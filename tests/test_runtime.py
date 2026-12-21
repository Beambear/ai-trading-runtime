from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trading.indicators import build_snapshot
from trading.models import (
    Bar,
    DecisionType,
    MarketSnapshot,
    ScheduledTradingDecision,
    Side,
    TradingDecision,
    TriggerEvent,
)
from trading.paper import PaperBroker
from trading.risk import RiskEngine
from trading.runtime import TradingRuntime, execute_decision_cycle
from trading.session import DaySession, write_day_session
from trading.settings import load_settings
from trading.store import AuditStore
from trading.trigger import VwapReclaimTrigger

ROOT = Path(__file__).resolve().parents[1]


def ensure_day_session(
    root: Path,
    *,
    symbols: list[str] | None = None,
    day: str = "2026-08-05",
) -> None:
    write_day_session(
        root,
        DaySession(
            trading_day=day,
            generated_at=f"{day}T06:15:00-07:00",
            status="ready",
            watchlist=symbols or ["SPY", "QQQ"],
            rationale="test fixture",
            news_summary="测试盘前简报",
        ),
    )


def trigger_bars() -> list[Bar]:
    # Fixed morning Pacific session so OUTSIDE_PAPER_ENTRY_WINDOW does not fire.
    now = datetime(2026, 8, 5, 16, 30, tzinfo=UTC)  # 09:30 PT
    values = [
        (100.0, 101.0, 99.0, 100.0, 100.0),
        (100.0, 100.0, 98.0, 99.0, 100.0),
        (99.0, 100.0, 98.5, 99.2, 100.0),
        (99.6, 102.2, 99.5, 102.0, 300.0),
    ]
    return [
        Bar(
            symbol="SPY",
            timestamp=now - timedelta(minutes=3 - index),
            open=value[0],
            high=value[1],
            low=value[2],
            close=value[3],
            volume=value[4],
        )
        for index, value in enumerate(values)
    ]


def enter_decision(event) -> TradingDecision:
    return TradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.9,
        strategy_id=event.strategy_id,
        symbol=event.snapshot.symbol,
        side=Side.BUY,
        quantity=1,
        max_limit_price=event.snapshot.last,
        valid_for_seconds=30,
        reason_codes=["TEST_ENTRY"],
        thesis="Validated fixture",
    )


def test_build_snapshot_detects_vwap_reclaim() -> None:
    snapshot = build_snapshot(trigger_bars())
    assert snapshot.crossed_above_vwap
    assert snapshot.higher_low_confirmed
    assert snapshot.volume_ratio == pytest.approx(3.0)
    assert snapshot.last > snapshot.vwap


@pytest.mark.parametrize("has_plan", [False, True])
def test_paper_missing_exit_plan_is_audited_without_changing_execution(
    tmp_path: Path, has_plan: bool
) -> None:
    _, rules = load_settings(ROOT)
    snapshot = build_snapshot(trigger_bars())
    event = VwapReclaimTrigger(use_market_clock=True).evaluate(snapshot)
    assert event is not None
    decision = enter_decision(event)
    if has_plan:
        decision = ScheduledTradingDecision(
            **decision.model_dump(),
            expected_hold_minutes=20,
            stop_price=round((snapshot.ask or snapshot.last) * 0.98, 4),
            take_profit_price=round((snapshot.ask or snapshot.last) * 1.03, 4),
            next_extra_run={"enabled": True, "delay_minutes": 5, "reason": "Review support"},
        )
    with AuditStore(tmp_path / "trading.db") as store:
        paper = PaperBroker(store, rules)
        position = paper.open(event, decision, snapshot)
        assert position is not None
        assert store.count("PAPER_FILL") == 1
        rows = store.connection.execute(
            "SELECT correlation_id, payload_json FROM audit_log "
            "WHERE event_type='PAPER_EXIT_PLAN_INCOMPLETE'"
        ).fetchall()
        assert len(rows) == (0 if has_plan else 1)
        if not has_plan:
            assert rows[0]["correlation_id"] == event.event_id
            assert json.loads(rows[0]["payload_json"]) == {
                "code": "EXIT_PLAN_MISSING",
                "lane": "paper",
                "position_id": position.position_id,
                "symbol": "SPY",
                "missing_fields": ["exit_plan", "next_review_at"],
                "expected_hold_minutes": None,
                "next_review_at": None,
                "disposition": "OPENED_UNCHANGED",
            }
        # Rejected duplicate entries must not emit a second planning warning.
        assert paper.open(event, decision, snapshot) is None
        assert store.count("PAPER_EXIT_PLAN_INCOMPLETE") == len(rows)
        bar = trigger_bars()[-1].model_copy(
            update={"low": position.stop_price - 1, "high": position.entry_price}
        )
        assert paper.manage_exits(bar) == [position.position_id]
        closed = store.connection.execute(
            "SELECT exit_reason FROM paper_positions WHERE position_id=?", (position.position_id,)
        ).fetchone()
        assert closed["exit_reason"] == "STOP_LOSS"


