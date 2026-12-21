from __future__ import annotations

from datetime import date
from pathlib import Path

from trading.pre_market import (
    collect_pre_market_evidence,
    load_pre_market_settings,
    render_pre_market_journal,
)
from trading.session import (
    DaySession,
    KeyTime,
    ScriptStrategyStub,
    fallback_watchlist,
    feed_symbols_for_today,
    load_day_watchlist,
    write_day_session,
)

ROOT = Path(__file__).resolve().parents[1]


def test_write_and_load_day_session(tmp_path: Path) -> None:
    session = DaySession(
        trading_day="2026-08-06",
        generated_at="2026-08-06T06:15:00-07:00",
        status="ready",
        watchlist=["spy", "QQQ", "SPY", "bad!!", "NVDA"],
        key_times=[KeyTime(at="06:30", label="开盘")],
        news_summary="测试",
        script_strategy=ScriptStrategyStub(enabled=True, name="noop"),
        rationale="单元测试",
    )
    # enabled stub is allowed in model; runtime forces false when writing via agent
    path = write_day_session(tmp_path, session)
    assert path.exists()
    loaded = load_day_watchlist(tmp_path, date(2026, 8, 6))
    assert loaded == ["SPY", "QQQ", "NVDA"]
    assert (tmp_path / "var/daily_session/current.json").exists()
    assert feed_symbols_for_today(
        tmp_path, seed_symbols=["AAPL"], trading_day=date(2026, 8, 6)
    ) == ["SPY", "QQQ", "NVDA"]


def test_ready_session_rejects_single_symbol() -> None:
    import pytest

    with pytest.raises(ValueError, match="at least 2"):
        DaySession(
            trading_day="2026-08-06",
            generated_at="2026-08-06T06:15:00-07:00",
            status="ready",
            watchlist=["SPY"],
            rationale="too thin",
        )


