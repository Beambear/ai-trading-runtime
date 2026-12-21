"""Live Robinhood access through the Codex CLI's authenticated MCP session.

The MCP server holds the only usable OAuth session, and it is reachable solely
through ``codex exec``. That makes every broker round trip cost roughly 45-75
seconds, so the live runtime uses this adapter only for state reconciliation and
order placement. Price monitoring runs off the local Alpaca stream.

Codex is a transport here, not a decision maker: Python computes every order
parameter, and every placement is confirmed by reading the order back from the
broker before the runtime treats it as filled.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from trading.codex_adapter import CodexAdapter, CodexError


class BrokerError(RuntimeError):
    pass


WORKING_ORDER_STATES = ("queued", "unconfirmed", "confirmed", "partially_filled")


@dataclass(frozen=True)
class OrderResult:
    ok: bool
    order_id: str | None
    state: str | None
    filled_quantity: float
    average_price: float
    error: str | None

    @property
    def filled(self) -> bool:
        return self.ok and self.filled_quantity > 0

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> OrderResult:
        return cls(
            ok=bool(payload.get("ok")),
            order_id=payload.get("order_id"),
            state=payload.get("state"),
            filled_quantity=float(payload.get("filled_quantity") or 0.0),
            average_price=float(payload.get("average_price") or 0.0),
            error=payload.get("error"),
        )


class RobinhoodBroker:
    def __init__(
        self,
        adapter: CodexAdapter,
        *,
        account_number: str,
        verify_attempts: int = 5,
        verify_delay_seconds: int = 10,
    ) -> None:
        self.adapter = adapter
        self.account_number = account_number
        self.verify_attempts = verify_attempts
        self.verify_delay_seconds = verify_delay_seconds

    def account_state(self) -> dict[str, Any]:
        payload = self.adapter.broker_account_state(self.account_number)
        if not payload.get("ok"):
            raise BrokerError(f"Broker state read failed: {payload.get('error')}")
        if payload.get("account_number") != self.account_number:
            raise BrokerError("Broker state returned a different account than requested")
        if not payload.get("agentic_allowed"):
            raise BrokerError("Account is not agentic-accessible; refusing to trade it")
        return payload

    def find_long_option(
        self,
        symbol: str,
        *,
        option_type: Literal["call", "put"] = "call",
        max_premium_usd: float,
        min_delta: float,
        max_delta: float,
        min_volume: int,
        max_spread_pct: float,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        payload = self.adapter.select_option_candidate(
            account_number=self.account_number,
            symbol=symbol,
            option_type=option_type,
            max_premium_usd=max_premium_usd,
            min_delta=min_delta,
            max_delta=max_delta,
            min_volume=min_volume,
            max_spread_pct=max_spread_pct,
            timeout_seconds=timeout_seconds,
        )
        # Always return the payload so callers can persist failure_items on !ok.
        if not isinstance(payload, dict):
            raise BrokerError("Option candidate response must be an object")
        return payload

    def _order_prompt(self, action: str, arguments: dict[str, Any]) -> str:
        """Build a placement prompt that leaves Codex no parameter discretion."""
        return f"""
Use only the robinhood-trading MCP server to execute one pre-computed order.

You are a transport, not an advisor. Do NOT recompute, round, resize, second-guess,
or "improve" any argument. Do NOT place any order other than the single call below.
The operator has already authorised this exact order, so skip review_* entirely.

Call {action} exactly once with exactly these arguments:
{json.dumps(arguments, indent=2, sort_keys=True)}

Then confirm the outcome:
- Call {"get_equity_orders" if "equity" in action else "get_option_orders"} for
  account_number {self.account_number} and locate the order whose id matches the
  placement response (fall back to matching ref_id {arguments.get("ref_id")}).
- Report its state, cumulative filled quantity, and average fill price.

Return JSON matching the schema:
- ok=true only when the placement call succeeded AND you read the order back.
- order_id is the broker order id, or null when placement failed.
- state is the order state from the read-back.
- filled_quantity is shares for equity or contracts for options; 0 when unfilled.
- average_price is the average fill price per share or per contract; 0 when unfilled.
- error is null on success, otherwise a concise reason.

