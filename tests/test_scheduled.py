from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from trading.models import (
    Bar,
    DecisionType,
    ExtraInvocationRequest,
    ScheduledTradingDecision,
    Side,
)
from trading.paper import PaperBroker
from trading.risk import RiskEngine
from trading.scheduled import ScheduledTradingScheduler, fixed_slots_for_day
from trading.session import DaySession, write_day_session
from trading.settings import load_scheduled_settings, load_settings
from trading.store import AuditStore

ROOT = Path(__file__).resolve().parents[1]


def _write_watchlist(root: Path, symbols: list[str], day: str = "2026-08-03") -> None:
    write_day_session(
        root,
        DaySession(
            trading_day=day,
            generated_at=f"{day}T06:15:00-07:00",
            status="ready",
            watchlist=symbols,
            rationale="test",
            news_summary="scheduled test guidance",
        ),
    )


def test_fixed_slots_cover_half_hour_window() -> None:
    settings = load_scheduled_settings(ROOT)
    slots = fixed_slots_for_day(date(2026, 8, 3), settings)
    assert len(slots) == 13
    assert (slots[0].hour, slots[0].minute, slots[0].second) == (6, 35, settings.settle_seconds)
    assert (slots[1].hour, slots[1].minute) == (7, 0)
    assert (slots[2].hour, slots[2].minute) == (7, 30)
    assert (slots[-1].hour, slots[-1].minute) == (12, 30)
    assert all(slot.tzinfo == ZoneInfo("America/Los_Angeles") for slot in slots)


def test_extra_invocations_can_chain(tmp_path: Path) -> None:
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    clock_now = [now]
    feed = tmp_path / "bars.jsonl"
    bars = [
        Bar(
            symbol="SPY",
            timestamp=now - timedelta(minutes=3 - index),
            received_at=now - timedelta(minutes=3 - index),
            open=100 + index * 0.1,
            high=100.5 + index * 0.1,
            low=99.5 + index * 0.1,
            close=100.2 + index * 0.1,
            volume=100 + index * 10,
            bid=100.1 + index * 0.1,
            ask=100.3 + index * 0.1,
        )
        for index in range(4)
    ]
    feed.write_text(
        "".join(f"{bar.model_dump_json()}\n" for bar in bars),
        encoding="utf-8",
    )
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})

    def decide(event, context) -> ScheduledTradingDecision:
        delay = 5 if context["invocation"]["depth"] == 0 else 7
        return ScheduledTradingDecision(
            decision=DecisionType.WAIT,
            confidence=0.8,
            strategy_id=event.strategy_id,
            symbol=event.snapshot.symbol,
            side=None,
            quantity=None,
            max_limit_price=None,
            valid_for_seconds=30,
            reason_codes=["WAIT_FOR_CONFIRMATION"],
            thesis="Request one deterministic follow-up.",
            next_extra_run=ExtraInvocationRequest(
                enabled=True,
                delay_minutes=delay,
                reason="Recheck the next short-term bar sequence.",
            ),
        )

    with AuditStore(tmp_path / "trading.db") as store:
        invocation_id = "fixed-test"
        _write_watchlist(tmp_path, ["SPY", "QQQ"])
        store.enqueue_scheduled_invocation(
            invocation_id=invocation_id,
            idempotency_key="fixed-test",
            strategy_id=schedule.strategy_id,
            symbol=schedule.symbol,
            kind="FIXED",
            chain_id=invocation_id,
            parent_id=None,
            depth=0,
            due_at=now.isoformat(),
        )
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=decide,
            feed=feed,
            clock=lambda: clock_now[0],
        )

        assert scheduler.run_due(now) == 1
        assert store.next_pending_scheduled_due() == (now + timedelta(minutes=5)).isoformat()
        assert store.count("SCHEDULED_EXTRA_ENQUEUED") == 1

        clock_now[0] = now + timedelta(minutes=5)
        advanced = [
            Bar(
                symbol="SPY",
                timestamp=clock_now[0] - timedelta(minutes=1 - index),
                received_at=clock_now[0] - timedelta(seconds=5),
                open=100.5 + index * 0.1,
                high=101.0 + index * 0.1,
                low=100.0 + index * 0.1,
                close=100.7 + index * 0.1,
                volume=120 + index * 10,
                bid=100.6 + index * 0.1,
                ask=100.8 + index * 0.1,
            )
            for index in range(2)
        ]
        feed.write_text(
            "".join(f"{bar.model_dump_json()}\n" for bar in [*bars, *advanced]),
            encoding="utf-8",
        )
        assert scheduler.run_due(clock_now[0]) == 1
        assert store.next_pending_scheduled_due() == (now + timedelta(minutes=12)).isoformat()
        assert store.count("SCHEDULED_EXTRA_ENQUEUED") == 2
        assert store.count("AI_DECISION") == 2


