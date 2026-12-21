from __future__ import annotations

import json
import random
import sqlite3
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from trading.backtest import (
    MIN_TRADES_FOR_VERDICT,
    ExperimentsFile,
    Variant,
    _signal_indices,
    _walk_forward,
    ai_decision_value,
    clear_cache,
    load_bars,
    load_experiments,
    matched_random_excess,
    run_experiments,
    simulate,
    summarize,
    verdict,
)
from trading.indicators import build_snapshot
from trading.models import Bar
from trading.trigger import VwapReclaimTrigger

OPEN_UTC = datetime(2026, 10, 12, 13, 30, tzinfo=UTC)  # 06:30 PDT


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    clear_cache()


def bar(
    minute: int,
    open_: float,
    high: float | None = None,
    low: float | None = None,
    close: float | None = None,
    *,
    day: int = 0,
    volume: float = 1000,
    symbol: str = "SPY",
) -> Bar:
    close = open_ if close is None else close
    return Bar(
        symbol=symbol,
        timestamp=OPEN_UTC + timedelta(days=day, minutes=minute),
        open=open_,
        high=max(open_, close) if high is None else high,
        low=min(open_, close) if low is None else low,
        close=close,
        volume=volume,
    )


def flat_variant(**overrides: object) -> Variant:
    params: dict[str, object] = {
        "name": "t",
        "entry_start": time(0, 0),
        "entry_end": time(23, 59),
        "slippage_bps": 0.0,
        "stop_pct": 1.0,
        "take_profit_pct": 1.5,
    }
    params.update(overrides)
    return Variant.model_validate(params)


# --------------------------------------------------------------------------- parity


def _random_feed(seed: int, days: int = 4, length: int = 70) -> list[Bar]:
    rng = random.Random(seed)
    bars: list[Bar] = []
    price = 100.0
    for day in range(days):
        for minute in range(length):
            drift = rng.gauss(0, 0.12) + (0.25 if rng.random() < 0.05 else 0)
            nxt = max(1.0, price + drift)
            bars.append(
                bar(
                    minute,
                    price,
                    high=max(price, nxt) + abs(rng.gauss(0, 0.03)),
                    low=min(price, nxt) - abs(rng.gauss(0, 0.03)),
                    close=nxt,
                    day=day,
                    volume=rng.choice([300, 800, 1000, 2500, 4000]),
                )
            )
            price = nxt
    return bars


@pytest.mark.parametrize("seed", [1, 2, 4, 5, 6])
def test_baseline_signal_matches_production_trigger(seed: int) -> None:
    """The replayed entry rule must fire on exactly the bars VwapReclaimTrigger fires on."""
    bars = _random_feed(seed)
    variant = flat_variant()  # production defaults, no window restriction
    expected: list[int] = []
    trigger = VwapReclaimTrigger(use_market_clock=True)
    sessions: dict[str, list[int]] = {}
    for index, item in enumerate(bars):
        sessions.setdefault(item.timestamp.date().isoformat(), []).append(index)
    for indices in sessions.values():
        session = [bars[i] for i in indices]
        for position in range(3, len(session)):
            event = trigger.evaluate(build_snapshot(session[: position + 1]))
            if event is not None:
                expected.append(indices[position])
    assert expected, "feed should produce at least one trigger for the test to mean anything"
    assert _signal_indices(bars, variant) == expected


# --------------------------------------------------------------------------- fills


def test_entry_fills_at_next_bar_open_with_slippage() -> None:
    bars = [bar(0, 100), bar(1, 100), bar(2, 100)]
    trade = _walk_forward(bars, 1, flat_variant(slippage_bps=10.0))
    assert trade.entry_price == pytest.approx(100 * 1.001)


def test_take_profit_and_stop_loss_levels() -> None:
    win = _walk_forward([bar(0, 100), bar(1, 100, high=101.6)], 0, flat_variant())
    assert win.exit_reason == "TAKE_PROFIT"
    assert win.return_pct == pytest.approx(1.5)
    loss = _walk_forward([bar(0, 100), bar(1, 100, low=98.9)], 0, flat_variant())
    assert loss.exit_reason == "STOP_LOSS"
    assert loss.return_pct == pytest.approx(-1.0)


def test_stop_wins_when_one_bar_touches_both() -> None:
    trade = _walk_forward([bar(0, 100), bar(1, 100, high=102.0, low=98.0)], 0, flat_variant())
    assert trade.exit_reason == "STOP_LOSS"


