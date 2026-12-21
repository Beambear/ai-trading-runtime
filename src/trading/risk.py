"""Hard risk checks that cannot be modified or bypassed by the AI response."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from trading.models import (
    DecisionType,
    MarketSnapshot,
    RiskDecision,
    RiskStatus,
    Side,
    TradingDecision,
)
from trading.session import entry_watchlist_reasons
from trading.settings import RiskSettings, SystemSettings


class RiskEngine:
    def __init__(
        self,
        root: Path,
        system: SystemSettings,
        rules: RiskSettings,
        *,
        use_market_clock: bool = False,
    ) -> None:
        self.root = root
        self.system = system
        self.rules = rules
        self.use_market_clock = use_market_clock

    def _session_label(self, when: datetime) -> str:
        local = when.astimezone(ZoneInfo("America/Los_Angeles"))
        minutes = local.hour * 60 + local.minute
        if minutes < 6 * 60 + 30:
            return "premarket"
        if minutes < 13 * 60:
            return "regular"
        return "after_hours"

    def check(
        self,
        decision: TradingDecision,
        snapshot: MarketSnapshot,
        *,
        open_positions: int = 0,
        trades_today: int = 0,
        realized_pnl_today: float = 0.0,
        expected_strategy_id: str | None = None,
    ) -> RiskDecision:
        reasons: list[str] = []
        kill_switch = self.root / self.rules.kill_switch_file
        now = snapshot.market_timestamp if self.use_market_clock else datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)

        if self.system.environment != "paper":
            reasons.append("LIVE_MODE_DISABLED_IN_MVP")
        if kill_switch.exists() and decision.decision is DecisionType.ENTER:
            reasons.append("KILL_SWITCH_ACTIVE")
        if decision.decision not in {DecisionType.ENTER, DecisionType.EXIT}:
            reasons.append("NO_TRADE_DECISION")
        if not self.rules.allow_any_symbol and decision.symbol not in self.rules.allowed_symbols:
            reasons.append("SYMBOL_NOT_ALLOWED")
        if decision.symbol != snapshot.symbol:
            reasons.append("SYMBOL_MISMATCH")
        if expected_strategy_id is not None and decision.strategy_id != expected_strategy_id:
            reasons.append("STRATEGY_MISMATCH")
        observed_at = snapshot.observed_at
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=UTC)
        snapshot_age = max(0.0, (now - observed_at).total_seconds())
        if snapshot_age > self.rules.max_quote_age_seconds:
            # EXIT is still allowed on a slightly stale quote: being unable to close is
            # worse than waiting for a fresher print. ENTER stays strict.
            if decision.decision is DecisionType.ENTER:
                reasons.append("STALE_MARKET_SNAPSHOT")
        # DECISION_EXPIRED used to compare wall-clock now against snapshot.observed_at.
        # That incorrectly counted Codex latency (~45-75s) as "decision age" and rejected
        # fresh EXIT intents. Data freshness is STALE_MARKET_SNAPSHOT above; once Codex
        # returns, execution is immediate, so a separate expiry gate is not needed.

        local_now = now.astimezone(ZoneInfo(self.rules.paper_timezone))
        if (
            decision.decision is DecisionType.ENTER
            and local_now.time() >= self.rules.paper_entry_end_time
        ):
            reasons.append("OUTSIDE_PAPER_ENTRY_WINDOW")

        if decision.decision is DecisionType.ENTER:
            reasons.extend(
                entry_watchlist_reasons(
                    self.root,
                    decision.symbol,
                    instrument="equity",
                    trading_day=local_now.date(),
                )
            )

        if decision.decision is DecisionType.ENTER:
            assert decision.quantity is not None
            assert decision.max_limit_price is not None
            if trades_today >= self.rules.max_trades_per_day:
                reasons.append("MAX_DAILY_TRADES")
            if realized_pnl_today <= -self.rules.max_daily_loss_usd:
                reasons.append("MAX_DAILY_LOSS")
            if decision.confidence < self.rules.min_entry_confidence:
                reasons.append("LOW_CONFIDENCE")
            if decision.side is not Side.BUY:
                reasons.append("SIDE_NOT_ALLOWED")
            executable_price = snapshot.ask or snapshot.last
            if decision.max_limit_price < executable_price:
                reasons.append("MARKET_ABOVE_LIMIT")
            if decision.max_limit_price > executable_price * 1.002:
                reasons.append("EXCESSIVE_LIMIT_SLIPPAGE")
            notional = decision.quantity * decision.max_limit_price
            if notional > self.rules.max_trade_notional_usd:
                reasons.append("MAX_TRADE_NOTIONAL")
        elif decision.decision is DecisionType.EXIT:
            assert decision.quantity is not None
            assert decision.max_limit_price is not None
            if open_positions <= 0:
                reasons.append("NO_OPEN_POSITION")
            if decision.side is not Side.SELL:
                reasons.append("SIDE_NOT_ALLOWED")
            if decision.quantity != 1:
                reasons.append("EXIT_QUANTITY_MISMATCH")
            executable_price = snapshot.bid or snapshot.last
            if decision.max_limit_price > executable_price:
                reasons.append("MARKET_BELOW_EXIT_LIMIT")
            if decision.max_limit_price < executable_price * 0.998:
                reasons.append("EXCESSIVE_EXIT_SLIPPAGE")

        status = RiskStatus.REJECTED if reasons else RiskStatus.APPROVED_PAPER
        return RiskDecision(
            status=status,
            reason_codes=reasons or ["ALL_CHECKS_PASSED"],
            snapshot_age_seconds=round(snapshot_age, 3),
            age_basis="observed_at",
            max_quote_age_seconds=float(self.rules.max_quote_age_seconds),
            market_timestamp=snapshot.market_timestamp,
            observed_at=snapshot.observed_at,
            trading_session=self._session_label(now),
        )