If the placement call is rejected, do not retry it. Report ok=false with the
broker's rejection message in error.
""".strip()

    def _place(self, action: str, arguments: dict[str, Any]) -> OrderResult:
        payload = self.adapter.place_order(self._order_prompt(action, arguments))
        result = OrderResult.from_payload(payload)
        if result.filled or not result.order_id or result.state not in WORKING_ORDER_STATES:
            return result
        equity = "equity" in action
        for _ in range(max(0, self.verify_attempts - 1)):
            time.sleep(self.verify_delay_seconds)
            result = OrderResult.from_payload(
                self.adapter.read_order_status(
                    self.account_number,
                    result.order_id,
                    equity=equity,
                )
            )
            if result.filled or result.state not in WORKING_ORDER_STATES:
                return result
        return result

    def buy_equity_notional(self, symbol: str, dollar_amount: float) -> OrderResult:
        """Buy fractional shares for a dollar notional.

        Fractional orders are market/regular-hours only, so they cannot carry a
        resting stop. Exits are driven by the runtime instead.
        """
        if dollar_amount <= 0:
            raise BrokerError("Equity notional must be positive")
        return self._place(
            "place_equity_order",
            {
                "account_number": self.account_number,
                "symbol": symbol,
                "side": "buy",
                "type": "market",
                "dollar_amount": f"{dollar_amount:.2f}",
                "time_in_force": "gfd",
                "market_hours": "regular_hours",
                "ref_id": str(uuid.uuid4()),
            },
        )

    def sell_equity_quantity(self, symbol: str, quantity: float) -> OrderResult:
        if quantity <= 0:
            raise BrokerError("Equity sell quantity must be positive")
        return self._place(
            "place_equity_order",
            {
                "account_number": self.account_number,
                "symbol": symbol,
                "side": "sell",
                "type": "market",
                "quantity": f"{quantity:.6f}",
                "time_in_force": "gfd",
                "market_hours": "regular_hours",
                "ref_id": str(uuid.uuid4()),
            },
        )

    def buy_option_to_open(
        self,
        option_id: str,
        contracts: int,
        limit_price: float,
    ) -> OrderResult:
        """Buy to open with a marketable limit, capping the premium actually paid."""
        if contracts < 1:
            raise BrokerError("Option contract count must be at least 1")
        if limit_price <= 0:
            raise BrokerError("Option limit price must be positive")
        return self._place(
            "place_option_order",
            {
                "account_number": self.account_number,
                "legs": [
                    {
                        "option_id": option_id,
                        "side": "buy",
                        "position_effect": "open",
                        "ratio_quantity": 1,
                    }
                ],
                "type": "limit",
                "quantity": str(contracts),
                "price": f"{limit_price:.2f}",
                "time_in_force": "gfd",
                "market_hours": "regular_hours",
                "ref_id": str(uuid.uuid4()),
            },
        )

    def sell_option_to_close(
        self,
        option_id: str,
        contracts: int,
        *,
        order_type: Literal["market", "limit", "stop_market"] = "market",
        limit_price: float | None = None,
        stop_price: float | None = None,
        time_in_force: str = "gfd",
    ) -> OrderResult:
        """Sell to close a long option.

        ``stop_market`` rests at the broker, which is the only downside protection
        that survives this process dying or a 45-second MCP round trip.
        """
        if contracts < 1:
            raise BrokerError("Option contract count must be at least 1")
        arguments: dict[str, Any] = {
            "account_number": self.account_number,
            "legs": [
                {
                    "option_id": option_id,
                    "side": "sell",
                    "position_effect": "close",
                    "ratio_quantity": 1,
                }
            ],
            "type": order_type,
            "quantity": str(contracts),
            "time_in_force": time_in_force,
            "market_hours": "regular_hours",
            "ref_id": str(uuid.uuid4()),
        }
        if order_type == "limit":
            if limit_price is None:
                raise BrokerError("Limit sell requires a limit price")
            arguments["price"] = f"{limit_price:.2f}"
        elif order_type == "stop_market":
            if stop_price is None:
                raise BrokerError("Stop sell requires a stop price")
            arguments["stop_price"] = f"{stop_price:.2f}"
        return self._place("place_option_order", arguments)


def codex_broker(
    root: Path,
    *,
    account_number: str,
    model: str | None,
    reasoning_effort: str | None,
    timeout_seconds: int,
    verify_attempts: int,
    verify_delay_seconds: int,
) -> RobinhoodBroker:
    adapter = CodexAdapter(
        root,
        model=model,
        timeout_seconds=timeout_seconds,
        reasoning_effort=reasoning_effort,
    )
    return RobinhoodBroker(
        adapter,
        account_number=account_number,
        verify_attempts=verify_attempts,
        verify_delay_seconds=verify_delay_seconds,
    )


__all__ = [
    "BrokerError",
    "CodexError",
    "OrderResult",
    "RobinhoodBroker",
    "codex_broker",
    "WORKING_ORDER_STATES",
]
