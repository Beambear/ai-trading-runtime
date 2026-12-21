"""Deterministic replay of entry/exit rule variants over the stored minute-bar feed.

Why this exists: the daily learning loop could only prove that a patch did not break the
tests. It could not tell whether a *decision* change would have made money, so decision
changes were never made. This module is the missing evaluator. It uses the production
indicator code (so signals match live behaviour), replays every Pacific trading day in
the feed, and reports per-variant statistics with an honest uncertainty estimate.

Conventions, all deliberately conservative:
* A signal on bar N fills at the OPEN of bar N+1 (never on the signal bar's close),
  plus slippage against us.
* When one bar touches both stop and target, the stop is assumed to hit first.
* A gap through the stop fills at the open, not at the stop price.
* Positions are held across days unless a flat time / max hold is set, matching the
  paper lane where equities have no EOD flatten.
* Multiple variants are compared with a Bonferroni-style correction, so trying many
  variants cannot manufacture "significant" winners by luck.

This module is the yardstick the learning agent is judged against; it is a protected path.
"""

from __future__ import annotations

import json
import random
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from statistics import mean, median
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading.indicators import build_snapshot
from trading.models import Bar, MarketSnapshot

LOCAL_ZONE = ZoneInfo("America/Los_Angeles")
SESSION_OPEN = time(6, 30)  # regular-hours open, Pacific
BOOTSTRAP_SAMPLES = 2000
MIN_TRADES_FOR_VERDICT = 30