def test_entry_persists_ai_exit_review_and_queues_agent(tmp_path: Path) -> None:
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    feed = tmp_path / "bars.jsonl"
    bars = [
        Bar(
            symbol="SPY",
            timestamp=now - timedelta(minutes=3 - index),
            received_at=now - timedelta(minutes=3 - index),
            open=100 + index * 0.1,
            high=100.5 + index * 0.1,
            low=99.5 + index * 0.1,
            close=100.2 + index * 0.1,
            volume=100 + index * 10,
            bid=100.1 + index * 0.1,
            ask=100.3 + index * 0.1,
        )
        for index in range(4)
    ]
    feed.write_text(
        "".join(f"{bar.model_dump_json()}\n" for bar in bars),
        encoding="utf-8",
    )
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})

    def decide(event, _context) -> ScheduledTradingDecision:
        return ScheduledTradingDecision(
            decision=DecisionType.ENTER,
            confidence=0.8,
            strategy_id=event.strategy_id,
            symbol=event.snapshot.symbol,
            side=Side.BUY,
            quantity=1,
            max_limit_price=event.snapshot.ask,
            valid_for_seconds=30,
            reason_codes=["ENTER_WITH_REVIEW"],
            thesis="Open and review after the next momentum interval.",
            expected_hold_minutes=20,
            stop_price=round(float(event.snapshot.ask or event.snapshot.last) * 0.98, 4),
            take_profit_price=round(float(event.snapshot.ask or event.snapshot.last) * 1.03, 4),
            next_extra_run=ExtraInvocationRequest(
                enabled=True,
                delay_minutes=11,
                reason="Exit if momentum fades; otherwise schedule another review.",
            ),
        )

    with AuditStore(tmp_path / "trading.db") as store:
        _write_watchlist(tmp_path, ["SPY", "QQQ"])
        store.enqueue_scheduled_invocation(
            invocation_id="fixed-entry",
            idempotency_key="fixed-entry",
            strategy_id=schedule.strategy_id,
            symbol=schedule.symbol,
            kind="FIXED",
            chain_id="fixed-entry",
            parent_id=None,
            depth=0,
            due_at=now.isoformat(),
        )
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=decide,
            feed=feed,
            clock=lambda: now,
        )

        assert scheduler.run_due(now) == 1
        positions = store.open_paper_positions()
        assert len(positions) == 1
        assert "expected_hold_minutes=20" in positions[0]["exit_plan"]
        assert positions[0]["exit_plan"].endswith(
            "Exit if momentum fades; otherwise schedule another review."
        )
        assert positions[0]["expected_hold_minutes"] == 20
        assert datetime.fromisoformat(positions[0]["next_review_at"]) == now + timedelta(minutes=11)
        assert store.next_pending_scheduled_due() == (now + timedelta(minutes=11)).isoformat()