def test_gap_through_stop_fills_at_open_not_at_stop() -> None:
    bars = [bar(0, 100), bar(1, 100), bar(0, 97.0, day=1)]
    trade = _walk_forward(bars, 0, flat_variant())
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.return_pct == pytest.approx(-3.0)


def test_gap_through_target_fills_at_open() -> None:
    bars = [bar(0, 100), bar(1, 100), bar(0, 104.0, day=1)]
    trade = _walk_forward(bars, 0, flat_variant())
    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.return_pct == pytest.approx(4.0)


def test_unresolved_position_is_marked_open_at_last_close() -> None:
    trade = _walk_forward([bar(0, 100), bar(1, 100, close=100.4)], 0, flat_variant())
    assert trade.is_open and trade.exit_reason == "OPEN"
    assert trade.return_pct == pytest.approx(0.4)


def test_trailing_stop_locks_in_gains() -> None:
    bars = [
        bar(0, 100),
        bar(1, 100, high=103.0, close=103.0),
        bar(2, 103.0, low=101.9, close=102.0),
    ]
    trade = _walk_forward(bars, 0, flat_variant(trailing_stop_pct=1.0, take_profit_pct=10.0))
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.return_pct == pytest.approx(103 * 0.99 / 100 * 100 - 100)


def test_max_hold_exits_on_time() -> None:
    bars = [bar(minute, 100) for minute in range(6)]
    trade = _walk_forward(bars, 0, flat_variant(max_hold_minutes=3))
    assert trade.exit_reason == "TIME_STOP"
    assert trade.hold_minutes == 3


def test_flat_time_exits_same_day_and_overnight_otherwise_holds() -> None:
    bars = [bar(0, 100), bar(10, 100), bar(380, 100.5), bar(390, 100.2)]
    flat = _walk_forward(bars, 0, flat_variant(flat_time=time(12, 45)))
    assert flat.exit_reason == "FLAT_TIME"
    held = _walk_forward(bars, 0, flat_variant())
    assert held.is_open


# ----------------------------------------------------------------- simulate limits


def _two_trigger_symbol(symbol: str) -> list[Bar]:
    """A tape with a VWAP reclaim at the end of its signal window (bar 12)."""
    prices = [100, 99.2, 99.0, 98.9, 99.5, 100.6, 100.7, 100.8, 99.0, 98.8, 98.7, 99.0, 100.9]
    volumes = [1000, 1000, 1000, 1000, 5000, 5000, 1000, 1000, 1000, 1000, 1000, 6000, 8000]
    prices += [100.9, 100.9]  # bars after the signal so the entry can fill
    volumes += [1000, 1000]
    return [
        bar(i, p, high=p + 0.05, low=p - 0.05, volume=v, symbol=symbol)
        for i, (p, v) in enumerate(zip(prices, volumes, strict=True))
    ]


def test_daily_trade_cap_and_one_position_per_symbol() -> None:
    feed = {name: _two_trigger_symbol(name) for name in ("AAA", "BBB", "CCC")}
    uncapped = simulate(flat_variant(stop_pct=50, take_profit_pct=50), feed)
    assert uncapped, "tape should trigger"
    capped = simulate(flat_variant(stop_pct=50, take_profit_pct=50, max_trades_per_day=1), feed)
    assert len(capped) == 1
    # positions never overlap on one symbol (nothing exits here, so one entry per symbol)
    assert len({t.symbol for t in uncapped}) == len(uncapped)


def _orb_tape() -> list[Bar]:
    """15 quiet minutes (high 100.4), then a close through that high, then a fill bar."""
    bars = [bar(i, 100, high=100.4, low=99.8, close=100.1) for i in range(15)]
    bars.append(bar(15, 100.1, high=100.3, low=100.0, close=100.2))
    bars.append(bar(16, 100.2, high=101.0, low=100.1, close=100.8))
    bars.append(bar(17, 100.9, high=101.0, low=100.8, close=100.9))
    return bars


def test_orb_fires_on_the_first_close_above_the_range() -> None:
    variant = flat_variant(
        entry_mode="orb",
        orb_minutes=15,
        require_higher_low=False,
        min_volume_ratio=0,
        entry_start=time(6, 45),
    )
    assert _signal_indices(_orb_tape(), variant) == [16]


