"""Pre-market brief agent: news/key times + day watchlist for all trade lanes."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from trading.codex_adapter import CodexError
from trading.session import (
    MAX_WATCHLIST,
    MIN_WATCHLIST,
    DaySession,
    KeyTime,
    ScriptStrategyStub,
    WatchlistEntry,
    fallback_watchlist,
    iso_now,
    with_held_positions,
    write_day_session,
)
from trading.settings import SystemSettings, _load_yaml, personal_config_path
from trading.store import AuditStore


class PreMarketAgentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = "America/Los_Angeles"
    journal_dir: Path
    obsidian_journal_dir: Path | None = None
    codex_timeout_seconds: int = Field(gt=0, le=1800)
    max_watchlist: int = Field(default=MAX_WATCHLIST, ge=MIN_WATCHLIST, le=MAX_WATCHLIST)
    min_watchlist: int = Field(default=MIN_WATCHLIST, ge=MIN_WATCHLIST, le=MAX_WATCHLIST)
    restart_market_data: bool = True
    market_data_launch_agent: str = "com.aitrading.market-data"

    @model_validator(mode="after")
    def validate_bounds(self) -> PreMarketAgentSettings:
        if self.min_watchlist > self.max_watchlist:
            raise ValueError("min_watchlist must not exceed max_watchlist")
        return self


class PreMarketBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_day: str
    watchlist: list[WatchlistEntry] = Field(min_length=MIN_WATCHLIST, max_length=MAX_WATCHLIST)
    key_times: list[KeyTime] = Field(default_factory=list, max_length=20)
    news_summary: str = Field(default="", max_length=4000)
    script_strategy: ScriptStrategyStub = Field(default_factory=ScriptStrategyStub)
    rationale: str = Field(default="", max_length=2000)

    @field_validator("watchlist", mode="before")
    @classmethod
    def normalize_watchlist(cls, value: Any) -> list[WatchlistEntry]:
        # Reuse DaySession coercion (strings → both; objects validated).
        return DaySession.normalize_watchlist(value)


def load_pre_market_settings(root: Path) -> PreMarketAgentSettings:
    return PreMarketAgentSettings.model_validate(
        _load_yaml(personal_config_path(root, "pre_market_agent.yaml"))
    )


def _utc_bounds(local_day: date, timezone: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone)
    start = datetime.combine(local_day, time.min, zone).astimezone(UTC)
    end = datetime.combine(local_day, time.max, zone).astimezone(UTC)
    return start, end


def collect_pre_market_evidence(
    root: Path,
    database: Path,
    *,
    local_day: date,
    timezone: str,
    seed_symbols: list[str],
) -> dict[str, Any]:
    prior = local_day - timedelta(days=1)
    # Walk back over weekend for prior session summary.
    while prior.weekday() > 4:
        prior -= timedelta(days=1)
    start, end = _utc_bounds(prior, timezone)
    evidence: dict[str, Any] = {
        "trading_day": local_day.isoformat(),
        "timezone": timezone,
        "regular_open": "06:30 America/Los_Angeles",
        "max_watchlist": MAX_WATCHLIST,
        "min_watchlist": MIN_WATCHLIST,
        "seed_universe": [str(s).upper() for s in seed_symbols],
        "constraints": [
            f"Watchlist length must be between {MIN_WATCHLIST} and {MAX_WATCHLIST} inclusive.",
            "Never return fewer than 2 symbols — empty or single-name guidance is forbidden.",
            "Each watchlist item MUST set focus to equity, option, or both.",
            "focus=equity means 正股观察 only; option means 期权观察 only; both means 正股+期权.",
            "Live options are enabled: include at least one focus=option or both "
            "when an options shot is plausible.",
            "Paper/scheduled are equity-only and will ignore option-only names for ENTER.",
            "Any US equity ticker is allowed, but Alpaca IEX only subscribes to this list today.",
            "Downstream agents receive this brief as mandatory session guidance.",
            "script_strategy.enabled may be true only as a plan stub; it is not executed yet.",
            "Prefer liquid names; avoid penny stocks and illiquid single-names.",
        ],
        "prior_trading_day": prior.isoformat(),
        "prior_event_counts": {},
        "prior_paper_pnl": None,
        "prior_live_pnl": None,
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
        evidence["prior_event_counts"] = {row["event_type"]: row["count"] for row in rows}

        paper = connection.execute(
            """
            SELECT COALESCE(SUM(realized_pnl), 0) AS pnl, COUNT(*) AS closed
            FROM paper_positions
            WHERE status='CLOSED'
              AND closed_at IS NOT NULL
              AND closed_at >= ? AND closed_at <= ?
            """,
            params,
        ).fetchone()
        if paper:
            evidence["prior_paper_pnl"] = {
                "realized_pnl": paper["pnl"],
                "closed_trades": paper["closed"],
            }

        live = connection.execute(
            """
            SELECT COALESCE(SUM(realized_pnl), 0) AS pnl, COUNT(*) AS closed
            FROM live_positions
            WHERE status='CLOSED'
              AND closed_at IS NOT NULL
              AND closed_at >= ? AND closed_at <= ?
            """,
            params,
        ).fetchone()
        if live:
            evidence["prior_live_pnl"] = {
                "realized_pnl": live["pnl"],
                "closed_trades": live["closed"],
            }
    finally:
        connection.close()
    return evidence


def held_live_equity_symbols(database: Path) -> list[str]:
    """Symbols of live equity positions still open when the brief runs, oldest first."""
    if not database.exists():
        return []
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            """
            SELECT symbol FROM live_positions
            WHERE status='OPEN' AND instrument='equity'
            ORDER BY opened_at
            """
        ).fetchall()
    finally:
        connection.close()
    symbols: list[str] = []
    for row in rows:
        symbol = str(row[0]).strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    return symbols


def render_pre_market_journal(session: DaySession) -> str:
    key_times = "\n".join(f"- `{item.at}` — {item.label}" for item in session.key_times) or "- 无"
    focus_label = {"equity": "正股", "option": "期权", "both": "正股+期权"}
    watch_lines = (
        "\n".join(
            f"- `{entry.symbol}` · **{focus_label.get(entry.focus, entry.focus)}**"
            + (" · 隔夜持仓" if entry.held else "")
            + (f" — {entry.note}" if entry.note else "")
            for entry in session.watchlist
        )
        or "- _空_"
    )
    script = session.script_strategy
    return f"""---
