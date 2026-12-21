"""Post-market learning agent with isolated edit + validated production apply."""

from __future__ import annotations

import difflib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from trading.codex_adapter import CodexError
from trading.hold_policy import min_agent_hold_minutes
from trading.research import (
    ResearchUpdate,
    apply_research_updates,
    board_for_evidence,
    board_path,
    load_research_board,
    save_research_board,
)
from trading.settings import (
    LearningAgentSettings,
    SystemSettings,
    load_launch_agent_settings,
    load_live_settings,
)
from trading.store import AuditStore


class LearningModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProposedChange(LearningModel):
    title: str = Field(max_length=300)
    rationale: str = Field(max_length=1200)
    risk: Literal["LOW", "MEDIUM", "HIGH"]
    files: list[str] = Field(max_length=30)
    research_goal_id: str | None = Field(default=None, max_length=80)


class DailyLearningReport(LearningModel):
    trading_day: str
    summary: str = Field(max_length=2000)
    operations: list[str] = Field(max_length=30)
    what_worked: list[str] = Field(max_length=20)
    gaps: list[str] = Field(max_length=20)
    lessons: list[str] = Field(max_length=20)
    proposed_changes: list[ProposedChange] = Field(max_length=20)
    next_session_focus: list[str] = Field(max_length=20)
    code_change_intent: bool
    research_updates: list[ResearchUpdate] = Field(default_factory=list, max_length=12)


def utc_bounds(local_day: date, timezone: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone)
    start = datetime.combine(local_day, time.min, zone).astimezone(UTC)
    end = datetime.combine(local_day, time.max, zone).astimezone(UTC)
    return start, end


def _decode_payload(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw[:2000]}


