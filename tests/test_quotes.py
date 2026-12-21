from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trading.indicators import build_snapshot
from trading.live import _spread_pct
from trading.models import Bar, MarketSnapshot
from trading.quotes import sanitize_top_of_book
from trading.scheduled import snapshot_from_bars


def test_sanitize_keeps_tight_book_near_last() -> None:
    assert sanitize_top_of_book(183.65, 183.75, 183.70) == (183.65, 183.75)


def test_sanitize_drops_stale_iex_wide_bid() -> None:
    # Today's PLTR-shaped distortion: last prints near 184 while bid is stuck ~174.
    assert sanitize_top_of_book(174.13, 186.43, 183.90) == (None, None)


def test_sanitize_drops_crossed_or_invalid_books() -> None:
    assert sanitize_top_of_book(10.0, 9.0, 9.5) == (None, None)
    assert sanitize_top_of_book(None, 10.0, 9.5) == (None, None)
    assert sanitize_top_of_book(9.0, None, 9.5) == (None, None)


def test_spread_pct_ignores_distorted_quote() -> None:
    snapshot = MarketSnapshot(
        symbol="PLTR",
        market_timestamp=datetime.now(UTC),
        observed_at=datetime.now(UTC),
        last=183.9,
        bid=174.13,
        ask=186.43,
    )
    assert _spread_pct(snapshot) is None


def test_spread_pct_reports_tight_book() -> None:
    snapshot = MarketSnapshot(
        symbol="PLTR",
        market_timestamp=datetime.now(UTC),
        observed_at=datetime.now(UTC),
        last=183.7,
        bid=183.65,
        ask=183.75,
    )
    mid = (183.65 + 183.75) / 2
    assert _spread_pct(snapshot) == pytest.approx(abs(183.75 - 183.65) / mid * 100)


def test_build_snapshot_clears_distorted_bid_ask() -> None:
    start = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)
    bars = [
        Bar(
            symbol="PLTR",
            timestamp=start + timedelta(minutes=index),
            open=183.0,
            high=184.0,
            low=182.5,
            close=183.5 + index * 0.1,
            volume=1000,
            bid=174.13,
            ask=186.43,
        )
        for index in range(4)
    ]
    snapshot = build_snapshot(bars)
    assert snapshot.bid is None
    assert snapshot.ask is None
    assert snapshot.last == bars[-1].close


def test_snapshot_from_single_bar_also_sanitizes() -> None:
    bar = Bar(
        symbol="PLTR",
        timestamp=datetime.now(UTC),
        open=183.0,
        high=184.0,
        low=182.5,
        close=183.9,
        volume=500,
        bid=174.13,
        ask=186.43,
    )
    snapshot = snapshot_from_bars([bar])
    assert snapshot is not None
    assert snapshot.bid is None
    assert snapshot.ask is None
