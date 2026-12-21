"""Deterministic indicators. No model calls belong in this module."""

from __future__ import annotations

from trading.models import Bar, MarketSnapshot
from trading.quotes import sanitize_top_of_book


def session_vwap(bars: list[Bar]) -> float:
    weighted = sum(((bar.high + bar.low + bar.close) / 3) * bar.volume for bar in bars)
    volume = sum(bar.volume for bar in bars)
    if volume <= 0:
        raise ValueError("VWAP requires positive session volume")
    return weighted / volume


def volume_ratio(bars: list[Bar], lookback: int = 20) -> float:
    if len(bars) < 2:
        return 0.0
    previous = bars[-(lookback + 1) : -1]
    average = sum(bar.volume for bar in previous) / len(previous)
    return bars[-1].volume / average if average > 0 else 0.0


def higher_low_confirmed(bars: list[Bar]) -> bool:
    if len(bars) < 4:
        return False
    first_swing = min(bar.low for bar in bars[-4:-2])
    second_swing = min(bar.low for bar in bars[-2:])
    return second_swing > first_swing and bars[-1].close > bars[-2].close


def build_snapshot(bars: list[Bar]) -> MarketSnapshot:
    if len(bars) < 2:
        raise ValueError("at least two bars are required")
    current_vwap = session_vwap(bars)
    previous_vwap = session_vwap(bars[:-1])
    current = bars[-1]
    previous = bars[-2]
    bid, ask = sanitize_top_of_book(current.bid, current.ask, current.close)
    return MarketSnapshot(
        symbol=current.symbol,
        market_timestamp=current.timestamp,
        observed_at=current.received_at or current.timestamp,
        last=current.close,
        bid=bid,
        ask=ask,
        vwap=current_vwap,
        volume_ratio=volume_ratio(bars),
        higher_low_confirmed=higher_low_confirmed(bars),
        crossed_above_vwap=previous.close <= previous_vwap and current.close > current_vwap,
        above_vwap=current.close > current_vwap,
    )