class Variant(BaseModel):
    """One parameter set. Parameters only: the engine is not editable through config."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    entry_mode: Literal["cross", "above", "orb"] = "cross"
    # Opening-range breakout: minutes after 06:30 PT that define the range.
    orb_minutes: int | None = Field(default=None, ge=5, le=90)
    require_higher_low: bool = True
    min_volume_ratio: float = Field(default=1.4, ge=0)
    cooldown_minutes: float = Field(default=5.0, ge=0)
    max_triggers_per_day: int = Field(default=2, ge=1, le=50)
    max_trades_per_day: int = Field(default=6, ge=1, le=100)
    entry_start: time = time(6, 35)
    entry_end: time = time(11, 30)
    max_vwap_distance_pct: float | None = Field(default=None, gt=0)
    stop_pct: float = Field(default=1.0, gt=0, lt=100)
    take_profit_pct: float | None = Field(default=1.5, gt=0)
    trailing_stop_pct: float | None = Field(default=None, gt=0, lt=100)
    max_hold_minutes: int | None = Field(default=None, gt=0)
    flat_time: time | None = None
    slippage_bps: float = Field(default=2.0, ge=0, le=100)

    @model_validator(mode="after")
    def _orb_needs_a_window(self) -> Variant:
        if self.entry_mode == "orb" and self.orb_minutes is None:
            raise ValueError("entry_mode 'orb' requires orb_minutes")
        return self


class ExperimentsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline: Variant
    variants: list[Variant] = Field(default_factory=list)


def load_experiments(path: Path) -> ExperimentsFile:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    experiments = ExperimentsFile.model_validate(loaded)
    names = [experiments.baseline.name, *(v.name for v in experiments.variants)]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate variant names in {path}: {names}")
    return experiments


@dataclass
class Trade:
    symbol: str
    entry_time: datetime
    exit_time: datetime | None
    entry_price: float
    exit_price: float
    exit_reason: str
    return_pct: float
    hold_minutes: float
    is_open: bool = False


# --------------------------------------------------------------------------- data


def load_bars(path: Path) -> dict[str, list[Bar]]:
    """Chronological, de-duplicated bars per symbol."""
    by_symbol: dict[str, dict[datetime, Bar]] = defaultdict(dict)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                bar = Bar.model_validate(json.loads(stripped))
            except ValueError:
                continue
            timestamp = bar.timestamp if bar.timestamp.tzinfo else bar.timestamp.replace(tzinfo=UTC)
            by_symbol[bar.symbol][timestamp] = bar.model_copy(update={"timestamp": timestamp})
    return {
        symbol: [rows[key] for key in sorted(rows)] for symbol, rows in sorted(by_symbol.items())
    }


def _local(timestamp: datetime) -> datetime:
    return timestamp.astimezone(LOCAL_ZONE)


# ------------------------------------------------------------------------ signals


_SNAPSHOT_CACHE: dict[int, tuple[list[Bar], list[MarketSnapshot | None]]] = {}


def clear_cache() -> None:
    _SNAPSHOT_CACHE.clear()


def _snapshots(bars: list[Bar]) -> list[MarketSnapshot | None]:
    """Production indicator snapshot for every bar (session = Pacific day), cached.

    Snapshots depend only on the data, not on the variant, so they are computed once and
    shared by every variant in a run. The first three bars of a day have no snapshot.
    """
    cached = _SNAPSHOT_CACHE.get(id(bars))
    if cached is not None and cached[0] is bars:
        return cached[1]
    result: list[MarketSnapshot | None] = [None] * len(bars)
    by_day: dict[date, list[int]] = defaultdict(list)
    for index, bar in enumerate(bars):
        by_day[_local(bar.timestamp).date()].append(index)
    for indices in by_day.values():
        session = [bars[i] for i in indices]
        for position in range(3, len(session)):
            result[indices[position]] = build_snapshot(session[: position + 1])
    _SNAPSHOT_CACHE[id(bars)] = (bars, result)
    return result


def _opening_range_high(
    bars: list[Bar], indices: list[int], minutes: int
) -> tuple[float, datetime] | None:
    """High of [06:30, 06:30+minutes), and the timestamp of the last bar inside it.

    Premarket bars are excluded. Returns None when the window is too sparse to be a
    real range, or when nothing prints after it (no bar left to break out on).
    """
    end = (datetime.combine(date.min, SESSION_OPEN) + timedelta(minutes=minutes)).time()
    in_range = [i for i in indices if SESSION_OPEN <= _local(bars[i].timestamp).time() < end]
    if len(in_range) < max(3, minutes // 2):
        return None
    span = (bars[in_range[-1]].timestamp - bars[in_range[0]].timestamp).total_seconds() / 60
    if span < minutes * 0.6:
        return None
    if not any(_local(bars[i].timestamp).time() >= end for i in indices):
        return None
    return max(bars[i].high for i in in_range), bars[in_range[-1]].timestamp


def _orb_signal_indices(bars: list[Bar], variant: Variant) -> list[int]:
    """First close above the opening-range high, edge-triggered, same caps as VWAP."""
    if variant.orb_minutes is None:
        return []
    fired: list[int] = []
    needs_snapshot = variant.min_volume_ratio > 0 or variant.require_higher_low
    snapshots = _snapshots(bars) if needs_snapshot else None
    by_day: dict[date, list[int]] = defaultdict(list)
    for index, item in enumerate(bars):
        by_day[_local(item.timestamp).date()].append(index)
    cooldown = timedelta(minutes=variant.cooldown_minutes)
    for indices in by_day.values():
        opening = _opening_range_high(bars, indices, variant.orb_minutes)
        if opening is None:
            continue
        range_high, ready_after = opening
        active = False
        count = 0
        fired_at: datetime | None = None
        for index in indices:
            now = bars[index].timestamp
            if now <= ready_after:
                continue
            level = bars[index].close > range_high
            if level and snapshots is not None:
                snapshot = snapshots[index]
                if snapshot is None:
                    continue
                if variant.require_higher_low and not snapshot.higher_low_confirmed:
                    level = False
                ratio = snapshot.volume_ratio
                if variant.min_volume_ratio > 0 and (
                    ratio is None or ratio < variant.min_volume_ratio
                ):
                    level = False
            edge = level and not active
            active = level
            if not edge or count >= variant.max_triggers_per_day:
                continue
            if fired_at is not None and now - fired_at < cooldown:
                continue
            fired_at = now
            count += 1
            clock = _local(now).time()
            if variant.entry_start <= clock <= variant.entry_end:
                fired.append(index)
    return fired


def _signal_indices(bars: list[Bar], variant: Variant) -> list[int]:
    """Bar indices at which the variant's entry rule fires, one symbol, all days.

    Mirrors VwapReclaimTrigger: edge-triggered, per-day trigger cap, cooldown. State
    updates when the trigger fires, whether or not the entry window later allows it.
    """
    if variant.entry_mode == "orb":
        return _orb_signal_indices(bars, variant)
    fired: list[int] = []
    snapshots = _snapshots(bars)
    by_day: dict[date, list[int]] = defaultdict(list)
    for index, bar in enumerate(bars):
        by_day[_local(bar.timestamp).date()].append(index)
    cooldown = timedelta(minutes=variant.cooldown_minutes)
    for indices in by_day.values():
        active = False
        count = 0
        fired_at: datetime | None = None
        for position in range(3, len(indices)):
            snapshot = snapshots[indices[position]]
            if snapshot is None:
                continue
            level = (
                snapshot.crossed_above_vwap
                if variant.entry_mode == "cross"
                else snapshot.above_vwap
            )
            matched = bool(
                level
                and (snapshot.higher_low_confirmed or not variant.require_higher_low)
                and snapshot.volume_ratio is not None
                and snapshot.volume_ratio >= variant.min_volume_ratio
            )
            edge = matched and not active
            active = matched
            now = bars[indices[position]].timestamp
            if not edge or count >= variant.max_triggers_per_day:
                continue
            if fired_at is not None and now - fired_at < cooldown:
                continue
            fired_at = now
            count += 1
            clock = _local(now).time()
            if not (variant.entry_start <= clock <= variant.entry_end):
                continue
            if variant.max_vwap_distance_pct is not None and snapshot.vwap:
                distance = (snapshot.last - snapshot.vwap) / snapshot.vwap * 100
                if distance > variant.max_vwap_distance_pct:
                    continue
            fired.append(indices[position])
    return fired


# --------------------------------------------------------------------- execution


def _walk_forward(
    bars: list[Bar],
    entry_index: int,
    variant: Variant,
    *,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
) -> Trade:
    """Fill at the open of `entry_index`, then walk bars until an exit rule triggers."""
    slip = variant.slippage_bps / 10_000
    entry_bar = bars[entry_index]
    entry = entry_bar.open * (1 + slip)
    stop = stop_price if stop_price is not None else entry * (1 - variant.stop_pct / 100)
    if take_profit_price is not None:
        target = take_profit_price
    elif variant.take_profit_pct is not None:
        target = entry * (1 + variant.take_profit_pct / 100)
    else:
        target = None
    highest = entry
    entry_day = _local(entry_bar.timestamp).date()

    def done(bar: Bar, price: float, reason: str) -> Trade:
        held = (bar.timestamp - entry_bar.timestamp).total_seconds() / 60
        return Trade(
            symbol=entry_bar.symbol,
            entry_time=entry_bar.timestamp,
            exit_time=bar.timestamp,
            entry_price=entry,
            exit_price=price,
            exit_reason=reason,
            return_pct=(price / entry - 1) * 100,
            hold_minutes=held,
        )

    for index in range(entry_index, len(bars)):
        bar = bars[index]
        local = _local(bar.timestamp)
        if index > entry_index:
            held_minutes = (bar.timestamp - entry_bar.timestamp).total_seconds() / 60
            if variant.flat_time is not None and (
                local.date() != entry_day or local.time() >= variant.flat_time
            ):
                return done(bar, bar.open * (1 - slip), "FLAT_TIME")
            if variant.max_hold_minutes is not None and held_minutes >= variant.max_hold_minutes:
                return done(bar, bar.open * (1 - slip), "TIME_STOP")
        if variant.trailing_stop_pct is not None:
            stop = max(stop, highest * (1 - variant.trailing_stop_pct / 100))
        # Stop is evaluated before target: if both are touched in one bar, assume the
        # worse outcome.
        if bar.open <= stop:
            return done(bar, bar.open * (1 - slip), "STOP_LOSS")
        if bar.low <= stop:
            return done(bar, stop * (1 - slip), "STOP_LOSS")
        if target is not None and bar.open >= target:
            return done(bar, bar.open, "TAKE_PROFIT")
        if target is not None and bar.high >= target:
            return done(bar, target, "TAKE_PROFIT")
        highest = max(highest, bar.high)

    last = bars[-1]
    held = (last.timestamp - entry_bar.timestamp).total_seconds() / 60
    return Trade(
        symbol=entry_bar.symbol,
        entry_time=entry_bar.timestamp,
        exit_time=None,
        entry_price=entry,
        exit_price=last.close,
        exit_reason="OPEN",
        return_pct=(last.close / entry - 1) * 100,
        hold_minutes=held,
        is_open=True,
    )


def simulate(variant: Variant, bars_by_symbol: dict[str, list[Bar]]) -> list[Trade]:
    """All trades for one variant, honouring one-position-per-symbol and the daily cap."""
    candidates: list[Trade] = []
    for symbol, bars in bars_by_symbol.items():
        for signal_index in _signal_indices(bars, variant):
            entry_index = signal_index + 1
            if entry_index >= len(bars):
                continue
            signal_day = _local(bars[signal_index].timestamp).date()
            if _local(bars[entry_index].timestamp).date() != signal_day:
                continue
            candidates.append(_walk_forward(bars, entry_index, variant))
    candidates.sort(key=lambda trade: trade.entry_time)

    accepted: list[Trade] = []
    free_at: dict[str, datetime | None] = {}
    per_day: dict[date, int] = defaultdict(int)
    for trade in candidates:
        day = _local(trade.entry_time).date()
        if per_day[day] >= variant.max_trades_per_day:
            continue
        busy_until = free_at.get(trade.symbol)
        if trade.symbol in free_at and (busy_until is None or trade.entry_time < busy_until):
            continue
        per_day[day] += 1
        free_at[trade.symbol] = trade.exit_time
        accepted.append(trade)
    return accepted


# --------------------------------------------------------------------- statistics


def _bootstrap_lower_bound(values: list[float], alpha: float) -> float | None:
    """One-sided lower confidence bound on the mean, by bootstrap. Seeded: reproducible."""
    if len(values) < 2:
        return None
    rng = random.Random(1337)
    n = len(values)
    means = sorted(mean(rng.choices(values, k=n)) for _ in range(BOOTSTRAP_SAMPLES))
    return means[max(0, int(alpha * BOOTSTRAP_SAMPLES) - 1)]


def summarize(trades: list[Trade], *, alpha: float = 0.05) -> dict[str, Any]:
    returns = [t.return_pct for t in trades]
    if not trades:
        return {"trades": 0}
    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r <= 0]
    ordered = sorted(trades, key=lambda t: t.entry_time)
    cumulative = peak = drawdown = 0.0
    for trade in ordered:
        cumulative += trade.return_pct
        peak = max(peak, cumulative)
        drawdown = max(drawdown, peak - cumulative)
    middle = len(ordered) // 2
    first, second = ordered[:middle], ordered[middle:]
    by_symbol: dict[str, list[float]] = defaultdict(list)
    exits: dict[str, int] = defaultdict(int)
    for trade in trades:
        by_symbol[trade.symbol].append(trade.return_pct)
        exits[trade.exit_reason] += 1
    lower = _bootstrap_lower_bound(returns, alpha)
    return {
        "trades": len(trades),
        "open_trades": sum(t.is_open for t in trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1),
        "mean_return_pct": round(mean(returns), 4),
        "median_return_pct": round(median(returns), 4),
        "total_return_pct": round(sum(returns), 2),
        "profit_factor": (
            round(sum(wins) / abs(sum(losses)), 3) if losses and sum(losses) < 0 else None
        ),
        "max_drawdown_pct": round(drawdown, 2),
        "avg_hold_minutes": round(mean(t.hold_minutes for t in trades), 1),
        "mean_ci_lower_pct": round(lower, 4) if lower is not None else None,
        "ci_alpha": round(alpha, 4),
        "first_half_mean_pct": round(mean(t.return_pct for t in first), 4) if first else None,
        "second_half_mean_pct": round(mean(t.return_pct for t in second), 4) if second else None,
        "exits": dict(sorted(exits.items())),
        "by_symbol": {
            symbol: {"trades": len(vals), "mean_return_pct": round(mean(vals), 4)}
            for symbol, vals in sorted(by_symbol.items())
        },
    }


NULL_DRAWS = 20


def matched_random_excess(
    trades: list[Trade], bars_by_symbol: dict[str, list[Bar]], variant: Variant
) -> list[float]:
    """Per-trade return minus the average of random same-symbol, same-day entries.

    The null uses identical exit rules and entry window, so market drift, overnight gaps
    and simulator costs cancel out. What is left is the value of *when* the rule enters.
    Seeded and deterministic.
    """
    start, end = variant.entry_start, variant.entry_end
    stamps = {symbol: [bar.timestamp for bar in bars] for symbol, bars in bars_by_symbol.items()}
    rng = random.Random(4242)
    excess: list[float] = []
    for trade in trades:
        bars = bars_by_symbol[trade.symbol]
        day = _local(trade.entry_time).date()
        pool = [
            index
            for index in range(len(bars))
            if _local(bars[index].timestamp).date() == day
            and start <= _local(bars[index].timestamp).time() <= end
            and index != bisect_left(stamps[trade.symbol], trade.entry_time)
        ]
        if len(pool) < 3:
            continue
        draws = [
            _walk_forward(bars, rng.choice(pool), variant).return_pct for _ in range(NULL_DRAWS)
        ]
        excess.append(trade.return_pct - mean(draws))
    return excess


def verdict(stats: dict[str, Any], baseline: dict[str, Any] | None) -> str:
    """Decision label. Only EVIDENCE_STRONG may ever justify a human promoting a variant."""
    n = int(stats.get("trades", 0))
    if n < MIN_TRADES_FOR_VERDICT:
        return "INSUFFICIENT_DATA"
    mean_return = float(stats["mean_return_pct"])
    lower = stats.get("mean_ci_lower_pct")
    halves = (stats.get("first_half_mean_pct"), stats.get("second_half_mean_pct"))
    excess_lower = stats.get("excess_ci_lower_pct")
    if lower is not None and lower > 0 and all(h is not None and h > 0 for h in halves):
        # Profitable on its own; it must also beat random entries with the same exits,
        # otherwise it is just riding the market (or the exit rule), not the signal.
        if excess_lower is not None and excess_lower > 0:
            return "EVIDENCE_STRONG"
        return "PROFITABLE_BUT_NOT_BEATING_RANDOM"
    if mean_return <= 0:
        return "NO_EDGE"
    if baseline is not None and baseline.get("trades"):
        if mean_return > float(baseline["mean_return_pct"]):
            return "PROMISING_UNPROVEN"
        return "NO_IMPROVEMENT"
    return "PROMISING_UNPROVEN"


# --------------------------------------------------------------------- orchestration


def run_experiments(
    experiments: ExperimentsFile, bars_by_symbol: dict[str, list[Bar]]
) -> dict[str, Any]:
    """Run baseline + every variant. The multiple-comparison correction is applied here."""
    variants = [experiments.baseline, *experiments.variants]
    alpha = 0.05 / max(1, len(experiments.variants))
    results: dict[str, Any] = {}
    baseline_stats: dict[str, Any] | None = None
    for variant in variants:
        trades = simulate(variant, bars_by_symbol)
        stats = summarize(trades, alpha=alpha)
        if trades:
            excess = matched_random_excess(trades, bars_by_symbol, variant)
            if excess:
                excess_lower = _bootstrap_lower_bound(excess, alpha)
                stats["excess_vs_random_mean_pct"] = round(mean(excess), 4)
                stats["excess_ci_lower_pct"] = (
                    round(excess_lower, 4) if excess_lower is not None else None
                )
                stats["random_entry_mean_pct"] = round(stats["mean_return_pct"] - mean(excess), 4)
        if variant is experiments.baseline:
            baseline_stats = stats
        results[variant.name] = {
            "description": variant.description,
            "params": json.loads(variant.model_dump_json()),
            "stats": stats,
            "verdict": (
                "BASELINE" if variant is experiments.baseline else verdict(stats, baseline_stats)
            ),
        }
    all_bars = [bar for bars in bars_by_symbol.values() for bar in bars]
    days = {_local(bar.timestamp).date() for bar in all_bars}
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "data": {
            "symbols": sorted(bars_by_symbol),
            "bars": len(all_bars),
            "trading_days": len(days),
            "first_day": min(days).isoformat() if days else None,
            "last_day": max(days).isoformat() if days else None,
        },
        "alpha_per_variant": round(alpha, 4),
        "results": results,
    }


# ----------------------------------------------------------------- AI decision value


def ai_decision_value(
    database: Path,
    bars_by_symbol: dict[str, list[Bar]],
    baseline: Variant,
    *,
    since: str | None = None,
) -> dict[str, Any]:
    """Did the AI's ENTER choices beat the triggers it declined?

    Every TRIGGERED event with an AI decision is replayed as a hypothetical entry on the
    next bar with the baseline exit rules. ENTER decisions are compared with WAIT/REJECT.
    EXIT decisions are ignored (they manage an existing position, not an entry).
    Caveat: scheduled-lane triggers can cluster, so samples are correlated.
    """
    if not database.exists():
        return {"status": "no_database"}
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            "SELECT t.correlation_id, t.payload_json, d.payload_json "
            "FROM audit_log t JOIN audit_log d "
            "  ON d.correlation_id = t.correlation_id AND d.event_type = 'AI_DECISION' "
            "WHERE t.event_type = 'TRIGGERED' AND (? IS NULL OR t.created_at >= ?)",
            (since, since),
        ).fetchall()
    finally:
        connection.close()

    index_by_symbol = {
        symbol: [bar.timestamp for bar in bars] for symbol, bars in bars_by_symbol.items()
    }
    groups: dict[str, list[float]] = {"ENTER": [], "SKIP": []}
    for _, raw_event, raw_decision in rows:
        try:
            event = json.loads(raw_event)
            decision_payload = json.loads(raw_decision)
            decision = decision_payload.get("decision")
            symbol = event["snapshot"]["symbol"]
            stamp = datetime.fromisoformat(
                str(event["snapshot"]["market_timestamp"]).replace("Z", "+00:00")
            )
        except (ValueError, KeyError, TypeError):
            continue
        if decision == "EXIT" or symbol not in bars_by_symbol:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        position = bisect_left(index_by_symbol[symbol], stamp) + 1
        bars = bars_by_symbol[symbol]
        if position >= len(bars):
            continue
        variant = baseline
        recorded_stop = None
        recorded_target = None
        if decision == "ENTER":
            hold = decision_payload.get("expected_hold_minutes")
            if isinstance(hold, int) and hold > 0:
                from trading.hold_policy import min_agent_hold_minutes

                variant = baseline.model_copy(
                    update={"max_hold_minutes": max(hold, min_agent_hold_minutes(stamp))}
                )
            raw_stop = decision_payload.get("stop_price")
            raw_target = decision_payload.get("take_profit_price")
            if isinstance(raw_stop, int | float) and raw_stop > 0:
                recorded_stop = float(raw_stop)
            if isinstance(raw_target, int | float) and raw_target > 0:
                recorded_target = float(raw_target)
        trade = _walk_forward(
            bars,
            position,
            variant,
            stop_price=recorded_stop,
            take_profit_price=recorded_target,
        )
        groups["ENTER" if decision == "ENTER" else "SKIP"].append(trade.return_pct)

    def describe(values: list[float]) -> dict[str, Any]:
        return {
            "n": len(values),
            "mean_return_pct": round(mean(values), 4) if values else None,
            "win_rate_pct": (
                round(sum(v > 0 for v in values) / len(values) * 100, 1) if values else None
            ),
        }

    enter, skip = groups["ENTER"], groups["SKIP"]
    advantage = None
    lower = None
    if len(enter) >= 2 and len(skip) >= 2:
        advantage = round(mean(enter) - mean(skip), 4)
        rng = random.Random(1337)
        diffs = sorted(
            mean(rng.choices(enter, k=len(enter))) - mean(rng.choices(skip, k=len(skip)))
            for _ in range(BOOTSTRAP_SAMPLES)
        )
        lower = round(diffs[int(0.05 * BOOTSTRAP_SAMPLES) - 1], 4)
    return {
        "status": "ok",
        "enter": describe(enter),
        "skip": describe(skip),
        "ai_advantage_mean_pct": advantage,
        "ai_advantage_ci_lower_pct": lower,
        "reading": (
            "AI_ADDS_VALUE"
            if lower is not None and lower > 0
            else "NO_PROVEN_AI_VALUE"
            if advantage is not None
            else "INSUFFICIENT_DATA"
        ),
        "caveat": (
            "ENTER replays use the recorded expected_hold_minutes, the live hold floor, "
            "and the stop and target recorded on that decision when both are present. "
            "Older ENTER decisions without those prices use the baseline stop and no "
            "take-profit. SKIP replays use the baseline hold. Scheduled-lane triggers "
            "are clustered."
        ),
    }