def test_trigger_is_edge_only() -> None:
    trigger = VwapReclaimTrigger()
    snapshot = build_snapshot(trigger_bars())
    assert trigger.evaluate(snapshot) is not None
    assert trigger.evaluate(snapshot) is None


def test_replay_clock_accepts_historical_snapshot(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path)
    snapshot = build_snapshot(trigger_bars())
    event = VwapReclaimTrigger(use_market_clock=True).evaluate(snapshot)
    assert event is not None
    result = RiskEngine(tmp_path, system, rules, use_market_clock=True).check(
        enter_decision(event),
        snapshot,
    )
    assert result.status.value == "APPROVED_PAPER"


def test_paper_runtime_audits_fill(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path)
    with AuditStore(tmp_path / "trading.db") as store:
        runtime = TradingRuntime(
            store,
            VwapReclaimTrigger(use_market_clock=True),
            RiskEngine(tmp_path, system, rules, use_market_clock=True),
            PaperBroker(store, rules),
            enter_decision,
        )
        for bar in trigger_bars():
            runtime.on_bar(bar)

        assert store.count("TRIGGERED") == 1
        assert store.count("AI_DECISION") == 1
        assert store.count("RISK_DECISION") == 1
        assert store.count("PAPER_FILL") == 1


def test_duplicate_paper_entry_is_audited_without_crashing(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path)
    bars = trigger_bars()
    snapshot = build_snapshot(bars)
    first = TriggerEvent(
        event_id="first-entry",
        trigger_id="scheduled:first",
        strategy_id="spy_vwap_reclaim",
        created_at=snapshot.market_timestamp,
        snapshot=snapshot,
        reason_codes=["TEST"],
    )
    second = first.model_copy(
        update={"event_id": "duplicate-entry", "trigger_id": "scheduled:duplicate"}
    )

    with AuditStore(tmp_path / "trading.db") as store:
        risk = RiskEngine(tmp_path, system, rules, use_market_clock=True)
        paper = PaperBroker(store, rules)
        execute_decision_cycle(
            store=store, risk=risk, paper=paper, decide=enter_decision, event=first
        )
        execute_decision_cycle(
            store=store, risk=risk, paper=paper, decide=enter_decision, event=second
        )

        assert len(store.open_paper_positions()) == 1
        assert store.count("PAPER_FILL") == 1
        assert store.count("PAPER_ENTRY_REJECTED") == 1