def collect_trading_evidence(
    database: Path,
    *,
    local_day: date,
    timezone: str,
) -> dict[str, Any]:
    start, end = utc_bounds(local_day, timezone)
    evidence: dict[str, Any] = {
        "trading_day": local_day.isoformat(),
        "timezone": timezone,
        "database_exists": database.exists(),
        "lanes": {
            "paper": "Simulated fills in paper_positions / PAPER_* audit events. No broker money.",
            "live": (
                "LIVE_* audit events and live_positions are real Robinhood Agentic activity. "
                "LIVE_RECONCILE is broker account state (cash, buying_power, unsettled_funds), "
                "not a naming-only paper adapter."
            ),
        },
        "event_counts": {},
        "paper_event_counts": {},
        "live_event_counts": {},
        "market_summary": {},
        "triggered_snapshot_summary": {},
        "paper_trade_performance": [],
        "paper_execution_events": [],
        "live_trade_performance": [],
        "decision_events": [],
        "decision_events_sampling": {
            "total_count": 0,
            "exported_count": 0,
            "truncated": False,
            "regular_event_selection": "first_120_by_id",
        },
        "paper_positions": [],
        "live_positions": [],
        "live_account_snapshots": [],
        "live_account_latest": None,
        "live_account_snapshot_integrity": {
            "ok": True,
            "required_fields": ["created_at", "cash", "buying_power", "unsettled_funds"],
            "issues": [],
            "reconcile_count": 0,
            "snapshot_count": 0,
        },
        "live_exit_unfilled_events": [],
        "live_exit_deferred_events": [],
        "live_entry_skipped_events": [],
        "live_hold_extensions": [],
        "live_hold_extension_summary": {
            "as_of": end.isoformat(),
            "reviewed_positions": 0,
            "extended_positions": 0,
        },
        "live_option_candidate_failures": [],
        "live_option_failure_code_counts": {},
        "scheduled_invocations": [],
        "scheduled_enter_hold_summary": {
            "scope": "all_invocations_due_on_local_day",
            "source": "scheduled_invocations.decision_json",
            "represents": "shared_scheduled_decisions_not_paper_or_live_fills",
            "enter_count": 0,
            "missing_or_invalid_hold_count": 0,
            "expected_hold_minutes_counts": {},
        },
    }
    if not database.exists():
        return evidence

    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        params = (start.isoformat(), end.isoformat())
        rows = connection.execute(
            """
            SELECT event_type, COUNT(*) AS count
            FROM audit_log
            WHERE created_at >= ? AND created_at <= ?
            GROUP BY event_type
            ORDER BY event_type
            """,
            params,
        ).fetchall()
        evidence["event_counts"] = {row["event_type"]: row["count"] for row in rows}
        evidence["paper_event_counts"] = {
            key: value
            for key, value in evidence["event_counts"].items()
            if key.startswith("PAPER_")
            or key.startswith("SCHEDULED_")
            or key in {"TRIGGERED", "AI_DECISION", "RISK_DECISION", "AI_FAILED"}
        }
        evidence["live_event_counts"] = {
            key: value for key, value in evidence["event_counts"].items() if key.startswith("LIVE_")
        }

        market = connection.execute(
            """
            SELECT
              COUNT(*) AS snapshots,
              MIN(json_extract(payload_json, '$.last')) AS low_snapshot,
              MAX(json_extract(payload_json, '$.last')) AS high_snapshot,
              SUM(
                CASE WHEN json_extract(payload_json, '$.crossed_above_vwap') IN (1, 'true')
                THEN 1 ELSE 0 END
              ) AS vwap_crosses,
              SUM(
                CASE WHEN json_extract(payload_json, '$.above_vwap') IN (1, 'true')
                THEN 1 ELSE 0 END
              ) AS above_vwap_snapshots,
              SUM(
                CASE WHEN json_extract(payload_json, '$.crossed_above_vwap') IN (1, 'true')
                  AND json_extract(payload_json, '$.higher_low_confirmed') IN (1, 'true')
                  AND json_extract(payload_json, '$.volume_ratio') >= 1.4
                THEN 1 ELSE 0 END
              ) AS full_signal_candidates
            FROM audit_log
            WHERE event_type='MARKET_SNAPSHOT'
              AND created_at >= ? AND created_at <= ?
            """,
            params,
        ).fetchone()
        evidence["market_summary"] = dict(market) if market else {}

        triggered = connection.execute(
            """
            SELECT
              COUNT(*) AS triggered_events,
              SUM(
                CASE WHEN json_extract(payload_json, '$.snapshot.crossed_above_vwap')
                  IN (1, 'true') THEN 1 ELSE 0 END
              ) AS vwap_crosses,
              SUM(
                CASE WHEN json_extract(payload_json, '$.snapshot.above_vwap')
                  IN (1, 'true') THEN 1 ELSE 0 END
              ) AS above_vwap,
              SUM(
                CASE WHEN json_extract(payload_json, '$.snapshot.higher_low_confirmed')
                  IN (1, 'true') THEN 1 ELSE 0 END
              ) AS higher_low_confirmed
            FROM audit_log
            WHERE event_type='TRIGGERED'
              AND created_at >= ? AND created_at <= ?
            """,
            params,
        ).fetchone()
        evidence["triggered_snapshot_summary"] = dict(triggered) if triggered else {}

        paper_rows = connection.execute(
            """
            SELECT event_type, correlation_id, created_at, payload_json
            FROM audit_log
            WHERE created_at >= ? AND created_at <= ?
              AND event_type IN (
                'PAPER_POSITION_OPENED', 'PAPER_POSITION_CLOSED', 'PAPER_FILL',
                'AI_FAILED', 'SCHEDULED_AI_SKIPPED', 'SCHEDULED_RUNTIME_FAILED',
                'SCHEDULED_EXTRA_CANCELLED', 'SCHEDULED_EXTRA_DECLINED'
              )
            ORDER BY id
            """,
            params,
        ).fetchall()
        sampled_rows = connection.execute(
            """
            SELECT event_type, correlation_id, created_at, payload_json,
                   COUNT(*) OVER () AS total_count
            FROM audit_log
            WHERE created_at >= ? AND created_at <= ?
              AND event_type IN (
                'TRIGGERED', 'AI_DECISION', 'RISK_DECISION', 'SCHEDULED_EXTRA_ENQUEUED'
              )
            ORDER BY id
            LIMIT 120
            """,
            params,
        ).fetchall()
        merged: dict[tuple[str, str, str], sqlite3.Row] = {}
        for row in [*paper_rows, *sampled_rows]:
            key = (row["event_type"], row["correlation_id"], row["created_at"])
            merged[key] = row
        evidence["decision_events"] = [
            {
                "event_type": row["event_type"],
                "correlation_id": row["correlation_id"],
                "created_at": row["created_at"],
                "payload": _decode_payload(row["payload_json"]),
            }
            for row in sorted(merged.values(), key=lambda item: item["created_at"])
        ]
        total_count = len(paper_rows) + (sampled_rows[0]["total_count"] if sampled_rows else 0)
        evidence["decision_events_sampling"].update(
            total_count=total_count,
            exported_count=len(evidence["decision_events"]),
            truncated=total_count > len(evidence["decision_events"]),
        )
        # Preserve execution timestamps and raw fills independently of the sampled
        # decision tail, which can contain only later WAIT decisions after compaction.
        evidence["paper_execution_events"] = [
            event
            for event in evidence["decision_events"]
            if event["event_type"]
            in {"PAPER_POSITION_OPENED", "PAPER_POSITION_CLOSED", "PAPER_FILL"}
        ]

        rows = connection.execute(
            """
            SELECT position_id, symbol, quantity, entry_price, stop_price,
                   take_profit_price, opened_at, exit_plan, next_review_at, status,
                   exit_price, closed_at, exit_reason, realized_pnl
            FROM paper_positions
            WHERE opened_at >= ? AND opened_at <= ?
               OR (closed_at IS NOT NULL AND closed_at >= ? AND closed_at <= ?)
            ORDER BY opened_at
            """,
            (*params, *params),
        ).fetchall()
        positions = [dict(row) for row in rows]
        evidence["paper_positions"] = positions
        performance: list[dict[str, Any]] = []
        for position in positions:
            item: dict[str, Any] = {
                "position_id": position["position_id"],
                "symbol": position["symbol"],
                "status": position["status"],
                "entry_price": position["entry_price"],
                "exit_price": position["exit_price"],
                "exit_reason": position["exit_reason"],
                "realized_pnl": position["realized_pnl"],
                "opened_at": position["opened_at"],
                "closed_at": position["closed_at"],
                "exit_plan": position.get("exit_plan") or "",
                "lane": "paper",
            }
            if position["opened_at"] and position["closed_at"]:
                opened = datetime.fromisoformat(str(position["opened_at"]))
                closed = datetime.fromisoformat(str(position["closed_at"]))
                if opened.tzinfo is None:
                    opened = opened.replace(tzinfo=UTC)
                if closed.tzinfo is None:
                    closed = closed.replace(tzinfo=UTC)
                item["holding_minutes"] = round(
                    (closed.astimezone(UTC) - opened.astimezone(UTC)).total_seconds() / 60,
                    2,
                )
                if position["entry_price"] and position["exit_price"]:
                    item["return_pct"] = round(
                        (float(position["exit_price"]) / float(position["entry_price"]) - 1) * 100,
                        4,
                    )
            performance.append(item)
        evidence["paper_trade_performance"] = performance

        rows = connection.execute(
            """
            SELECT invocation_id, kind, depth, due_at, status, error, decision_json
            FROM scheduled_invocations
            WHERE due_at >= ? AND due_at <= ?
            ORDER BY due_at
            LIMIT 200
            """,
            params,
        ).fetchall()
        evidence["scheduled_invocations"] = [
            {
                **{key: row[key] for key in row.keys() if key != "decision_json"},
                "decision": (
                    _decode_payload(row["decision_json"]) if row["decision_json"] else None
                ),
            }
            for row in rows
        ]

        # Aggregate independently of both the 200-invocation export limit and
        # prompt compaction. These are requested durations, not broker fills or
        # durations after the live floor has been enforced.
        hold_summary = evidence["scheduled_enter_hold_summary"]
        for row in connection.execute(
            """
            SELECT decision_json FROM scheduled_invocations
            WHERE due_at >= ? AND due_at <= ? AND decision_json IS NOT NULL
            """,
            params,
        ):
            decision = _decode_payload(row["decision_json"])
            if not isinstance(decision, dict) or decision.get("decision") != "ENTER":
                continue
            hold_summary["enter_count"] += 1
            minutes = decision.get("expected_hold_minutes")
            if type(minutes) is not int or not 1 <= minutes <= 2880:
                hold_summary["missing_or_invalid_hold_count"] += 1
                continue
            key = str(minutes)
            counts = hold_summary["expected_hold_minutes_counts"]
            counts[key] = counts.get(key, 0) + 1

        live_rows = connection.execute(
            """
            SELECT position_id, instrument, symbol, quantity, entry_price, entry_cost_usd,
                   stop_price, take_profit_price, opened_at, status,
                   exit_price, closed_at, exit_reason, realized_pnl
            FROM live_positions
            WHERE opened_at >= ? AND opened_at <= ?
               OR (closed_at IS NOT NULL AND closed_at >= ? AND closed_at <= ?)
            ORDER BY opened_at
            """,
            (*params, *params),
        ).fetchall()
        live_positions = [dict(row) for row in live_rows]
        evidence["live_positions"] = live_positions
        live_performance: list[dict[str, Any]] = []
        for position in live_positions:
            item = {
                "position_id": position["position_id"],
                "instrument": position.get("instrument"),
                "symbol": position["symbol"],
                "status": position["status"],
                "entry_price": position["entry_price"],
                "exit_price": position["exit_price"],
                "exit_reason": position["exit_reason"],
                "realized_pnl": position["realized_pnl"],
                "opened_at": position["opened_at"],
                "closed_at": position["closed_at"],
                "lane": "live",
                # Reconciliation can close a local record without a broker fill price.
                "pnl_evidence_status": (
                    "UNVERIFIED_BROKER_ABSENT"
                    if position["exit_reason"] == "BROKER_ABSENT"
                    else "LOCAL_RECORD"
                ),
            }
            if position["opened_at"] and position["closed_at"]:
                opened = datetime.fromisoformat(str(position["opened_at"]))
                closed = datetime.fromisoformat(str(position["closed_at"]))
                if opened.tzinfo is None:
                    opened = opened.replace(tzinfo=UTC)
                if closed.tzinfo is None:
                    closed = closed.replace(tzinfo=UTC)
                item["holding_minutes"] = round(
                    (closed.astimezone(UTC) - opened.astimezone(UTC)).total_seconds() / 60,
                    2,
                )
            live_performance.append(item)
        evidence["live_trade_performance"] = live_performance

        reconcile_rows = connection.execute(
            """
            SELECT created_at, payload_json
            FROM audit_log
            WHERE event_type='LIVE_RECONCILE'
              AND created_at >= ? AND created_at <= ?
            ORDER BY id DESC
            LIMIT 5
            """,
            params,
        ).fetchall()
        snapshots: list[dict[str, Any]] = []
        for row in reconcile_rows:
            payload = _decode_payload(row["payload_json"])
            if not isinstance(payload, dict):
                continue
            snapshots.append(
                {
                    "created_at": row["created_at"],
                    "cash": payload.get("cash"),
                    "buying_power": payload.get("buying_power"),
                    "unsettled_funds": payload.get("unsettled_funds"),
                    # LIVE_RECONCILE stores broker_* keys; keep both names for clarity.
                    "broker_equity_positions": payload.get("broker_equity_positions"),
                    "broker_option_positions": payload.get("broker_option_positions"),
                    "equity_positions": payload.get("broker_equity_positions"),
                    "option_positions": payload.get("broker_option_positions"),
                    "local_open": payload.get("local_open"),
                    "untracked_broker_positions": payload.get("untracked_broker_positions"),
                    "divergences": payload.get("divergences"),
                }
            )
        evidence["live_account_snapshots"] = snapshots
        evidence["live_account_latest"] = snapshots[0] if snapshots else None

        reconcile_count = int(evidence["live_event_counts"].get("LIVE_RECONCILE", 0) or 0)
        live_fill_count = int(evidence["live_event_counts"].get("LIVE_ENTRY_FILLED", 0) or 0) + int(
            evidence["live_event_counts"].get("LIVE_EXIT_FILLED", 0) or 0
        )
        integrity_issues: list[str] = []
        required_fields = ["created_at", "cash", "buying_power", "unsettled_funds"]
        if (reconcile_count > 0 or live_fill_count > 0) and not snapshots:
            integrity_issues.append(
                "LIVE_RECONCILE or live fills exist but live_account_snapshots is empty"
            )
        for snap in snapshots:
            missing = [field for field in required_fields if snap.get(field) is None]
            if missing:
                integrity_issues.append(
                    f"snapshot {snap.get('created_at')} missing fields: {', '.join(missing)}"
                )
        evidence["live_account_snapshot_integrity"] = {
            "ok": not integrity_issues,
            "required_fields": required_fields,
            "issues": integrity_issues,
            "reconcile_count": reconcile_count,
            "snapshot_count": len(snapshots),
            "latest_created_at": snapshots[0]["created_at"] if snapshots else None,
            "latest_cash": snapshots[0].get("cash") if snapshots else None,
            "latest_buying_power": snapshots[0].get("buying_power") if snapshots else None,
            "latest_unsettled_funds": snapshots[0].get("unsettled_funds") if snapshots else None,
        }

        exit_unfilled_rows = connection.execute(
            """
            SELECT created_at, payload_json
            FROM audit_log
            WHERE event_type='LIVE_EXIT_UNFILLED'
              AND created_at >= ? AND created_at <= ?
            ORDER BY created_at
            """,
            params,
        ).fetchall()
        filled_by_position: dict[str, dict[str, Any]] = {}
        for position in live_positions:
            pid = str(position.get("position_id") or "")
            if pid and position.get("status") == "CLOSED":
                filled_by_position[pid] = {
                    "closed_at": position.get("closed_at"),
                    "exit_reason": position.get("exit_reason"),
                    "exit_price": position.get("exit_price"),
                    "realized_pnl": position.get("realized_pnl"),
                    "pnl_evidence_status": (
                        "UNVERIFIED_BROKER_ABSENT"
                        if position.get("exit_reason") == "BROKER_ABSENT"
                        else "LOCAL_RECORD"
                    ),
                }
        exit_events: list[dict[str, Any]] = []
        for row in exit_unfilled_rows:
            payload = _decode_payload(row["payload_json"])
            if not isinstance(payload, dict):
                continue
            position_id = str(payload.get("position_id") or "")
            later = filled_by_position.get(position_id)
            still_open = later is None
            if later is not None:
                final_disposition = (
                    "LOCAL_CLOSED_BROKER_ABSENT"
                    if later["exit_reason"] == "BROKER_ABSENT"
                    else "LATER_FILLED_OR_CLOSED"
                )
            elif payload.get("disposition"):
                final_disposition = str(payload["disposition"])
            else:
                final_disposition = "STILL_OPEN_OR_UNKNOWN"
            exit_events.append(
                {
                    "created_at": row["created_at"],
                    "position_id": position_id or None,
                    "instrument": payload.get("instrument"),
                    "symbol": payload.get("symbol"),
                    "option_id": payload.get("option_id"),
                    "quantity": payload.get("quantity"),
                    "reason": payload.get("reason"),
                    "order_id": payload.get("order_id"),
                    "state": payload.get("state"),
                    "error": payload.get("error"),
                    "request": payload.get("request"),
                    "attempt_count": payload.get("attempt_count", 1),
                    "retries_remaining": payload.get("retries_remaining", 0),
                    "still_open_at_event": payload.get("still_open", True),
                    "disposition_at_event": payload.get("disposition"),
                    "final_disposition": final_disposition,
                    "later_close": later,
                    "still_open_at_eod": still_open,
                }
            )
        evidence["live_exit_unfilled_events"] = exit_events

        # A deferred agent EXIT is not an unfilled broker order. Preserve its
        # original hold-policy context independently of sampled paper decisions.
        deferred_rows = connection.execute(
            """
            SELECT correlation_id, created_at, payload_json
            FROM audit_log
            WHERE event_type='LIVE_EXIT_DEFERRED'
              AND created_at >= ? AND created_at <= ?
            ORDER BY id
            """,
            params,
        ).fetchall()
        evidence["live_exit_deferred_events"] = [
            {
                "event_type": "LIVE_EXIT_DEFERRED",
                "correlation_id": row["correlation_id"],
                "created_at": row["created_at"],
                "payload": _decode_payload(row["payload_json"]),
            }
            for row in deferred_rows
        ]

        # Keep skipped real-money entries explainable even when decision tails
        # are sampled or dropped from the learning prompt.
        skipped_rows = connection.execute(
            """
            SELECT correlation_id, created_at, payload_json
            FROM audit_log
            WHERE event_type='LIVE_ENTRY_SKIPPED'
              AND created_at >= ? AND created_at <= ?
            ORDER BY id
            """,
            params,
        ).fetchall()
        evidence["live_entry_skipped_events"] = [
            {
                "event_type": "LIVE_ENTRY_SKIPPED",
                "correlation_id": row["correlation_id"],
                "created_at": row["created_at"],
                "payload": _decode_payload(row["payload_json"]),
            }
            for row in skipped_rows
        ]

        # Hold-extension trial: the review at each first expiry, and what an extension
        # added or cost against selling there.
        extension_rows = connection.execute(
            """
            SELECT created_at, event_type, payload_json
            FROM audit_log
            WHERE event_type IN ('LIVE_HOLD_EXTEND_DECISION', 'LIVE_HOLD_EXTEND_RESULT')
              AND created_at >= ? AND created_at <= ?
            ORDER BY created_at
            """,
            params,
        ).fetchall()
        extensions: list[dict[str, Any]] = []
        for row in extension_rows:
            payload = _decode_payload(row["payload_json"])
            if isinstance(payload, dict):
                extensions.append(
                    {"created_at": row["created_at"], "event": row["event_type"], **payload}
                )
        evidence["live_hold_extensions"] = extensions
        # Daily events alone cannot supply the trial's running trade count.
        # Count positions, not audit rows, and exclude evidence after this report day.
        extension_summary = connection.execute(
            """
            SELECT
              COUNT(DISTINCT json_extract(payload_json, '$.position_id'))
                AS reviewed_positions,
              COUNT(DISTINCT CASE
                WHEN json_extract(payload_json, '$.extend') IN (1, 'true')
                THEN json_extract(payload_json, '$.position_id') END)
                AS extended_positions
            FROM audit_log
            WHERE event_type='LIVE_HOLD_EXTEND_DECISION' AND created_at <= ?
            """,
            (end.isoformat(),),
        ).fetchone()
        evidence["live_hold_extension_summary"] = {
            "as_of": end.isoformat(),
            **dict(extension_summary),
        }

        option_fail_rows = connection.execute(
            """
            SELECT created_at, payload_json
            FROM audit_log
            WHERE event_type='LIVE_OPTION_CANDIDATE_FAILED'
              AND created_at >= ? AND created_at <= ?
            ORDER BY created_at
            """,
            params,
        ).fetchall()
        option_failures: list[dict[str, Any]] = []
        failure_code_counts: dict[str, int] = {}
        for row in option_fail_rows:
            payload = _decode_payload(row["payload_json"])
            if not isinstance(payload, dict):
                continue
            items = payload.get("failure_items") or []
            codes: list[str] = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("code"):
                        code = str(item["code"])
                        codes.append(code)
                        failure_code_counts[code] = failure_code_counts.get(code, 0) + 1
                    elif isinstance(item, str) and item.strip():
                        codes.append("OTHER")
                        failure_code_counts["OTHER"] = failure_code_counts.get("OTHER", 0) + 1
            if not codes:
                # Legacy opaque failures (e.g. error=NO_CANDIDATE with no items).
                opaque = str(payload.get("error") or "UNKNOWN")
                codes = [opaque]
                failure_code_counts[opaque] = failure_code_counts.get(opaque, 0) + 1
            option_failures.append(
                {
                    "created_at": row["created_at"],
                    "symbol": payload.get("symbol"),
                    "error": payload.get("error"),
                    "failure_items": items if isinstance(items, list) else [],
                    "failure_codes": codes,
                    "elapsed_seconds": payload.get("elapsed_seconds"),
                    "screens": payload.get("screens"),
                }
            )
        evidence["live_option_candidate_failures"] = option_failures
        evidence["live_option_failure_code_counts"] = failure_code_counts
    finally:
        connection.close()
    return evidence


