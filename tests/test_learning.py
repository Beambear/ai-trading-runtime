from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from trading.learning import (
    DailyLearningReport,
    ProposedChange,
    collect_trading_evidence,
    create_unified_patch,
    evidence_for_learning_agent,
    render_journal,
)
from trading.settings import load_learning_settings
from trading.store import AuditStore

ROOT = Path(__file__).resolve().parents[1]


def test_scheduled_hold_distribution_uses_full_day_and_survives_compaction(tmp_path: Path):
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        cases = [
            *[("2026-12-21T18:00:00+00:00", "ENTER", 60)] * 201,
            ("2026-12-21T19:00:00+00:00", "ENTER", 35),
            ("2026-12-21T20:00:00+00:00", "ENTER", None),
            ("2026-12-21T20:00:00+00:00", "ENTER", True),
            ("2026-12-21T20:00:00+00:00", "ENTER", 0),
            ("2026-12-21T20:00:00+00:00", "ENTER", 2881),
            ("2026-12-21T20:00:00+00:00", "ENTER", "90"),
            ("2026-12-21T20:00:00+00:00", "WAIT", 90),
            ("2026-12-21T07:59:59+00:00", "ENTER", 45),
            ("2026-12-22T08:00:00+00:00", "ENTER", 45),
        ]
        for index, (stamp, decision, minutes) in enumerate(cases):
            store.connection.execute(
                """INSERT INTO scheduled_invocations
                (invocation_id, idempotency_key, strategy_id, symbol, kind, chain_id,
                 depth, due_at, status, created_at, decision_json)
                VALUES (?, ?, 'scheduled', 'MU', 'FIXED', 'chain', 0, ?, 'COMPLETED', ?, ?)
                """,
                (
                    str(index),
                    str(index),
                    stamp,
                    stamp,
                    json.dumps({"decision": decision, "expected_hold_minutes": minutes}),
                ),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 21), timezone="America/Los_Angeles"
    )
    summary = evidence["scheduled_enter_hold_summary"]
    assert len(evidence["scheduled_invocations"]) == 200
    assert summary == {
        "scope": "all_invocations_due_on_local_day",
        "source": "scheduled_invocations.decision_json",
        "represents": "shared_scheduled_decisions_not_paper_or_live_fills",
        "enter_count": 207,
        "missing_or_invalid_hold_count": 5,
        "expected_hold_minutes_counts": {"60": 201, "35": 1},
    }
    assert evidence["live_trade_performance"] == []
    for limit in (60000, 1):
        assert (
            evidence_for_learning_agent(evidence, max_chars=limit)["scheduled_enter_hold_summary"]
            == summary
        )
    empty = collect_trading_evidence(
        tmp_path / "missing.db", local_day=date(2026, 12, 21), timezone="America/Los_Angeles"
    )
    assert empty["scheduled_enter_hold_summary"]["enter_count"] == 0


def test_paper_execution_events_survive_decision_tail_compaction(tmp_path: Path):
    database = tmp_path / "trading.db"
    payload = {"symbol": "AVGO", "fill_price": 323, "market_timestamp": "2026-12-10T14:29:00Z"}
    execution_types = ["PAPER_POSITION_OPENED", "PAPER_FILL", "PAPER_POSITION_CLOSED"]
    with AuditStore(database) as store:
        for index, (event_type, stamp) in enumerate(
            [
                *((kind, "2026-12-10T14:30:00+00:00") for kind in execution_types),
                ("PAPER_FILL", "2026-12-10T07:59:00+00:00"),  # Previous local day.
                ("LIVE_ENTRY_FILLED", "2026-12-10T14:30:00+00:00"),
                *[("AI_DECISION", "2026-12-10T20:00:00+00:00")] * 20,
            ]
        ):
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                (event_type, str(index), stamp, json.dumps(payload)),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 10), timezone="America/Los_Angeles"
    )
    expected = [
        {
            "event_type": kind,
            "correlation_id": str(index),
            "created_at": "2026-12-10T14:30:00+00:00",
            "payload": payload,
        }
        for index, kind in enumerate(execution_types)
    ]
    assert evidence["paper_execution_events"] == expected
    for limit in (60000, 1):
        compact = evidence_for_learning_agent(evidence, max_chars=limit)
        assert compact["paper_execution_events"] == expected
        assert all(
            event["event_type"] == "AI_DECISION" for event in compact["decision_events_tail"]
        )
    empty = collect_trading_evidence(
        tmp_path / "missing.db", local_day=date(2026, 12, 10), timezone="America/Los_Angeles"
    )
    assert empty["paper_execution_events"] == []


