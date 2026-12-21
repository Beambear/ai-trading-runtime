"""Top-of-book helpers for sparse feeds such as Alpaca IEX.

IEX is a single-exchange tape. Quotes can freeze for minutes while trades print
elsewhere, so a bar's close can sit far from a still-attached bid/ask. Those
quotes are not usable for spread gates or limit pricing.
"""

from __future__ import annotations


def sanitize_top_of_book(
    bid: float | None,
    ask: float | None,
    last: float,
    *,
    max_side_vs_last_pct: float = 1.5,
) -> tuple[float | None, float | None]:
    """Keep bid/ask only when both sides sit near the latest trade.

    A crossed or one-sided stale book (e.g. bid 5% below last while ask is live)
    returns ``(None, None)`` so callers fall back to last/close.
    """
    if bid is None or ask is None or last <= 0:
        return None, None
    if bid <= 0 or ask <= 0 or ask < bid:
        return None, None
    bid_gap = abs(last - bid) / last * 100
    ask_gap = abs(ask - last) / last * 100
    if bid_gap > max_side_vs_last_pct or ask_gap > max_side_vs_last_pct:
        return None, None
    return bid, ask