def evidence_for_learning_agent(
    evidence: dict[str, Any],
    *,
    max_chars: int = 60000,
) -> dict[str, Any]:
    """Compact evidence so critical live facts are not truncated out of the Codex prompt.

    scheduled_invocations / decision_events can dominate JSON size; keep counts and
    a short tail, and put account integrity / option failures near the top.
    """
    compact: dict[str, Any] = {
        "trading_day": evidence.get("trading_day"),
        "timezone": evidence.get("timezone"),
        "lanes": evidence.get("lanes"),
        "pre_market_session": evidence.get("pre_market_session"),
        "event_counts": evidence.get("event_counts"),
        "paper_event_counts": evidence.get("paper_event_counts"),
        "live_event_counts": evidence.get("live_event_counts"),
        "market_summary": evidence.get("market_summary"),
        "triggered_snapshot_summary": evidence.get("triggered_snapshot_summary"),
        "live_account_snapshot_integrity": evidence.get("live_account_snapshot_integrity"),
        "live_account_latest": evidence.get("live_account_latest"),
        "live_account_snapshots": evidence.get("live_account_snapshots"),
        "live_trade_performance": evidence.get("live_trade_performance"),
        "live_positions": evidence.get("live_positions"),
        "live_exit_unfilled_events": evidence.get("live_exit_unfilled_events"),
        "live_exit_deferred_events": evidence.get("live_exit_deferred_events"),
        "live_entry_skipped_events": evidence.get("live_entry_skipped_events"),
        "live_hold_extensions": evidence.get("live_hold_extensions"),
        "live_hold_extension_summary": evidence.get("live_hold_extension_summary"),
        "live_option_failure_code_counts": evidence.get("live_option_failure_code_counts"),
        "live_option_candidate_failures": evidence.get("live_option_candidate_failures"),
        "paper_trade_performance": evidence.get("paper_trade_performance"),
        "paper_execution_events": evidence.get("paper_execution_events"),
        "paper_positions": evidence.get("paper_positions"),
        "error_logs": evidence.get("error_logs"),
        "error_log_metadata": evidence.get("error_log_metadata"),
        "learning_history": evidence.get("learning_history"),
        "experiment_results": evidence.get("experiment_results"),
        "research_board": evidence.get("research_board"),
        "scheduled_enter_hold_summary": evidence.get("scheduled_enter_hold_summary"),
    }
    decisions = evidence.get("decision_events") or []
    scheduled = evidence.get("scheduled_invocations") or []
    sampling = evidence.get("decision_events_sampling")
    compact["decision_events_sampling"] = sampling
    compact["decision_events_count"] = sampling["total_count"] if sampling else len(decisions)
    compact["decision_events_tail_scope"] = "exported_sample"
    compact["decision_events_tail"] = decisions[-15:]
    compact["scheduled_invocations_count"] = len(scheduled)
    compact["scheduled_invocations_tail"] = scheduled[-15:]

    encoded = json.dumps(compact, ensure_ascii=False, default=str)
    if len(encoded) <= max_chars:
        return compact
    # Drop bulky tails first while preserving integrity / live money facts.
    compact["decision_events_tail"] = decisions[-5:]
    compact["scheduled_invocations_tail"] = scheduled[-5:]
    compact["paper_positions"] = (evidence.get("paper_positions") or [])[-10:]
    encoded = json.dumps(compact, ensure_ascii=False, default=str)
    if len(encoded) <= max_chars:
        return compact
    compact["error_logs"] = (str(evidence.get("error_logs") or ""))[:2000]
    compact["decision_events_tail"] = []
    compact["scheduled_invocations_tail"] = []
    return compact