def test_deferred_live_exits_keep_raw_context_and_day_scope_when_compacted(tmp_path: Path):
    database = tmp_path / "trading.db"
    payload = {
        "position_id": "live-position",
        "symbol": "MU",
        "reason": "HOLD_EXTEND_PENDING",
        "exit_plan": "AGENT_HOLD expected_hold_minutes=90",
    }
    with AuditStore(database) as store:
        for event_type, stamp in [
            ("LIVE_EXIT_DEFERRED", "2026-12-09T16:00:00+00:00"),
            ("LIVE_EXIT_DEFERRED", "2026-12-10T16:00:00+00:00"),
            ("AI_DECISION", "2026-12-09T16:00:00+00:00"),
        ]:
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                (event_type, "correlation", stamp, json.dumps(payload)),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 9), timezone="America/Los_Angeles"
    )
    expected = [
        {
            "event_type": "LIVE_EXIT_DEFERRED",
            "correlation_id": "correlation",
            "created_at": "2026-12-09T16:00:00+00:00",
            "payload": payload,
        }
    ]
    assert evidence["live_exit_deferred_events"] == expected
    assert evidence["live_exit_unfilled_events"] == []
    for limit in (60000, 1):
        assert (
            evidence_for_learning_agent(evidence, max_chars=limit)["live_exit_deferred_events"]
            == expected
        )
    empty = collect_trading_evidence(
        tmp_path / "missing.db", local_day=date(2026, 12, 9), timezone="America/Los_Angeles"
    )
    assert empty["live_exit_deferred_events"] == []


def test_live_entry_skips_keep_day_scope_and_context_after_compaction(tmp_path: Path):
    database = tmp_path / "trading.db"
    payload = {
        "reason": "ALREADY_HELD",
        "symbol": "NVDA",
        "instrument": "equity",
        "position_id": "live-position",
    }
    with AuditStore(database) as store:
        for event_type, stamp in [
            ("LIVE_ENTRY_SKIPPED", "2026-12-11T07:59:59+00:00"),
            ("LIVE_ENTRY_SKIPPED", "2026-12-11T08:00:00+00:00"),
            ("LIVE_ENTRY_SKIPPED", "2026-12-12T08:00:00+00:00"),
            ("LIVE_ENTRY_FILLED", "2026-12-11T16:00:00+00:00"),
        ]:
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                (event_type, "entry-correlation", stamp, json.dumps(payload)),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 11), timezone="America/Los_Angeles"
    )
    expected = [
        {
            "event_type": "LIVE_ENTRY_SKIPPED",
            "correlation_id": "entry-correlation",
            "created_at": "2026-12-11T08:00:00+00:00",
            "payload": payload,
        }
    ]
    assert evidence["live_entry_skipped_events"] == expected
    for limit in (60000, 1):
        assert (
            evidence_for_learning_agent(evidence, max_chars=limit)["live_entry_skipped_events"]
            == expected
        )
    empty = collect_trading_evidence(
        tmp_path / "missing.db", local_day=date(2026, 12, 11), timezone="America/Los_Angeles"
    )
    assert empty["live_entry_skipped_events"] == []


def test_decision_sampling_reports_full_count_and_retains_scope_when_compacted(tmp_path: Path):
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        for index in range(125):
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                ("AI_DECISION", str(index), "2026-12-08T18:00:00+00:00", "{}"),
            )
        for event_type, stamp in [
            ("SCHEDULED_AI_SKIPPED", "2026-12-08T20:00:00+00:00"),
            ("LIVE_DAEMON_START", "2026-12-08T20:00:00+00:00"),
            ("AI_DECISION", "2026-12-07T18:00:00+00:00"),
        ]:
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                (event_type, event_type, stamp, "{}"),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 8), timezone="America/Los_Angeles"
    )
    assert evidence["decision_events_sampling"] == {
        "total_count": 126,
        "exported_count": 121,
        "truncated": True,
        "regular_event_selection": "first_120_by_id",
    }
    assert evidence["decision_events"][-1]["event_type"] == "SCHEDULED_AI_SKIPPED"
    for limit in (60000, 1):
        compact = evidence_for_learning_agent(evidence, max_chars=limit)
        assert compact["decision_events_count"] == 126
        assert compact["decision_events_sampling"] == evidence["decision_events_sampling"]
        assert compact["decision_events_tail_scope"] == "exported_sample"