def test_fallback_watchlist_skips_banned_etfs_and_caps() -> None:
    result = fallback_watchlist(
        ["AAPL", "SPY", "NVDA", "MSFT", "AMZN", "GOOGL", "META", "TSLA"],
        max_symbols=6,
    )
    assert result[0].symbol == "AAPL"
    banned = {"SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "SMH"}
    assert all(entry.symbol not in banned for entry in result)
    assert len(result) == 6
    assert all(e.focus in {"equity", "option", "both"} for e in result)
    assert len(fallback_watchlist(["SPY"], min_symbols=2)) >= 2
    assert all(entry.symbol != "SPY" for entry in fallback_watchlist(["SPY"], min_symbols=2))


def test_day_session_public_and_instrument_filter(tmp_path: Path) -> None:
    from trading.session import (
        WatchlistEntry,
        day_session_guidance,
        day_session_public,
        format_watchlist_line,
        load_day_watchlist,
    )

    write_day_session(
        tmp_path,
        DaySession(
            trading_day="2026-08-06",
            generated_at="2026-08-06T06:15:00-07:00",
            status="ready",
            watchlist=[
                WatchlistEntry(symbol="SPY", focus="both"),
                WatchlistEntry(symbol="NVDA", focus="option"),
                WatchlistEntry(symbol="QQQ", focus="equity"),
            ],
            rationale="public api",
        ),
    )
    public = day_session_public(tmp_path, date(2026, 8, 6))
    assert public is not None
    assert public["labels"] == ["SPY(both)", "NVDA(option)", "QQQ(equity)"]
    assert public["equity_symbols"] == ["SPY", "QQQ"]
    assert public["option_symbols"] == ["SPY", "NVDA"]
    assert load_day_watchlist(tmp_path, date(2026, 8, 6), instrument="equity") == [
        "SPY",
        "QQQ",
    ]
    assert load_day_watchlist(tmp_path, date(2026, 8, 6), instrument="option") == [
        "SPY",
        "NVDA",
    ]
    guidance = day_session_guidance(tmp_path, date(2026, 8, 6))
    assert guidance is not None
    assert "instructions" in guidance
    assert guidance["labels"] == public["labels"]
    assert (
        format_watchlist_line(
            [
                WatchlistEntry(symbol="SPY", focus="both"),
                WatchlistEntry(symbol="NVDA", focus="option"),
            ]
        )
        == "SPY(both), NVDA(option)"
    )


def test_focus_gate_rejects_instrument_mismatch(tmp_path: Path) -> None:
    from trading.session import WatchlistEntry, entry_watchlist_reasons

    write_day_session(
        tmp_path,
        DaySession(
            trading_day="2026-08-06",
            generated_at="2026-08-06T06:15:00-07:00",
            status="ready",
            watchlist=[
                WatchlistEntry(symbol="SPY", focus="option"),
                WatchlistEntry(symbol="QQQ", focus="equity"),
            ],
            rationale="focus test",
        ),
    )
    assert entry_watchlist_reasons(
        tmp_path, "SPY", instrument="equity", trading_day=date(2026, 8, 6)
    ) == ["WATCHLIST_FOCUS_MISMATCH"]
    assert (
        entry_watchlist_reasons(tmp_path, "SPY", instrument="option", trading_day=date(2026, 8, 6))
        == []
    )
    assert entry_watchlist_reasons(
        tmp_path, "QQQ", instrument="option", trading_day=date(2026, 8, 6)
    ) == ["WATCHLIST_FOCUS_MISMATCH"]
    assert (
        entry_watchlist_reasons(tmp_path, "QQQ", instrument="equity", trading_day=date(2026, 8, 6))
        == []
    )


def test_missing_session_returns_none(tmp_path: Path) -> None:
    assert load_day_watchlist(tmp_path, date(2026, 8, 6)) is None
    assert feed_symbols_for_today(tmp_path, seed_symbols=["SPY", "QQQ"]) == ["SPY", "QQQ"]


def test_pre_market_config_and_journal(tmp_path: Path) -> None:
    settings = load_pre_market_settings(ROOT)
    assert settings.max_watchlist == 6
    assert settings.min_watchlist == 2
    assert settings.restart_market_data is True
    session = DaySession(
        trading_day="2026-08-06",
        generated_at="2026-08-06T06:15:00-07:00",
        status="fallback",
        watchlist=["SPY", "QQQ"],
        news_summary="回退",
        rationale="fallback",
    )
    journal = render_pre_market_journal(session)
    assert "盘前简报" in journal
    assert "`SPY`" in journal
    assert "正股+期权" in journal or "both" in journal.lower() or "正股" in journal

    evidence = collect_pre_market_evidence(
        ROOT,
        tmp_path / "missing.db",
        local_day=date(2026, 8, 6),
        timezone="America/Los_Angeles",
        seed_symbols=["SPY", "QQQ"],
    )
    assert evidence["max_watchlist"] == 6
    assert evidence["min_watchlist"] == 2
    assert evidence["seed_universe"] == ["SPY", "QQQ"]


def _picks(*symbols: str) -> list[dict]:
    return [{"symbol": symbol, "focus": "equity", "note": f"pick {symbol}"} for symbol in symbols]


def test_held_positions_join_the_watchlist_outside_the_pick_limit(tmp_path: Path) -> None:
    from trading.session import HELD_NOTE, day_session_public, with_held_positions

    session = DaySession(
        trading_day="2026-12-08",
        generated_at="2026-12-08T06:15:00-08:00",
        status="ready",
        watchlist=_picks("NVDA", "AVGO", "AMD", "LLY", "PLTR", "ANET"),
    )
    # MU is held and was not picked; NVDA is held and was picked.
    merged = with_held_positions(session, ["mu", "NVDA", "MU"])
    assert merged.symbols() == ["NVDA", "AVGO", "AMD", "LLY", "PLTR", "ANET", "MU"]
    assert [entry.symbol for entry in merged.watchlist if entry.held] == ["NVDA", "MU"]
    assert merged.entry_for("NVDA").note == "pick NVDA"
    assert merged.entry_for("MU").note == HELD_NOTE
    assert merged.entry_for("MU").focus == "equity"
    assert with_held_positions(session, []) is session

    write_day_session(tmp_path, merged)
    day = date(2026, 12, 8)
    assert load_day_watchlist(tmp_path, day, instrument="equity")[-1] == "MU"
    assert "MU" in feed_symbols_for_today(tmp_path, seed_symbols=["AAPL"], trading_day=day)
    assert day_session_public(tmp_path, day)["labels"][-1] == "MU(equity,held)"
    assert "`MU` · **正股** · 隔夜持仓" in render_pre_market_journal(merged)

    # The pick limit itself is unchanged: a seventh pick is still dropped.
    capped = DaySession(
        trading_day="2026-12-08",
        generated_at="2026-12-08T06:15:00-08:00",
        status="ready",
        watchlist=_picks("NVDA", "AVGO", "AMD", "LLY", "PLTR", "ANET", "CRDO")
        + [{"symbol": "MU", "focus": "equity", "note": "", "held": True}],
    )
    assert capped.symbols() == ["NVDA", "AVGO", "AMD", "LLY", "PLTR", "ANET", "MU"]


def test_pre_market_run_adds_the_open_live_position(tmp_path: Path, monkeypatch) -> None:
    import json
    import subprocess

    from trading import pre_market
    from trading.pre_market import PreMarketAgent, PreMarketAgentSettings
    from trading.settings import load_settings
    from trading.store import AuditStore

    database = tmp_path / "trading.db"
    with AuditStore(database) as store:
        store.open_live_position(
            {
                "position_id": "mu-lot",
                "instrument": "equity",
                "symbol": "MU",
                "quantity": 0.1,
                "entry_price": 700.0,
                "entry_cost_usd": 70.0,
                "stop_price": 693.0,
                "take_profit_price": 710.5,
                "opened_at": "2026-12-07T18:00:00+00:00",
                "entry_order_id": "mu-lot",
                "exit_plan": "AGENT_HOLD expected_hold_minutes=90; review",
            }
        )
    prompts: list[str] = []
    brief = {
        "trading_day": "2026-12-08",
        "watchlist": _picks("NVDA", "AVGO", "AMD", "LLY", "PLTR", "ANET"),
        "key_times": [],
        "news_summary": "测试",
        "script_strategy": {"enabled": False, "name": None, "notes": "stub"},
        "rationale": "测试",
    }

    def fake_run(command, **_kwargs):  # noqa: ANN001
        prompts.append(command[-1])
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text(json.dumps(brief), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(pre_market.subprocess, "run", fake_run)
    agent = PreMarketAgent(
        root=tmp_path,
        database=database,
        system=load_settings(ROOT)[0],
        settings=PreMarketAgentSettings(
            journal_dir=Path("journal"), codex_timeout_seconds=60, restart_market_data=False
        ),
    )
    result = agent.run(date(2026, 12, 8))
    assert result["session_status"] == "ready"
    assert result["held_positions_added"] == ["MU"]
    assert result["held_positions_error"] is None
    assert "still holds MU" in prompts[0]
    assert load_day_watchlist(tmp_path, date(2026, 12, 8)) == [
        "NVDA",
        "AVGO",
        "AMD",
        "LLY",
        "PLTR",
        "ANET",
        "MU",
    ]
    assert "隔夜持仓" in (tmp_path / "journal/2026-12-08.md").read_text(encoding="utf-8")