@pytest.mark.parametrize(
    ("adapter_code", "error", "audit_code"),
    [
        ("RATE_LIMITED", "too many requests", "RATE_LIMITED"),
        (
            "PROCESS_FAILED",
            "Codex exited 1: ERROR: You’ve hit your usage limit. Try again at 10:02 AM.",
            "USAGE_LIMIT_EXCEEDED",
        ),
        (
            "PROCESS_FAILED",
            "Codex exited 1: ERROR: You've hit your usage limit.",
            "USAGE_LIMIT_EXCEEDED",
        ),
        ("PROCESS_FAILED", "Codex exited 1: unknown process error", "PROCESS_FAILED"),
    ],
)
def test_ai_failure_has_structured_failure_code(
    tmp_path: Path, adapter_code: str, error: str, audit_code: str
) -> None:
    from trading.codex_adapter import CodexError

    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path)
    snapshot = build_snapshot(trigger_bars())
    event = TriggerEvent(
        event_id="rate-limited",
        trigger_id="scheduled:test",
        strategy_id="spy_vwap_reclaim",
        created_at=snapshot.market_timestamp,
        snapshot=snapshot,
        reason_codes=["TEST"],
    )

    def fail(_event: TriggerEvent) -> TradingDecision:
        raise CodexError(error, code=adapter_code)

    with AuditStore(tmp_path / "trading.db") as store:
        result = execute_decision_cycle(
            store=store,
            risk=RiskEngine(tmp_path, system, rules, use_market_clock=True),
            paper=PaperBroker(store, rules),
            decide=fail,
            event=event,
        )
        payload = store.connection.execute(
            "SELECT payload_json FROM audit_log WHERE event_type='AI_FAILED'"
        ).fetchone()

        assert result is None
        assert payload is not None
        evidence = json.loads(payload["payload_json"])
        assert evidence["failure_code"] == adapter_code
        assert evidence["failure_items"] == [{"code": audit_code, "detail": error}]
        assert evidence["error"] == error
        assert evidence["fallback"] == "REJECT"
        assert store.count("RISK_DECISION") == 0
        assert store.count("PAPER_FILL") == 0