title: "{session.trading_day} 盘前简报"
date: {session.trading_day}
type: pre-market
status: {session.status}
tags: [trading, pre-market, watchlist]
---

# {session.trading_day} 盘前简报

> 由 06:15 PT Pre-market Agent 生成。今日开仓受观察名单与 focus 约束。

## 状态

`{session.status}` · 生成于 `{session.generated_at}`

## 今日观察名单（自选至少 2，最多 6；隔夜持仓另加，不占名额）

{watch_lines}

## 核心时间

{key_times}

## 新闻与事件摘要

{session.news_summary or "_无_"}

## 脚本策略（预留，尚未执行）

- enabled: `{script.enabled}`
- name: `{script.name}`
- notes: {script.notes}

## 选股理由

{session.rationale or "_无_"}
"""


def restart_market_data_agent(label: str) -> dict[str, Any]:
    """Best-effort LaunchAgent restart so Alpaca resubscribes to the day watchlist."""
    domain = f"gui/{subprocess.check_output(['id', '-u'], text=True).strip()}"
    target = f"{domain}/{label}"
    completed = subprocess.run(
        ["launchctl", "kickstart", "-k", target],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "label": label,
        "returncode": completed.returncode,
        "stdout": (completed.stdout or "")[-500:],
        "stderr": (completed.stderr or "")[-500:],
    }


class PreMarketAgent:
    def __init__(
        self,
        *,
        root: Path,
        database: Path,
        system: SystemSettings,
        settings: PreMarketAgentSettings,
    ) -> None:
        self.root = root
        self.database = database
        self.system = system
        self.settings = settings

    def _state(self, payload: dict[str, Any]) -> None:
        path = self.root / "var/pre_market_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    def _run_codex(self, evidence: dict[str, Any]) -> PreMarketBrief:
        held = evidence.get("held_overnight_positions") or []
        held_rule = (
            f"\n   The live account still holds {', '.join(held)} from an earlier session."
            "\n   Those names are put on today's watchlist automatically, outside the limit"
            "\n   above. Do not include them in your watchlist; choose from other names."
            if held
            else ""
        )
        prompt = f"""
