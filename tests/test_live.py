"""Tests for the real-money gates.

These cover the rules that decide how long a small account survives, so they assert
on reason codes rather than only on approve/reject.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from trading.broker import BrokerError, OrderResult
from trading.hold_policy import min_agent_hold_minutes
from trading.live import LivePosition, LiveTrader, _sell_etf_lots_for_hold, run_live_session
from trading.live_risk import LiveAccountFacts, LiveIntent, LiveRiskEngine
from trading.models import (
    Bar,
    DecisionType,
    ExtraInvocationRequest,
    HoldExtensionDecision,
    MarketSnapshot,
    ScheduledTradingDecision,
    Side,
)
from trading.session import DaySession, write_day_session
from trading.settings import LiveSettings, load_live_settings
from trading.store import AuditStore
from trading.trigger import VwapReclaimTrigger

PACIFIC = ZoneInfo("America/Los_Angeles")
ROOT = Path(__file__).resolve().parents[1]


def load_scalp_settings() -> LiveSettings:
    """Gate tests keep the old scalp limits. Production config is the hold strategy."""
    return load_live_settings(ROOT).model_copy(
        update={
            "enabled": True,
            "strategy": "scalp",
            "symbol": "SPY",
            "etf_symbols": [],
            "allow_any_symbol": True,
            "options_enabled": True,
            "max_equity_notional_usd": 40.0,
            "max_entries_per_day": 3,
            "max_open_positions": 5,
            "extra_option_entries_per_day": 1,
        }
    )


def load_hold_settings(**overrides: object) -> LiveSettings:
    """Hold-path tests turn live trading on even when the public example leaves it off."""
    update: dict[str, object] = {"enabled": True}
    update.update(overrides)
    return load_live_settings(ROOT).model_copy(update=update)


def pacific(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=PACIFIC).astimezone(UTC)


def ensure_live_session(root: Path, symbols: list[str] | None = None) -> None:
    write_day_session(
        root,
        DaySession(
            trading_day="2026-08-05",
            generated_at="2026-08-05T06:15:00-07:00",
            status="ready",
            watchlist=symbols or ["SPY", "NVDA", "QQQ"],
            rationale="live test fixture",
            news_summary="测试",
        ),
    )


# Wednesday mid-session and after the option flat time.
MIDSESSION = pacific(2026, 8, 5, 7, 30)
LATE = pacific(2026, 8, 5, 12, 30)
WEEKEND = pacific(2026, 8, 8, 7, 30)


@pytest.fixture
def engine(tmp_path: Path) -> LiveRiskEngine:
    settings = load_scalp_settings()
    ensure_live_session(tmp_path)
    return LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")


@pytest.fixture
def options_engine(tmp_path: Path) -> LiveRiskEngine:
    """Engine with options force-enabled, so the screens can be tested independently
    of whether options are currently switched on in config."""
    settings = load_scalp_settings()
    ensure_live_session(tmp_path)
    return LiveRiskEngine(
        tmp_path,
        settings.model_copy(update={"options_enabled": True}),
        tmp_path / "KILL_SWITCH",
    )


def facts(**overrides: float) -> LiveAccountFacts:
    base = {
        "cash": 100.0,
        "buying_power": 100.0,
        "unsettled_funds": 0.0,
        "open_positions": 0,
        "entries_today": 0,
        "option_entries_today": 0,
    }
    base.update(overrides)
    return LiveAccountFacts(**base)  # type: ignore[arg-type]


def equity_intent(notional: float = 40.0, **overrides: object) -> LiveIntent:
    base: dict[str, object] = {
        "action": "ENTER",
        "instrument": "equity",
        "symbol": "SPY",
        "notional_usd": notional,
        "last_price": 770.0,
        "spread_pct": 0.02,
        "quote_age_seconds": 5.0,
    }
    base.update(overrides)
    return LiveIntent(**base)  # type: ignore[arg-type]


def option_intent(**overrides: object) -> LiveIntent:
    base: dict[str, object] = {
        "action": "ENTER",
        "instrument": "option",
        "symbol": "SPY",
        "premium_per_contract": 0.20,
        "contracts": 1,
        "delta": 0.15,
        "volume": 40_000,
        "spread_pct": 6.0,
        "quote_age_seconds": 5.0,
    }
    base.update(overrides)
    return LiveIntent(**base)  # type: ignore[arg-type]


@pytest.fixture
def cash_account_engine(tmp_path: Path) -> LiveRiskEngine:
    """The settled-cash rule, which applies if the account ever reverts to plain cash."""
    settings = load_scalp_settings()
    ensure_live_session(tmp_path)
    return LiveRiskEngine(
        tmp_path,
        settings.model_copy(update={"require_settled_cash": True}),
        tmp_path / "KILL_SWITCH",
    )


def test_limited_margin_config_spends_unsettled_proceeds(engine: LiveRiskEngine) -> None:
    assert engine.settings.require_settled_cash is False
    spendable = engine.spendable_cash(facts(cash=88.57, buying_power=88.57, unsettled_funds=72.86))
    assert spendable == pytest.approx(88.57 - engine.settings.min_cash_reserve_usd)
    verdict = engine.check(
        equity_intent(40.0),
        facts(cash=88.57, buying_power=88.57, unsettled_funds=72.86),
        now=MIDSESSION,
    )
    assert verdict.approved, verdict.reason_codes


def test_spendable_cash_excludes_unsettled_funds_on_a_cash_account(
    cash_account_engine: LiveRiskEngine,
) -> None:
    # Cash accounts settle sale proceeds a day later; spending them risks a violation.
    engine = cash_account_engine
    spendable = engine.spendable_cash(facts(cash=100.0, buying_power=100.0, unsettled_funds=60.0))
    assert spendable == pytest.approx(100.0 - 60.0 - engine.settings.min_cash_reserve_usd)


def test_live_entry_rejected_off_day_watchlist(tmp_path: Path) -> None:
    settings = load_scalp_settings()
    ensure_live_session(tmp_path, symbols=["QQQ", "IWM"])
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    verdict = engine.check(equity_intent(), facts(), now=MIDSESSION)
    assert not verdict.approved
    assert "NOT_IN_DAY_WATCHLIST" in verdict.reason_codes


def test_live_entry_rejected_on_focus_mismatch(tmp_path: Path) -> None:
    from trading.session import WatchlistEntry

    settings = load_scalp_settings()
    write_day_session(
        tmp_path,
        DaySession(
            trading_day="2026-08-05",
            generated_at="2026-08-05T06:15:00-07:00",
            status="ready",
            watchlist=[
                WatchlistEntry(symbol="SPY", focus="option"),
                WatchlistEntry(symbol="QQQ", focus="equity"),
            ],
            rationale="focus mismatch fixture",
        ),
    )
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    equity = engine.check(equity_intent(symbol="SPY"), facts(), now=MIDSESSION)
    assert not equity.approved
    assert "WATCHLIST_FOCUS_MISMATCH" in equity.reason_codes
    option = engine.check(option_intent(symbol="QQQ"), facts(), now=MIDSESSION)
    assert not option.approved
    assert "WATCHLIST_FOCUS_MISMATCH" in option.reason_codes


def test_equity_entry_approved_midsession(engine: LiveRiskEngine) -> None:
    verdict = engine.check(equity_intent(40.0), facts(), now=MIDSESSION)
    assert verdict.approved
    assert verdict.reason_codes == ["ALL_CHECKS_PASSED"]


def test_any_symbol_passes_when_universe_is_open(engine: LiveRiskEngine) -> None:
    verdict = engine.check(equity_intent(symbol="NVDA", last_price=120.0), facts(), now=MIDSESSION)
    assert verdict.approved, verdict.reason_codes


def test_penny_and_wide_spread_equities_are_rejected(engine: LiveRiskEngine) -> None:
    assert (
        "EQUITY_PRICE_TOO_LOW"
        in engine.check(equity_intent(last_price=1.5), facts(), now=MIDSESSION).reason_codes
    )
    assert (
        "EQUITY_SPREAD_TOO_WIDE"
        in engine.check(equity_intent(spread_pct=5.0), facts(), now=MIDSESSION).reason_codes
    )


def test_equity_entry_rejected_above_notional_cap(engine: LiveRiskEngine) -> None:
    verdict = engine.check(equity_intent(90.0), facts(), now=MIDSESSION)
    assert not verdict.approved
    assert "EQUITY_NOTIONAL_ABOVE_CAP" in verdict.reason_codes


def test_equity_entry_rejected_when_cash_is_unsettled(
    cash_account_engine: LiveRiskEngine,
) -> None:
    engine = cash_account_engine
    verdict = engine.check(
        equity_intent(40.0),
        facts(unsettled_funds=80.0),
        now=MIDSESSION,
    )
    assert not verdict.approved
    assert "INSUFFICIENT_SETTLED_CASH" in verdict.reason_codes


def test_kill_switch_blocks_entries_but_never_exits(engine: LiveRiskEngine) -> None:
    engine.kill_switch_file.parent.mkdir(parents=True, exist_ok=True)
    engine.kill_switch_file.write_text("halt", encoding="utf-8")

    entry = engine.check(equity_intent(), facts(), now=MIDSESSION)
    assert not entry.approved
    assert "KILL_SWITCH_ACTIVE" in entry.reason_codes

    # Being unable to close a live position is the worst failure mode, so exits pass
    # the kill switch, the entry window, and the daily budgets.
    exit_intent = LiveIntent(action="EXIT", instrument="equity", symbol="SPY", notional_usd=40.0)
    assert engine.check(exit_intent, facts(open_positions=1), now=LATE).approved


def test_entries_rejected_outside_window_and_on_weekends(engine: LiveRiskEngine) -> None:
    assert "OUTSIDE_ENTRY_WINDOW" in engine.check(equity_intent(), facts(), now=LATE).reason_codes
    assert (
        "OUTSIDE_ENTRY_WINDOW" in engine.check(equity_intent(), facts(), now=WEEKEND).reason_codes
    )


def test_daily_entry_budget_blocks_entries(engine: LiveRiskEngine) -> None:
    codes = engine.check(
        equity_intent(),
        facts(open_positions=1, entries_today=engine.settings.max_entries_per_day),
        now=MIDSESSION,
    ).reason_codes
    assert "MAX_ENTRIES_PER_DAY" in codes
    # Concurrent open positions no longer block additional ENTERs.
    assert "MAX_OPEN_POSITIONS" not in codes
    assert engine.check(equity_intent(), facts(open_positions=1), now=MIDSESSION).approved


def test_options_consume_dedicated_slots_before_general_pool(engine: LiveRiskEngine) -> None:
    """Options use extra_option_entries first; only then occupy general max_entries slots."""
    settings = engine.settings
    assert settings.extra_option_entries_per_day >= 1

    # 3 equities fill the general pool; dedicated option slot is still free.
    three_equity = facts(
        entries_today=settings.max_entries_per_day,
        option_entries_today=0,
    )
    assert (
        "MAX_ENTRIES_PER_DAY"
        in engine.check(equity_intent(), three_equity, now=MIDSESSION).reason_codes
    )
    assert engine.check(option_intent(), three_equity, now=MIDSESSION).approved

    # Dedicated option slot used (1 option + 3 equity). Next option needs general room → blocked.
    dedicated_used = facts(
        entries_today=settings.max_entries_per_day + settings.extra_option_entries_per_day,
        option_entries_today=settings.extra_option_entries_per_day,
    )
    assert (
        "MAX_ENTRIES_PER_DAY"
        in engine.check(option_intent(), dedicated_used, now=MIDSESSION).reason_codes
    )
    assert (
        "MAX_ENTRIES_PER_DAY"
        in engine.check(equity_intent(), dedicated_used, now=MIDSESSION).reason_codes
    )

    # Options-first day: first option takes dedicated; equities still have full general pool.
    one_option = facts(entries_today=1, option_entries_today=1)
    assert engine.check(equity_intent(), one_option, now=MIDSESSION).approved
    # Second option spills into general while general still has room.
    assert engine.check(option_intent(), one_option, now=MIDSESSION).approved


def test_options_are_gated_off_until_the_equity_path_is_proven(
    tmp_path: Path,
) -> None:
    settings = load_scalp_settings()
    ensure_live_session(tmp_path)
    engine = LiveRiskEngine(
        tmp_path,
        settings.model_copy(update={"options_enabled": False}),
        tmp_path / "KILL_SWITCH",
    )
    verdict = engine.check(option_intent(), facts(), now=MIDSESSION)
    assert not verdict.approved
    assert "OPTIONS_DISABLED" in verdict.reason_codes


def test_live_config_is_a_hold() -> None:
    settings = load_live_settings(ROOT)
    assert settings.strategy == "hold"
    assert settings.symbol == ""
    assert "QQQ" in settings.etf_symbols
    assert "SPY" in settings.etf_symbols
    assert settings.options_enabled is False
    assert settings.hold_extend_enabled is True


def test_option_entry_approved_within_all_screens(options_engine: LiveRiskEngine) -> None:
    verdict = options_engine.check(option_intent(), facts(), now=MIDSESSION)
    assert verdict.approved, verdict.reason_codes


def test_option_premium_cap_is_per_contract_times_multiplier(
    options_engine: LiveRiskEngine,
) -> None:
    # $0.45 premium is $45 of real money, above the $40 cap.
    verdict = options_engine.check(
        option_intent(premium_per_contract=0.45), facts(), now=MIDSESSION
    )
    assert not verdict.approved
    assert "OPTION_PREMIUM_ABOVE_CAP" in verdict.reason_codes


def test_option_screens_reject_bad_contracts(options_engine: LiveRiskEngine) -> None:
    assert (
        "DELTA_OUTSIDE_BAND"
        in options_engine.check(option_intent(delta=0.75), facts(), now=MIDSESSION).reason_codes
    )
    assert (
        "OPTION_TOO_ILLIQUID"
        in options_engine.check(option_intent(volume=12), facts(), now=MIDSESSION).reason_codes
    )
    assert (
        "OPTION_SPREAD_TOO_WIDE"
        in options_engine.check(
            option_intent(spread_pct=40.0), facts(), now=MIDSESSION
        ).reason_codes
    )
    assert (
        "OPTION_CONTRACTS_MUST_BE_ONE"
        in options_engine.check(option_intent(contracts=3), facts(), now=MIDSESSION).reason_codes
    )


def test_option_daily_entry_cap_is_separate_from_equity(options_engine: LiveRiskEngine) -> None:
    verdict = options_engine.check(
        option_intent(),
        facts(option_entries_today=options_engine.settings.max_option_entries_per_day),
        now=MIDSESSION,
    )
    assert "MAX_OPTION_ENTRIES_PER_DAY" in verdict.reason_codes


def test_options_flatten_at_broker_deadline_equities_do_not(engine: LiveRiskEngine) -> None:
    # Robinhood force-closes 0DTE at 12:45 PT; equities have no EOD flatten.
    before = pacific(2026, 8, 5, 12, 44)
    at_deadline = pacific(2026, 8, 5, 12, 45)
    after_close = pacific(2026, 8, 5, 12, 55)
    assert not engine.must_flatten("option", before)
    assert engine.must_flatten("option", at_deadline)
    assert engine.must_flatten("option", after_close)
    assert not engine.must_flatten("equity", before)
    assert not engine.must_flatten("equity", at_deadline)
    assert not engine.must_flatten("equity", after_close)


def test_live_stats_separate_entry_counts_and_pnl(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    store.open_live_position(
        {
            "position_id": "p1",
            "instrument": "equity",
            "symbol": "SPY",
            "quantity": 0.05,
            "entry_price": 770.0,
            "entry_cost_usd": 38.5,
            "stop_price": 762.3,
            "take_profit_price": 781.55,
            "opened_at": "2026-08-05T14:00:00+00:00",
        }
    )
    store.close_live_position(
        "p1",
        exit_price=775.0,
        exit_proceeds_usd=38.75,
        closed_at="2026-08-05T18:00:00+00:00",
        exit_reason="TAKE_PROFIT",
        exit_order_id="o1",
        realized_pnl=0.25,
    )
    store.open_live_position(
        {
            "position_id": "p2",
            "instrument": "option",
            "symbol": "SPY",
            "option_id": "opt-1",
            "quantity": 1,
            "entry_price": 0.20,
            "entry_cost_usd": 20.0,
            "stop_price": 0.13,
            "take_profit_price": 0.32,
            "opened_at": "2026-08-05T15:00:00+00:00",
        }
    )

    stats = store.live_stats("2026-08-05")
    assert stats["entries_today"] == 2
    assert stats["option_entries_today"] == 1
    assert stats["equity_entries_today"] == 1
    assert stats["open_positions"] == 1
    assert stats["realized_pnl_today"] == pytest.approx(0.25)
    store.close()


def test_only_one_live_position_per_symbol_and_instrument(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    row = {
        "position_id": "p1",
        "instrument": "equity",
        "symbol": "SPY",
        "quantity": 0.05,
        "entry_price": 770.0,
        "entry_cost_usd": 38.5,
        "stop_price": 762.3,
        "take_profit_price": 781.55,
        "opened_at": "2026-08-05T14:00:00+00:00",
    }
    store.open_live_position(row)
    with pytest.raises(Exception):
        store.open_live_position({**row, "position_id": "p2"})
    store.close()


class FakeBroker:
    """Stands in for the Codex-mediated broker so the loop can be exercised offline."""

    def __init__(self, *, cash: float = 100.0) -> None:
        self.account_number = load_scalp_settings().account_number
        self.cash = cash
        self.equity_quantity = 0.0
        self.calls: list[tuple[str, object]] = []
        self.state_reads = 0

    def account_state(self) -> dict:
        self.state_reads += 1
        positions = (
            [{"symbol": "SPY", "quantity": self.equity_quantity, "average_buy_price": 742.0}]
            if self.equity_quantity > 0
            else []
        )
        return {
            "ok": True,
            "account_number": self.account_number,
            "agentic_allowed": True,
            "option_level": "option_level_2",
            "cash": self.cash,
            "buying_power": self.cash,
            "unsettled_funds": 0.0,
            "equity_positions": positions,
            "option_positions": [],
            "open_equity_order_count": 0,
            "open_option_order_count": 0,
            "error": None,
        }

    def buy_equity_notional(self, symbol: str, dollar_amount: float) -> OrderResult:
        self.calls.append(("buy", dollar_amount))
        price = 742.0
        quantity = round(dollar_amount / price, 6)
        self.equity_quantity = quantity
        self.cash -= dollar_amount
        return OrderResult(
            ok=True,
            order_id=f"buy-{len(self.calls)}",
            state="filled",
            filled_quantity=quantity,
            average_price=price,
            error=None,
        )

    def find_long_option(self, symbol: str, **kwargs: object) -> dict:
        return {
            "ok": False,
            "error": "NO_CANDIDATE",
            "failure_items": [
                {
                    "code": "PREMIUM_ABOVE_CAP",
                    "detail": "mock: ask=1.25 cash=125 budget=40",
                },
                {
                    "code": "DELTA_OUTSIDE_BAND",
                    "detail": "mock: nearest delta=0.05 below min",
                },
            ],
            "option_id": None,
            "symbol": symbol,
            "option_type": None,
            "expiration_date": None,
            "strike": None,
            "premium": None,
            "bid": None,
            "ask": None,
            "delta": None,
            "volume": None,
            "spread_pct": None,
            "description": None,
        }

    def buy_option_to_open(self, option_id: str, contracts: int, limit_price: float) -> OrderResult:
        raise BrokerError("options not mocked")

    def sell_option_to_close(self, option_id: str, contracts: int, **kwargs: object) -> OrderResult:
        self.calls.append(("sell_option", option_id, contracts, kwargs))
        if getattr(self, "sell_raises", False):
            raise BrokerError(getattr(self, "sell_error", "options not mocked"))
        raise BrokerError("options not mocked")

    def sell_equity_quantity(self, symbol: str, quantity: float) -> OrderResult:
        self.calls.append(("sell", quantity))
        if getattr(self, "sell_unfilled", False):
            return OrderResult(
                ok=False,
                order_id="sell-reject-1",
                state="rejected",
                filled_quantity=0.0,
                average_price=0.0,
                error="order rejected",
            )
        if getattr(self, "sell_raises", False):
            raise BrokerError("MCP unavailable")
        price = 730.0
        self.equity_quantity = 0.0
        self.cash += price * quantity
        return OrderResult(
            ok=True,
            order_id=f"sell-{len(self.calls)}",
            state="filled",
            filled_quantity=quantity,
            average_price=price,
            error=None,
        )


def make_bar(
    minute: int,
    *,
    open_: float,
    high: float,
    low: float,
    close: float,
    volume: int,
) -> Bar:
    timestamp = pacific(2026, 8, 5, 7, 25 + minute)
    return Bar(
        symbol="SPY",
        timestamp=timestamp,
        received_at=timestamp,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        bid=close - 0.01,
        ask=close + 0.01,
    )


# A VWAP reclaim on a higher low with a volume surge, which VwapReclaimTrigger requires.
RECLAIM_BARS = [
    (740.00, 741.00, 739.00, 740.00, 100_000),
    (740.00, 740.00, 738.00, 739.00, 100_000),
    (739.00, 740.00, 738.50, 739.20, 100_000),
    (739.60, 742.20, 739.50, 742.00, 300_000),
]
# Continues below the 1% stop on the 742.00 entry.
BREAKDOWN_BARS = [
    (742.00, 742.10, 730.00, 730.50, 150_000),
    (730.50, 731.00, 728.00, 729.00, 150_000),
]


def reclaim_feed(*, include_breakdown: bool) -> list[Bar]:
    rows = RECLAIM_BARS + (BREAKDOWN_BARS if include_breakdown else [])
    return [
        make_bar(i, open_=o, high=h, low=lo, close=c, volume=v)
        for i, (o, h, lo, c, v) in enumerate(rows, start=1)
    ]


def build_trader(
    tmp_path: Path,
    broker: FakeBroker,
    *,
    now: datetime = MIDSESSION,
) -> LiveTrader:
    root = Path(__file__).resolve().parents[1]
    settings = load_scalp_settings()
    ensure_live_session(tmp_path)
    store = AuditStore(tmp_path / "live.db")
    risk = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    return LiveTrader(
        root=root,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=risk,
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: now,
    )


def test_live_session_enters_once_then_stops_out(tmp_path: Path) -> None:
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker)
    bars = reclaim_feed(include_breakdown=True)

    run_live_session(
        trader,
        bars=bars,
        trigger=VwapReclaimTrigger(use_market_clock=True),
        now_fn=lambda: MIDSESSION,
    )

    sides = [side for side, _ in broker.calls]
    assert sides.count("buy") == 1, broker.calls
    assert sides.count("sell") == 1, broker.calls
    # Entry size respects the configured per-trade cap, not the whole account.
    assert broker.calls[0][1] <= trader.settings.max_equity_notional_usd
    closed = trader.store.open_live_positions()
    assert closed == []
    trader.store.close()


def test_live_session_places_no_orders_outside_the_entry_window(tmp_path: Path) -> None:
    premarket = pacific(2026, 8, 5, 1, 0)
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker, now=premarket)
    bars = reclaim_feed(include_breakdown=False)

    # 01:00 PT: pre-market, so entries must be refused even if the trigger fires.
    run_live_session(
        trader,
        bars=bars,
        trigger=VwapReclaimTrigger(use_market_clock=True),
        now_fn=lambda: premarket,
    )

    assert broker.calls == []
    trader.store.close()


def test_normalize_failure_items_accepts_dicts_and_strings() -> None:
    from trading.live import _normalize_failure_items

    assert _normalize_failure_items(
        [
            {"code": "PREMIUM_ABOVE_CAP", "detail": "cash=125"},
            "raw string miss",
            {"code": "", "detail": ""},
        ]
    ) == [
        {"code": "PREMIUM_ABOVE_CAP", "detail": "cash=125"},
        {"code": "OTHER", "detail": "raw string miss"},
        {"code": "OTHER", "detail": "OTHER"},
    ]


def test_live_option_candidate_failure_records_failure_items(tmp_path: Path) -> None:
    """Opaque NO_CANDIDATE is not enough — failure_items must be auditable."""
    ensure_live_session(tmp_path)
    settings = load_scalp_settings()
    store = AuditStore(tmp_path / "trading.db")
    broker = FakeBroker()
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    # Fresh snapshot so preflight does not skip.
    snap = MarketSnapshot(
        symbol="SPY",
        market_timestamp=MIDSESSION,
        observed_at=MIDSESSION,
        last=770.0,
        bid=769.9,
        ask=770.1,
        vwap=768.0,
        volume_ratio=1.5,
        higher_low_confirmed=True,
        crossed_above_vwap=True,
        above_vwap=True,
    )
    opened = trader.enter_option(
        broker_state={
            "cash": 100.0,
            "buying_power": 100.0,
            "unsettled_funds": 0.0,
            "equity_positions": [],
            "option_positions": [],
        },
        snapshot=snap,
        correlation_id="opt-fail-test",
    )
    assert opened is None
    row = store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_OPTION_CANDIDATE_FAILED'"
    ).fetchone()
    assert row is not None
    payload = json.loads(row["payload_json"])
    assert payload["error"] == "NO_CANDIDATE"
    codes = [item["code"] for item in payload["failure_items"]]
    assert "PREMIUM_ABOVE_CAP" in codes
    assert "DELTA_OUTSIDE_BAND" in codes
    assert "screens" in payload
    store.close()

    # Bars stop arriving but the clock moves on; a fill priced off a 20-minute-old
    # quote is exactly the mistake this gate exists to prevent.
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker, now=pacific(2026, 8, 5, 7, 50))
    run_live_session(
        trader,
        bars=reclaim_feed(include_breakdown=False),
        trigger=VwapReclaimTrigger(use_market_clock=True),
        now_fn=lambda: pacific(2026, 8, 5, 7, 50),
    )
    assert broker.calls == []
    reasons = [
        row["payload_json"]
        for row in trader.store.connection.execute(
            "SELECT payload_json FROM audit_log WHERE event_type='LIVE_RISK'"
        ).fetchall()
    ]
    assert any("STALE_QUOTE" in row for row in reasons)
    trader.store.close()


def test_live_exit_unfilled_records_disposition_chain(tmp_path: Path) -> None:
    ensure_live_session(tmp_path)
    settings = load_scalp_settings()
    store = AuditStore(tmp_path / "trading.db")
    store.open_live_position(
        {
            "position_id": "exit-pos-1",
            "instrument": "equity",
            "symbol": "SPY",
            "quantity": 0.05,
            "entry_price": 740.0,
            "entry_cost_usd": 37.0,
            "stop_price": 730.0,
            "take_profit_price": 750.0,
            "opened_at": MIDSESSION.isoformat(),
            "entry_order_id": "entry-1",
            "exit_plan": "flat at close",
        }
    )
    broker = FakeBroker()
    broker.sell_unfilled = True
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    position = LivePosition.from_row(store.open_live_positions()[0])
    closed = trader.exit_equity(position, reason="FLAT_TIME", correlation_id="exit-unfilled")
    assert closed is False
    row = store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_EXIT_UNFILLED'"
    ).fetchone()
    assert row is not None
    payload = json.loads(row["payload_json"])
    assert payload["symbol"] == "SPY"
    assert payload["instrument"] == "equity"
    assert payload["order_id"] == "sell-reject-1"
    assert payload["attempt_count"] == 1
    assert payload["still_open"] is True
    assert payload["disposition"] == "ORDER_UNFILLED_STILL_OPEN"
    assert payload["request"]["type"] == "market"
    assert store.open_live_positions()  # still open locally
    store.close()


def test_live_exit_broker_error_also_emits_unfilled(tmp_path: Path) -> None:
    ensure_live_session(tmp_path)
    settings = load_scalp_settings()
    store = AuditStore(tmp_path / "trading.db")
    store.open_live_position(
        {
            "position_id": "exit-pos-2",
            "instrument": "equity",
            "symbol": "QQQ",
            "quantity": 0.05,
            "entry_price": 500.0,
            "entry_cost_usd": 25.0,
            "stop_price": 490.0,
            "take_profit_price": 510.0,
            "opened_at": MIDSESSION.isoformat(),
            "entry_order_id": "entry-2",
            "exit_plan": "flat at close",
        }
    )
    broker = FakeBroker()
    broker.sell_raises = True
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    position = LivePosition.from_row(store.open_live_positions()[0])
    assert trader.exit_equity(position, reason="STOP_LOSS", correlation_id="exit-err") is False
    payload = json.loads(
        store.connection.execute(
            "SELECT payload_json FROM audit_log WHERE event_type='LIVE_EXIT_UNFILLED'"
        ).fetchone()["payload_json"]
    )
    assert payload["disposition"] == "ORDER_NOT_PLACED"
    assert "MCP unavailable" in payload["error"]
    store.close()


def _ghost_option_trader(tmp_path: Path, *, opened_at: datetime = MIDSESSION):
    ensure_live_session(tmp_path)
    settings = load_scalp_settings()
    store = AuditStore(tmp_path / "trading.db")
    store.open_live_position(
        {
            "position_id": "ghost-option",
            "instrument": "option",
            "symbol": "NVDA",
            "option_id": "opt-ghost",
            "quantity": 1.0,
            "entry_price": 0.30,
            "entry_cost_usd": 30.0,
            "stop_price": 0.195,
            "take_profit_price": 0.48,
            "opened_at": opened_at.isoformat(),
            "protective_order_id": "stop-1",
        }
    )
    broker = FakeBroker()
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: LATE,
    )
    return store, broker, trader


def test_reconcile_closes_local_only_after_repeated_broker_absence(tmp_path: Path) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)

    trader.reconcile(broker.account_state(), "reconcile-1")
    # One read is evidence, not truth: the position must still be open and managed.
    assert [r["position_id"] for r in store.open_live_positions()] == ["ghost-option"]
    first = json.loads(
        store.connection.execute(
            "SELECT payload_json FROM audit_log WHERE event_type='LIVE_RECONCILE'"
        ).fetchone()["payload_json"]
    )
    assert first["absence_pending"] == {"ghost-option": 1}
    assert first["absence_confirmed"] == []

    trader.reconcile(broker.account_state(), "reconcile-2")
    snapshot = MarketSnapshot(
        symbol="NVDA",
        market_timestamp=LATE,
        observed_at=LATE,
        last=180.0,
        bid=179.99,
        ask=180.01,
        vwap=179.0,
        volume_ratio=1.25,
    )
    assert trader.manage_open_positions(snapshot, "manage-1") == []
    assert broker.calls == []
    assert store.open_live_positions() == []
    closed = store.connection.execute(
        "SELECT exit_reason, exit_price, realized_pnl, exit_order_id "
        "FROM live_positions WHERE position_id='ghost-option'"
    ).fetchone()
    assert closed["exit_reason"] == "BROKER_PROTECTIVE_STOP"
    assert closed["exit_price"] == 0.195
    assert closed["realized_pnl"] == -10.5
    assert closed["exit_order_id"] == "stop-1"
    event = store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_LOCAL_POSITION_BROKER_ABSENT'"
    ).fetchone()
    assert event is not None
    payload = json.loads(event["payload_json"])
    assert payload["disposition"] == "LOCAL_CLOSED_BROKER_ABSENT"
    store.close()


def test_reconcile_resets_absence_streak_when_broker_shows_the_position(
    tmp_path: Path,
) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    present = broker.account_state()
    present["option_positions"] = [
        {
            "option_id": "opt-ghost",
            "chain_symbol": "NVDA",
            "type": "call",
            "strike_price": 180.0,
            "expiration_date": "2026-08-05",
            "quantity": 1.0,
            "average_open_price": 0.30,
        }
    ]
    trader.reconcile(broker.account_state(), "r1")  # miss
    trader.reconcile(present, "r2")  # seen again: streak resets
    trader.reconcile(broker.account_state(), "r3")  # miss, but only the first in a row
    assert [r["position_id"] for r in store.open_live_positions()] == ["ghost-option"]
    store.close()


def test_reconcile_ignores_positions_younger_than_the_grace_window(tmp_path: Path) -> None:
    # Opened one minute before "now": the fill may simply not be visible yet.
    store, broker, trader = _ghost_option_trader(
        tmp_path, opened_at=datetime(2026, 8, 5, 12, 29, tzinfo=ZoneInfo("America/Los_Angeles"))
    )
    for index in range(4):
        trader.reconcile(broker.account_state(), f"r{index}")
    assert [r["position_id"] for r in store.open_live_positions()] == ["ghost-option"]
    store.close()


def test_implausible_broker_state_is_rejected(tmp_path: Path) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    broker.cash = 5000.0  # above max_plausible_cash_usd
    with pytest.raises(BrokerError, match="implausible"):
        trader.read_broker_state()

    broker.cash = 50.0
    wrong = broker.account_state()
    wrong["account_number"] = "111111111"
    with pytest.raises(BrokerError, match="account_number"):
        trader.validate_broker_state(wrong)
    store.close()


def _close_ghost(store: AuditStore) -> None:
    store.close_live_position(
        "ghost-option",
        exit_price=0.2,
        exit_proceeds_usd=20.0,
        closed_at=MIDSESSION.isoformat(),
        exit_reason="TEST",
        exit_order_id=None,
        realized_pnl=-10.0,
    )


def test_untracked_broker_equity_is_adopted_after_repeated_reads(tmp_path: Path) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    _close_ghost(store)
    broker.equity_quantity = 0.1
    marks = {"SPY": 750.0}  # cost 742.0, so the position is in profit

    trader.reconcile(broker.account_state(), "r1", marks)
    assert store.open_live_positions() == []  # first sighting only

    trader.reconcile(broker.account_state(), "r2", marks)
    adopted = store.open_live_positions()
    assert len(adopted) == 1
    row = adopted[0]
    assert (row["symbol"], row["instrument"], row["quantity"]) == ("SPY", "equity", 0.1)
    assert row["entry_price"] == 742.0
    # In profit: stop protects from cost, target is measured from the higher mark.
    assert row["stop_price"] == pytest.approx(742.0 * 0.99, abs=1e-3)
    assert row["take_profit_price"] == pytest.approx(750.0 * 1.015, abs=1e-3)
    assert row["exit_plan"].startswith("ADOPTED_FROM_BROKER")
    count = store.connection.execute(
        "SELECT COUNT(*) FROM audit_log WHERE event_type='LIVE_POSITION_ADOPTED'"
    ).fetchone()[0]
    assert count == 1
    store.close()


def test_adopting_an_underwater_holding_never_triggers_an_immediate_sale(
    tmp_path: Path,
) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    _close_ghost(store)
    broker.equity_quantity = 0.1  # cost 742.0
    marks = {"SPY": 680.0}  # 8% under water, far past a cost-based 1% stop
    for index in range(2):
        trader.reconcile(broker.account_state(), f"r{index}", marks)
    row = store.open_live_positions()[0]
    assert row["stop_price"] == pytest.approx(680.0 * 0.99, abs=1e-3)
    assert row["take_profit_price"] == pytest.approx(742.0 * 1.015, abs=1e-3)
    assert (
        trader.exit_reason_for(
            LivePosition.from_row(row),
            680.0,
            now=MIDSESSION,
        )
        is None
    )
    store.close()


def test_adoption_waits_until_a_price_mark_exists(tmp_path: Path) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    _close_ghost(store)
    broker.equity_quantity = 0.1
    for index in range(3):
        trader.reconcile(broker.account_state(), f"r{index}")  # no marks yet
    assert store.open_live_positions() == []
    trader.reconcile(broker.account_state(), "r-late", {"SPY": 745.0})
    assert len(store.open_live_positions()) == 1
    store.close()


def test_exit_option_closes_local_when_broker_says_not_enough_shares(
    tmp_path: Path,
) -> None:
    ensure_live_session(tmp_path)
    settings = load_scalp_settings()
    store = AuditStore(tmp_path / "trading.db")
    store.open_live_position(
        {
            "position_id": "ghost-exit",
            "instrument": "option",
            "symbol": "NVDA",
            "option_id": "opt-ghost-2",
            "quantity": 1.0,
            "entry_price": 0.30,
            "entry_cost_usd": 30.0,
            "stop_price": 0.195,
            "take_profit_price": 0.48,
            "opened_at": MIDSESSION.isoformat(),
            "protective_order_id": "stop-2",
        }
    )
    broker = FakeBroker()
    broker.sell_raises = True
    broker.sell_error = (
        "This order is invalid because you do not have enough shares to close your position."
    )
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: LATE,
    )
    position = LivePosition.from_row(store.open_live_positions()[0])
    assert trader.exit_option(position, reason="FLAT_TIME", correlation_id="exit-gone") is True
    assert store.open_live_positions() == []
    assert (
        store.connection.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event_type='LIVE_EXIT_UNFILLED'"
        ).fetchone()[0]
        == 0
    )
    store.close()


def test_live_session_survives_a_broker_outage_without_trading(tmp_path: Path) -> None:
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker)

    def explode() -> dict:
        raise BrokerError("MCP unavailable")

    broker.account_state = explode  # type: ignore[method-assign]
    bars = reclaim_feed(include_breakdown=False)

    run_live_session(
        trader,
        bars=bars,
        trigger=VwapReclaimTrigger(use_market_clock=True),
        now_fn=lambda: MIDSESSION,
    )

    assert broker.calls == []
    trader.store.close()


def test_broker_outage_is_one_episode_not_one_row_per_bar(tmp_path: Path) -> None:
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker)
    attempts = 0

    def explode() -> dict:
        nonlocal attempts
        attempts += 1
        raise BrokerError("MCP unavailable")

    broker.account_state = explode  # type: ignore[method-assign]
    run_live_session(
        trader,
        bars=reclaim_feed(include_breakdown=False),
        trigger=VwapReclaimTrigger(use_market_clock=True),
        now_fn=lambda: MIDSESSION,
    )

    rows = {
        row["event_type"]: row["n"]
        for row in trader.store.connection.execute(
            "SELECT event_type, COUNT(*) n FROM audit_log "
            "WHERE event_type LIKE 'LIVE_BROKER_%' GROUP BY event_type"
        )
    }
    assert rows == {"LIVE_BROKER_OUTAGE_STARTED": 1}
    assert attempts == 1  # backoff: later bars never touch the broker again
    trader.store.close()


def _spy_snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        symbol="SPY",
        market_timestamp=MIDSESSION,
        observed_at=MIDSESSION,
        last=742.0,
        bid=741.9,
        ask=742.1,
        vwap=741.0,
        volume_ratio=1.5,
    )


def _hold_spy_locally(trader: LiveTrader) -> None:
    trader.store.open_live_position(
        {
            "position_id": "held-spy",
            "instrument": "equity",
            "symbol": "SPY",
            "quantity": 0.05,
            "entry_price": 740.0,
            "entry_cost_usd": 37.0,
            "stop_price": 732.6,
            "take_profit_price": 751.1,
            "opened_at": MIDSESSION.isoformat(),
        }
    )


def test_entry_is_skipped_before_any_order_when_the_symbol_is_already_held(
    tmp_path: Path,
) -> None:
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker)
    _hold_spy_locally(trader)

    opened = trader.enter_equity(
        broker_state=broker.account_state(),
        snapshot=_spy_snapshot(),
        correlation_id="dup-entry",
    )

    assert opened is None
    assert broker.calls == []  # no real order was sent
    skipped = trader.store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_ENTRY_SKIPPED'"
    ).fetchone()
    assert json.loads(skipped["payload_json"])["reason"] == "ALREADY_HELD"
    trader.store.close()


def test_a_position_record_conflict_is_logged_and_does_not_crash(tmp_path: Path) -> None:
    broker = FakeBroker()
    trader = build_trader(tmp_path, broker)
    _hold_spy_locally(trader)
    duplicate = {
        "position_id": "dup",
        "instrument": "equity",
        "symbol": "SPY",
        "quantity": 0.01,
        "entry_price": 742.0,
        "entry_cost_usd": 7.4,
        "stop_price": 730.0,
        "take_profit_price": 750.0,
        "opened_at": MIDSESSION.isoformat(),
    }
    assert trader._persist_position("c", duplicate) is False
    row = trader.store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_POSITION_RECORD_CONFLICT'"
    ).fetchone()
    assert row is not None
    trader.store.close()


def test_adopted_positions_do_not_spend_the_daily_entry_budget(tmp_path: Path) -> None:
    store, broker, trader = _ghost_option_trader(tmp_path)
    _close_ghost(store)
    broker.equity_quantity = 0.1
    for index in range(2):
        trader.reconcile(broker.account_state(), f"r{index}", {"SPY": 745.0})
    assert len(store.open_live_positions()) == 1  # adopted
    day = trader.risk.local_day(LATE).isoformat()
    stats = store.live_stats(day)
    # The adopted row opens "now"; use the real opened_at day to be sure it is excluded.
    adopted_day = store.open_live_positions()[0]["opened_at"][:10]
    assert store.live_stats(adopted_day)["entries_today"] == 0
    assert stats["open_positions"] == 1
    store.close()


def test_hold_equity_uses_the_entry_stop_and_target(tmp_path: Path) -> None:
    trader = build_trader(tmp_path, FakeBroker())
    held = trader.settings.model_copy(update={"strategy": "hold"})
    trader.settings = held
    trader.risk.settings = held
    position = LivePosition(
        position_id="p",
        instrument="equity",
        symbol="QQQ",
        quantity=0.05,
        entry_price=700,
        entry_cost_usd=35,
        stop_price=693,
        take_profit_price=710.5,
    )
    assert trader.exit_reason_for(position, 680.0, now=MIDSESSION) == "STOP_LOSS"
    assert trader.exit_reason_for(position, 711.0, now=MIDSESSION) == "TAKE_PROFIT"
    assert trader.exit_reason_for(position, 705.0, now=MIDSESSION) is None
    trader.store.close()


def test_hold_sells_etf_lots_inside_the_window_and_keeps_the_stock(tmp_path: Path) -> None:
    settings = load_hold_settings(symbol="NVDA")
    ensure_live_session(tmp_path)
    store = AuditStore(tmp_path / "live.db")
    for position_id, symbol in (("spy-lot", "SPY"), ("qqq-lot", "QQQ"), ("nvda-lot", "NVDA")):
        store.open_live_position(
            {
                "position_id": position_id,
                "instrument": "equity",
                "symbol": symbol,
                "quantity": 0.05,
                "entry_price": 100.0,
                "entry_cost_usd": 5.0,
                "stop_price": 99.0,
                "take_profit_price": 101.0,
                "opened_at": MIDSESSION.isoformat(),
                "entry_order_id": position_id,
                "exit_plan": "hold",
            }
        )
    broker = FakeBroker(cash=5)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    before_window = pacific(2026, 10, 30, 6, 0)
    assert (
        _sell_etf_lots_for_hold(trader, moment=before_window, correlation_id="too-early") is False
    )
    after_close = pacific(2026, 10, 30, 12, 30)
    assert (
        _sell_etf_lots_for_hold(trader, moment=after_close, correlation_id="after-window") is False
    )
    friday_open = pacific(2026, 10, 30, 7, 30)
    assert _sell_etf_lots_for_hold(trader, moment=friday_open, correlation_id="rotate") is True
    assert {row["symbol"] for row in store.open_live_positions()} == {"NVDA"}
    assert [call for call in broker.calls if call[0] == "sell"] == [("sell", 0.05), ("sell", 0.05)]
    trader.store.close()


def test_hold_entry_uses_the_watchlist_until_a_symbol_is_named(tmp_path: Path) -> None:
    settings = load_hold_settings()
    ensure_live_session(tmp_path, symbols=["NVDA", "IWM"])
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    early = engine.check(
        equity_intent(symbol="QQQ", notional=80),
        facts(cash=90),
        now=MIDSESSION,
    )
    assert not early.approved
    assert "NOT_IN_DAY_WATCHLIST" in early.reason_codes

    later = engine.check(
        equity_intent(symbol="QQQ", notional=80),
        facts(cash=90),
        now=MIDSESSION,
    )
    assert not later.approved
    assert "ETF_PROHIBITED" in later.reason_codes

    picked = engine.check(
        equity_intent(symbol="NVDA", notional=80, last_price=180.0),
        facts(cash=90),
        now=MIDSESSION,
    )
    assert picked.approved, picked.reason_codes

    named = settings.model_copy(update={"symbol": "AAPL"})
    stock = LiveRiskEngine(tmp_path, named, tmp_path / "KILL_SWITCH").check(
        equity_intent(symbol="AAPL", notional=80, last_price=270.0),
        facts(cash=90),
        now=MIDSESSION,
    )
    assert stock.approved, stock.reason_codes


def test_min_hold_floor_is_30_from_next_week() -> None:
    assert min_agent_hold_minutes(date(2026, 12, 18)) == 60
    assert min_agent_hold_minutes(pacific(2026, 12, 21, 6, 30)) == 30
    assert min_agent_hold_minutes(date(2026, 12, 22)) == 30


def _agent_enter(symbol: str, hold_minutes: int = 40) -> ScheduledTradingDecision:
    return ScheduledTradingDecision(
        decision=DecisionType.ENTER,
        confidence=0.8,
        strategy_id="spy_scheduled_codex",
        symbol=symbol,
        side=Side.BUY,
        quantity=1,
        max_limit_price=180.2,
        valid_for_seconds=30,
        reason_codes=["ENTER_WITH_REVIEW"],
        thesis="Buy only if the open holds.",
        expected_hold_minutes=hold_minutes,
        stop_price=176.0,
        take_profit_price=186.0,
        next_extra_run=ExtraInvocationRequest(
            enabled=True,
            delay_minutes=15,
            reason="Exit if the open fails.",
        ),
    )


def _nvda_snapshot(when: datetime) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="NVDA",
        market_timestamp=when,
        observed_at=when,
        last=180.0,
        bid=179.9,
        ask=180.1,
    )


class _BrokerLink:
    def __init__(self, broker: FakeBroker) -> None:
        self.broker = broker

    def fetch(self, **kwargs: object) -> dict:
        return self.broker.account_state()


def test_agent_entry_buys_a_watchlist_stock_and_can_fund_it(tmp_path: Path) -> None:
    settings = load_hold_settings()
    ensure_live_session(tmp_path, symbols=["NVDA", "IWM"])
    store = AuditStore(tmp_path / "live.db")
    store.open_live_position(
        {
            "position_id": "spy-lot",
            "instrument": "equity",
            "symbol": "SPY",
            # FakeBroker sells at 730, so this lot returns $73: enough for a $40+ buy.
            "quantity": 0.1,
            "entry_price": 100.0,
            "entry_cost_usd": 10.0,
            "stop_price": 99.0,
            "take_profit_price": 101.0,
            "opened_at": pacific(2026, 8, 4, 7, 30).isoformat(),
            "entry_order_id": "spy-lot",
            "exit_plan": "old etf lot",
        }
    )
    broker = FakeBroker(cash=5)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    assert _sell_etf_lots_for_hold(trader, moment=MIDSESSION, correlation_id="clock") is False
    trader.apply_agent_decision(
        _agent_enter("NVDA"),
        _nvda_snapshot(MIDSESSION),
        "agent-enter",
        _BrokerLink(broker),  # type: ignore[arg-type]
    )
    assert [call[0] for call in broker.calls] == ["sell", "buy"]
    held = store.open_live_positions()
    assert [row["symbol"] for row in held] == ["NVDA"]
    assert held[0]["exit_plan"].startswith("AGENT_HOLD expected_hold_minutes=60")
    assert held[0]["stop_price"] == pytest.approx(176.0)
    assert held[0]["take_profit_price"] == pytest.approx(186.0)
    trader.store.close()


def test_agent_entry_skips_a_stop_that_is_not_below_the_bid(tmp_path: Path) -> None:
    settings = load_hold_settings()
    ensure_live_session(tmp_path, symbols=["NVDA", "AMD"])
    store = AuditStore(tmp_path / "live.db")
    broker = FakeBroker(cash=90)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: MIDSESSION,
    )
    decision = _agent_enter("NVDA").model_copy(update={"stop_price": 180.0})
    trader.apply_agent_decision(
        decision,
        _nvda_snapshot(MIDSESSION),
        "bad-stop",
        _BrokerLink(broker),  # type: ignore[arg-type]
    )
    assert broker.calls == []
    assert store.open_live_positions() == []
    skipped = store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type='LIVE_ENTRY_SKIPPED'"
    ).fetchone()
    assert skipped is not None
    assert json.loads(skipped[0])["reason"] == "STOP_NOT_BELOW_PRICE"
    trader.store.close()


def test_agent_hold_floor_is_30_minutes_from_2026_12_21(tmp_path: Path) -> None:
    settings = load_hold_settings()
    write_day_session(
        tmp_path,
        DaySession(
            trading_day="2026-12-21",
            generated_at="2026-12-21T06:15:00-08:00",
            status="ready",
            watchlist=["NVDA", "AVGO"],
            rationale="live test fixture",
            news_summary="测试",
        ),
    )
    store = AuditStore(tmp_path / "live.db")
    when = pacific(2026, 12, 21, 7, 30)
    broker = FakeBroker(cash=90)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: when,
    )
    trader.apply_agent_decision(
        _agent_enter("NVDA", hold_minutes=20),
        _nvda_snapshot(when),
        "agent-enter-floor",
        _BrokerLink(broker),  # type: ignore[arg-type]
    )
    held = store.open_live_positions()
    assert held[0]["exit_plan"].startswith("AGENT_HOLD expected_hold_minutes=30")
    trader.store.close()


def test_agent_hold_expires_without_the_old_bracket(tmp_path: Path) -> None:
    settings = load_hold_settings()
    ensure_live_session(tmp_path)
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 10, 30, 7, 0)
    store.open_live_position(
        {
            "position_id": "nvda-lot",
            "instrument": "equity",
            "symbol": "NVDA",
            "quantity": 0.2,
            "entry_price": 180.0,
            "entry_cost_usd": 36.0,
            "stop_price": 100.0,
            "take_profit_price": 300.0,
            "opened_at": opened.isoformat(),
            "entry_order_id": "nvda-lot",
            "exit_plan": "AGENT_HOLD expected_hold_minutes=20; review the open",
        }
    )
    store.open_live_position(
        {
            "position_id": "spy-lot",
            "instrument": "equity",
            "symbol": "SPY",
            "quantity": 0.05,
            "entry_price": 700.0,
            "entry_cost_usd": 35.0,
            "stop_price": 800.0,
            "take_profit_price": 701.0,
            "opened_at": opened.isoformat(),
            "entry_order_id": "spy-lot",
            "exit_plan": "old etf lot",
        }
    )
    clock = {"now": opened + timedelta(minutes=10)}
    broker = FakeBroker(cash=5)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: clock["now"],
    )
    snapshot = MarketSnapshot(
        symbol="NVDA",
        market_timestamp=clock["now"],
        observed_at=clock["now"],
        last=250.0,
        bid=249.9,
        ask=250.1,
    )
    assert trader.manage_open_positions(snapshot, "too-soon") == []
    clock["now"] = opened + timedelta(minutes=25)
    closed = trader.manage_open_positions(snapshot, "elapsed")
    assert closed == ["nvda-lot"]
    assert {row["symbol"] for row in store.open_live_positions()} == {"SPY"}
    trader.store.close()


def test_agent_exit_before_the_hold_does_not_sell(tmp_path: Path) -> None:
    settings = load_hold_settings()
    ensure_live_session(tmp_path)
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 10, 30, 7, 0)
    store.open_live_position(
        {
            "position_id": "nvda-lot",
            "instrument": "equity",
            "symbol": "NVDA",
            "quantity": 0.2,
            "entry_price": 180.0,
            "entry_cost_usd": 36.0,
            "stop_price": 100.0,
            "take_profit_price": 181.0,
            "opened_at": opened.isoformat(),
            "entry_order_id": "nvda-lot",
            "exit_plan": "AGENT_HOLD expected_hold_minutes=60; review later",
        }
    )
    broker = FakeBroker(cash=90)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: opened + timedelta(minutes=5),
    )
    assert trader._exit_agent_position("NVDA", "too-soon") is False
    assert broker.calls == []
    assert [row["symbol"] for row in store.open_live_positions()] == ["NVDA"]
    trader.store.close()


# -- hold-extension trial ---------------------------------------------------


def _agent_lot(store: AuditStore, *, opened: datetime, minutes: int = 60) -> None:
    store.open_live_position(
        {
            "position_id": "nvda-lot",
            "instrument": "equity",
            "symbol": "NVDA",
            "quantity": 0.1,
            "entry_price": 700.0,
            "entry_cost_usd": 70.0,
            "stop_price": 600.0,
            "take_profit_price": 800.0,
            "opened_at": opened.isoformat(),
            "entry_order_id": "nvda-lot",
            "exit_plan": f"AGENT_HOLD expected_hold_minutes={minutes}; review the open",
        }
    )


def _extend_trader(
    tmp_path: Path,
    store: AuditStore,
    clock: dict[str, datetime],
    decider: object,
    *,
    enabled: bool = True,
) -> tuple[LiveTrader, FakeBroker]:
    settings = load_hold_settings(hold_extend_enabled=enabled)
    broker = FakeBroker(cash=5)
    trader = LiveTrader(
        root=tmp_path,
        settings=settings,
        store=store,
        broker=broker,  # type: ignore[arg-type]
        risk=LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH"),
        feed=tmp_path / "bars.jsonl",
        now_fn=lambda: clock["now"],
        extend_decider=decider,  # type: ignore[arg-type]
    )
    return trader, broker


def _mark(when: datetime, bid: float = 720.0) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="NVDA",
        market_timestamp=when,
        observed_at=when,
        last=bid + 0.1,
        bid=bid,
        ask=bid + 0.2,
    )


def _events(store: AuditStore, event_type: str) -> list[dict]:
    rows = store.connection.execute(
        "SELECT payload_json FROM audit_log WHERE event_type=? ORDER BY id", (event_type,)
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _exit_reason(store: AuditStore) -> str:
    return store.connection.execute(
        "SELECT exit_reason FROM live_positions WHERE position_id='nvda-lot'"
    ).fetchone()[0]


def test_first_expiry_asks_once_and_an_extension_is_held_then_sold(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": opened + timedelta(minutes=61)}
    asked: list[dict] = []

    def decider(context: dict) -> HoldExtensionDecision:
        asked.append(context)
        return HoldExtensionDecision(
            extend=True,
            expected_hold_minutes_extend=45,
            stop_price=700.0,
            take_profit_price=760.0,
            reason="Higher lows above VWAP.",
        )

    trader, broker = _extend_trader(tmp_path, store, clock, decider)
    assert trader.manage_open_positions(_mark(clock["now"]), "first-expiry") == []
    row = store.open_live_positions()[0]
    assert row["hold_extend_minutes"] == 45
    assert row["hold_first_expiry_price"] == pytest.approx(720.0)
    assert row["stop_price"] == pytest.approx(700.0)
    assert row["take_profit_price"] == pytest.approx(760.0)
    assert asked[0]["position"]["first_hold_minutes"] == 60
    assert asked[0]["limits"]["max_extend_minutes"] == 2880 - 61
    assert asked[0]["clock"]["minutes_until_regular_close"] == pytest.approx(299.0)

    # Inside the extension: no second review and no sale, and an EXIT is ignored.
    clock["now"] = opened + timedelta(minutes=100)
    assert trader.manage_open_positions(_mark(clock["now"]), "inside") == []
    assert trader._exit_agent_position("NVDA", "exit-inside") is False
    assert len(asked) == 1
    assert broker.calls == []

    # The extension counts from the review at minute 61, so it ends at minute 106.
    clock["now"] = opened + timedelta(minutes=107)
    assert trader.manage_open_positions(_mark(clock["now"]), "extension-over") == ["nvda-lot"]
    assert len(asked) == 1
    assert _exit_reason(store) == "HOLD_EXTEND_ELAPSED"
    decision = _events(store, "LIVE_HOLD_EXTEND_DECISION")[0]
    assert decision["extend"] is True
    assert decision["expected_hold_minutes_extend"] == 45
    result = _events(store, "LIVE_HOLD_EXTEND_RESULT")[0]
    # FakeBroker sells at 730; selling at the first expiry would have fetched 720.
    assert result["first_expiry_price"] == pytest.approx(720.0)
    assert result["extend_pnl_usd"] == pytest.approx(1.0)
    trader.store.close()


def test_renewal_target_can_sell_before_the_new_hold_ends(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": opened + timedelta(minutes=61)}

    def decider(_context: dict) -> HoldExtensionDecision:
        return HoldExtensionDecision(
            extend=True,
            expected_hold_minutes_extend=45,
            stop_price=700.0,
            take_profit_price=725.0,
            reason="Renew with a nearer target.",
        )

    trader, broker = _extend_trader(tmp_path, store, clock, decider)
    assert trader.manage_open_positions(_mark(clock["now"]), "renew") == []
    clock["now"] = opened + timedelta(minutes=70)
    assert trader.manage_open_positions(_mark(clock["now"], bid=726.0), "target") == ["nvda-lot"]
    assert _exit_reason(store) == "TAKE_PROFIT"
    assert broker.calls == [("sell", 0.1)]
    store.close()


def test_renewal_with_a_stop_above_the_bid_sells(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": opened + timedelta(minutes=61)}

    def decider(_context: dict) -> HoldExtensionDecision:
        return HoldExtensionDecision(
            extend=True,
            expected_hold_minutes_extend=45,
            stop_price=721.0,
            take_profit_price=760.0,
            reason="Stop is already through the bid.",
        )

    trader, broker = _extend_trader(tmp_path, store, clock, decider)
    assert trader.manage_open_positions(_mark(clock["now"]), "bad-levels") == ["nvda-lot"]
    assert _exit_reason(store) == "HOLD_ELAPSED"
    assert broker.calls == [("sell", 0.1)]
    decision = _events(store, "LIVE_HOLD_EXTEND_DECISION")[0]
    assert decision["extend"] is False
    assert decision["skipped"] == "LEVELS_NOT_AROUND_PRICE"
    store.close()


def test_declined_or_failed_extension_sells_at_the_first_expiry(tmp_path: Path) -> None:
    opened = pacific(2026, 12, 8, 7, 0)
    clock = {"now": opened + timedelta(minutes=61)}

    def decline(_context: dict) -> HoldExtensionDecision:
        return HoldExtensionDecision(
            extend=False,
            expected_hold_minutes_extend=None,
            stop_price=None,
            take_profit_price=None,
            reason="Lost VWAP.",
        )

    def broken(_context: dict) -> HoldExtensionDecision:
        raise RuntimeError("Codex timed out after 60s")

    for name, decider in (("decline", decline), ("broken", broken)):
        store = AuditStore(tmp_path / f"{name}.db")
        _agent_lot(store, opened=opened)
        trader, broker = _extend_trader(tmp_path, store, clock, decider)
        assert trader.manage_open_positions(_mark(clock["now"]), name) == ["nvda-lot"]
        assert _exit_reason(store) == "HOLD_ELAPSED"
        assert broker.calls == [("sell", 0.1)]
        decision = _events(store, "LIVE_HOLD_EXTEND_DECISION")[0]
        assert decision["extend"] is False
        assert (decision["skipped"] or "").startswith("AI_FAILED") is (name == "broken")
        assert _events(store, "LIVE_HOLD_EXTEND_RESULT") == []
        store.close()


def test_extension_switch_off_sells_without_asking(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": opened + timedelta(minutes=61)}
    asked: list[dict] = []

    def decider(context: dict) -> HoldExtensionDecision:
        asked.append(context)
        return HoldExtensionDecision(
            extend=True,
            expected_hold_minutes_extend=45,
            stop_price=700.0,
            take_profit_price=760.0,
            reason="x",
        )

    trader, _ = _extend_trader(tmp_path, store, clock, decider, enabled=False)
    assert trader.manage_open_positions(_mark(clock["now"]), "off") == ["nvda-lot"]
    assert asked == []
    assert _exit_reason(store) == "HOLD_ELAPSED"
    store.close()


def test_expiry_outside_the_regular_session_waits_for_the_next_one(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 12, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": pacific(2026, 12, 8, 13, 5)}
    asked: list[dict] = []

    def decider(context: dict) -> HoldExtensionDecision:
        asked.append(context)
        return HoldExtensionDecision(
            extend=False,
            expected_hold_minutes_extend=None,
            stop_price=None,
            take_profit_price=None,
            reason="x",
        )

    trader, broker = _extend_trader(tmp_path, store, clock, decider)
    assert trader.manage_open_positions(_mark(clock["now"]), "after-close") == []
    clock["now"] = pacific(2026, 12, 9, 5, 30)
    assert trader.manage_open_positions(_mark(clock["now"]), "pre-market") == []
    assert asked == []
    assert broker.calls == []

    clock["now"] = pacific(2026, 12, 9, 6, 31)
    assert trader.manage_open_positions(_mark(clock["now"]), "next-open") == ["nvda-lot"]
    assert len(asked) == 1
    store.close()


def test_extension_cannot_carry_a_hold_past_48_hours(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened, minutes=2870)
    clock = {"now": opened + timedelta(minutes=2870)}

    def decider(_context: dict) -> HoldExtensionDecision:
        return HoldExtensionDecision(
            extend=True,
            expected_hold_minutes_extend=600,
            stop_price=700.0,
            take_profit_price=760.0,
            reason="x",
        )

    trader, _ = _extend_trader(tmp_path, store, clock, decider)
    assert trader.manage_open_positions(_mark(clock["now"]), "late-review") == []
    assert store.open_live_positions()[0]["hold_extend_minutes"] == 10
    decision = _events(store, "LIVE_HOLD_EXTEND_DECISION")[0]
    assert decision["requested_extend_minutes"] == 600
    clock["now"] = opened + timedelta(minutes=2881)
    assert trader.manage_open_positions(_mark(clock["now"]), "cap") == ["nvda-lot"]
    store.close()


def test_agent_exit_waits_while_the_extension_review_is_owed(tmp_path: Path) -> None:
    store = AuditStore(tmp_path / "live.db")
    opened = pacific(2026, 12, 8, 7, 0)
    _agent_lot(store, opened=opened)
    clock = {"now": opened + timedelta(minutes=70)}
    trader, broker = _extend_trader(tmp_path, store, clock, None)
    assert trader._exit_agent_position("NVDA", "scheduled-exit") is False
    assert broker.calls == []
    assert _events(store, "LIVE_EXIT_DEFERRED")[0]["reason"] == "HOLD_EXTEND_PENDING"
    store.close()


def test_a_second_entry_the_same_day_is_allowed_when_cash_is_back(tmp_path: Path) -> None:
    """A later entry the same day is allowed when cash is available again."""
    settings = load_hold_settings()
    assert settings.max_entries_per_day == 10
    ensure_live_session(tmp_path, symbols=["NVDA", "IWM"])
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    # The morning position is sold: one entry used, nothing open, cash returned.
    second = engine.check(
        equity_intent(symbol="NVDA", notional=78.62, last_price=180.0),
        facts(cash=83.62, buying_power=83.62, entries_today=1, open_positions=0),
        now=MIDSESSION,
    )
    assert second.approved, second.reason_codes
    # Cash, not the count, is what stops a buy while the money is still in a position.
    while_held = engine.check(
        equity_intent(symbol="NVDA", notional=78.62, last_price=180.0),
        facts(cash=5.0, buying_power=5.0, entries_today=1, open_positions=1),
        now=MIDSESSION,
    )
    assert while_held.reason_codes == ["INSUFFICIENT_SETTLED_CASH"]


def test_a_buy_under_forty_dollars_is_not_placed(tmp_path: Path) -> None:
    settings = load_hold_settings()
    assert settings.min_equity_notional_usd == 40.0
    ensure_live_session(tmp_path, symbols=["NVDA", "IWM"])
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    small = engine.check(
        equity_intent(symbol="NVDA", notional=39.99, last_price=180.0),
        facts(cash=44.99, buying_power=44.99, entries_today=1, open_positions=1),
        now=MIDSESSION,
    )
    assert small.reason_codes == ["NOTIONAL_BELOW_MINIMUM"]
    forty = engine.check(
        equity_intent(symbol="NVDA", notional=40.0, last_price=180.0),
        facts(cash=45.0, buying_power=45.0, entries_today=1, open_positions=1),
        now=MIDSESSION,
    )
    assert forty.approved, forty.reason_codes


def test_production_has_no_per_trade_cap_and_buys_with_all_spendable_cash(
    tmp_path: Path,
) -> None:
    settings = load_hold_settings()
    assert settings.max_equity_notional_usd is None
    ensure_live_session(tmp_path, symbols=["NVDA", "IWM"])
    engine = LiveRiskEngine(tmp_path, settings, tmp_path / "KILL_SWITCH")
    rich = facts(cash=250.0, buying_power=250.0)
    # Everything above the $5 reserve, where the old cap would have stopped at $80.
    assert engine.equity_entry_notional(rich) == pytest.approx(245.0)
    verdict = engine.check(
        equity_intent(symbol="NVDA", notional=245.0, last_price=180.0), rich, now=MIDSESSION
    )
    assert verdict.approved, verdict.reason_codes
    over = engine.check(
        equity_intent(symbol="NVDA", notional=246.0, last_price=180.0), rich, now=MIDSESSION
    )
    assert over.reason_codes == ["INSUFFICIENT_SETTLED_CASH"]