def test_kill_switch_blocks_paper_fill(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    rules.kill_switch_file = Path("KILL_SWITCH")
    (tmp_path / "KILL_SWITCH").write_text("active\n", encoding="utf-8")
    ensure_day_session(tmp_path)
    with AuditStore(tmp_path / "trading.db") as store:
        runtime = TradingRuntime(
            store,
            VwapReclaimTrigger(use_market_clock=True),
            RiskEngine(tmp_path, system, rules, use_market_clock=True),
            PaperBroker(store, rules),
            enter_decision,
        )
        for bar in trigger_bars():
            runtime.on_bar(bar)

        assert store.count("RISK_DECISION") == 1
        assert store.count("PAPER_FILL") == 0


def test_take_profit_closes_persisted_position(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    bars = trigger_bars()
    ensure_day_session(tmp_path)
    with AuditStore(tmp_path / "trading.db") as store:
        runtime = TradingRuntime(
            store,
            VwapReclaimTrigger(use_market_clock=True),
            RiskEngine(tmp_path, system, rules, use_market_clock=True),
            PaperBroker(store, rules),
            enter_decision,
        )
        for bar in bars:
            runtime.on_bar(bar)

        runtime.on_bar(
            Bar(
                symbol="SPY",
                timestamp=bars[-1].timestamp + timedelta(minutes=1),
                open=102.0,
                high=104.0,
                low=101.9,
                close=103.8,
                volume=100.0,
            )
        )

        open_positions, trades_today, realized_pnl = store.paper_stats(
            bars[-1].timestamp.date().isoformat()
        )
        assert open_positions == 0
        assert trades_today == 1
        assert realized_pnl > 0
        assert store.count("PAPER_POSITION_CLOSED") == 1
        assert store.count("PAPER_FILL") == 2


def test_elapsed_time_does_not_close_position(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    bars = trigger_bars()
    ensure_day_session(tmp_path)
    with AuditStore(tmp_path / "trading.db") as store:
        runtime = TradingRuntime(
            store,
            VwapReclaimTrigger(use_market_clock=True),
            RiskEngine(tmp_path, system, rules, use_market_clock=True),
            PaperBroker(store, rules),
            enter_decision,
        )
        for bar in bars:
            runtime.on_bar(bar)

        runtime.on_bar(
            Bar(
                symbol="SPY",
                timestamp=bars[-1].timestamp + timedelta(minutes=60),
                open=102.2,
                high=102.8,
                low=101.5,
                close=102.4,
                volume=100.0,
            )
        )

        open_positions, trades_today, _ = store.paper_stats(bars[-1].timestamp.date().isoformat())
        assert open_positions == 1
        assert trades_today == 0
        assert store.count("PAPER_POSITION_CLOSED") == 0


def test_ai_exit_closes_open_position(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    bars = trigger_bars()
    ensure_day_session(tmp_path)
    with AuditStore(tmp_path / "trading.db") as store:
        runtime = TradingRuntime(
            store,
            VwapReclaimTrigger(use_market_clock=True),
            RiskEngine(tmp_path, system, rules, use_market_clock=True),
            PaperBroker(store, rules),
            enter_decision,
        )
        for bar in bars:
            runtime.on_bar(bar)

        now = bars[-1].timestamp + timedelta(minutes=5)
        snapshot = MarketSnapshot(
            symbol="SPY",
            market_timestamp=now,
            observed_at=now,
            last=102.9,
            bid=102.9,
            ask=103.0,
        )
        event = TriggerEvent(
            event_id="ai-exit",
            trigger_id="scheduled:exit",
            strategy_id="spy_scheduled_codex",
            created_at=now,
            snapshot=snapshot,
            reason_codes=["SCHEDULED_EXTRA"],
        )
        exit_decision = TradingDecision(
            decision=DecisionType.EXIT,
            confidence=0.6,
            strategy_id=event.strategy_id,
            symbol="SPY",
            side=Side.SELL,
            quantity=1,
            max_limit_price=102.9,
            valid_for_seconds=30,
            reason_codes=["AI_POSITION_EXIT"],
            thesis="Close the existing paper position.",
        )
        execute_decision_cycle(
            store=store,
            risk=runtime.risk,
            paper=runtime.paper,
            decide=lambda _: exit_decision,
            event=event,
        )

        open_positions, trades_today, realized_pnl = store.paper_stats(now.date().isoformat())
        assert open_positions == 0
        assert trades_today == 1
        assert realized_pnl > 0
        closed = store.connection.execute(
            "SELECT exit_reason FROM paper_positions LIMIT 1"
        ).fetchone()
        assert closed["exit_reason"] == "AI_EXIT"


def test_risk_decision_exposes_freshness_diagnostics(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path)
    now = datetime(2026, 8, 5, 16, 30, tzinfo=UTC)  # 09:30 PT
    snapshot = MarketSnapshot(
        symbol="SPY",
        market_timestamp=now - timedelta(seconds=20),
        observed_at=now - timedelta(seconds=20),
        last=100.0,
        bid=99.9,
        ask=100.1,
        above_vwap=True,
    )
    decision = TradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.66,
        strategy_id="spy_scheduled_codex",
        symbol="SPY",
        side=Side.BUY,
        quantity=1,
        max_limit_price=100.1,
        valid_for_seconds=60,
        reason_codes=["CONTINUATION_ENTRY"],
        thesis="Aggressive paper continuation entry.",
    )
    risk = RiskEngine(tmp_path, system, rules, use_market_clock=True)
    result = risk.check(decision, snapshot, expected_strategy_id="spy_scheduled_codex")
    assert result.status.value == "APPROVED_PAPER"
    assert result.snapshot_age_seconds == 0.0
    assert result.age_basis == "observed_at"
    assert result.max_quote_age_seconds == float(rules.max_quote_age_seconds)
    assert result.trading_session in {"premarket", "regular", "after_hours"}


def test_enter_rejected_without_day_session(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    market_now = datetime(2026, 8, 5, 16, 30, tzinfo=UTC)
    snapshot = MarketSnapshot(
        symbol="SPY",
        market_timestamp=market_now,
        observed_at=market_now,
        last=100.0,
        bid=99.9,
        ask=100.1,
    )
    decision = TradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.9,
        strategy_id="spy_vwap_reclaim",
        symbol="SPY",
        side=Side.BUY,
        quantity=1,
        max_limit_price=100.1,
        valid_for_seconds=30,
        reason_codes=["TEST"],
        thesis="No session yet.",
    )
    result = RiskEngine(tmp_path, system, rules, use_market_clock=True).check(decision, snapshot)
    assert "NO_DAY_SESSION" in result.reason_codes


def test_enter_rejected_when_not_on_watchlist(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    ensure_day_session(tmp_path, symbols=["QQQ", "IWM"])
    market_now = datetime(2026, 8, 5, 16, 30, tzinfo=UTC)
    snapshot = MarketSnapshot(
        symbol="SPY",
        market_timestamp=market_now,
        observed_at=market_now,
        last=100.0,
        bid=99.9,
        ask=100.1,
    )
    decision = TradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.9,
        strategy_id="spy_vwap_reclaim",
        symbol="SPY",
        side=Side.BUY,
        quantity=1,
        max_limit_price=100.1,
        valid_for_seconds=30,
        reason_codes=["TEST"],
        thesis="Off watchlist.",
    )
    result = RiskEngine(tmp_path, system, rules, use_market_clock=True).check(decision, snapshot)
    assert "NOT_IN_DAY_WATCHLIST" in result.reason_codes
    assert result.status.value == "REJECTED"


def test_exit_not_rejected_as_decision_expired_after_slow_ai(tmp_path: Path) -> None:
    """Codex latency must not invent DECISION_EXPIRED; freshness is snapshot age only."""
    system, rules = load_settings(ROOT)
    # Market clock = snapshot time. Wall clock would be ~75s later after a slow Codex call.
    market_now = datetime(2026, 8, 5, 19, 5, tzinfo=UTC)
    snapshot = MarketSnapshot(
        symbol="SPY",
        market_timestamp=market_now,
        observed_at=market_now - timedelta(seconds=5),
        last=100.0,
        bid=99.95,
        ask=100.05,
    )
    with AuditStore(tmp_path / "trading.db") as store:
        from trading.models import PaperPosition

        store.open_paper_position(
            PaperPosition(
                position_id="open-1",
                symbol="SPY",
                quantity=1,
                entry_price=100.0,
                stop_price=99.0,
                take_profit_price=101.5,
                opened_at=market_now - timedelta(minutes=10),
                max_holding_minutes=390,
            ).model_dump(mode="json")
        )
        exit_decision = TradingDecision(
            decision=DecisionType.EXIT,
            confidence=0.7,
            strategy_id="spy_vwap_reclaim",
            symbol="SPY",
            side=Side.SELL,
            quantity=1,
            max_limit_price=99.95,
            valid_for_seconds=30,
            reason_codes=["AI_POSITION_EXIT"],
            thesis="Close after review.",
        )
        risk = RiskEngine(tmp_path, system, rules, use_market_clock=True)
        result = risk.check(exit_decision, snapshot, open_positions=1)
        assert "DECISION_EXPIRED" not in result.reason_codes
        assert result.status.value == "APPROVED_PAPER"


def test_paper_entry_blocked_after_entry_end_time(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    # 12:35 PT = 19:35 UTC on a standard PDT day
    market_now = datetime(2026, 8, 5, 19, 35, tzinfo=UTC)
    snapshot = MarketSnapshot(
        symbol="SPY",
        market_timestamp=market_now,
        observed_at=market_now,
        last=100.0,
        bid=99.9,
        ask=100.1,
    )
    decision = TradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.9,
        strategy_id="spy_vwap_reclaim",
        symbol="SPY",
        side=Side.BUY,
        quantity=1,
        max_limit_price=100.1,
        valid_for_seconds=30,
        reason_codes=["TEST"],
        thesis="Too late for paper entry.",
    )
    result = RiskEngine(tmp_path, system, rules, use_market_clock=True).check(decision, snapshot)
    assert "OUTSIDE_PAPER_ENTRY_WINDOW" in result.reason_codes
    assert result.status.value == "REJECTED"


def test_paper_does_not_flatten_at_eod(tmp_path: Path) -> None:
    system, rules = load_settings(ROOT)
    assert rules.paper_flat_time is None
    opened = datetime(2026, 8, 5, 18, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        from trading.models import PaperPosition

        store.open_paper_position(
            PaperPosition(
                position_id="xlf-leftover",
                symbol="XLF",
                quantity=1,
                entry_price=58.02,
                stop_price=57.0,
                take_profit_price=59.0,
                opened_at=opened,
                max_holding_minutes=390,
                expected_hold_minutes=25,
            ).model_dump(mode="json")
        )
        paper = PaperBroker(store, rules)
        after_close = datetime(2026, 8, 5, 19, 55, tzinfo=UTC)  # 12:55 PT
        assert paper.flatten_due(after_close, last_prices={"XLF": 58.1}) == []
        assert len(store.open_paper_positions()) == 1


def test_expected_hold_minutes_is_advisory_only(tmp_path: Path) -> None:
    """Past expected_hold_minutes must not force a time-stop close."""
    system, rules = load_settings(ROOT)
    opened = datetime(2026, 8, 5, 16, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        from trading.models import PaperPosition

        store.open_paper_position(
            PaperPosition(
                position_id="hold-ref",
                symbol="SPY",
                quantity=1,
                entry_price=100.0,
                stop_price=90.0,
                take_profit_price=120.0,
                opened_at=opened,
                max_holding_minutes=390,
                expected_hold_minutes=5,
            ).model_dump(mode="json")
        )
        paper = PaperBroker(store, rules)
        bar = Bar(
            symbol="SPY",
            timestamp=opened + timedelta(minutes=30),
            open=100.0,
            high=100.5,
            low=99.5,
            close=100.2,
            volume=100,
        )
        assert paper.manage_exits(bar) == []
        assert len(store.open_paper_positions()) == 1


def test_hold_paper_sells_at_the_entry_target_before_the_clock(tmp_path: Path) -> None:
    _, rules = load_settings(ROOT)
    snapshot = build_snapshot(trigger_bars())
    event = VwapReclaimTrigger(use_market_clock=True).evaluate(snapshot)
    assert event is not None
    ask = snapshot.ask or snapshot.last
    decision = ScheduledTradingDecision(
        **enter_decision(event).model_dump(),
        expected_hold_minutes=40,
        stop_price=round(ask * 0.98, 4),
        take_profit_price=round(ask * 1.02, 4),
        next_extra_run={"enabled": True, "delay_minutes": 5, "reason": "Review support"},
    )
    with AuditStore(tmp_path / "trading.db") as store:
        paper = PaperBroker(store, rules, hold_mode=True)
        position = paper.open(event, decision, snapshot)
        assert position is not None
        assert position.stop_price == pytest.approx(decision.stop_price)
        assert position.take_profit_price == pytest.approx(decision.take_profit_price)
        bar = trigger_bars()[-1].model_copy(
            update={
                "timestamp": snapshot.market_timestamp + timedelta(minutes=5),
                "open": ask,
                "high": decision.take_profit_price + 0.1,
                "low": ask,
                "close": decision.take_profit_price,
            }
        )
        assert paper.manage_exits(bar) == [position.position_id]
        closed = store.connection.execute(
            "SELECT exit_reason FROM paper_positions WHERE position_id=?",
            (position.position_id,),
        ).fetchone()
        assert closed["exit_reason"] == "TAKE_PROFIT"
