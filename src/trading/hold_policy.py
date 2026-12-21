"""Live hold-clock bounds shared by the trader and the decision prompt."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

# Live hold floor by Pacific trading day: 60 minutes before MIN_HOLD_30_FROM,
# then 30 minutes.
LEGACY_MIN_AGENT_HOLD_MINUTES = 60
MIN_AGENT_HOLD_MINUTES = 30
MIN_HOLD_30_FROM = date(2026, 12, 21)
# First hold plus any extension, counted from the buy. 48 hours.
MAX_AGENT_HOLD_MINUTES = 2880


def min_agent_hold_minutes(moment: datetime | date | None = None) -> int:
    """Minimum live hold for the Pacific trading day of moment."""
    if moment is None:
        local_day = datetime.now(PACIFIC).date()
    elif isinstance(moment, datetime):
        aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=PACIFIC)
        local_day = aware.astimezone(PACIFIC).date()
    else:
        local_day = moment
    if local_day >= MIN_HOLD_30_FROM:
        return MIN_AGENT_HOLD_MINUTES
    return LEGACY_MIN_AGENT_HOLD_MINUTES