def test_hold_extension_running_count_is_distinct_and_as_of_report_day(tmp_path: Path) -> None:
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        for stamp, position_id, extend in [
            ("2026-12-07T18:00:00+00:00", "extended", True),
            ("2026-12-08T18:00:00+00:00", "extended", True),
            ("2026-12-08T19:00:00+00:00", "declined", False),
            ("2026-12-09T18:00:00+00:00", "future", True),
        ]:
            store.connection.execute(
                """INSERT INTO audit_log
                (event_type, correlation_id, created_at, payload_json) VALUES (?, ?, ?, ?)""",
                (
                    "LIVE_HOLD_EXTEND_DECISION",
                    position_id,
                    stamp,
                    json.dumps({"position_id": position_id, "extend": extend}),
                ),
            )
        store.connection.commit()
    evidence = collect_trading_evidence(
        database, local_day=date(2026, 12, 8), timezone="America/Los_Angeles"
    )
    summary = evidence["live_hold_extension_summary"]
    assert summary == {
        "as_of": "2026-12-09T07:59:59.999999+00:00",
        "reviewed_positions": 2,
        "extended_positions": 1,
    }
    assert len(evidence["live_hold_extensions"]) == 2
    assert (
        evidence_for_learning_agent(evidence, max_chars=1)["live_hold_extension_summary"] == summary
    )
    empty = collect_trading_evidence(
        database, local_day=date(2026, 12, 6), timezone="America/Los_Angeles"
    )
    assert empty["live_hold_extension_summary"]["extended_positions"] == 0


def test_error_log_tail_does_not_claim_trading_day_attribution(tmp_path: Path) -> None:
    import os
    from datetime import UTC, datetime

    from trading.learning import DailyLearningAgent

    logs = tmp_path / "var/logs"
    logs.mkdir(parents=True)
    path = logs / "paper-runtime.err.log"
    path.write_text("\n".join(f"旧错误 {i}" for i in range(60)), encoding="utf-8")
    modified_at = datetime(2026, 10, 19, 12, tzinfo=UTC)
    os.utime(path, (modified_at.timestamp(), modified_at.timestamp()))
    agent = DailyLearningAgent(
        root=tmp_path,
        database=tmp_path / "missing.db",
        system=None,  # type: ignore[arg-type]
        settings=load_learning_settings(ROOT),
    )
    metadata: dict = {}
    tails = agent._log_context(metadata=metadata)
    assert tails[path.name] == [f"旧错误 {i}" for i in range(10, 60)]
    assert set(metadata) == {path.name}
    assert metadata[path.name]["file_modified_at"] == modified_at.isoformat()
    assert metadata[path.name]["filtered_by_trading_day"] is False
    assert metadata[path.name]["event_time_status"] == "UNKNOWN"
    assert datetime.fromisoformat(metadata[path.name]["collected_at"]).tzinfo is not None
    compact = evidence_for_learning_agent(
        {"error_logs": tails, "error_log_metadata": metadata}, max_chars=1
    )
    assert compact["error_log_metadata"] == metadata