def test_orb_ignores_premarket_and_an_incomplete_range() -> None:
    variant = flat_variant(
        entry_mode="orb", orb_minutes=15, require_higher_low=False, min_volume_ratio=0
    )
    spiked = [bar(-60, 100, high=130, low=99, close=100), *_orb_tape()]
    assert _signal_indices(spiked, variant) == [17]  # same breakout, shifted by the premarket bar
    thin = [bar(0, 100), bar(1, 100), bar(2, 100), bar(120, 100, high=140, close=140)]
    assert _signal_indices(thin, variant) == []


def test_orb_requires_minutes_and_fills_the_next_open() -> None:
    with pytest.raises(ValidationError, match="orb_minutes"):
        Variant(name="x", entry_mode="orb")
    trades = simulate(
        flat_variant(
            entry_mode="orb",
            orb_minutes=15,
            require_higher_low=False,
            min_volume_ratio=0,
            stop_pct=50,
            take_profit_pct=50,
        ),
        {"SPY": _orb_tape()},
    )
    assert len(trades) == 1
    assert trades[0].entry_price == pytest.approx(100.9)


def test_entry_window_blocks_signals_outside_it() -> None:
    feed = {"AAA": _two_trigger_symbol("AAA")}
    assert simulate(flat_variant(stop_pct=50, take_profit_pct=50), feed)
    closed = flat_variant(entry_start=time(9, 0), entry_end=time(10, 0))
    assert simulate(closed, feed) == []


# ---------------------------------------------------------------------- statistics


def _stats(mean_pct: float, *, n: int = 60, lower: float | None = 0.1, **extra: object) -> dict:
    stats: dict = {
        "trades": n,
        "mean_return_pct": mean_pct,
        "mean_ci_lower_pct": lower,
        "first_half_mean_pct": mean_pct,
        "second_half_mean_pct": mean_pct,
    }
    stats.update(extra)
    return stats


def test_verdict_labels() -> None:
    base = _stats(-0.2, lower=-0.5)
    assert verdict(_stats(0.5, n=MIN_TRADES_FOR_VERDICT - 1), base) == "INSUFFICIENT_DATA"
    assert verdict(_stats(-0.1, lower=-0.4), base) == "NO_EDGE"
    assert verdict(_stats(0.1, lower=-0.2), base) == "PROMISING_UNPROVEN"
    assert verdict(_stats(0.1, lower=-0.2), _stats(0.3, lower=-0.2)) == "NO_IMPROVEMENT"


def test_evidence_strong_needs_ci_halves_and_beating_random() -> None:
    base = _stats(-0.2, lower=-0.5)
    assert verdict(_stats(0.4, lower=0.1, excess_ci_lower_pct=0.05), base) == "EVIDENCE_STRONG"
    assert (
        verdict(_stats(0.4, lower=0.1, excess_ci_lower_pct=-0.05), base)
        == "PROFITABLE_BUT_NOT_BEATING_RANDOM"
    )
    assert verdict(_stats(0.4, lower=0.1), base) == "PROFITABLE_BUT_NOT_BEATING_RANDOM"
    split = _stats(0.4, lower=0.1, excess_ci_lower_pct=0.05, second_half_mean_pct=-0.2)
    assert verdict(split, base) != "EVIDENCE_STRONG"


def test_summarize_basic_numbers() -> None:
    trades = [
        _walk_forward([bar(0, 100), bar(1, 100, high=101.6)], 0, flat_variant()),
        _walk_forward([bar(0, 100), bar(1, 100, low=98.9)], 0, flat_variant()),
    ]
    stats = summarize(trades)
    assert stats["trades"] == 2
    assert stats["win_rate_pct"] == 50.0
    assert stats["mean_return_pct"] == pytest.approx(0.25)
    assert summarize([]) == {"trades": 0}


def test_matched_random_excess_is_zero_for_a_signal_free_tape() -> None:
    """On a flat tape every entry time is equivalent, so excess over random is ~0."""
    bars = [bar(i, 100, high=100.05, low=99.95) for i in range(60)]
    feed = {"SPY": bars}
    variant = flat_variant(max_hold_minutes=5)
    trades = [_walk_forward(bars, 10, variant), _walk_forward(bars, 20, variant)]
    excess = matched_random_excess(trades, feed, variant)
    assert excess == pytest.approx([0.0, 0.0])


