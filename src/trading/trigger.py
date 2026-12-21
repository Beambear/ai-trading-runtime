"""Edge-triggered VWAP reclaim detector with cooldown and daily limits."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from trading.models import MarketSnapshot, TriggerEvent


@dataclass
class TriggerState:
    active: bool = False
    fired_at: datetime | None = None
    day: str = ""
    count: int = 0


@dataclass
class VwapReclaimTrigger:
    strategy_id: str = "spy_vwap_reclaim"
    min_volume_ratio: float = 1.4
    cooldown_seconds: int = 300
    max_triggers_per_day: int = 2
    use_market_clock: bool = False
    state: dict[str, TriggerState] = field(default_factory=dict)

    def evaluate(self, snapshot: MarketSnapshot) -> TriggerEvent | None:
        now = snapshot.market_timestamp if self.use_market_clock else datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        symbol_state = self.state.setdefault(snapshot.symbol, TriggerState())
        day = now.date().isoformat()
        if symbol_state.day != day:
            symbol_state.day = day
            symbol_state.count = 0
            symbol_state.active = False

        matched = (
            snapshot.crossed_above_vwap
            and snapshot.higher_low_confirmed
            and snapshot.volume_ratio is not None
            and snapshot.volume_ratio >= self.min_volume_ratio
        )
        edge = matched and not symbol_state.active
        symbol_state.active = matched

        cooldown_active = (
            symbol_state.fired_at is not None
            and now - symbol_state.fired_at < timedelta(seconds=self.cooldown_seconds)
        )
        if not edge or cooldown_active or symbol_state.count >= self.max_triggers_per_day:
            return None

        symbol_state.fired_at = now
        symbol_state.count += 1
        event_id = str(uuid4())
        return TriggerEvent(
            event_id=event_id,
            trigger_id=f"{self.strategy_id}:{snapshot.symbol}:{symbol_state.count}",
            strategy_id=self.strategy_id,
            created_at=now,
            snapshot=snapshot,
            reason_codes=["VWAP_RECLAIM", "HIGHER_LOW", "VOLUME_CONFIRMATION"],
        )