def _copy_workspace(root: Path, destination: Path, paths: list[Path]) -> None:
    ignore = shutil.ignore_patterns(
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "*.pyc",
        "var",
        "backups",
    )
    for relative in paths:
        source = root / relative
        target = destination / relative
        if not source.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, ignore=ignore)
        else:
            shutil.copy2(source, target)


def _text_files(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
            continue
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        try:
            result[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return result


def create_unified_patch(before: dict[str, str], after: dict[str, str]) -> str:
    chunks: list[str] = []
    for relative in sorted(before.keys() | after.keys()):
        old = before.get(relative)
        new = after.get(relative)
        if old == new:
            continue
        old_lines = [] if old is None else old.splitlines(keepends=True)
        new_lines = [] if new is None else new.splitlines(keepends=True)
        chunks.extend(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile="/dev/null" if old is None else f"a/{relative}",
                tofile="/dev/null" if new is None else f"b/{relative}",
            )
        )
    return "".join(chunks)


def _python_and_ruff(root: Path) -> tuple[str, list[str]]:
    """The project interpreter and a ruff invocation.

    `root` may itself be an isolated workspace (the tests exercise this code from inside
    one), and a workspace has no .venv. Falling back to the running interpreter keeps
    validation relocatable; a hard-coded `<root>/.venv/bin/python` made every patch fail.
    """
    venv_python = root / ".venv/bin/python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    return python, [python, "-m", "ruff"]


def _normalize_workspace(root: Path, workspace: Path) -> str:
    """Auto-fix/format the isolated tree so style nits do not block merges."""
    _, ruff = _python_and_ruff(root)
    commands = [
        [*ruff, "check", "--fix", "src", "tests"],
        [*ruff, "format", "src", "tests"],
    ]
    output: list[str] = []
    env = _workspace_env(workspace)
    for command in commands:
        completed = subprocess.run(
            command,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        output.append(f"$ {' '.join(command[1:])}\n{completed.stdout}{completed.stderr}".strip())
    return "\n\n".join(output)


def _workspace_env(workspace: Path) -> dict[str, str]:
    """Environment that makes ``import trading`` resolve to the isolated workspace.

    The project venv is an editable install whose ``.pth`` points at the production
    ``src``. Without this override the tests would import production code, so every
    patch that changes ``src/`` (with a matching new test) would fail validation.
    """
    env = dict(os.environ)
    src = str(workspace / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
    return env


def _run_validation(root: Path, workspace: Path) -> tuple[bool, str]:
    python, ruff = _python_and_ruff(root)
    env = _workspace_env(workspace)
    commands = [
        [*ruff, "check", "src", "tests"],
        [*ruff, "format", "--check", "src", "tests"],
        [python, "-m", "pytest", "-q", "tests"],
    ]
    output: list[str] = []
    passed = True

    # Guard: fail loudly if validation would test anything other than the workspace.
    probe = subprocess.run(
        [python, "-c", "import trading, sys; sys.stdout.write(trading.__file__)"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    resolved = Path(probe.stdout.strip()).resolve() if probe.stdout.strip() else None
    if resolved is None or not resolved.is_relative_to(workspace.resolve()):
        output.append(
            "VALIDATION_IMPORT_ISOLATION_FAILED: `trading` resolved to "
            f"{resolved} instead of the isolated workspace {workspace}"
        )
        return False, "\n\n".join(output)
    output.append(f"import trading -> {resolved}")

    for command in commands:
        completed = subprocess.run(
            command,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        output.append(f"$ {' '.join(command[1:])}\n{completed.stdout}{completed.stderr}".strip())
        if completed.returncode != 0:
            passed = False
    return passed, "\n\n".join(output)


def changed_relative_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(
        relative
        for relative in (before.keys() | after.keys())
        if before.get(relative) != after.get(relative)
    )


def apply_validated_workspace_changes(
    root: Path,
    workspace: Path,
    *,
    before: dict[str, str],
    after: dict[str, str],
) -> list[str]:
    """Copy validated file contents from the isolated workspace into the project root."""
    applied: list[str] = []
    for relative in changed_relative_paths(before, after):
        destination = root / relative
        if relative not in after:
            if destination.exists() or destination.is_symlink():
                destination.unlink()
                applied.append(relative)
            continue
        source = workspace / relative
        if not source.is_file():
            raise FileNotFoundError(f"validated workspace missing file: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        applied.append(relative)
    return applied


def compact_experiment_report(report: dict[str, Any]) -> dict[str, Any]:
    """Replay results trimmed to what the agent needs to judge a variant."""
    keep = (
        "trades",
        "win_rate_pct",
        "mean_return_pct",
        "mean_ci_lower_pct",
        "random_entry_mean_pct",
        "excess_vs_random_mean_pct",
        "excess_ci_lower_pct",
        "first_half_mean_pct",
        "second_half_mean_pct",
        "max_drawdown_pct",
        "exits",
    )
    results = {
        name: {
            "description": entry.get("description"),
            "verdict": entry.get("verdict"),
            **{key: entry.get("stats", {}).get(key) for key in keep},
        }
        for name, entry in report.get("results", {}).items()
    }
    compact: dict[str, Any] = {
        "status": "ok",
        "data": report.get("data"),
        "alpha_per_variant": report.get("alpha_per_variant"),
        "results": results,
    }
    if report.get("ai_decision_value"):
        compact["ai_decision_value"] = report["ai_decision_value"]
    return compact


def run_experiment_replay(
    root: Path,
    settings: LearningAgentSettings,
    database: Path,
    *,
    experiments_path: Path | None = None,
    with_ai_value: bool = True,
) -> dict[str, Any]:
    """Replay the experiments file over the stored bar feed. Never raises.

    `experiments_path` lets the pipeline score variants the agent just added in its
    isolated workspace, against the real data on the running tree.
    """
    try:
        from trading.backtest import (
            ai_decision_value,
            load_bars,
            load_experiments,
            run_experiments,
        )

        bars_path = root / settings.bars_file
        if not bars_path.exists():
            return {"status": "unavailable", "reason": f"no bar feed at {settings.bars_file}"}
        experiments = load_experiments(experiments_path or root / settings.experiments_file)
        bars = load_bars(bars_path)
        report = run_experiments(experiments, bars)
        if with_ai_value:
            report["ai_decision_value"] = ai_decision_value(database, bars, experiments.baseline)
        return report
    except Exception as exc:  # evidence must never take the learning run down
        return {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}


def protected_hits(changed: list[str], protected: list[str]) -> list[str]:
    """Changed files that fall under a protected file or directory prefix."""
    rules = [rule.strip().strip("/") for rule in protected if rule.strip()]
    return sorted(
        path
        for path in changed
        if any(path == rule or path.startswith(rule + "/") for rule in rules)
    )


def snapshot_originals(root: Path, relatives: list[str]) -> dict[str, bytes | None]:
    """Current bytes of each file (None when absent) so an apply can be undone exactly."""
    originals: dict[str, bytes | None] = {}
    for relative in relatives:
        target = root / relative
        originals[relative] = target.read_bytes() if target.is_file() else None
    return originals


def restore_originals(root: Path, originals: dict[str, bytes | None]) -> None:
    for relative, content in originals.items():
        target = root / relative
        if content is None:
            if target.exists() or target.is_symlink():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def write_apply_update_log(
    path: Path,
    *,
    trading_day: str,
    applied_files: list[str],
    proposed_changes: list[Any],
    daemon_restarts: list[dict[str, str]],
    rolled_back: bool = False,
) -> None:
    """Append one production-apply record: what changed and why."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("# Learning Agent 合入记录\n\n", encoding="utf-8")
    reasons: list[str] = []
    for change in proposed_changes:
        if hasattr(change, "title"):
            title = str(change.title)
            rationale = str(change.rationale)
            files = list(change.files)
            risk = str(change.risk)
        elif isinstance(change, dict):
            title = str(change.get("title") or "")
            rationale = str(change.get("rationale") or "")
            files = [str(item) for item in (change.get("files") or [])]
            risk = str(change.get("risk") or "")
        else:
            continue
        reasons.append(
            f"- **{title}**（风险 `{risk}`）\n"
            f"  - 原因：{rationale}\n"
            f"  - 提案文件：{', '.join(f'`{item}`' for item in files) or '无'}"
        )

    def _restart_status(item: dict[str, str]) -> str:
        return "ok" if item.get("ok") in {True, "True", "true"} else "fail"

    restart_line = (
        ", ".join(f"{item.get('label', '?')}:{_restart_status(item)}" for item in daemon_restarts)
        or "无"
    )
    outcome = "已回滚" if rolled_back else "已合入并激活"
    block = (
        f"## {trading_day} · {datetime.now(UTC).isoformat()}\n\n"
        f"- 结果：{outcome}\n"
        f"- 合入文件：{', '.join(f'`{item}`' for item in applied_files) or '无'}\n"
        f"- 服务重启：{restart_line}\n"
        f"- 改动原因：\n"
        f"{chr(10).join(reasons) if reasons else '  - （报告未写明 proposed_changes）'}\n\n"
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(block)


def run_post_apply_check(root: Path, timeout_seconds: int = 900) -> tuple[bool, str]:
    """Run the suite against the *running* tree after files were written into it."""
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "tests"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"post-apply pytest timed out after {timeout_seconds}s"
    tail = (completed.stdout + completed.stderr)[-1500:]
    return completed.returncode == 0, tail


def collect_learning_history(
    root: Path,
    proposal_dir: Path,
    database: Path,
    local_day: date,
    days: int,
) -> list[dict[str, Any]]:
    """What the agent proposed on recent days and what actually happened to it.

    Without this the agent re-proposed the same fix every day for two months, because
    each run starts from a fresh copy of the tree and no memory of prior runs.
    """
    if days <= 0:
        return []
    outcomes: dict[str, dict[str, Any]] = {}
    if database.exists():
        connection = sqlite3.connect(database)
        try:
            rows = connection.execute(
                "SELECT correlation_id, payload_json FROM audit_log "
                "WHERE event_type='DAILY_LEARNING_COMPLETED' ORDER BY id DESC LIMIT 120"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            connection.close()
        for correlation_id, raw in rows:
            decoded = _decode_payload(raw)
            if isinstance(decoded, dict):
                outcomes.setdefault(str(correlation_id), decoded)
    history: list[dict[str, Any]] = []
    for offset in range(1, days + 1):
        day = (local_day - timedelta(days=offset)).isoformat()
        report_path = root / proposal_dir / day / "report.json"
        if not report_path.is_file():
            continue
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        outcome = outcomes.get(day, {})
        history.append(
            {
                "day": day,
                "proposals": [
                    {
                        "title": item.get("title"),
                        "risk": item.get("risk"),
                        "files": item.get("files"),
                    }
                    for item in report.get("proposed_changes", [])
                ],
                "had_patch": bool(outcome.get("patch")),
                "validation_passed": outcome.get("validation_passed"),
                "applied_files": outcome.get("applied_files") or [],
                "held_for_review": outcome.get("held_for_review") or [],
                "rolled_back": bool(outcome.get("rolled_back")),
            }
        )
    return history


def restart_trading_daemons(root: Path | None = None) -> list[dict[str, str]]:
    """Reload paper/scheduled/live so applied code is what the next session runs."""
    labels_config = load_launch_agent_settings(root or Path.cwd())
    labels = [
        labels_config.paper,
        labels_config.scheduled_codex,
        labels_config.live,
    ]
    results: list[dict[str, str]] = []
    uid = subprocess.run(
        ["id", "-u"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    for label in labels:
        target = f"gui/{uid}/{label}" if uid else label
        completed = subprocess.run(
            ["launchctl", "kickstart", "-k", target],
            capture_output=True,
            text=True,
            check=False,
        )
        results.append(
            {
                "label": label,
                "ok": str(completed.returncode == 0),
                "detail": (completed.stdout or completed.stderr or "").strip()[:500],
            }
        )
    return results


def _research_journal_block(evidence: dict[str, Any]) -> str:
    board = evidence.get("research_board") or {}
    active = board.get("active_goals") or []
    merge = evidence.get("research_merge") or {}
    lines: list[str] = []
    if active:
        for goal in active:
            phase = next(
                (
                    item.get("name")
                    for item in (goal.get("phases") or [])
                    if item.get("status") == "active"
                ),
                "?",
            )
            lines.append(
                f"- `{goal.get('id')}` · {goal.get('title')} · 状态 `{goal.get('status')}` · "
                f"阶段 `{phase}` · 截止 `{goal.get('due_on')}`"
            )
            if goal.get("hypothesis"):
                lines.append(f"  - 假设：{goal['hypothesis']}")
    else:
        lines.append("- 当前无进行中的研究目标（允许 1～3 个并行）。")
    accepted = merge.get("accepted") or []
    rejected = merge.get("rejected") or []
    if accepted:
        lines.append(f"- 今日推进：{', '.join(accepted)}")
    if rejected:
        lines.append(f"- 未接受：{', '.join(rejected)}")
    return "\n".join(lines)


def render_journal(
    report: DailyLearningReport,
    *,
    evidence: dict[str, Any],
    patch_path: Path | None,
    validation_passed: bool,
    validation_output: str,
    production_changes_applied: bool = False,
    applied_files: list[str] | None = None,
) -> str:
    def bullets(values: list[str]) -> str:
        return "\n".join(f"- {value}" for value in values) if values else "- 无"

    changes = "\n".join(
        (
            f"### {index}. {change.title}\n"
            f"- 风险：`{change.risk}`\n"
            f"- 原因：{change.rationale}\n"
            f"- 文件：{', '.join(f'`{path}`' for path in change.files) or '无'}"
        )
        for index, change in enumerate(report.proposed_changes, start=1)
    )
    patch_note = str(patch_path) if patch_path else "未生成代码补丁"
    if patch_path is None and not validation_output:
        validation_label = "未执行（没有代码变更）"
    else:
        validation_label = "通过" if validation_passed else "未通过"
    session = evidence.get("pre_market_session") or {}
    if session.get("labels"):
        watch_block = ", ".join(f"`{label}`" for label in session["labels"])
        focus_block = (
            f"- 状态：`{session.get('status')}`\n"
            f"- 名单：{watch_block}\n"
            f"- 正股可用：{', '.join(session.get('equity_symbols') or []) or '_无_'}\n"
            f"- 期权可用：{', '.join(session.get('option_symbols') or []) or '_无_'}"
        )
    else:
        focus_block = "- _无盘前名单_"
    return f"""---
title: "{report.trading_day} 每日交易学习"
date: {report.trading_day}
type: trading-learning
status: review-required
tags: [trading, ai, paper-trading, learning]
---

# {report.trading_day} 每日交易学习

> 本日记由 13:15 PT 学习 Agent 生成。代码先在隔离副本修改；自动验证通过后直接合入运行树
> 并重启交易服务，原因写入 `user/learning/UPDATE_LOG.md`。验证失败则不合入。

## 盘前观察（focus）

{focus_block}

## 今日总结

{report.summary}

## 今日操作

{bullets(report.operations)}

## 做得好的

{bullets(report.what_worked)}

## 不足

{bullets(report.gaps)}

## 学到的内容

{bullets(report.lessons)}

## 研究目标

{_research_journal_block(evidence)}

## 优化建议

{changes or "本日没有足够证据支持系统修改。"}

## 下一交易日重点

{bullets(report.next_session_focus)}

## 证据摘要

```json
{json.dumps(evidence, ensure_ascii=False, indent=2)}
```

## 隔离修改验证

- 补丁：`{patch_note}`
- 自动测试：{validation_label}
- 生产合入：{"已写入运行树" if production_changes_applied else "未写入运行树"}
- 合入文件：{", ".join(f"`{path}`" for path in (applied_files or [])) or "无"}

```text
{validation_output or "没有代码变更，无需执行验证。"}
```
"""


def _upsert_changelog_entry(path: Path, local_day: date, entry: str) -> None:
    day = local_day.isoformat()
    start_marker = f"<!-- daily-learning:{day}:start -->"
    end_marker = f"<!-- daily-learning:{day}:end -->"
    wrapped = f"{start_marker}\n{entry.rstrip()}\n{end_marker}\n"
    content = path.read_text(encoding="utf-8")
    if start_marker in content and end_marker in content:
        start = content.index(start_marker)
        end = content.index(end_marker, start) + len(end_marker)
        updated = content[:start] + wrapped.rstrip() + content[end:]
    else:
        legacy = f"## {day}\n"
        if legacy in content:
            start = content.index(legacy)
            next_heading = content.find("\n## ", start + len(legacy))
            end = len(content) if next_heading == -1 else next_heading + 1
            updated = content[:start] + wrapped + content[end:]
        else:
            updated = content.rstrip() + "\n\n" + wrapped
    path.write_text(updated.rstrip() + "\n", encoding="utf-8")


class DailyLearningAgent:
    def __init__(
        self,
        *,
        root: Path,
        database: Path,
        system: SystemSettings,
        settings: LearningAgentSettings,
        post_apply_check: Callable[[Path], tuple[bool, str]] | None = None,
    ) -> None:
        self.root = root
        self.database = database
        self.system = system
        self.settings = settings
        self.post_apply_check = post_apply_check or run_post_apply_check

    def _state(self, payload: dict[str, Any]) -> None:
        path = self.root / "var/daily_learning_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    def _log_context(self, *, metadata: dict[str, Any] | None = None) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for name in [
            "market-data.err.log",
            "paper-runtime.err.log",
            "scheduled-codex.err.log",
        ]:
            path = self.root / "var/logs" / name
            if path.exists():
                result[name] = path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
                if metadata is not None:
                    metadata[name] = {
                        "file_modified_at": datetime.fromtimestamp(
                            path.stat().st_mtime, UTC
                        ).isoformat(),
                        "collected_at": datetime.now(UTC).isoformat(),
                        "filtered_by_trading_day": False,
                        "event_time_status": "UNKNOWN",
                        "note": "日志尾部未按交易日筛选；文件修改时间不代表各条错误发生时间。",
                    }
        return result

    def _run_codex(
        self,
        workspace: Path,
        evidence: dict[str, Any],
    ) -> DailyLearningReport:
        trading_day = str(evidence.get("trading_day") or "")
        try:
            hold_floor = min_agent_hold_minutes(date.fromisoformat(trading_day))
        except ValueError:
            hold_floor = min_agent_hold_minutes()
        live = load_live_settings(self.root)
        notional_cap = (
            "none" if live.max_equity_notional_usd is None else f"${live.max_equity_notional_usd:g}"
        )
        prompt = f"""
You are the daily learning and improvement agent for a dual-lane trading system:
paper (simulated) and live (real Robinhood money).
You are working in a disposable isolated copy of the project, never the running project.

Change policy (follow strictly):
- Systemic / observability / audit gaps MAY be fixed the same day when the fix is
  low-risk and does not change entry/exit judgment (logging, schemas, evidence export,
  integrity checks, structured failure codes). Prefer implementing these over prose-only
  proposals with empty files[].
- Trading judgment / threshold / filter looseness / hold-time rules should wait for
  multi-day evidence unless they ride an open research goal that has reached
  ready_to_apply with multi-day findings (see research program below).

Research program (this trading system's daily learning agent — not Cursor):
- Maintain 1–3 concurrent research goals on research_board. You invent the goals,
  except a goal already on the board stays until it is applied, abandoned with
  evidence, or expires. Advance an active goal every run.
- expected_hold_minutes is a judgment of how long this thesis should be held.
  Do not collapse the choice onto 60 or 90. Do not raise the live hold floor.
  Each ENTER sets its own stop_price and take_profit_price. Do not restore a
  fixed 1% stop or a fixed 1.5% target. Each renewal resets the hold time,
  stop_price, and take_profit_price. Do not revert that. Do not change the hold
  clock or disable hold extension unless a goal is ready_to_apply with multi-day
  evidence.
- Each goal is phased (define → gather → validate → apply) and may span several days,
  but due_on is capped at about 15 calendar days; overdue goals auto-expire.
- Every run: either create a missing useful goal, or advance at least one active goal
  a little via research_updates (note / set_phase / add_finding / ready_to_apply /
  mark_applied / abandon). Empty research_updates is allowed only when the board is
  healthy and today's evidence truly adds nothing.
- Validation methods you may use across days: live/paper performance comparisons,
  hold-extension outcomes, experiment replay variants in config/experiments.yaml,
  telemetry/audit patches that make the next days measurable, journal/history diffs.
- When a goal is ready_to_apply and evidence supports it, implement the smallest
  strategy/code change in this workspace, put research_goal_id on proposed_changes,
  and emit mark_applied after you intend the merge (the pipeline still requires
  ruff+pytest). Prefer experiments.yaml first for pure judgment knobs; promote into
  live prompts/config/code only with multi-day or EVIDENCE_STRONG support.
- Do not open a fourth active goal. Abandon stale or disproven goals instead.

Tasks:
1. Summarize the supplied trading-day evidence and operational behavior.
2. ALWAYS separate paper vs live. Never treat LIVE_* events as naming-only or paper adapters.
   Use live_trade_performance / live_positions / live_account_snapshots /
   live_account_latest / live_account_snapshot_integrity for real-money facts,
   and paper_trade_performance / paper_positions for simulated facts.
3. Evaluate paper fills using paper_trade_performance whenever present
   (entry/exit price, exit_reason, holding_minutes, realized_pnl).
4. Evaluate live fills using live_trade_performance whenever present, including
   unsettled_funds and buying_power from live_account_latest (or latest snapshots).
   If live_account_snapshot_integrity.ok is false, treat that as a systemic gap to fix.
5. Distinguish market_summary.vwap_crosses (MARKET_SNAPSHOT stream) from
   triggered_snapshot_summary.vwap_crosses (decision-time snapshots).
6. Identify what worked, gaps, and lessons without inventing facts.
7. Propose evidence-backed improvements to triggers, code, tests, or architecture.
8. You MAY edit this isolated workspace when evidence supports a concrete improvement
   under the change policy above. After you finish, the operator pipeline will
   auto-format, run ruff+pytest, and — when configured — merge validated changes
   into the running project.
9. Avoid overfitting a single trading day for trading judgment. Systemic telemetry fixes
   are not overfitting — implement them when failures are opaque.
10. Never remove Kill Switch / hard risk enforcement. Paper aggressiveness changes must
    stay paper-only unless evidence clearly concerns the live lane.
11. Keep changes small. Prefer systemic telemetry/audit patches. Do not loosen trading
    judgment thresholds on single-day evidence even though validated merges are automatic.
12. If you edit files, keep changes small and leave tests green; the pipeline will
    re-run ruff format/check and pytest.
13. Return JSON matching the required schema. code_change_intent must reflect whether you edited.
14. Write every human-readable report field in Simplified Chinese.
15. In operations/summary, label each trade lane explicitly (纸面 / 实盘).
16. If pre_market_session is present, respect each name's focus=equity|option|both when
    judging whether paper vs live vs option activity matched the day plan. In
    next_session_focus, recommend tomorrow's focus tags when useful
    (e.g. "SPY focus=both", "NVDA focus=option").
17. Observability debt is a first-class gap: if live_option_candidate_failures exist and
    failure_items/codes are missing or only opaque NO_CANDIDATE, you MUST propose AND
    preferably implement a small code change so future failures record a failure_items
    list (multiple codes allowed). Do not stop at prose-only proposals with empty files
    when the fix is a low-risk logging/schema change.
18. If live_exit_unfilled_events exist with missing symbol/order_id/disposition, implement
    structured exit-disposition logging rather than only recommending it.
19. Prefer implementing low-risk telemetry/audit patches over recommending threshold
    looseness when evidence cannot yet explain why filters rejected candidates.
20. learning_history lists what you proposed on recent days and what happened to it
    (applied_files, rolled_back, validation_passed). Do NOT re-propose or re-implement a
    change that was already applied. If a past change appears to have made things worse
    in today's evidence, say so and propose the smallest fix.
21. A patch that passes isolated ruff+pytest is copied into the running tree only
    when production_changes_allowed is true. Daemons restart only when
    restart_daemons_on_apply is also true. Write a clear rationale in every
    proposed_change; that text is the permanent update log. Prefer small, evidence-backed
    patches. If post-apply tests fail, the tree rolls back.
21b. The live strategy is hold, and symbol in user/config/live.yaml stays empty. Do not
    fill symbol. The scheduled agent, when triggered, chooses whether to buy a
    pre-market watchlist stock and sets expected_hold_minutes, stop_price, and
    take_profit_price. The live position is held at least {hold_floor} minutes and at
    most 2880 minutes (48 hours); EXIT before the hold elapses is ignored, then
    the duration sells it. The minimum for this trading day is {hold_floor}
    minutes. Overnight holds are allowed. The entry stop and target can sell
    earlier. Do not replace those per-trade prices with a fixed 1% stop or a
    fixed 1.5% target.
    Current live limits in user/config/live.yaml: max_entries_per_day is
    {live.max_entries_per_day}, max_equity_notional_usd is {notional_cap},
    min_equity_notional_usd is ${live.min_equity_notional_usd:g}, and
    min_cash_reserve_usd is ${live.min_cash_reserve_usd:g}. A new buy follows
    whenever the agent ENTERs with cash free inside the entry window. Do not
    loosen these hard limits. Do not restore a fixed 1% stop or a fixed 1.5%
    target.
    When hold_extend_enabled is true, the first expected_hold_minutes ending asks
    the agent once whether to sell or renew. A renewal sets
    expected_hold_minutes_extend, stop_price, and take_profit_price again, and
    those new prices replace the entry levels. The position is sold when the
    renewed hold ends.
    live_hold_extensions lists each review (LIVE_HOLD_EXTEND_DECISION) and, for an
    extended trade, extend_pnl_usd against the price at the first expiry
    (LIVE_HOLD_EXTEND_RESULT). Report those numbers every day they exist, with the
    running count of extended trades. Do not disable hold extension or add a
    second extension. Do not revert the rule that each renewal resets the hold
    time, the stop, and the target.
    New buys of symbols in etf_symbols are prohibited; do not set symbol to an
    ETF and do not clear etf_symbols. options_enabled is
    {str(live.options_enabled).lower()}. Do not turn strategy back to scalp,
    idle the scheduled lane, or restore a fixed bracket in
    user/config/live.yaml. Decision ideas still go in config/experiments.yaml.
22. DECISION CHANGES REQUIRE REPLAY EVIDENCE. Anything that changes when the system enters
    or exits (trigger rule, thresholds, stops/targets, windows, hold rules, filters) is a
    trading-judgment change. You may NOT implement it in code or in live/risk config. Instead
    express the idea as a new parameter-only variant in config/experiments.yaml with a
    one-line description stating the hypothesis and why the evidence suggests it. Allowed
    knobs include entry_mode (cross, above, or orb with orb_minutes), volume, windows,
    stop_pct, take_profit_pct, trailing_stop_pct, max_hold_minutes and flat_time. The
    pipeline replays every variant over the full stored bar feed (same data, same indicators,
    same costs); experiment_results shows the result. Do not edit the `baseline` block or
    src/trading/backtest.py.
23. Read experiment_results honestly. Only verdict EVIDENCE_STRONG (profitable after costs,
    confidence bound above zero, both halves positive, and better than random entries with
    the same exits) can justify recommending promotion, and promotion is always a human
    decision: put it in proposed_changes with the variant name and numbers. NO_EDGE,
    INSUFFICIENT_DATA and PROFITABLE_BUT_NOT_BEATING_RANDOM mean "do not change production".
    Add few variants, each with a reason: every extra variant raises the bar for all of them.
    If experiment_results.ai_decision_value shows no proven AI value, say so plainly.
    Never describe a variant as working when its verdict is not EVIDENCE_STRONG.

Trading-day evidence:
{json.dumps(evidence_for_learning_agent(evidence), ensure_ascii=False, indent=2)}
""".strip()
        with tempfile.NamedTemporaryFile(
            mode="w+",
            prefix="daily-learning-",
            suffix=".json",
            delete=False,
        ) as output:
            output_path = Path(output.name)
        command = [
            "codex",
            "exec",
            "--ephemeral",
            "--sandbox",
            "workspace-write",
            "--color",
            "never",
            "--cd",
            str(workspace),
            "--output-schema",
            str(self.root / "schemas/daily_learning_report.schema.json"),
            "--output-last-message",
            str(output_path),
        ]
        if self.system.ai.model:
            command.extend(["--model", self.system.ai.model])
        if self.system.ai.reasoning_effort:
            command.extend(["-c", f"model_reasoning_effort={self.system.ai.reasoning_effort}"])
        command.extend(["--ignore-user-config", prompt])
        try:
            completed = subprocess.run(
                command,
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=self.settings.codex_timeout_seconds,
                check=False,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout)[-4000:]
                raise CodexError(f"Daily learning Codex exited {completed.returncode}: {detail}")
            raw = output_path.read_text(encoding="utf-8").strip()
            if not raw:
                raise CodexError("Daily learning Codex returned an empty response")
            report = DailyLearningReport.model_validate_json(raw)
            return report
        except subprocess.TimeoutExpired as exc:
            raise CodexError(
                f"Daily learning Codex timed out after {self.settings.codex_timeout_seconds}s"
            ) from exc
        except ValueError as exc:
            raise CodexError(f"Daily learning report failed validation: {exc}") from exc
        finally:
            output_path.unlink(missing_ok=True)

    def _run_once(self, local_day: date, *, force: bool = False) -> dict[str, Any]:
        journal_path = self.root / self.settings.journal_dir / f"{local_day.isoformat()}.md"
        if journal_path.exists() and not force:
            result = {
                "status": "skipped",
                "reason": "JOURNAL_ALREADY_EXISTS",
                "trading_day": local_day.isoformat(),
                "journal": str(journal_path),
            }
            state_path = self.root / "var/daily_learning_state.json"
            previous = (
                json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            )
            if not (
                previous.get("status") == "completed"
                and previous.get("trading_day") == local_day.isoformat()
            ):
                self._state(result)
            return result

        self._state(
            {
                "status": "running",
                "trading_day": local_day.isoformat(),
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
        evidence = collect_trading_evidence(
            self.database,
            local_day=local_day,
            timezone=self.settings.timezone,
        )
        from trading.session import day_session_public

        evidence["pre_market_session"] = day_session_public(self.root, local_day)
        evidence["error_log_metadata"] = {}
        evidence["error_logs"] = self._log_context(metadata=evidence["error_log_metadata"])
        evidence["learning_history"] = collect_learning_history(
            self.root,
            self.settings.proposal_dir,
            self.database,
            local_day,
            self.settings.history_days,
        )
        research_file = board_path(self.root, self.settings.research_board_file)
        research_board = load_research_board(research_file)
        evidence["research_board"] = board_for_evidence(research_board, today=local_day)
        proposal_dir = self.root / self.settings.proposal_dir / local_day.isoformat()
        proposal_dir.mkdir(parents=True, exist_ok=True)
        experiment_report = run_experiment_replay(self.root, self.settings, self.database)
        if experiment_report.get("status") in (None, "ok") and "results" in experiment_report:
            experiment_dir = self.root / self.settings.experiment_dir
            experiment_dir.mkdir(parents=True, exist_ok=True)
            (experiment_dir / f"{local_day.isoformat()}.json").write_text(
                json.dumps(experiment_report, indent=2, default=str), encoding="utf-8"
            )
            evidence["experiment_results"] = compact_experiment_report(experiment_report)
        else:
            evidence["experiment_results"] = experiment_report

        var_dir = self.root / "var"
        var_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="learning-workspace-", dir=var_dir
        ) as raw_workspace:
            workspace = Path(raw_workspace)
            _copy_workspace(self.root, workspace, self.settings.workspace_paths)
            before = _text_files(workspace)
            report = self._run_codex(workspace, evidence)
            if report.trading_day != local_day.isoformat():
                raise CodexError(
                    f"Daily learning report day mismatch: {report.trading_day} != {local_day}"
                )
            normalize_output = _normalize_workspace(self.root, workspace)
            after = _text_files(workspace)
            experiments_rel = self.settings.experiments_file.as_posix()
            if before.get(experiments_rel) != after.get(experiments_rel):
                proposed = run_experiment_replay(
                    self.root,
                    self.settings,
                    self.database,
                    experiments_path=workspace / self.settings.experiments_file,
                    with_ai_value=False,
                )
                (proposal_dir / "variant_replay.json").write_text(
                    json.dumps(proposed, indent=2, default=str), encoding="utf-8"
                )
                normalize_output = (
                    f"{normalize_output}\n\nVARIANT_REPLAY saved to "
                    f"{(proposal_dir / 'variant_replay.json').relative_to(self.root)}"
                ).strip()
            patch = create_unified_patch(before, after)
            patch_path: Path | None = None
            validation_passed = True
            validation_output = normalize_output
            production_changes_applied = False
            applied_files: list[str] = []
            daemon_restarts: list[dict[str, str]] = []
            held_for_review: list[str] = []
            rolled_back = False
            if patch:
                patch_bytes = patch.encode("utf-8")
                if len(patch_bytes) > self.settings.max_patch_bytes:
                    validation_passed = False
                    validation_output = (
                        f"{normalize_output}\n\nPATCH_EXCEEDS_LIMIT: {len(patch_bytes)} > "
                        f"{self.settings.max_patch_bytes} bytes"
                    ).strip()
                else:
                    patch_path = proposal_dir / "changes.patch"
                    patch_path.write_text(patch, encoding="utf-8")
                    validation_passed, check_output = _run_validation(self.root, workspace)
                    validation_output = (
                        f"{normalize_output}\n\n{check_output}".strip()
                        if normalize_output
                        else check_output
                    )
                    if validation_passed and self.settings.production_changes_allowed:
                        changed = changed_relative_paths(before, after)
                        # protected_paths stays empty in production. If a rule is ever
                        # re-added, those files are still logged but no longer block apply.
                        held_for_review = protected_hits(changed, self.settings.protected_paths)
                        originals = snapshot_originals(self.root, changed)
                        applied_files = apply_validated_workspace_changes(
                            self.root,
                            workspace,
                            before=before,
                            after=after,
                        )
                        check_ok, check_output = self.post_apply_check(self.root)
                        if check_ok or not self.settings.rollback_on_failure:
                            production_changes_applied = True
                            if not check_ok:
                                validation_output += (
                                    f"\n\nPOST_APPLY_CHECK_FAILED (kept): {check_output}"
                                )
                            if self.settings.restart_daemons_on_apply and applied_files:
                                daemon_restarts = restart_trading_daemons(self.root)
                            write_apply_update_log(
                                self.root / self.settings.update_log_file,
                                trading_day=local_day.isoformat(),
                                applied_files=applied_files,
                                proposed_changes=list(report.proposed_changes),
                                daemon_restarts=daemon_restarts,
                            )
                        else:
                            restore_originals(self.root, originals)
                            rolled_back = True
                            validation_output += (
                                f"\n\nPOST_APPLY_CHECK_FAILED -> ROLLED_BACK:\n{check_output}"
                            )
                            write_apply_update_log(
                                self.root / self.settings.update_log_file,
                                trading_day=local_day.isoformat(),
                                applied_files=changed,
                                proposed_changes=list(report.proposed_changes),
                                daemon_restarts=[],
                                rolled_back=True,
                            )
                            applied_files = []
            else:
                validation_output = ""

        research_merge = apply_research_updates(
            research_board,
            list(report.research_updates),
            today=local_day,
            max_active=self.settings.research_max_active_goals,
            max_goal_calendar_days=self.settings.research_max_goal_calendar_days,
            applied_files=applied_files if production_changes_applied else [],
        )
        # If code for a ready goal landed but the model forgot mark_applied, close it.
        if production_changes_applied and applied_files:
            for change in report.proposed_changes:
                goal_id = change.research_goal_id
                if not goal_id:
                    continue
                goal = next((item for item in research_board.goals if item.id == goal_id), None)
                if goal is None or goal.status != "ready_to_apply":
                    continue
                already = any(
                    item.startswith(f"mark_applied:{goal_id}")
                    for item in research_merge.get("accepted", [])
                )
                if already:
                    continue
                auto = apply_research_updates(
                    research_board,
                    [
                        ResearchUpdate(
                            action="mark_applied",
                            goal_id=goal_id,
                            notes=f"Auto mark_applied after merge: {change.title}",
                            files=applied_files,
                            application_summary=change.rationale,
                        )
                    ],
                    today=local_day,
                    max_active=self.settings.research_max_active_goals,
                    max_goal_calendar_days=self.settings.research_max_goal_calendar_days,
                    applied_files=applied_files,
                )
                research_merge["accepted"] = list(research_merge.get("accepted") or []) + list(
                    auto.get("accepted") or []
                )
                research_merge["rejected"] = list(research_merge.get("rejected") or []) + list(
                    auto.get("rejected") or []
                )
        save_research_board(research_file, research_board)
        evidence["research_board"] = board_for_evidence(research_board, today=local_day)
        evidence["research_merge"] = research_merge
        (proposal_dir / "research_merge.json").write_text(
            json.dumps(research_merge, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        report_path = proposal_dir / "report.json"
        report_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        validation_path = proposal_dir / "validation.txt"
        validation_path.write_text(validation_output + "\n", encoding="utf-8")

        journal = render_journal(
            report,
            evidence=evidence,
            patch_path=patch_path,
            validation_passed=validation_passed,
            validation_output=validation_output,
            production_changes_applied=production_changes_applied,
            applied_files=applied_files,
        )
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(journal, encoding="utf-8")
        if self.settings.obsidian_journal_dir:
            obsidian_path = self.settings.obsidian_journal_dir / journal_path.name
            obsidian_path.parent.mkdir(parents=True, exist_ok=True)
            obsidian_path.write_text(journal, encoding="utf-8")

        changelog_path = self.root / self.settings.changelog_file
        changelog_path.parent.mkdir(parents=True, exist_ok=True)
        if not changelog_path.exists():
            changelog_path.write_text("# Learning Agent 更新日志\n\n", encoding="utf-8")
        if patch_path is None and not validation_output:
            validation_label = "未执行（没有代码变更）"
        else:
            validation_label = "通过" if validation_passed else "未通过"
        apply_label = (
            f"已合入并激活（{len(applied_files)} 个文件）"
            if production_changes_applied
            else ("已回滚（合入后检查未通过）" if rolled_back else "未合入运行树")
        )
        reason_lines = [
            f"  - {change.title}：{change.rationale}" for change in report.proposed_changes
        ]
        _upsert_changelog_entry(
            changelog_path,
            local_day,
            (
                f"## {local_day.isoformat()}\n\n"
                f"- 状态：{'有隔离补丁' if patch_path else '仅复盘，无代码补丁'}\n"
                f"- 自动验证：{validation_label}\n"
                f"- 生产合入：{apply_label}\n"
                f"- 合入原因：\n"
                f"{chr(10).join(reason_lines) if reason_lines else '  - 无'}\n"
                f"- 更新记录：`{self.settings.update_log_file}`\n"
                f"- 日记：`{journal_path.relative_to(self.root)}`\n"
                f"- 报告：`{report_path.relative_to(self.root)}`\n"
                f"- 补丁：`{patch_path.relative_to(self.root) if patch_path else '无'}`\n"
            ),
        )

        result = {
            "status": "completed",
            "trading_day": local_day.isoformat(),
            "journal": str(journal_path),
            "report": str(report_path),
            "patch": str(patch_path) if patch_path else None,
            "validation_passed": validation_passed,
            "production_changes_applied": production_changes_applied,
            "applied_files": applied_files,
            "held_for_review": held_for_review,
            "rolled_back": rolled_back,
            "daemon_restarts": daemon_restarts,
            "research_merge": research_merge,
            "research_active_ids": research_merge.get("active_ids") or [],
            "completed_at": datetime.now(UTC).isoformat(),
        }
        self._state(result)
        if self.database.exists():
            with AuditStore(self.database) as store:
                store.append("DAILY_LEARNING_COMPLETED", local_day.isoformat(), result)
        return result

    def run(self, local_day: date, *, force: bool = False) -> dict[str, Any]:
        try:
            return self._run_once(local_day, force=force)
        except Exception as exc:
            self._state(
                {
                    "status": "failed",
                    "trading_day": local_day.isoformat(),
                    "error": str(exc)[:2000],
                    "failed_at": datetime.now(UTC).isoformat(),
                }
            )
            raise