def test_extra_skips_unchanged_snapshot_and_fixed_cancels_pending(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    clock_now = [now]
    feed = tmp_path / "bars.jsonl"
    bars = [
        Bar(
            symbol="SPY",
            timestamp=now - timedelta(minutes=3 - index),
            received_at=now - timedelta(seconds=5),
            open=100 + index * 0.1,
            high=100.5 + index * 0.1,
            low=99.5 + index * 0.1,
            close=100.2 + index * 0.1,
            volume=100 + index * 10,
            bid=100.1 + index * 0.1,
            ask=100.3 + index * 0.1,
        )
        for index in range(4)
    ]
    feed.write_text("".join(f"{bar.model_dump_json()}\n" for bar in bars), encoding="utf-8")
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})

    def decide(event, _context) -> ScheduledTradingDecision:
        return ScheduledTradingDecision(
            decision=DecisionType.WAIT,
            confidence=0.8,
            strategy_id=event.strategy_id,
            symbol=event.snapshot.symbol,
            side=None,
            quantity=None,
            max_limit_price=None,
            valid_for_seconds=30,
            reason_codes=["WAIT"],
            thesis="Hold for a short confirmation.",
            next_extra_run=ExtraInvocationRequest(
                enabled=True,
                delay_minutes=5,
                reason="Recheck if the next bar advances.",
            ),
        )

    with AuditStore(tmp_path / "trading.db") as store:
        _write_watchlist(tmp_path, ["SPY", "QQQ"])
        store.enqueue_scheduled_invocation(
            invocation_id="fixed-1",
            idempotency_key="fixed-1",
            strategy_id=schedule.strategy_id,
            symbol=schedule.symbol,
            kind="FIXED",
            chain_id="fixed-1",
            parent_id=None,
            depth=0,
            due_at=now.isoformat(),
        )
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=decide,
            feed=feed,
            clock=lambda: clock_now[0],
        )
        assert scheduler.run_due(now) == 1
        assert store.count("SCHEDULED_EXTRA_ENQUEUED") == 1

        # Keep received_at fresh, but do not advance market_timestamp.
        refreshed = [
            bar.model_copy(
                update={"received_at": now + timedelta(minutes=5) - timedelta(seconds=5)}
            )
            for bar in bars
        ]
        feed.write_text(
            "".join(f"{bar.model_dump_json()}\n" for bar in refreshed),
            encoding="utf-8",
        )
        clock_now[0] = now + timedelta(minutes=5)
        assert scheduler.run_due(clock_now[0]) == 1
        assert store.count("SCHEDULED_AI_SKIPPED") == 1
        skipped = store.connection.execute(
            "SELECT error FROM scheduled_invocations WHERE kind='EXTRA'"
        ).fetchone()
        assert skipped["error"] == "UNCHANGED_MARKET_SNAPSHOT"

        store.enqueue_scheduled_invocation(
            invocation_id="extra-pending",
            idempotency_key="extra-pending",
            strategy_id=schedule.strategy_id,
            symbol=schedule.symbol,
            kind="EXTRA",
            chain_id="other",
            parent_id="fixed-1",
            depth=1,
            due_at=(clock_now[0] + timedelta(minutes=20)).isoformat(),
        )
        store.enqueue_scheduled_invocation(
            invocation_id="fixed-2",
            idempotency_key="fixed-2",
            strategy_id=schedule.strategy_id,
            symbol=schedule.symbol,
            kind="FIXED",
            chain_id="fixed-2",
            parent_id=None,
            depth=0,
            due_at=(clock_now[0] + timedelta(minutes=1)).isoformat(),
        )
        later = bars[-1].model_copy(
            update={
                "timestamp": clock_now[0] + timedelta(minutes=1),
                "received_at": clock_now[0] + timedelta(minutes=1),
                "close": 100.8,
                "high": 100.9,
                "open": 100.6,
                "low": 100.5,
                "bid": 100.7,
                "ask": 100.85,
            }
        )
        feed.write_text(
            "".join(f"{bar.model_dump_json()}\n" for bar in [*bars, later]),
            encoding="utf-8",
        )
        clock_now[0] = clock_now[0] + timedelta(minutes=1)
        assert scheduler.run_due(clock_now[0]) == 1
        cancelled = store.connection.execute(
            "SELECT error FROM scheduled_invocations WHERE invocation_id='extra-pending'"
        ).fetchone()
        assert cancelled["error"] == "SUPERSEDED_BY_FIXED"
        assert store.count("SCHEDULED_EXTRA_CANCELLED") == 1


def test_prepare_fixed_enqueues_every_watchlist_symbol(tmp_path: Path) -> None:
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})
    _write_watchlist(tmp_path, ["SPY", "QQQ", "IWM"], day="2026-08-03")
    # 10:00 PT on a weekday — after the 06:35 first decision.
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=lambda event, _ctx: ScheduledTradingDecision(
                decision=DecisionType.WAIT,
                confidence=0.5,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=None,
                quantity=None,
                max_limit_price=None,
                valid_for_seconds=30,
                reason_codes=["WAIT"],
                thesis="noop",
                next_extra_run=ExtraInvocationRequest(
                    enabled=False, delay_minutes=None, reason="none"
                ),
            ),
            feed=tmp_path / "bars.jsonl",
            clock=lambda: now,
        )
        (tmp_path / "bars.jsonl").write_text("", encoding="utf-8")
        inserted = scheduler.prepare_fixed_invocations(now)
        # Past slots within catch-up grace may be PENDING or SKIPPED; count rows by symbol.
        rows = store.connection.execute(
            """
            SELECT symbol, COUNT(*) AS n
            FROM scheduled_invocations
            WHERE kind='FIXED'
            GROUP BY symbol
            ORDER BY symbol
            """
        ).fetchall()
        by_symbol = {row["symbol"]: row["n"] for row in rows}
        assert set(by_symbol) == {"IWM", "QQQ", "SPY"}
        assert by_symbol["SPY"] == by_symbol["QQQ"] == by_symbol["IWM"]
        assert inserted == sum(by_symbol.values())
        assert by_symbol["SPY"] == 13