You are the pre-market brief agent for a dual-lane (paper + live) US equity system.
Regular open is 06:30 America/Los_Angeles. You run at ~06:15 PT.

Tasks:
1. Summarize trading-relevant overnight news, macro events, and earnings that matter
   for the coming regular session. Prefer concrete times in Pacific when known.
2. Choose {self.settings.min_watchlist} to {self.settings.max_watchlist} liquid
   names as today's watchlist. You MUST return at least
   {self.settings.min_watchlist} items — never 0 or 1.
   Each item is an object: {{"symbol":"SPY","focus":"both","note":"..."}}.
   focus MUST be one of: equity (正股观察), option (期权观察), both (两者).
   Live options are off and new ETF buys are prohibited. Do not put SPY, QQQ, IWM,
   DIA, XLK, XLF, SMH, or any other ETF on the watchlist.
   Paper/scheduled only trade equity/both names.
   You MAY pick names outside the seed universe. Choose liquid single stocks.
   Keep a name only when the latest reported quarter's revenue AND gross profit
   both grew at least 27 percent versus the same quarter a year earlier. That is
   the bar for a 2 percent monthly target, compounded (about 26.8 percent a year).
   The company must be profitable. Do not rank by past stock-price performance.
   Ignore a one-time jump in net income that revenue and gross profit do not confirm.
   If the year-ago quarter was a cyclical trough, say so in the note instead of
   treating the growth rate as a run-rate.
   Do not exceed {self.settings.max_watchlist} items.{held_rule}
3. Fill script_strategy as a stub only: set enabled=false unless you have a clear
   named plan; it will NOT be executed by the runtime yet. Put intent in notes.
4. Write news_summary, rationale, and key_times labels in Simplified Chinese.
   Keep ticker symbols uppercase ASCII.
5. trading_day must equal the evidence trading_day.
6. Return JSON matching the required schema. Do not invent fills or account balances.

