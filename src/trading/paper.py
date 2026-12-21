"""Deterministic, restart-safe paper position manager."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from trading.hold_policy import min_agent_hold_minutes
from trading.models import Bar, MarketSnapshot, PaperPosition, TradingDecision, TriggerEvent
from trading.settings import RiskSettings
from trading.store import AuditStore, PaperPositionConflict


class PaperBroker:
    def __init__(
        self,
        store: AuditStore,
        rules: RiskSettings,
        *,
        hold_mode: bool = False,
    ) -> None:
        self.store = store
        self.rules = rules
        self.zone = ZoneInfo(rules.paper_timezone)
        self.hold_mode = hold_mode

    def open(
        self,
        event: TriggerEvent,
        decision: TradingDecision,
        snapshot: MarketSnapshot,
    ) -> PaperPosition | None:
        assert decision.quantity is not None
        assert decision.max_limit_price is not None
        entry_price = snapshot.ask or snapshot.last
        next_extra_run = getattr(decision, "next_extra_run", None)
        review_delay = (
            next_extra_run.delay_minutes
            if next_extra_run is not None and next_extra_run.enabled
            else None
        )
        expected_hold = getattr(decision, "expected_hold_minutes", None)
        if self.hold_mode and expected_hold is not None:
            expected_hold = max(int(expected_hold), min_agent_hold_minutes(event.created_at))
        chosen_stop = getattr(decision, "stop_price", None)
        chosen_target = getattr(decision, "take_profit_price", None)
        if chosen_stop is not None and chosen_target is not None:
            if not (chosen_stop < entry_price < chosen_target):
                self.store.append(
                    "PAPER_ENTRY_REJECTED",
                    event.event_id,
                    {
                        "code": "STOP_TARGET_NOT_AROUND_ENTRY",
                        "symbol": decision.symbol,
                        "entry_price": entry_price,
                        "stop_price": chosen_stop,
                        "take_profit_price": chosen_target,
                    },
                )
                return None
            stop_price = float(chosen_stop)
            take_profit_price = float(chosen_target)
        elif self.hold_mode:
            self.store.append(
                "PAPER_ENTRY_REJECTED",
                event.event_id,
                {"code": "STOP_TARGET_MISSING", "symbol": decision.symbol},
            )
            return None
        else:
            stop_price = entry_price * (1 - self.rules.paper_stop_loss_pct / 100)
            take_profit_price = entry_price * (1 + self.rules.paper_take_profit_pct / 100)
        review_reason = next_extra_run.reason if next_extra_run is not None else ""
        exit_plan = review_reason
        if expected_hold is not None:
            exit_plan = f"expected_hold_minutes={expected_hold}; {review_reason}".strip()
        position = PaperPosition(
            position_id=event.event_id,
            symbol=decision.symbol,
            quantity=decision.quantity,
            entry_price=entry_price,
            stop_price=stop_price,
            take_profit_price=take_profit_price,
            opened_at=snapshot.market_timestamp,
            max_holding_minutes=self.rules.paper_max_holding_minutes,
            exit_plan=exit_plan[:1000],
            next_review_at=(
                event.created_at + timedelta(minutes=review_delay)
                if review_delay is not None
                else None
            ),
            expected_hold_minutes=expected_hold,
        )
        try:
            self.store.open_paper_position(position.model_dump(mode="json"))
        except PaperPositionConflict as exc:
            self.store.append(
                "PAPER_ENTRY_REJECTED",
                event.event_id,
                {
                    "code": "OPEN_POSITION_EXISTS",
                    "symbol": position.symbol,
                    "existing_position_id": str(exc),
                    "attempted_position_id": position.position_id,
                },
            )
            return None
        self.store.append("PAPER_POSITION_OPENED", event.event_id, position)
        if not position.exit_plan.strip():
            # Audit missing planning evidence without changing execution or review timing.
            missing_fields = ["exit_plan"]
            if position.next_review_at is None:
                missing_fields.append("next_review_at")
            self.store.append(
                "PAPER_EXIT_PLAN_INCOMPLETE",
                event.event_id,
                {
                    "code": "EXIT_PLAN_MISSING",
                    "lane": "paper",
                    "position_id": position.position_id,
                    "symbol": position.symbol,
                    "missing_fields": missing_fields,
                    "expected_hold_minutes": expected_hold,
                    "next_review_at": (
                        position.next_review_at.isoformat() if position.next_review_at else None
                    ),
                    "disposition": "OPENED_UNCHANGED",
                },
            )
        self.store.append(
            "PAPER_FILL",
            event.event_id,
            {
                "action": "OPEN",
                "symbol": position.symbol,
                "quantity": position.quantity,
                "fill_price": position.entry_price,
            },
        )
        return position

    def _close(
        self,
        position: PaperPosition,
        *,
        exit_price: float,
        closed_at: str,
        exit_reason: str,
        correlation_id: str,
    ) -> str:
        realized_pnl = (exit_price - position.entry_price) * position.quantity
        self.store.close_paper_position(
            position.position_id,
            exit_price=exit_price,
            closed_at=closed_at,
            exit_reason=exit_reason,
            realized_pnl=realized_pnl,
        )
        self.store.append(
            "PAPER_POSITION_CLOSED",
            correlation_id,
            {
                "position_id": position.position_id,
                "symbol": position.symbol,
                "quantity": position.quantity,
                "entry_price": position.entry_price,
                "exit_price": exit_price,
                "exit_reason": exit_reason,
                "realized_pnl": realized_pnl,
                "closed_at": closed_at,
            },
        )
        self.store.append(
            "PAPER_FILL",
            correlation_id,
            {
                "action": "CLOSE",
                "position_id": position.position_id,
                "symbol": position.symbol,
                "quantity": position.quantity,
                "fill_price": exit_price,
            },
        )
        return position.position_id

    def close_from_decision(
        self,
        event: TriggerEvent,
        decision: TradingDecision,
        snapshot: MarketSnapshot,
    ) -> str:
        for raw in self.store.open_paper_positions():
            if raw["symbol"] != decision.symbol:
                continue
            position = PaperPosition.model_validate(raw)
            if self.hold_mode and not self._hold_elapsed(position, event.created_at):
                self.store.append(
                    "PAPER_EXIT_DEFERRED",
                    event.event_id,
                    {
                        "position_id": position.position_id,
                        "symbol": position.symbol,
                        "reason": "HOLD_NOT_ELAPSED",
                        "expected_hold_minutes": position.expected_hold_minutes,
                    },
                )
                return position.position_id
            return self._close(
                position,
                exit_price=snapshot.bid or snapshot.last,
                closed_at=snapshot.market_timestamp.isoformat(),
                exit_reason="AI_EXIT",
                correlation_id=event.event_id,
            )
        raise RuntimeError(f"no open paper position for {decision.symbol}")

    def flatten_due(
        self,
        when: datetime,
        *,
        last_prices: dict[str, float] | None = None,
    ) -> list[str]:
        """Close leftover paper positions if paper_flat_time is configured.

        When paper_flat_time is null, equities may be held; stop/target/AI_EXIT still apply.
        """
        if self.rules.paper_flat_time is None:
            return []
        moment = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
        local = moment.astimezone(self.zone)
        if local.time() < self.rules.paper_flat_time:
            return []
        closed: list[str] = []
        prices = last_prices or {}
        for raw in self.store.open_paper_positions():
            position = PaperPosition.model_validate(raw)
            exit_price = prices.get(position.symbol, position.entry_price)
            closed.append(
                self._close(
                    position,
                    exit_price=exit_price,
                    closed_at=moment.isoformat(),
                    exit_reason="PAPER_FLAT_TIME",
                    correlation_id=position.position_id,
                )
            )
        return closed

    def manage_exits(self, bar: Bar) -> list[str]:
        closed: list[str] = []
        for raw in self.store.open_paper_positions():
            if raw["symbol"] != bar.symbol:
                continue
            position = PaperPosition.model_validate(raw)
            exit_reason: str | None = None
            exit_price: float | None = None

            # If stop and target occur in one bar, assume the adverse path first.
            if bar.low <= position.stop_price:
                exit_reason = "STOP_LOSS"
                exit_price = min(bar.open, position.stop_price)
            elif bar.high >= position.take_profit_price:
                exit_reason = "TAKE_PROFIT"
                exit_price = max(bar.open, position.take_profit_price)
            elif self.hold_mode and self._hold_elapsed(position, bar.timestamp):
                exit_reason = "HOLD_ELAPSED"
                exit_price = bar.close

            if exit_reason is None or exit_price is None:
                continue
            closed.append(
                self._close(
                    position,
                    exit_price=exit_price,
                    closed_at=bar.timestamp.isoformat(),
                    exit_reason=exit_reason,
                    correlation_id=position.position_id,
                )
            )
        closed.extend(self.flatten_due(bar.timestamp, last_prices={bar.symbol: bar.close}))
        return closed

    def _hold_elapsed(self, position: PaperPosition, now: datetime) -> bool:
        minutes = position.expected_hold_minutes
        if minutes is None:
            return False
        opened = position.opened_at
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=UTC)
        moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
        return moment >= opened + timedelta(minutes=minutes)