def test_prepare_fixed_skips_option_only_focus(tmp_path: Path) -> None:
    from trading.session import WatchlistEntry

    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})
    write_day_session(
        tmp_path,
        DaySession(
            trading_day="2026-08-03",
            generated_at="2026-08-03T06:15:00-07:00",
            status="ready",
            watchlist=[
                WatchlistEntry(symbol="SPY", focus="both"),
                WatchlistEntry(symbol="NVDA", focus="option"),
            ],
            rationale="option-only skip",
        ),
    )
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=lambda event, _ctx: ScheduledTradingDecision(
                decision=DecisionType.WAIT,
                confidence=0.5,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=None,
                quantity=None,
                max_limit_price=None,
                valid_for_seconds=30,
                reason_codes=["WAIT"],
                thesis="noop",
                next_extra_run=ExtraInvocationRequest(
                    enabled=False, delay_minutes=None, reason="none"
                ),
            ),
            feed=tmp_path / "bars.jsonl",
            clock=lambda: now,
        )
        (tmp_path / "bars.jsonl").write_text("", encoding="utf-8")
        scheduler.prepare_fixed_invocations(now)
        rows = store.connection.execute(
            "SELECT DISTINCT symbol FROM scheduled_invocations WHERE kind='FIXED'"
        ).fetchall()
        assert {row["symbol"] for row in rows} == {"SPY"}


def test_prepare_fixed_skips_when_no_day_session(tmp_path: Path) -> None:
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=lambda event, _ctx: ScheduledTradingDecision(
                decision=DecisionType.WAIT,
                confidence=0.5,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=None,
                quantity=None,
                max_limit_price=None,
                valid_for_seconds=30,
                reason_codes=["WAIT"],
                thesis="noop",
                next_extra_run=ExtraInvocationRequest(
                    enabled=False, delay_minutes=None, reason="none"
                ),
            ),
            feed=tmp_path / "bars.jsonl",
            clock=lambda: now,
        )
        (tmp_path / "bars.jsonl").write_text("", encoding="utf-8")
        assert scheduler.prepare_fixed_invocations(now) == 0
        assert store.pending_scheduled_count() == 0


def test_scheduled_context_includes_pre_market_guidance(tmp_path: Path) -> None:
    system, risk_settings = load_settings(ROOT)
    schedule = load_scheduled_settings(ROOT).model_copy(update={"settle_seconds": 0})
    _write_watchlist(tmp_path, ["SPY", "QQQ"])
    now = datetime(2026, 8, 3, 17, 0, tzinfo=UTC)
    with AuditStore(tmp_path / "trading.db") as store:
        scheduler = ScheduledTradingScheduler(
            root=tmp_path,
            settings=schedule,
            store=store,
            risk=RiskEngine(tmp_path, system, risk_settings, use_market_clock=True),
            paper=PaperBroker(store, risk_settings),
            decide=lambda event, _ctx: ScheduledTradingDecision(
                decision=DecisionType.WAIT,
                confidence=0.5,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=None,
                quantity=None,
                max_limit_price=None,
                valid_for_seconds=30,
                reason_codes=["WAIT"],
                thesis="noop",
                next_extra_run=ExtraInvocationRequest(
                    enabled=False, delay_minutes=None, reason="none"
                ),
            ),
            feed=tmp_path / "bars.jsonl",
            clock=lambda: now,
        )
        context = scheduler._context(
            {
                "invocation_id": "x",
                "kind": "FIXED",
                "depth": 0,
                "due_at": now.isoformat(),
            },
            now,
            [],
        )
        assert context["pre_market_guidance"] is not None
        watch = context["pre_market_guidance"]["watchlist"]
        assert [item["symbol"] for item in watch] == ["SPY", "QQQ"]
        assert all(item["focus"] in {"equity", "option", "both"} for item in watch)
        assert "news_summary" in context["pre_market_guidance"]
        assert "equity_symbols" in context["pre_market_guidance"]