def test_bonferroni_alpha_scales_with_variant_count() -> None:
    feed = {"SPY": _random_feed(9, days=2)}
    few = ExperimentsFile(baseline=flat_variant(name="b"), variants=[flat_variant(name="a")])
    many = ExperimentsFile(
        baseline=flat_variant(name="b"),
        variants=[flat_variant(name=f"v{i}") for i in range(10)],
    )
    assert run_experiments(few, feed)["alpha_per_variant"] == 0.05
    assert run_experiments(many, feed)["alpha_per_variant"] == 0.005


# ------------------------------------------------------------------------ config IO


def test_variant_rejects_unknown_fields_and_bad_values(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Variant.model_validate({"name": "x", "mystery_knob": 3})
    with pytest.raises(ValidationError):
        Variant.model_validate({"name": "x", "stop_pct": 0})
    path = tmp_path / "e.yaml"
    path.write_text(
        yaml.safe_dump({"baseline": {"name": "b"}, "variants": [{"name": "b"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_experiments(path)


def test_shipped_experiments_file_loads_and_baseline_is_the_mechanical_rule() -> None:
    root = Path(__file__).resolve().parents[1]
    experiments = load_experiments(root / "config/experiments.yaml")
    baseline = experiments.baseline
    assert baseline.stop_pct == 1.0
    assert baseline.take_profit_pct is None
    assert baseline.max_hold_minutes == 90
    assert baseline.entry_start.hour == 6 and baseline.entry_start.minute == 35
    assert baseline.entry_end.hour == 11 and baseline.entry_end.minute == 30
    assert experiments.variants == []


def test_load_bars_dedupes_and_sorts(tmp_path: Path) -> None:
    rows = [bar(2, 100), bar(1, 100), bar(1, 100)]
    path = tmp_path / "bars.jsonl"
    path.write_text(
        "\n".join(json.dumps(r.model_dump(mode="json")) for r in rows) + "\n\nnot json\n",
        encoding="utf-8",
    )
    loaded = load_bars(path)["SPY"]
    assert [b.timestamp for b in loaded] == sorted({r.timestamp for r in rows})


# ------------------------------------------------------------------ AI decision value


def _audit_db(path: Path, decisions: list[tuple[str, str, datetime]]) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at TEXT, correlation_id TEXT,"
        " event_type TEXT, payload_json TEXT)"
    )
    for index, (decision, symbol, stamp) in enumerate(decisions):
        corr = f"c{index}"
        snapshot = {"snapshot": {"symbol": symbol, "market_timestamp": stamp.isoformat()}}
        connection.execute(
            "INSERT INTO audit_log (created_at, correlation_id, event_type, payload_json)"
            " VALUES (?,?,?,?)",
            (stamp.isoformat(), corr, "TRIGGERED", json.dumps(snapshot)),
        )
        connection.execute(
            "INSERT INTO audit_log (created_at, correlation_id, event_type, payload_json)"
            " VALUES (?,?,?,?)",
            (stamp.isoformat(), corr, "AI_DECISION", json.dumps({"decision": decision})),
        )
    connection.commit()
    connection.close()


def test_ai_decision_value_separates_enter_from_skip(tmp_path: Path) -> None:
    winners = [bar(i, 100) for i in range(3)] + [bar(3, 100, high=102.0)]
    losers = [bar(i, 100, symbol="BAD") for i in range(3)] + [bar(3, 100, low=98.0, symbol="BAD")]
    feed = {"SPY": winners, "BAD": losers}
    database = tmp_path / "audit.db"
    stamp = OPEN_UTC + timedelta(minutes=1)
    _audit_db(
        database,
        [
            ("ENTER", "SPY", stamp),
            ("ENTER", "SPY", stamp),
            ("WAIT", "BAD", stamp),
            ("REJECT", "BAD", stamp),
            ("EXIT", "BAD", stamp),
        ],
    )
    result = ai_decision_value(database, feed, flat_variant())
    assert result["enter"]["n"] == 2
    assert result["skip"]["n"] == 2  # EXIT decisions are not entry choices
    assert result["enter"]["mean_return_pct"] > 0 > result["skip"]["mean_return_pct"]
    assert result["ai_advantage_mean_pct"] > 0


def test_ai_decision_value_without_database(tmp_path: Path) -> None:
    assert ai_decision_value(tmp_path / "nope.db", {}, flat_variant())["status"] == ("no_database")
