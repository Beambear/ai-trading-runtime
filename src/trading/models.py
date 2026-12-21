"""Validated facts and decisions used across the trading runtime."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Bar(StrictModel):
    symbol: str
    timestamp: datetime
    received_at: datetime | None = None
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    volume: float = Field(ge=0)
    bid: float | None = Field(default=None, gt=0)
    ask: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_ohlc(self) -> Bar:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("OHLC values are inconsistent")
        if self.low > self.high:
            raise ValueError("low cannot exceed high")
        return self


class MarketSnapshot(StrictModel):
    symbol: str
    market_timestamp: datetime
    observed_at: datetime
    last: float = Field(gt=0)
    bid: float | None = Field(default=None, gt=0)
    ask: float | None = Field(default=None, gt=0)
    vwap: float | None = Field(default=None, gt=0)
    volume_ratio: float | None = Field(default=None, ge=0)
    higher_low_confirmed: bool = False
    crossed_above_vwap: bool = False
    above_vwap: bool = False

    @property
    def age_seconds(self) -> float:
        now = datetime.now(UTC)
        observed = self.observed_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        return max(0.0, (now - observed.astimezone(UTC)).total_seconds())


class TriggerEvent(StrictModel):
    event_id: str
    trigger_id: str
    strategy_id: str
    created_at: datetime
    snapshot: MarketSnapshot
    reason_codes: list[str]


class DecisionType(StrEnum):
    ENTER = "ENTER"
    EXIT = "EXIT"
    WAIT = "WAIT"
    REJECT = "REJECT"


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class TradingDecision(StrictModel):
    decision: DecisionType
    confidence: float = Field(ge=0, le=1)
    strategy_id: str
    symbol: str
    side: Side | None = None
    quantity: int | None = Field(default=None, gt=0)
    max_limit_price: float | None = Field(default=None, gt=0)
    valid_for_seconds: int = Field(default=30, gt=0, le=300)
    reason_codes: list[str] = Field(default_factory=list)
    thesis: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def validate_enter_fields(self) -> TradingDecision:
        if self.decision in {DecisionType.ENTER, DecisionType.EXIT}:
            required = (self.side, self.quantity, self.max_limit_price)
            if any(value is None for value in required):
                raise ValueError(
                    f"{self.decision.value} requires side, quantity, and max_limit_price"
                )
        return self


class ExtraInvocationRequest(StrictModel):
    enabled: bool
    delay_minutes: int | None = Field(default=None, ge=1, le=29)
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def validate_delay(self) -> ExtraInvocationRequest:
        if self.enabled and self.delay_minutes is None:
            raise ValueError("enabled extra invocation requires delay_minutes")
        if not self.enabled and self.delay_minutes is not None:
            raise ValueError("disabled extra invocation requires null delay_minutes")
        return self


class ScheduledTradingDecision(TradingDecision):
    next_extra_run: ExtraInvocationRequest
    # How long the live position is held. The live account sells when this elapses.
    # A later EXIT may sell sooner. Paper does not force-close on this timer.
    # Cap is 48 hours wall-clock; live sells when this elapses.
    expected_hold_minutes: int | None = Field(default=None, ge=1, le=2880)
    # Chosen on ENTER. Live and paper sell the long at these absolute prices.
    stop_price: float | None = Field(default=None, gt=0)
    take_profit_price: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_entry_review(self) -> ScheduledTradingDecision:
        if self.decision is DecisionType.ENTER and not self.next_extra_run.enabled:
            raise ValueError("scheduled ENTER requires a subsequent position review")
        if self.decision is DecisionType.ENTER and self.expected_hold_minutes is None:
            raise ValueError("scheduled ENTER requires expected_hold_minutes")
        if self.decision is DecisionType.ENTER:
            if self.stop_price is None or self.take_profit_price is None:
                raise ValueError("scheduled ENTER requires stop_price and take_profit_price")
            if self.max_limit_price is not None and not (
                self.stop_price < self.max_limit_price < self.take_profit_price
            ):
                raise ValueError(
                    "ENTER requires stop_price below max_limit_price and take_profit_price above it"
                )
        elif self.stop_price is not None or self.take_profit_price is not None:
            raise ValueError("stop_price and take_profit_price are only set on ENTER")
        return self


class HoldExtensionDecision(StrictModel):
    """The one review at the end of a live position's first holding period."""

    extend: bool
    # Further minutes to hold, counted from the review. Ignored when extend is false.
    expected_hold_minutes_extend: int | None = Field(default=None, ge=1, le=2880)
    # New exit levels for the renewed hold. Required when extend is true.
    stop_price: float | None = Field(default=None, gt=0)
    take_profit_price: float | None = Field(default=None, gt=0)
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def validate_minutes(self) -> HoldExtensionDecision:
        if self.extend and self.expected_hold_minutes_extend is None:
            raise ValueError("extend=true requires expected_hold_minutes_extend")
        if self.extend:
            if self.stop_price is None or self.take_profit_price is None:
                raise ValueError("extend=true requires stop_price and take_profit_price")
            if not self.stop_price < self.take_profit_price:
                raise ValueError("stop_price must be below take_profit_price")
        elif (
            self.expected_hold_minutes_extend is not None
            or self.stop_price is not None
            or self.take_profit_price is not None
        ):
            raise ValueError(
                "extend=false requires null hold minutes, stop_price, and take_profit_price"
            )
        return self


class RiskStatus(StrEnum):
    APPROVED_PAPER = "APPROVED_PAPER"
    REJECTED = "REJECTED"


class RiskDecision(StrictModel):
    status: RiskStatus
    reason_codes: list[str]
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    snapshot_age_seconds: float | None = None
    age_basis: str | None = None
    max_quote_age_seconds: float | None = None
    market_timestamp: datetime | None = None
    observed_at: datetime | None = None
    trading_session: str | None = None


class PaperPosition(StrictModel):
    position_id: str
    symbol: str
    quantity: int = Field(gt=0)
    entry_price: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    take_profit_price: float = Field(gt=0)
    opened_at: datetime
    max_holding_minutes: int = Field(gt=0)
    exit_plan: str = Field(default="", max_length=1000)
    next_review_at: datetime | None = None
    # AI estimate only; never drives a deterministic exit.
    expected_hold_minutes: int | None = Field(default=None, ge=1, le=2880)