def test_collect_trading_evidence_uses_pacific_day(tmp_path: Path) -> None:
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        store.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "MARKET_SNAPSHOT",
                "SPY",
                "2026-08-03T17:00:00+00:00",
                json.dumps(
                    {
                        "last": 755.0,
                        "crossed_above_vwap": True,
                        "above_vwap": True,
                        "higher_low_confirmed": True,
                        "volume_ratio": 1.5,
                    }
                ),
            ),
        )
        store.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "TRIGGERED",
                "fixed-1",
                "2026-08-03T17:05:00+00:00",
                json.dumps(
                    {
                        "snapshot": {
                            "last": 756.0,
                            "crossed_above_vwap": True,
                            "above_vwap": True,
                            "higher_low_confirmed": False,
                        }
                    }
                ),
            ),
        )
        store.connection.execute(
            """
            INSERT INTO paper_positions(
                position_id, symbol, quantity, entry_price, stop_price,
                take_profit_price, opened_at, max_holding_minutes, status,
                exit_price, closed_at, exit_reason, realized_pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "pos-1",
                "SPY",
                1,
                100.0,
                99.0,
                101.5,
                "2026-08-03T17:10:00+00:00",
                25,
                "CLOSED",
                101.0,
                "2026-08-03T17:40:00+00:00",
                "AI_EXIT",
                1.0,
            ),
        )
        store.connection.commit()

    evidence = collect_trading_evidence(
        database,
        local_day=date(2026, 8, 3),
        timezone="America/Los_Angeles",
    )
    assert evidence["event_counts"]["MARKET_SNAPSHOT"] == 1
    assert evidence["market_summary"]["snapshots"] == 1
    assert evidence["market_summary"]["full_signal_candidates"] == 1
    assert evidence["triggered_snapshot_summary"]["vwap_crosses"] == 1
    assert evidence["paper_trade_performance"][0]["exit_reason"] == "AI_EXIT"
    assert evidence["paper_trade_performance"][0]["holding_minutes"] == 30.0
    assert evidence["paper_trade_performance"][0]["return_pct"] == 1.0
    assert evidence["paper_trade_performance"][0]["lane"] == "paper"
    assert "live_event_counts" in evidence
    assert "lanes" in evidence
    assert evidence["live_trade_performance"] == []
    assert evidence["live_account_snapshots"] == []
    assert evidence["live_account_latest"] is None
    assert evidence["live_account_snapshot_integrity"]["ok"] is True
    assert evidence["live_exit_unfilled_events"] == []


@pytest.mark.parametrize(
    ("exit_reason", "final_disposition", "pnl_status"),
    [
        ("FLAT_TIME", "LATER_FILLED_OR_CLOSED", "LOCAL_RECORD"),
        ("BROKER_ABSENT", "LOCAL_CLOSED_BROKER_ABSENT", "UNVERIFIED_BROKER_ABSENT"),
    ],
)
def test_live_account_snapshot_integrity_and_exit_disposition(
    tmp_path: Path, exit_reason: str, final_disposition: str, pnl_status: str
) -> None:
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        store.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "LIVE_RECONCILE",
                "recon-1",
                "2026-08-07T20:00:00+00:00",
                json.dumps(
                    {
                        "cash": 100.25,
                        "buying_power": 15.0,
                        "unsettled_funds": 85.25,
                        "broker_equity_positions": {"SPY": 0.1},
                        "broker_option_positions": {},
                        "local_open": 1,
                        "divergences": [],
                        "untracked_broker_positions": [],
                    }
                ),
            ),
        )
        store.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "LIVE_EXIT_UNFILLED",
                "exit-1",
                "2026-08-07T19:50:00+00:00",
                json.dumps(
                    {
                        "position_id": "pos-live-1",
                        "instrument": "equity",
                        "symbol": "SPY",
                        "quantity": 0.1,
                        "reason": "FLAT_TIME",
                        "order_id": None,
                        "state": None,
                        "error": "MCP unavailable",
                        "request": {"symbol": "SPY", "side": "sell", "type": "market"},
                        "attempt_count": 1,
                        "retries_remaining": 0,
                        "still_open": True,
                        "disposition": "ORDER_NOT_PLACED",
                    }
                ),
            ),
        )
        store.connection.execute(
            """
            INSERT INTO live_positions(
                position_id, instrument, symbol, quantity, entry_price, entry_cost_usd,
                stop_price, take_profit_price, opened_at, status,
                exit_price, closed_at, exit_reason, realized_pnl
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "pos-live-1",
                "equity",
                "SPY",
                0.1,
                640.0,
                64.0,
                630.0,
                650.0,
                "2026-08-07T14:00:00+00:00",
                "CLOSED",
                640.0 if exit_reason == "BROKER_ABSENT" else 641.0,
                "2026-08-07T20:05:00+00:00",
                exit_reason,
                0.0 if exit_reason == "BROKER_ABSENT" else 0.1,
            ),
        )
        store.connection.commit()

    evidence = collect_trading_evidence(
        database,
        local_day=date(2026, 8, 7),
        timezone="America/Los_Angeles",
    )
    assert evidence["live_account_snapshot_integrity"]["ok"] is True
    assert evidence["live_account_latest"]["buying_power"] == 15.0
    assert evidence["live_account_snapshots"][0]["equity_positions"] == {"SPY": 0.1}
    assert evidence["live_account_snapshots"][0]["broker_equity_positions"] == {"SPY": 0.1}
    event = evidence["live_exit_unfilled_events"][0]
    assert event["symbol"] == "SPY"
    assert event["disposition_at_event"] == "ORDER_NOT_PLACED"
    assert event["final_disposition"] == final_disposition
    assert event["later_close"]["pnl_evidence_status"] == pnl_status
    assert event["still_open_at_eod"] is False
    performance = evidence["live_trade_performance"][0]
    assert performance["pnl_evidence_status"] == pnl_status
    assert performance["realized_pnl"] == (0.0 if exit_reason == "BROKER_ABSENT" else 0.1)

    compact = evidence_for_learning_agent(evidence)
    assert compact["live_account_latest"]["cash"] == 100.25
    assert "live_account_snapshot_integrity" in compact
    assert "scheduled_invocations_count" in compact
    assert compact["live_trade_performance"][0]["pnl_evidence_status"] == pnl_status