Evidence:
{json.dumps(evidence, ensure_ascii=False, indent=2)[:50000]}
""".strip()
        with tempfile.NamedTemporaryFile(
            mode="w+",
            prefix="pre-market-",
            suffix=".json",
            delete=False,
        ) as output:
            output_path = Path(output.name)
        command = [
            "codex",
            "exec",
            "--ephemeral",
            "--sandbox",
            "danger-full-access",
            "--color",
            "never",
            "--cd",
            str(self.root),
            "--output-schema",
            str(self.root / "schemas/pre_market_brief.schema.json"),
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
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=self.settings.codex_timeout_seconds,
                check=False,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout)[-4000:]
                raise CodexError(f"Pre-market Codex exited {completed.returncode}: {detail}")
            raw = output_path.read_text(encoding="utf-8").strip()
            if not raw:
                raise CodexError("Pre-market Codex returned an empty response")
            return PreMarketBrief.model_validate_json(raw)
        except subprocess.TimeoutExpired as exc:
            raise CodexError(
                f"Pre-market Codex timed out after {self.settings.codex_timeout_seconds}s"
            ) from exc
        except ValueError as exc:
            raise CodexError(f"Pre-market brief failed validation: {exc}") from exc
        finally:
            output_path.unlink(missing_ok=True)

    def _session_from_brief(self, brief: PreMarketBrief, *, status: str) -> DaySession:
        return DaySession(
            trading_day=brief.trading_day,
            timezone=self.settings.timezone,
            generated_at=iso_now(),
            status=status,  # type: ignore[arg-type]
            # Only the runtime marks a name as held; the agent's items are all picks.
            watchlist=[entry.model_copy(update={"held": False}) for entry in brief.watchlist],
            key_times=brief.key_times,
            news_summary=brief.news_summary,
            script_strategy=ScriptStrategyStub(
                enabled=False,
                name=brief.script_strategy.name,
                notes=brief.script_strategy.notes or "reserved; not executed yet",
            ),
            rationale=brief.rationale,
        )

    def _fallback_session(self, local_day: date, reason: str) -> DaySession:
        watchlist = fallback_watchlist(
            self.system.symbols,
            max_symbols=self.settings.max_watchlist,
            min_symbols=self.settings.min_watchlist,
        )
        return DaySession(
            trading_day=local_day.isoformat(),
            timezone=self.settings.timezone,
            generated_at=iso_now(),
            status="fallback",
            watchlist=watchlist,
            key_times=[
                KeyTime(at="06:30", label="常规开盘"),
                KeyTime(at="12:45", label="实盘期权 0DTE 强平窗口"),
            ],
            news_summary=(
                f"盘前 Codex 不可用，已回退到 universe 前 {len(watchlist)} 只。原因：{reason[:500]}"
            ),
            script_strategy=ScriptStrategyStub(enabled=False, name=None),
            rationale="fallback_watchlist_from_universe",
        )

    def _persist(self, session: DaySession) -> Path:
        path = write_day_session(self.root, session)
        journal = render_pre_market_journal(session)
        journal_path = self.root / self.settings.journal_dir / f"{session.trading_day}.md"
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_path.write_text(journal, encoding="utf-8")
        if self.settings.obsidian_journal_dir:
            obsidian = self.settings.obsidian_journal_dir / journal_path.name
            obsidian.parent.mkdir(parents=True, exist_ok=True)
            obsidian.write_text(journal, encoding="utf-8")
        return path

    def run(
        self,
        local_day: date,
        *,
        force: bool = False,
        restart_feed: bool | None = None,
    ) -> dict[str, Any]:
        session_file = self.root / "var/daily_session" / f"{local_day.isoformat()}.json"
        if session_file.exists() and not force:
            result = {
                "status": "skipped",
                "reason": "SESSION_ALREADY_EXISTS",
                "trading_day": local_day.isoformat(),
                "session": str(session_file),
            }
            self._state(result)
            return result

        self._state(
            {
                "status": "running",
                "trading_day": local_day.isoformat(),
                "started_at": datetime.now(UTC).isoformat(),
            }
        )
        evidence = collect_pre_market_evidence(
            self.root,
            self.database,
            local_day=local_day,
            timezone=self.settings.timezone,
            seed_symbols=self.system.symbols,
        )
        # Live positions carried into today go on the watchlist whatever the agent
        # picks, and outside its limit, so the feed and every lane can price them.
        held: list[str] = []
        held_error: str | None = None
        try:
            held = held_live_equity_symbols(self.database)
        except sqlite3.Error as exc:
            held_error = str(exc)[:500]
        evidence["held_overnight_positions"] = held

        used_fallback = False
        fallback_reason = ""
        try:
            brief = self._run_codex(evidence)
            if brief.trading_day != local_day.isoformat():
                raise CodexError(
                    f"Pre-market day mismatch: {brief.trading_day} != {local_day.isoformat()}"
                )
            # Never execute script strategies yet — force stub off.
            brief = brief.model_copy(
                update={
                    "script_strategy": brief.script_strategy.model_copy(
                        update={
                            "enabled": False,
                            "notes": brief.script_strategy.notes or "reserved; not executed yet",
                        }
                    )
                }
            )
            session = self._session_from_brief(brief, status="ready")
        except (CodexError, OSError, ValueError) as exc:
            used_fallback = True
            fallback_reason = str(exc)
            session = self._fallback_session(local_day, fallback_reason)

        session = with_held_positions(session, held)
        session_path = self._persist(session)
        restart_info = None
        do_restart = self.settings.restart_market_data if restart_feed is None else restart_feed
        if do_restart:
            restart_info = restart_market_data_agent(self.settings.market_data_launch_agent)

        result = {
            "status": "completed",
            "trading_day": local_day.isoformat(),
            "session_status": session.status,
            "watchlist": [entry.model_dump() for entry in session.watchlist],
            "held_positions_added": [e.symbol for e in session.watchlist if e.held],
            "held_positions_error": held_error,
            "session": str(session_path),
            "used_fallback": used_fallback,
            "fallback_reason": fallback_reason[:1000] if used_fallback else None,
            "market_data_restart": restart_info,
            "completed_at": datetime.now(UTC).isoformat(),
        }
        self._state(result)
        if self.database.exists():
            with AuditStore(self.database) as store:
                store.append("PRE_MARKET_COMPLETED", local_day.isoformat(), result)
        return result