def test_live_account_snapshot_integrity_flags_missing_fields(tmp_path: Path) -> None:
    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        store.connection.execute(
            """
            INSERT INTO audit_log(event_type, correlation_id, created_at, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "LIVE_RECONCILE",
                "recon-bad",
                "2026-08-07T20:00:00+00:00",
                json.dumps({"divergences": [], "local_open": 0}),
            ),
        )
        store.connection.commit()

    evidence = collect_trading_evidence(
        database,
        local_day=date(2026, 8, 7),
        timezone="America/Los_Angeles",
    )
    assert evidence["live_account_snapshot_integrity"]["ok"] is False
    assert any(
        "missing fields" in issue for issue in evidence["live_account_snapshot_integrity"]["issues"]
    )


def test_patch_and_journal_are_review_only(tmp_path: Path) -> None:
    patch = create_unified_patch(
        {"config/risk.yaml": "limit: 1\n"},
        {"config/risk.yaml": "limit: 2\n"},
    )
    assert "--- a/config/risk.yaml" in patch
    assert "+++ b/config/risk.yaml" in patch

    report = DailyLearningReport(
        trading_day="2026-08-03",
        summary="No paper trades were opened.",
        operations=["Collected market snapshots."],
        what_worked=["Services remained healthy."],
        gaps=["The trigger did not fire."],
        lessons=["One day is insufficient for threshold changes."],
        proposed_changes=[
            ProposedChange(
                title="Add trigger diagnostics",
                rationale="Expose each failed trigger condition.",
                risk="LOW",
                files=["src/trading/trigger.py"],
            )
        ],
        next_session_focus=["Collect another full session."],
        code_change_intent=True,
    )
    journal = render_journal(
        report,
        evidence={
            "event_counts": {"MARKET_SNAPSHOT": 10},
            "pre_market_session": {
                "status": "ready",
                "labels": ["SPY(both)", "NVDA(option)"],
                "equity_symbols": ["SPY"],
                "option_symbols": ["SPY", "NVDA"],
            },
        },
        patch_path=tmp_path / "changes.patch",
        validation_passed=True,
        validation_output="tests passed",
        production_changes_applied=True,
        applied_files=["src/trading/trigger.py"],
    )
    assert "盘前观察（focus）" in journal
    assert "`SPY(both)`" in journal
    assert "正股可用：SPY" in journal
    assert "研究目标" in journal
    assert "当前无进行中的研究目标" in journal
    assert "下一交易日重点" in journal
    assert "直接合入运行树" in journal
    assert "已写入运行树" in journal
    assert "`src/trading/trigger.py`" in journal
    assert "Add trigger diagnostics" in journal
    assert "tests passed" in journal


def test_apply_validated_workspace_changes_copies_and_deletes(tmp_path: Path) -> None:
    from trading.learning import apply_validated_workspace_changes

    root = tmp_path / "root"
    workspace = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    (workspace / "src").mkdir(parents=True)
    (root / "src" / "keep.py").write_text("old\n", encoding="utf-8")
    (root / "src" / "gone.py").write_text("delete-me\n", encoding="utf-8")
    (workspace / "src" / "keep.py").write_text("new\n", encoding="utf-8")
    (workspace / "src" / "added.py").write_text("fresh\n", encoding="utf-8")

    before = {
        "src/keep.py": "old\n",
        "src/gone.py": "delete-me\n",
    }
    after = {
        "src/keep.py": "new\n",
        "src/added.py": "fresh\n",
    }
    applied = apply_validated_workspace_changes(root, workspace, before=before, after=after)
    assert applied == ["src/added.py", "src/gone.py", "src/keep.py"]
    assert (root / "src" / "keep.py").read_text(encoding="utf-8") == "new\n"
    assert (root / "src" / "added.py").read_text(encoding="utf-8") == "fresh\n"
    assert not (root / "src" / "gone.py").exists()


def test_public_learning_example_does_not_auto_apply() -> None:
    from trading.settings import LearningAgentSettings, _load_yaml

    settings = LearningAgentSettings.model_validate(
        _load_yaml(ROOT / "config/learning_agent.example.yaml")
    )
    assert settings.production_changes_allowed is False
    assert settings.restart_daemons_on_apply is False
    assert settings.protected_paths == []
    assert settings.update_log_file.as_posix() == "user/learning/UPDATE_LOG.md"


def test_daily_learning_schema_required_covers_every_property() -> None:
    """Codex structured output rejects schemas whose required list omits a property."""
    schema = json.loads((ROOT / "schemas/daily_learning_report.schema.json").read_text())

    def check(node: object, path: str) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            required = node.get("required")
            if isinstance(props, dict) and node.get("additionalProperties") is False:
                assert isinstance(required, list), path
                missing = sorted(set(props) - set(required))
                extra = sorted(set(required) - set(props))
                assert not missing, f"{path} required missing {missing}"
                assert not extra, f"{path} required extra {extra}"
            for key, value in node.items():
                check(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                check(value, f"{path}[{index}]")

    check(schema, "schema")


def test_validation_tests_the_workspace_not_production_src(tmp_path: Path) -> None:
    """A patch to src/ plus its new test must pass; the venv .pth points at prod src."""
    import shutil

    from trading.learning import _run_validation

    workspace = tmp_path / "workspace"
    shutil.copytree(
        ROOT / "src",
        workspace / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(ROOT / "pyproject.toml", workspace / "pyproject.toml")
    (workspace / "tests").mkdir()
    # Behaviour that exists only in the isolated copy, never in production src.
    (workspace / "src/trading/_patched_marker.py").write_text("VALUE = 1\n", encoding="utf-8")
    (workspace / "tests/test_patched_marker.py").write_text(
        "from trading._patched_marker import VALUE\n\n\n"
        "def test_marker() -> None:\n    assert VALUE == 1\n",
        encoding="utf-8",
    )
    passed, output = _run_validation(ROOT, workspace)
    assert "VALIDATION_IMPORT_ISOLATION_FAILED" not in output
    assert passed, output


def _fake_agent(
    tmp_path: Path,
    monkeypatch,
    *,
    edits: dict[str, str],
    protected: list[str],
    workspace_paths: tuple[str, ...] = ("src",),
):
    """A DailyLearningAgent whose Codex step writes `edits` into the isolated workspace."""
    from datetime import date

    from trading import learning
    from trading.learning import DailyLearningAgent, DailyLearningReport
    from trading.settings import LearningAgentSettings

    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "src" / "live.py").write_text("ORDER = 1\n", encoding="utf-8")
    settings = LearningAgentSettings(
        journal_dir=Path("journal"),
        proposal_dir=Path("proposals"),
        changelog_file=Path("CHANGELOG.md"),
        codex_timeout_seconds=60,
        max_patch_bytes=100000,
        production_changes_allowed=True,
        restart_daemons_on_apply=False,
        protected_paths=protected,
        workspace_paths=[Path(item) for item in workspace_paths],
    )
    calls: list[str] = []
    evidence_seen: list[dict] = []
    agent = DailyLearningAgent(
        root=root,
        database=tmp_path / "missing.db",
        system=None,  # type: ignore[arg-type]
        settings=settings,
        post_apply_check=lambda _root: (True, "ok"),
    )
    agent.evidence_seen = evidence_seen  # type: ignore[attr-defined]

    def fake_codex(workspace: Path, evidence: dict) -> DailyLearningReport:
        calls.append(json.dumps(evidence.get("learning_history")))
        evidence_seen.append(evidence)
        for relative, content in edits.items():
            (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
            (workspace / relative).write_text(content, encoding="utf-8")
        return DailyLearningReport(
            trading_day="2026-10-20",
            summary="s",
            operations=[],
            what_worked=[],
            gaps=[],
            lessons=[],
            proposed_changes=[
                {"title": "touch things", "rationale": "r", "risk": "LOW", "files": list(edits)}
            ],
            next_session_focus=[],
            code_change_intent=True,
        )

    monkeypatch.setattr(agent, "_run_codex", fake_codex)
    monkeypatch.setattr(learning, "_normalize_workspace", lambda *_: "")
    monkeypatch.setattr(learning, "_run_validation", lambda *_: (True, "validated"))
    monkeypatch.setattr(learning, "restart_trading_daemons", lambda *_args, **_kwargs: [])
    return agent, root, date(2026, 10, 20), calls


def test_validated_patch_applies_live_path_without_human_hold(tmp_path: Path, monkeypatch) -> None:
    agent, root, day, _ = _fake_agent(
        tmp_path,
        monkeypatch,
        edits={"src/keep.py": "VALUE = 2\n", "src/live.py": "ORDER = 2\n"},
        protected=["src/live.py"],
    )
    result = agent.run(day)
    assert result["validation_passed"] is True
    assert result["production_changes_applied"] is True
    assert result["applied_files"] == ["src/keep.py", "src/live.py"]
    assert (root / "src/keep.py").read_text() == "VALUE = 2\n"
    assert (root / "src/live.py").read_text() == "ORDER = 2\n"
    update_log = (root / "user/learning/UPDATE_LOG.md").read_text(encoding="utf-8")
    assert "已合入并激活" in update_log
    assert "touch things" in update_log
    assert "src/live.py" in update_log


def test_unprotected_patch_is_applied(tmp_path: Path, monkeypatch) -> None:
    agent, root, day, _ = _fake_agent(
        tmp_path, monkeypatch, edits={"src/keep.py": "VALUE = 2\n"}, protected=[]
    )
    result = agent.run(day)
    assert result["production_changes_applied"] is True
    assert result["applied_files"] == ["src/keep.py"]
    assert (root / "src/keep.py").read_text() == "VALUE = 2\n"
    assert (root / "user/learning/UPDATE_LOG.md").is_file()


def test_failed_post_apply_check_rolls_the_tree_back(tmp_path: Path, monkeypatch) -> None:
    agent, root, day, _ = _fake_agent(
        tmp_path,
        monkeypatch,
        edits={"src/keep.py": "VALUE = 2\n", "src/new.py": "X = 1\n"},
        protected=[],
    )
    agent.post_apply_check = lambda _root: (False, "1 failed")
    result = agent.run(day)
    assert result["rolled_back"] is True
    assert result["production_changes_applied"] is False
    assert result["applied_files"] == []
    assert (root / "src/keep.py").read_text() == "VALUE = 1\n"
    assert not (root / "src/new.py").exists()  # a file the patch created is removed again


def test_learning_history_reports_prior_outcomes(tmp_path: Path, monkeypatch) -> None:
    agent, root, day, calls = _fake_agent(
        tmp_path, monkeypatch, edits={"src/keep.py": "VALUE = 2\n"}, protected=[]
    )
    agent.run(day)
    from datetime import timedelta

    from trading.learning import collect_learning_history

    history = collect_learning_history(root, Path("proposals"), tmp_path / "x.db", day, 14)
    assert history == []  # no completed-event DB, and the same day is excluded

    next_day = day + timedelta(days=1)
    history = collect_learning_history(root, Path("proposals"), tmp_path / "x.db", next_day, 14)
    assert history[0]["day"] == "2026-10-20"
    assert history[0]["proposals"][0]["title"] == "touch things"


def test_protected_hits_matches_files_and_directories() -> None:
    from trading.learning import protected_hits

    changed = ["src/trading/live.py", "scripts/run.sh", "src/trading/other.py", "deployment.md"]
    assert protected_hits(changed, ["src/trading/live.py", "scripts"]) == [
        "scripts/run.sh",
        "src/trading/live.py",
    ]
    assert protected_hits(changed, []) == []


def test_learning_settings_load_without_a_personal_config(tmp_path: Path) -> None:
    from trading.settings import load_learning_settings, personal_config_path

    (tmp_path / "config").mkdir()
    example = (ROOT / "config/learning_agent.example.yaml").read_text(encoding="utf-8")
    (tmp_path / "config/learning_agent.example.yaml").write_text(example, encoding="utf-8")
    assert personal_config_path(tmp_path, "learning_agent.yaml").name == (
        "learning_agent.example.yaml"
    )
    settings = load_learning_settings(tmp_path)
    assert settings.protected_paths == []
    assert settings.production_changes_allowed is False
    assert settings.rollback_on_failure is True


def test_validation_tools_resolve_inside_a_workspace_without_a_venv(tmp_path: Path) -> None:
    """Regression: tests run from inside an isolated copy, which has no .venv.

    A hard-coded `<root>/.venv/bin/python` made every patch fail validation for a week.
    """
    import sys

    from trading.learning import _python_and_ruff

    python, ruff = _python_and_ruff(tmp_path)  # tmp_path has no .venv
    assert python == sys.executable
    assert ruff == [sys.executable, "-m", "ruff"]


def test_pytest_ignores_isolated_learning_workspaces() -> None:
    """Regression: a live workspace under var/ holds a copy of tests/ and broke collection."""
    import tomllib

    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    options = config["tool"]["pytest"]["ini_options"]
    assert "var" in options["norecursedirs"]
    assert options["testpaths"] == ["tests"]


def test_empty_protected_paths_do_not_block_decision_files() -> None:
    from trading.learning import protected_hits

    settings = load_learning_settings(ROOT)
    decision_files = [
        "src/trading/trigger.py",
        "src/trading/live.py",
        "user/config/live.yaml",
    ]
    assert settings.protected_paths == []
    assert protected_hits(decision_files, settings.protected_paths) == []


def _write_feed(root: Path) -> None:
    """A small deterministic bar feed so the replay has something to chew on."""
    from test_backtest import _random_feed

    (root / "var").mkdir(exist_ok=True)
    with (root / "var/live_bars.jsonl").open("w", encoding="utf-8") as handle:
        for item in _random_feed(1) + _random_feed(2, days=2):
            handle.write(json.dumps(item.model_dump(mode="json")) + "\n")


EXPERIMENTS_BASE = (
    "baseline:\n  name: base\n  entry_start: '00:00'\n  entry_end: '23:59'\nvariants: []\n"
)


def test_experiment_replay_unavailable_and_error_do_not_raise(tmp_path: Path) -> None:
    from trading.learning import run_experiment_replay

    settings = load_learning_settings(ROOT)
    assert run_experiment_replay(tmp_path, settings, tmp_path / "x.db")["status"] == "unavailable"
    _write_feed(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/experiments.yaml").write_text("baseline: {bogus: 1}\n", encoding="utf-8")
    assert run_experiment_replay(tmp_path, settings, tmp_path / "x.db")["status"] == "error"


def test_agent_sees_replay_results_and_new_variants_are_replayed(
    tmp_path: Path, monkeypatch
) -> None:
    new_file = EXPERIMENTS_BASE.replace(
        "variants: []", "variants:\n  - name: tighter\n    stop_pct: 0.5"
    )
    agent, root, day, _ = _fake_agent(
        tmp_path,
        monkeypatch,
        edits={"config/experiments.yaml": new_file},
        protected=[],
        workspace_paths=("src", "config"),
    )
    (root / "config").mkdir()
    (root / "config/experiments.yaml").write_text(EXPERIMENTS_BASE, encoding="utf-8")
    _write_feed(root)
    agent.settings.bars_file = Path("var/live_bars.jsonl")

    result = agent.run(day)

    seen = agent.evidence_seen[0]["experiment_results"]  # type: ignore[attr-defined]
    assert seen["status"] == "ok"
    assert set(seen["results"]) == {"base"}
    assert (root / "user/learning/experiments/2026-10-20.json").exists()
    replay = json.loads((root / "proposals/2026-10-20/variant_replay.json").read_text())
    assert set(replay["results"]) == {"base", "tighter"}
    # Adding a hypothesis is allowed (it never trades) and is applied.
    assert result["applied_files"] == ["config/experiments.yaml"]
