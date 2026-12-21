"""Real-money runtime for the Robinhood agentic account.

Split of responsibilities, forced by a 45-75 second broker round trip:

* Prices come from the local Alpaca JSONL feed, so stop and target evaluation is
  immediate and free.
* The broker is touched only to reconcile state and to send orders.
* Option downside protection rests at the broker as a stop_market sell-to-close, so
  it survives this process dying.

The broker is treated as the source of truth for positions. Local rows exist for
cost basis and audit, and any divergence is logged and resolved in the broker's
favour rather than silently trusted.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from trading.broker import BrokerError, OrderResult, RobinhoodBroker
from trading.codex_adapter import CodexError
from trading.hold_policy import MAX_AGENT_HOLD_MINUTES, min_agent_hold_minutes
from trading.live_risk import LiveAccountFacts, LiveIntent, LiveRiskEngine, LiveVerdict
from trading.models import (
    Bar,
    DecisionType,
    HoldExtensionDecision,
    MarketSnapshot,
    ScheduledTradingDecision,
)
from trading.quotes import sanitize_top_of_book
from trading.resilience import BrokerLink
from trading.scheduled import load_session_bars, snapshot_from_bars
from trading.settings import LiveSettings
from trading.store import AuditStore
from trading.trigger import VwapReclaimTrigger


def _normalize_failure_items(raw: Any) -> list[dict[str, str]]:
    """Coerce candidate failure_items into a list of {code, detail} dicts."""
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            cleaned.append({"code": "OTHER", "detail": item.strip()[:400]})
            continue
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "OTHER").strip() or "OTHER"
        detail = str(item.get("detail") or "").strip()
        if not detail:
            detail = code
        cleaned.append({"code": code[:80], "detail": detail[:400]})
    return cleaned


def _exit_unfilled_payload(
    position: LivePosition,
    *,
    reason: str,
    request: dict[str, Any],
    result: OrderResult | None,
    error: str | None = None,
    attempt_count: int = 1,
) -> dict[str, Any]:
    """Structured disposition for an exit that did not close local exposure."""
    state = result.state if result is not None else None
    order_id = result.order_id if result is not None else None
    result_error = result.error if result is not None else None
    combined_error = error or result_error
    if combined_error and order_id is None and state is None:
        disposition = "ORDER_NOT_PLACED"
    elif result is not None and not result.filled:
        disposition = "ORDER_UNFILLED_STILL_OPEN"
    else:
        disposition = "EXIT_FAILED_STILL_OPEN"
    return {
        "position_id": position.position_id,
        "instrument": position.instrument,
        "symbol": position.symbol,
        "option_id": position.option_id,
        "quantity": position.quantity,
        "entry_cost_usd": position.entry_cost_usd,
        "reason": reason,
        "order_id": order_id,
        "state": state,
        "error": combined_error,
        "request": request,
        "attempt_count": attempt_count,
        "retries_remaining": 0,
        "still_open": True,
        "disposition": disposition,
    }


@dataclass
class LivePosition:
    position_id: str
    instrument: str
    symbol: str
    quantity: float
    entry_price: float
    entry_cost_usd: float
    stop_price: float
    take_profit_price: float
    option_id: str | None = None
    option_description: str | None = None
    protective_order_id: str | None = None
    # Minutes granted at the first expiry, and the price at that expiry.
    hold_extend_minutes: int | None = None
    hold_first_expiry_price: float | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> LivePosition:
        extend = row.get("hold_extend_minutes")
        first_price = row.get("hold_first_expiry_price")
        return cls(
            position_id=row["position_id"],
            instrument=row["instrument"],
            symbol=row["symbol"],
            quantity=float(row["quantity"]),
            entry_price=float(row["entry_price"]),
            entry_cost_usd=float(row["entry_cost_usd"]),
            stop_price=float(row["stop_price"]),
            take_profit_price=float(row["take_profit_price"]),
            option_id=row.get("option_id"),
            option_description=row.get("option_description"),
            protective_order_id=row.get("protective_order_id"),
            hold_extend_minutes=int(extend) if extend is not None else None,
            hold_first_expiry_price=float(first_price) if first_price is not None else None,
        )


class LiveTrader:
    def __init__(
        self,
        *,
        root: Path,
        settings: LiveSettings,
        store: AuditStore,
        broker: RobinhoodBroker,
        risk: LiveRiskEngine,
        feed: Path,
        recent_bars: int = 500,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
        extend_decider: Callable[[dict[str, Any]], HoldExtensionDecision] | None = None,
    ) -> None:
        self.root = root
        self.settings = settings
        self.store = store
        self.broker = broker
        self.risk = risk
        self.feed = feed
        self.recent_bars = recent_bars
        # Asks the agent once, at a hold's first expiry, whether to keep holding.
        # Without it (or with hold_extend_enabled off) the first expiry sells.
        self.extend_decider = extend_decider
        # Single clock for risk windows, quote age, and timestamps, so a replay or a
        # test evaluates the same gates the live session does.
        self.now_fn = now_fn
        # Authoritative reconcile (or an exit rejection) can prove a local OPEN row
        # no longer exists at the broker — e.g. a resting protective option stop
        # filled while we were offline. Suppress further close attempts and sync
        # the local row so flat-time cannot spam LIVE_EXIT_UNFILLED.
        self._broker_absent_position_ids: set[str] = set()
        self._absence_streak: dict[str, int] = {}
        self._untracked_streak: dict[str, int] = {}

    # -- state -----------------------------------------------------------

    def snapshot(
        self,
        now: datetime | None = None,
        *,
        instrument: str | None = "equity",
    ) -> MarketSnapshot | None:
        from trading.session import load_day_watch_entries, load_day_watchlist

        moment = now or self.now_fn()
        local_day = self.risk.local_day(moment)
        # Prefer focus-compatible names for the caller's instrument (probe = equity).
        # Fall back to the full day list, then the configured pin.
        candidates: list[str] = []
        if instrument in {"equity", "option"}:
            filtered = load_day_watchlist(
                self.risk.root,
                local_day,
                instrument=instrument,  # type: ignore[arg-type]
            )
            if filtered is not None:
                candidates = list(filtered)
        if not candidates:
            entries = load_day_watch_entries(self.risk.root, local_day)
            if entries:
                candidates = [entry.symbol for entry in entries]
        if not candidates:
            candidates = [self.settings.symbol]
        for symbol in candidates:
            bars = load_session_bars(
                self.feed,
                symbol=symbol,
                local_day=local_day,
                timezone=self.settings.timezone,
                limit=self.recent_bars,
            )
            snap = snapshot_from_bars(bars)
            if snap is not None:
                return snap
        return None

    def account_facts(
        self,
        broker_state: dict[str, Any],
        now: datetime | None = None,
    ) -> LiveAccountFacts:
        stats = self.store.live_stats(self.risk.local_day(now or self.now_fn()).isoformat())
        return LiveAccountFacts(
            cash=float(broker_state.get("cash") or 0.0),
            buying_power=float(broker_state.get("buying_power") or 0.0),
            unsettled_funds=float(broker_state.get("unsettled_funds") or 0.0),
            # Broker position count wins over the local table so a manual trade or a
            # partially recorded fill cannot let the runtime double up.
            open_positions=max(
                len(broker_state.get("equity_positions") or [])
                + len(broker_state.get("option_positions") or []),
                stats["open_positions"],
            ),
            entries_today=stats["entries_today"],
            option_entries_today=stats["option_entries_today"],
        )

    def _already_held(self, symbol: str, instrument: str, correlation_id: str) -> bool:
        """Never buy what a local open row already covers.

        The store allows one open row per (symbol, instrument). Buying anyway fills a real
        order and then fails to record it, which once killed the daemon with an untracked
        position. Checked before any order or option hunt.
        """
        for row in self.store.open_live_positions():
            if row["symbol"] == symbol and row["instrument"] == instrument:
                self.store.append(
                    "LIVE_ENTRY_SKIPPED",
                    correlation_id,
                    {
                        "reason": "ALREADY_HELD",
                        "symbol": symbol,
                        "instrument": instrument,
                        "position_id": row["position_id"],
                    },
                )
                return True
        return False

    def _persist_position(self, correlation_id: str, position: dict[str, Any]) -> bool:
        """Record a position; a conflict is logged, never allowed to crash the loop."""
        try:
            self.store.open_live_position(position)
        except sqlite3.IntegrityError as exc:
            self.store.append(
                "LIVE_POSITION_RECORD_CONFLICT",
                correlation_id,
                {"error": str(exc), "position": position},
            )
            return False
        return True

    # -- broker trust ----------------------------------------------------

    def validate_broker_state(self, state: dict[str, Any]) -> None:
        """Reject a read that cannot be our account. A bad read is worse than none.

        The state comes back through an LLM + MCP hop. A read for the wrong account,
        or with cash above max_plausible_cash_usd, is discarded.
        """
        problems: list[str] = []
        echoed = state.get("account_number")
        if echoed and str(echoed) != self.settings.account_number:
            problems.append("account_number does not match the configured account")
        cash = float(state.get("cash") or 0.0)
        if cash > self.settings.max_plausible_cash_usd:
            limit = self.settings.max_plausible_cash_usd
            problems.append(f"cash {cash:.2f} exceeds plausible maximum {limit:.2f}")
        if problems:
            raise BrokerError("implausible broker state: " + "; ".join(problems))

    def read_broker_state(self) -> dict[str, Any]:
        """The only way the live loop should fetch broker state."""
        state = self.broker.account_state()
        self.validate_broker_state(state)
        return state

    @staticmethod
    def _age_minutes(row: dict[str, Any], now: datetime) -> float:
        try:
            opened = datetime.fromisoformat(str(row["opened_at"]))
        except (KeyError, ValueError):
            return float("inf")
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=UTC)
        return (now - opened).total_seconds() / 60.0

    def reconcile(
        self,
        broker_state: dict[str, Any],
        correlation_id: str,
        marks: Mapping[str, float] | None = None,
    ) -> None:
        """Compare broker truth with local rows and act only on repeated evidence.

        * A local position the broker does not show is closed only after
          `absence_confirmations` consecutive reads, and only once it is older than
          `absence_grace_minutes`. One read is never enough.
        * A broker equity holding with no local row is adopted under the normal
          stop/target rules after `adopt_confirmations` consecutive reads.
        """
        now = self.now_fn()
        local = self.store.open_live_positions()
        state_is_authoritative = broker_state.get("ok") is True
        equity_state_complete = state_is_authoritative and isinstance(
            broker_state.get("equity_positions"), list
        )
        option_state_complete = state_is_authoritative and isinstance(
            broker_state.get("option_positions"), list
        )
        broker_equity = {
            str(item["symbol"]): float(item["quantity"])
            for item in broker_state.get("equity_positions") or []
        }
        broker_equity_cost = {
            str(item["symbol"]): float(item.get("average_buy_price") or 0.0)
            for item in broker_state.get("equity_positions") or []
        }
        broker_options = {
            str(item["option_id"]): float(item["quantity"])
            for item in broker_state.get("option_positions") or []
        }
        divergences: list[dict[str, Any]] = []
        confirmed_absent: set[str] = set()
        pending_absence: dict[str, int] = {}
        for row in local:
            position_id = str(row["position_id"])
            if row["instrument"] == "equity":
                held = broker_equity.get(row["symbol"], 0.0)
                state_complete = equity_state_complete
            else:
                held = broker_options.get(str(row["option_id"]), 0.0)
                state_complete = option_state_complete
            if abs(held - float(row["quantity"])) > 1e-6:
                divergences.append(
                    {
                        "position_id": position_id,
                        "instrument": row["instrument"],
                        "local_quantity": float(row["quantity"]),
                        "broker_quantity": held,
                    }
                )
            if held > 1e-6:
                self._absence_streak.pop(position_id, None)
                continue
            if not state_complete or float(row["quantity"]) <= 1e-6:
                continue
            if self._age_minutes(row, now) < self.settings.absence_grace_minutes:
                continue
            streak = self._absence_streak.get(position_id, 0) + 1
            self._absence_streak[position_id] = streak
            if streak >= self.settings.absence_confirmations:
                confirmed_absent.add(position_id)
            else:
                pending_absence[position_id] = streak

        untracked = [
            {"symbol": symbol, "quantity": quantity}
            for symbol, quantity in broker_equity.items()
            if not any(r["instrument"] == "equity" and r["symbol"] == symbol for r in local)
        ] + [
            {"option_id": option_id, "quantity": quantity}
            for option_id, quantity in broker_options.items()
            if not any(r["instrument"] == "option" and r["option_id"] == option_id for r in local)
        ]
        self.store.append(
            "LIVE_RECONCILE",
            correlation_id,
            {
                "local_open": len(local),
                "broker_equity_positions": broker_equity,
                "broker_option_positions": broker_options,
                "divergences": divergences,
                "untracked_broker_positions": untracked,
                "cash": broker_state.get("cash"),
                "buying_power": broker_state.get("buying_power"),
                "unsettled_funds": broker_state.get("unsettled_funds"),
                "absence_pending": pending_absence,
                "absence_confirmed": sorted(confirmed_absent),
            },
        )
        for position_id in sorted(confirmed_absent):
            row = next(r for r in local if str(r["position_id"]) == position_id)
            self._close_broker_absent_position(
                row,
                correlation_id=correlation_id,
                mark=(marks or {}).get(str(row["symbol"])),
            )
            self._absence_streak.pop(position_id, None)
        self._broker_absent_position_ids |= confirmed_absent

        if self.settings.adopt_untracked_equity and equity_state_complete:
            self._adopt_untracked_equity(
                local,
                broker_equity,
                broker_equity_cost,
                marks or {},
                correlation_id=correlation_id,
            )

    def _adopt_untracked_equity(
        self,
        local: list[dict[str, Any]],
        broker_equity: dict[str, float],
        broker_cost: dict[str, float],
        marks: Mapping[str, float],
        *,
        correlation_id: str,
    ) -> list[str]:
        """Put real, unmanaged equity holdings under stop/target management.

        Adoption must never itself trigger a sale. A holding that is already far below
        its cost would be stopped out on the very next bar if the stop were measured
        from cost, which silently turns a bookkeeping fix into a real-money decision.
        So the stop is `stop%` below the less favourable of cost and the current mark,
        and the target `target%` above the more favourable. Without a mark (no bar seen
        for the symbol yet) adoption waits.
        """
        tracked = {r["symbol"] for r in local if r["instrument"] == "equity"}
        seen: set[str] = set()
        adopted: list[str] = []
        for symbol, quantity in broker_equity.items():
            cost = broker_cost.get(symbol, 0.0)
            if symbol in tracked or quantity <= 1e-9 or cost <= 0:
                continue
            if quantity * cost < self.settings.adopt_min_notional_usd:
                continue
            seen.add(symbol)
            streak = self._untracked_streak.get(symbol, 0) + 1
            self._untracked_streak[symbol] = streak
            mark = float(marks.get(symbol) or 0.0)
            if streak < self.settings.adopt_confirmations or mark <= 0:
                continue
            stop_reference = min(cost, mark)
            target_reference = max(cost, mark)
            position_id = str(uuid.uuid4())
            if not self._persist_position(
                correlation_id,
                {
                    "position_id": position_id,
                    "instrument": "equity",
                    "symbol": symbol,
                    "quantity": quantity,
                    "entry_price": cost,
                    "entry_cost_usd": round(cost * quantity, 4),
                    "stop_price": round(
                        stop_reference * (1 - self.settings.equity_stop_loss_pct / 100), 4
                    ),
                    "take_profit_price": round(
                        target_reference * (1 + self.settings.equity_take_profit_pct / 100), 4
                    ),
                    "opened_at": datetime.now(UTC).isoformat(),
                    "entry_order_id": None,
                    "exit_plan": "ADOPTED_FROM_BROKER: untracked holding; stop/target from mark",
                },
            ):
                continue
            self.store.append(
                "LIVE_POSITION_ADOPTED",
                correlation_id,
                {
                    "position_id": position_id,
                    "symbol": symbol,
                    "quantity": quantity,
                    "average_buy_price": cost,
                    "mark": mark,
                    "confirmations": streak,
                },
            )
            self._untracked_streak.pop(symbol, None)
            adopted.append(position_id)
        for symbol in list(self._untracked_streak):
            if symbol not in seen:
                del self._untracked_streak[symbol]
        return adopted

    # -- order plumbing --------------------------------------------------

    def _record(
        self,
        *,
        intent: str,
        instrument: str,
        position_id: str | None,
        request: dict[str, Any],
        result: OrderResult | None,
        error: str | None = None,
    ) -> str:
        order_ref = str(uuid.uuid4())
        self.store.record_live_order(
            order_ref=order_ref,
            position_id=position_id,
            instrument=instrument,
            intent=intent,
            submitted_at=datetime.now(UTC).isoformat(),
            request=request,
            order_id=result.order_id if result else None,
            state=result.state if result else None,
            filled_quantity=result.filled_quantity if result else 0.0,
            average_price=result.average_price if result else 0.0,
            error=error or (result.error if result else None),
        )
        return order_ref

    def _gate(
        self,
        intent: LiveIntent,
        facts: LiveAccountFacts,
        correlation_id: str,
    ) -> LiveVerdict:
        verdict = self.risk.check(intent, facts, now=self.now_fn())
        self.store.append(
            "LIVE_RISK",
            correlation_id,
            {
                "action": intent.action,
                "instrument": intent.instrument,
                "approved": verdict.approved,
                "reason_codes": verdict.reason_codes,
                "details": verdict.details,
                "intent": {
                    "notional_usd": intent.notional_usd,
                    "premium_per_contract": intent.premium_per_contract,
                    "contracts": intent.contracts,
                    "delta": intent.delta,
                    "volume": intent.volume,
                    "spread_pct": intent.spread_pct,
                    "quote_age_seconds": intent.quote_age_seconds,
                },
            },
        )
        return verdict

    # -- equity ----------------------------------------------------------

    def enter_equity(
        self,
        *,
        broker_state: dict[str, Any],
        snapshot: MarketSnapshot,
        correlation_id: str,
        notional_usd: float | None = None,
        exit_plan: str = "",
        stop_price: float | None = None,
        take_profit_price: float | None = None,
    ) -> str | None:
        symbol = snapshot.symbol
        if self._already_held(symbol, "equity", correlation_id):
            return None
        facts = self.account_facts(broker_state)
        budget = self.risk.equity_entry_notional(facts)
        amount = round(min(budget if notional_usd is None else notional_usd, budget), 2)
        spread_pct = _spread_pct(snapshot)
        intent = LiveIntent(
            action="ENTER",
            instrument="equity",
            symbol=symbol,
            notional_usd=amount,
            last_price=snapshot.last,
            spread_pct=spread_pct,
            quote_age_seconds=self._quote_age(snapshot),
        )
        if not self._gate(intent, facts, correlation_id).approved:
            return None

        request = {"symbol": symbol, "dollar_amount": amount, "side": "buy"}
        try:
            result = self.broker.buy_equity_notional(symbol, amount)
        except BrokerError as exc:
            self._record(
                intent="ENTER_EQUITY",
                instrument="equity",
                position_id=None,
                request=request,
                result=None,
                error=str(exc),
            )
            return None

        order_ref = self._record(
            intent="ENTER_EQUITY",
            instrument="equity",
            position_id=None,
            request=request,
            result=result,
        )
        if not result.filled:
            self.store.append(
                "LIVE_ENTRY_UNFILLED",
                correlation_id,
                {"order_ref": order_ref, "state": result.state, "error": result.error},
            )
            return None

        entry_price = result.average_price
        position_id = str(uuid.uuid4())
        if not self._persist_position(
            correlation_id,
            {
                "position_id": position_id,
                "instrument": "equity",
                "symbol": symbol,
                "quantity": result.filled_quantity,
                "entry_price": entry_price,
                "entry_cost_usd": round(entry_price * result.filled_quantity, 4),
                "stop_price": round(
                    stop_price
                    if stop_price is not None
                    else entry_price * (1 - self.settings.equity_stop_loss_pct / 100),
                    4,
                ),
                "take_profit_price": round(
                    take_profit_price
                    if take_profit_price is not None
                    else entry_price * (1 + self.settings.equity_take_profit_pct / 100),
                    4,
                ),
                "opened_at": datetime.now(UTC).isoformat(),
                "entry_order_id": result.order_id,
                "exit_plan": exit_plan,
            },
        ):
            return None
        self.store.append(
            "LIVE_ENTRY_FILLED",
            correlation_id,
            {
                "position_id": position_id,
                "instrument": "equity",
                "symbol": symbol,
                "quantity": result.filled_quantity,
                "entry_price": entry_price,
                "order_id": result.order_id,
            },
        )
        return position_id

    def enter_option(
        self,
        *,
        broker_state: dict[str, Any],
        snapshot: MarketSnapshot,
        correlation_id: str,
        option_type: Literal["call", "put"] = "call",
        exit_plan: str = "",
    ) -> str | None:
        """Buy one long option that clears live risk, then rest a broker stop."""
        if not self.settings.options_enabled:
            return None
        symbol = snapshot.symbol
        if self._already_held(symbol, "option", correlation_id):
            return None
        facts = self.account_facts(broker_state)
        budget = self.risk.option_premium_budget(facts)
        if budget <= 0:
            return None

        # Gate on underlying freshness BEFORE the slow MCP hunt so we do not burn
        # ~100s only to fail STALE_QUOTE afterward. Age is frozen at this moment;
        # option premium itself comes from live MCP quotes.
        signal_age = self._quote_age(snapshot)
        if signal_age > self.settings.max_quote_age_seconds:
            self.store.append(
                "LIVE_OPTION_SKIPPED",
                correlation_id,
                {
                    "symbol": symbol,
                    "reason": "STALE_QUOTE_PREFLIGHT",
                    "quote_age_seconds": signal_age,
                    "max_quote_age_seconds": self.settings.max_quote_age_seconds,
                },
            )
            return None

        selection_budget = int(self.settings.max_option_selection_seconds)
        started = self.now_fn()
        try:
            candidate = self.broker.find_long_option(
                symbol,
                option_type=option_type,
                max_premium_usd=budget,
                min_delta=self.settings.option_min_delta,
                max_delta=self.settings.option_max_delta,
                min_volume=self.settings.option_min_volume,
                max_spread_pct=self.settings.option_max_spread_pct,
                timeout_seconds=selection_budget,
            )
        except (BrokerError, CodexError) as exc:
            self.store.append(
                "LIVE_OPTION_CANDIDATE_FAILED",
                correlation_id,
                {
                    "symbol": symbol,
                    "error": str(exc),
                    "failure_items": [
                        {"code": "MCP_ERROR", "detail": str(exc)[:400]},
                    ],
                    "elapsed_seconds": (self.now_fn() - started).total_seconds(),
                },
            )
            return None

        elapsed = (self.now_fn() - started).total_seconds()
        if not candidate.get("ok"):
            failure_items = _normalize_failure_items(candidate.get("failure_items"))
            if not failure_items:
                failure_items = [
                    {
                        "code": "OTHER",
                        "detail": str(candidate.get("error") or "NO_CANDIDATE")[:400],
                    }
                ]
            self.store.append(
                "LIVE_OPTION_CANDIDATE_FAILED",
                correlation_id,
                {
                    "symbol": symbol,
                    "error": candidate.get("error") or "NO_CANDIDATE",
                    "failure_items": failure_items,
                    "elapsed_seconds": elapsed,
                    "screens": {
                        "max_premium_usd": budget,
                        "min_delta": self.settings.option_min_delta,
                        "max_delta": self.settings.option_max_delta,
                        "min_volume": self.settings.option_min_volume,
                        "max_spread_pct": self.settings.option_max_spread_pct,
                    },
                },
            )
            return None

        if elapsed > self.settings.max_option_selection_seconds:
            self.store.append(
                "LIVE_OPTION_SKIPPED",
                correlation_id,
                {
                    "symbol": symbol,
                    "reason": "OPTION_SELECTION_TOO_SLOW",
                    "failure_items": [
                        {
                            "code": "OTHER",
                            "detail": (
                                f"selection elapsed {elapsed:.1f}s > "
                                f"{self.settings.max_option_selection_seconds}s"
                            ),
                        }
                    ],
                    "elapsed_seconds": elapsed,
                    "max_option_selection_seconds": self.settings.max_option_selection_seconds,
                },
            )
            return None

        premium = float(candidate["premium"] or 0)
        contracts = 1
        intent = LiveIntent(
            action="ENTER",
            instrument="option",
            symbol=symbol,
            premium_per_contract=premium,
            contracts=contracts,
            last_price=snapshot.last,
            spread_pct=float(candidate.get("spread_pct") or 0),
            delta=float(candidate.get("delta") or 0),
            volume=int(candidate.get("volume") or 0),
            quote_age_seconds=signal_age,
        )
        if not self._gate(intent, facts, correlation_id).approved:
            return None

        option_id = str(candidate["option_id"])
        limit_price = round(premium * 1.02, 2)  # small cushion above ask
        request = {
            "option_id": option_id,
            "contracts": contracts,
            "limit_price": limit_price,
            "side": "buy_to_open",
        }
        try:
            result = self.broker.buy_option_to_open(option_id, contracts, limit_price)
        except BrokerError as exc:
            self._record(
                intent="ENTER_OPTION",
                instrument="option",
                position_id=None,
                request=request,
                result=None,
                error=str(exc),
            )
            return None

        order_ref = self._record(
            intent="ENTER_OPTION",
            instrument="option",
            position_id=None,
            request=request,
            result=result,
        )
        if not result.filled:
            self.store.append(
                "LIVE_ENTRY_UNFILLED",
                correlation_id,
                {"order_ref": order_ref, "state": result.state, "error": result.error},
            )
            return None

        entry_price = result.average_price
        position_id = str(uuid.uuid4())
        cost = round(entry_price * 100 * contracts, 4)
        stop_price = round(entry_price * (1 - self.settings.option_stop_loss_pct / 100), 4)
        take_profit = round(entry_price * (1 + self.settings.option_take_profit_pct / 100), 4)
        if not self._persist_position(
            correlation_id,
            {
                "position_id": position_id,
                "instrument": "option",
                "symbol": symbol,
                "option_id": option_id,
                "option_description": candidate.get("description") or "",
                "quantity": float(contracts),
                "entry_price": entry_price,
                "entry_cost_usd": cost,
                "stop_price": stop_price,
                "take_profit_price": take_profit,
                "opened_at": datetime.now(UTC).isoformat(),
                "entry_order_id": result.order_id,
                "exit_plan": exit_plan
                or f"{option_type} {candidate.get('expiration_date')} "
                f"{candidate.get('strike')}; broker stop + flat-time",
            },
        ):
            return None
        # Resting broker stop survives process death / MCP latency.
        try:
            stop = self.broker.sell_option_to_close(
                option_id,
                contracts,
                order_type="stop_market",
                stop_price=stop_price,
            )
            self._record(
                intent="PROTECTIVE_OPTION_STOP",
                instrument="option",
                position_id=position_id,
                request={"option_id": option_id, "stop_price": stop_price},
                result=stop,
            )
            if stop.order_id:
                self.store.set_live_protective_order(position_id, stop.order_id)
        except BrokerError as exc:
            self.store.append(
                "LIVE_OPTION_STOP_FAILED",
                correlation_id,
                {"position_id": position_id, "error": str(exc)},
            )

        self.store.append(
            "LIVE_ENTRY_FILLED",
            correlation_id,
            {
                "position_id": position_id,
                "instrument": "option",
                "symbol": symbol,
                "option_id": option_id,
                "quantity": contracts,
                "entry_price": entry_price,
                "order_id": result.order_id,
            },
        )
        return position_id

    @staticmethod
    def _broker_reports_position_gone(error: str | None) -> bool:
        text = (error or "").lower()
        needles = (
            "do not have enough shares",
            "not enough shares",
            "not enough contracts",
            "no position",
            "does not have a position",
        )
        return any(needle in text for needle in needles)

    def _protective_order_id_for(self, position_id: str) -> str | None:
        row = self.store.connection.execute(
            """
            SELECT protective_order_id FROM live_positions WHERE position_id=?
            """,
            (position_id,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        order = self.store.connection.execute(
            """
            SELECT order_id FROM live_orders
            WHERE position_id=? AND intent='PROTECTIVE_OPTION_STOP' AND order_id IS NOT NULL
            ORDER BY submitted_at DESC LIMIT 1
            """,
            (position_id,),
        ).fetchone()
        return str(order[0]) if order and order[0] else None

    def _close_broker_absent_position(
        self,
        row: dict[str, Any],
        *,
        correlation_id: str,
        error: str | None = None,
        mark: float | None = None,
    ) -> None:
        """Sync a local OPEN row that the broker no longer holds.

        Prefer the resting protective stop price for options (the usual cause).
        Equity absences use the latest mark when one exists, so the close is not
        booked as a zero-PnL scratch. Without a mark the close stays flat and the
        audit row says the PnL is unknown.
        """
        position_id = str(row["position_id"])
        self._broker_absent_position_ids.add(position_id)
        still_open = any(
            str(r["position_id"]) == position_id for r in self.store.open_live_positions()
        )
        if not still_open:
            return

        protective_order_id = self._protective_order_id_for(position_id)
        instrument = str(row["instrument"])
        quantity = float(row["quantity"])
        entry_cost = float(row["entry_cost_usd"])
        stop_price = float(row.get("stop_price") or 0.0)
        entry_price = float(row["entry_price"])

        if instrument == "option" and stop_price > 0:
            exit_price = stop_price
            contracts = max(1, int(quantity))
            proceeds = round(exit_price * 100 * contracts, 4)
            realized = round(proceeds - entry_cost, 4)
            reason = "BROKER_PROTECTIVE_STOP" if protective_order_id else "BROKER_ABSENT"
        elif mark is not None and mark > 0:
            exit_price = float(mark)
            proceeds = round(exit_price * quantity, 4)
            realized = round(proceeds - entry_cost, 4)
            reason = "BROKER_ABSENT"
            pnl_basis = "mark"
        else:
            exit_price = entry_price
            proceeds = round(entry_cost, 4)
            realized = 0.0
            reason = "BROKER_ABSENT"
            pnl_basis = "unknown_entry"

        disposition = {
            "position_id": position_id,
            "instrument": instrument,
            "symbol": row["symbol"],
            "option_id": row.get("option_id"),
            "local_quantity": quantity,
            "broker_quantity": 0.0,
            "exit_price": exit_price,
            "realized_pnl": realized,
            "exit_reason": reason,
            "protective_order_id": protective_order_id,
            "disposition": "LOCAL_CLOSED_BROKER_ABSENT",
            "pnl_basis": pnl_basis if instrument != "option" else "protective_or_entry",
        }
        if error:
            disposition["broker_error"] = error
        self.store.append("LIVE_LOCAL_POSITION_BROKER_ABSENT", correlation_id, disposition)
        self.store.close_live_position(
            position_id,
            exit_price=exit_price,
            exit_proceeds_usd=proceeds,
            closed_at=datetime.now(UTC).isoformat(),
            exit_reason=reason,
            exit_order_id=protective_order_id,
            realized_pnl=realized,
        )
        self.store.append(
            "LIVE_EXIT_FILLED",
            correlation_id,
            {
                "position_id": position_id,
                "instrument": instrument,
                "exit_price": exit_price,
                "realized_pnl": realized,
                "reason": reason,
                "source": "broker_absent_sync",
            },
        )

    def exit_option(
        self,
        position: LivePosition,
        *,
        reason: str,
        correlation_id: str,
    ) -> bool:
        if position.position_id in self._broker_absent_position_ids:
            return False
        if not position.option_id:
            return False
        contracts = max(1, int(position.quantity))
        request = {
            "option_id": position.option_id,
            "contracts": contracts,
            "side": "sell_to_close",
            "type": "market",
        }
        try:
            result = self.broker.sell_option_to_close(
                position.option_id,
                contracts,
                order_type="market",
            )
        except BrokerError as exc:
            self._record(
                intent="EXIT_OPTION",
                instrument="option",
                position_id=position.position_id,
                request=request,
                result=None,
                error=str(exc),
            )
            if self._broker_reports_position_gone(str(exc)):
                self._close_broker_absent_position(
                    {
                        "position_id": position.position_id,
                        "instrument": position.instrument,
                        "symbol": position.symbol,
                        "option_id": position.option_id,
                        "quantity": position.quantity,
                        "entry_price": position.entry_price,
                        "entry_cost_usd": position.entry_cost_usd,
                        "stop_price": position.stop_price,
                    },
                    correlation_id=correlation_id,
                    error=str(exc),
                )
                return True
            self.store.append(
                "LIVE_EXIT_UNFILLED",
                correlation_id,
                _exit_unfilled_payload(
                    position,
                    reason=reason,
                    request=request,
                    result=None,
                    error=str(exc),
                ),
            )
            return False

        self._record(
            intent="EXIT_OPTION",
            instrument="option",
            position_id=position.position_id,
            request=request,
            result=result,
        )
        if not result.filled:
            self.store.append(
                "LIVE_EXIT_UNFILLED",
                correlation_id,
                _exit_unfilled_payload(
                    position,
                    reason=reason,
                    request=request,
                    result=result,
                ),
            )
            return False

        proceeds = result.average_price * 100 * contracts
        realized = round(proceeds - position.entry_cost_usd, 4)
        self.store.close_live_position(
            position.position_id,
            exit_price=result.average_price,
            exit_proceeds_usd=round(proceeds, 4),
            closed_at=datetime.now(UTC).isoformat(),
            exit_reason=reason,
            exit_order_id=result.order_id,
            realized_pnl=realized,
        )
        self.store.append(
            "LIVE_EXIT_FILLED",
            correlation_id,
            {
                "position_id": position.position_id,
                "instrument": "option",
                "exit_price": result.average_price,
                "realized_pnl": realized,
                "reason": reason,
            },
        )
        return True

    def exit_equity(
        self,
        position: LivePosition,
        *,
        reason: str,
        correlation_id: str,
    ) -> bool:
        if position.position_id in self._broker_absent_position_ids:
            return False
        request = {
            "symbol": position.symbol,
            "quantity": position.quantity,
            "side": "sell",
            "type": "market",
        }
        try:
            result = self.broker.sell_equity_quantity(position.symbol, position.quantity)
        except BrokerError as exc:
            self._record(
                intent="EXIT_EQUITY",
                instrument="equity",
                position_id=position.position_id,
                request=request,
                result=None,
                error=str(exc),
            )
            if self._broker_reports_position_gone(str(exc)):
                self._close_broker_absent_position(
                    {
                        "position_id": position.position_id,
                        "instrument": position.instrument,
                        "symbol": position.symbol,
                        "option_id": position.option_id,
                        "quantity": position.quantity,
                        "entry_price": position.entry_price,
                        "entry_cost_usd": position.entry_cost_usd,
                        "stop_price": position.stop_price,
                    },
                    correlation_id=correlation_id,
                    error=str(exc),
                )
                return True
            self.store.append(
                "LIVE_EXIT_UNFILLED",
                correlation_id,
                _exit_unfilled_payload(
                    position,
                    reason=reason,
                    request=request,
                    result=None,
                    error=str(exc),
                ),
            )
            return False

        self._record(
            intent="EXIT_EQUITY",
            instrument="equity",
            position_id=position.position_id,
            request=request,
            result=result,
        )
        if not result.filled:
            self.store.append(
                "LIVE_EXIT_UNFILLED",
                correlation_id,
                _exit_unfilled_payload(
                    position,
                    reason=reason,
                    request=request,
                    result=result,
                ),
            )
            return False

        if result.filled_quantity + 1e-6 < position.quantity:
            sold_cost = position.entry_cost_usd * (result.filled_quantity / position.quantity)
            remaining_qty = round(position.quantity - result.filled_quantity, 6)
            remaining_cost = round(position.entry_cost_usd - sold_cost, 4)
            self.store.reduce_live_position(
                position.position_id,
                quantity=remaining_qty,
                entry_cost_usd=remaining_cost,
            )
            self.store.append(
                "LIVE_EXIT_PARTIAL",
                correlation_id,
                {
                    "position_id": position.position_id,
                    "symbol": position.symbol,
                    "filled_quantity": result.filled_quantity,
                    "remaining_quantity": remaining_qty,
                    "average_price": result.average_price,
                    "reason": reason,
                },
            )
            return False

        proceeds = result.average_price * result.filled_quantity
        realized = round(proceeds - position.entry_cost_usd, 4)
        self.store.close_live_position(
            position.position_id,
            exit_price=result.average_price,
            exit_proceeds_usd=round(proceeds, 4),
            closed_at=datetime.now(UTC).isoformat(),
            exit_reason=reason,
            exit_order_id=result.order_id,
            realized_pnl=realized,
        )
        self.store.append(
            "LIVE_EXIT_FILLED",
            correlation_id,
            {
                "position_id": position.position_id,
                "instrument": "equity",
                "exit_price": result.average_price,
                "realized_pnl": realized,
                "reason": reason,
            },
        )
        first_price = position.hold_first_expiry_price
        if first_price and (position.hold_extend_minutes or 0) > 0:
            # What the extension added or cost against selling at the first expiry.
            self.store.append(
                "LIVE_HOLD_EXTEND_RESULT",
                correlation_id,
                {
                    "position_id": position.position_id,
                    "symbol": position.symbol,
                    "extend_minutes": position.hold_extend_minutes,
                    "first_expiry_price": first_price,
                    "exit_price": result.average_price,
                    "extend_pnl_usd": round(
                        (result.average_price - first_price) * result.filled_quantity, 4
                    ),
                    "extend_return_pct": round((result.average_price / first_price - 1) * 100, 4),
                    "exit_reason": reason,
                },
            )
        return True

    # -- exits driven by local prices ------------------------------------

    def exit_reason_for(
        self,
        position: LivePosition,
        last_price: float,
        *,
        now: datetime | None = None,
    ) -> str | None:
        """Decide whether an open position should be closed, using local prices only."""
        if position.instrument == "equity" and self.settings.strategy == "hold":
            # Levels come from the ENTER that opened the lot. The hold clock still
            # sells if neither price is reached.
            if last_price <= position.stop_price:
                return "STOP_LOSS"
            if last_price >= position.take_profit_price:
                return "TAKE_PROFIT"
            return None
        if self.risk.must_flatten(position.instrument, now or self.now_fn()):
            return "FLAT_TIME"
        if position.instrument == "equity":
            if last_price <= position.stop_price:
                return "STOP_LOSS"
            if last_price >= position.take_profit_price:
                return "TAKE_PROFIT"
        return None

    def manage_open_positions(self, snapshot: MarketSnapshot, correlation_id: str) -> list[str]:
        closed: list[str] = []
        rows = self.store.open_live_positions()
        for row in rows:
            if row["instrument"] != "equity":
                continue
            if row["position_id"] in self._broker_absent_position_ids:
                continue
            due = self._agent_hold_due(row, snapshot, correlation_id)
            if due is None:
                continue
            reason, current = due
            position = LivePosition.from_row(current)
            if self.exit_equity(position, reason=reason, correlation_id=correlation_id):
                closed.append(position.position_id)
        for row in self.store.open_live_positions():
            if row["position_id"] in closed:
                continue
            position = LivePosition.from_row(row)
            if position.position_id in self._broker_absent_position_ids:
                continue
            if position.instrument == "option":
                # Broker resting stop covers downside. Local loop handles flat-time
                # and take-profit when we have an underlying bar for the symbol.
                if position.symbol != snapshot.symbol:
                    if self.risk.must_flatten("option"):
                        if self.exit_option(
                            position, reason="FLAT_TIME", correlation_id=correlation_id
                        ):
                            closed.append(position.position_id)
                    continue
                reason = self.exit_reason_for(position, snapshot.last)
                # For options, exit_reason_for only returns FLAT_TIME from must_flatten;
                # also take profit when underlying moved enough that premium mark is
                # unavailable — use entry take_profit on option premium mark if we had
                # one. Without live option marks, only enforce FLAT_TIME here.
                if reason == "FLAT_TIME" and self.exit_option(
                    position, reason=reason, correlation_id=correlation_id
                ):
                    closed.append(position.position_id)
                continue
            if position.symbol != snapshot.symbol:
                continue
            reason = self.exit_reason_for(position, snapshot.last)
            if reason and self.exit_equity(position, reason=reason, correlation_id=correlation_id):
                closed.append(position.position_id)
        return closed

    # -- agent hold expiry and the one extension review --------------------

    def _agent_hold_due(
        self,
        row: dict[str, Any],
        snapshot: MarketSnapshot,
        correlation_id: str,
    ) -> tuple[str, dict[str, Any]] | None:
        """The exit reason and current row when an agent hold should be sold now.

        Nothing happens outside the regular session: a fractional sell cannot execute
        there, and a price there is not one the position could have been sold at.
        """
        now = self.now_fn()
        if not first_hold_elapsed(row, now) or not self.risk.regular_session_open(now):
            return None
        decider = self.extend_decider
        if self._extension_pending(row) and decider is not None:
            row = self._review_hold_extension(row, snapshot, correlation_id, decider)
            now = self.now_fn()
        if not agent_hold_elapsed(row, now):
            return None
        extended = (row.get("hold_extend_minutes") or 0) > 0
        return ("HOLD_EXTEND_ELAPSED" if extended else "HOLD_ELAPSED"), row

    def _extension_pending(self, row: dict[str, Any]) -> bool:
        return self.settings.hold_extend_enabled and row.get("hold_extend_minutes") is None

    def _review_hold_extension(
        self,
        row: dict[str, Any],
        snapshot: MarketSnapshot,
        correlation_id: str,
        decider: Callable[[dict[str, Any]], HoldExtensionDecision],
    ) -> dict[str, Any]:
        """Ask the agent once whether to keep holding. Any failure sells, as before."""
        now = self.now_fn()
        symbol = str(row["symbol"])
        bars = load_session_bars(
            self.feed,
            symbol=symbol,
            local_day=self.risk.local_day(now),
            timezone=self.settings.timezone,
            limit=self.recent_bars,
        )
        mark = snapshot if snapshot.symbol == symbol else snapshot_from_bars(bars)
        minutes_held = (now - _aware(str(row["opened_at"]))).total_seconds() / 60
        remaining = MAX_AGENT_HOLD_MINUTES - int(minutes_held)
        skipped: str | None = None
        if mark is None:
            skipped = "NO_MARKET_DATA"
        elif self._quote_age(mark) > self.settings.max_quote_age_seconds:
            skipped = "STALE_MARKET_DATA"
        elif remaining < 1:
            skipped = "MAX_HOLD_REACHED"

        granted = 0
        requested: int | None = None
        reason = ""
        new_stop: float | None = None
        new_target: float | None = None
        first_price = (mark.bid or mark.last) if mark is not None else None
        if skipped is None and mark is not None:
            context = self._hold_extension_context(row, mark, bars, now, remaining)
            try:
                decision = decider(context)
            except Exception as exc:  # a failed review must not strand the position
                skipped = f"AI_FAILED: {str(exc)[:300]}"
            else:
                reason = decision.reason
                if decision.extend:
                    requested = int(decision.expected_hold_minutes_extend or 0)
                    granted = max(0, min(requested, remaining))
                    new_stop = decision.stop_price
                    new_target = decision.take_profit_price
                    protective = mark.bid or mark.last
                    executable = mark.ask or mark.last
                    if (
                        granted < 1
                        or new_stop is None
                        or new_target is None
                        or new_stop >= protective
                        or new_target <= executable
                    ):
                        skipped = "LEVELS_NOT_AROUND_PRICE"
                        granted = 0
                        new_stop = None
                        new_target = None

        decided_at = self.now_fn().isoformat()
        self.store.set_live_hold_extension(
            str(row["position_id"]),
            minutes=granted,
            decided_at=decided_at,
            first_expiry_price=first_price,
            reason=reason or (skipped or ""),
            stop_price=new_stop,
            take_profit_price=new_target,
        )
        entry_price = float(row["entry_price"])
        self.store.append(
            "LIVE_HOLD_EXTEND_DECISION",
            correlation_id,
            {
                "position_id": row["position_id"],
                "symbol": symbol,
                "first_hold_minutes": first_hold_minutes(row),
                "minutes_held": round(minutes_held, 1),
                "entry_price": entry_price,
                "first_expiry_price": first_price,
                "return_at_first_expiry_pct": (
                    round((first_price / entry_price - 1) * 100, 4) if first_price else None
                ),
                "extend": granted > 0,
                "requested_extend_minutes": requested,
                "expected_hold_minutes_extend": granted,
                "max_extend_minutes": max(remaining, 0),
                "previous_stop_price": row["stop_price"],
                "previous_take_profit_price": row["take_profit_price"],
                "stop_price": new_stop if granted > 0 else row["stop_price"],
                "take_profit_price": new_target if granted > 0 else row["take_profit_price"],
                "reason": reason,
                "skipped": skipped,
            },
        )
        updated = {
            **row,
            "hold_extend_minutes": granted,
            "hold_extend_decided_at": decided_at,
            "hold_first_expiry_price": first_price,
        }
        if granted > 0 and new_stop is not None and new_target is not None:
            updated["stop_price"] = new_stop
            updated["take_profit_price"] = new_target
        return updated

    def _hold_extension_context(
        self,
        row: dict[str, Any],
        mark: MarketSnapshot,
        bars: list[Bar],
        now: datetime,
        remaining: int,
    ) -> dict[str, Any]:
        from trading.session import day_session_guidance

        entry_price = float(row["entry_price"])
        price = mark.bid or mark.last
        return {
            "position": {
                "symbol": row["symbol"],
                "quantity": row["quantity"],
                "entry_price": entry_price,
                "stop_price": row["stop_price"],
                "take_profit_price": row["take_profit_price"],
                "opened_at": row["opened_at"],
                "first_hold_minutes": first_hold_minutes(row),
                "entry_plan": row.get("exit_plan"),
                "sell_price_now": price,
                "return_now_pct": round((price / entry_price - 1) * 100, 4),
            },
            "limits": {"max_extend_minutes": remaining},
            "clock": {
                "now_utc": now.isoformat(),
                "now_pacific": self.risk.local_now(now).isoformat(),
                "minutes_until_regular_close": self.risk.minutes_until_regular_close(now),
            },
            "market": {
                "snapshot": mark.model_dump(mode="json"),
                "recent_bars": [bar.model_dump(mode="json") for bar in bars[-60:]],
            },
            "pre_market_guidance": day_session_guidance(self.root, self.risk.local_day(now)),
        }

    def apply_agent_decision(
        self,
        decision: ScheduledTradingDecision,
        snapshot: MarketSnapshot,
        correlation_id: str,
        link: BrokerLink,
    ) -> None:
        """Carry one triggered-agent ENTER or EXIT onto the live account.

        The agent chooses the moment, expected_hold_minutes, stop_price, and
        take_profit_price. ETF lots are sold only when that ENTER has no other
        blocker and the account otherwise has nothing to spend.
        """
        if decision.decision is DecisionType.EXIT:
            self._exit_agent_position(decision.symbol, correlation_id)
            return
        if decision.decision is not DecisionType.ENTER or snapshot.symbol != decision.symbol:
            return
        snapshot = self._fresh_entry_snapshot(decision, snapshot, correlation_id)
        if snapshot is None:
            return
        state = link.fetch(stage="agent_entry", correlation_id=correlation_id)
        if state is None:
            return
        # Broker read is slow. Re-check the quote that will actually be bought.
        snapshot = self._fresh_entry_snapshot(decision, snapshot, correlation_id)
        if snapshot is None:
            return
        if self._entry_blocked_besides_cash(snapshot, state, correlation_id):
            return
        if self.risk.equity_entry_notional(self.account_facts(state)) <= 0:
            sold = _sell_etf_lots_for_hold(
                self,
                moment=self.now_fn(),
                correlation_id=correlation_id,
                allow_unnamed=True,
            )
            if sold:
                state = link.fetch(stage="agent_entry_funded", correlation_id=correlation_id)
                if state is None:
                    return
        reason = decision.next_extra_run.reason
        hold_minutes = max(
            int(decision.expected_hold_minutes or 0),
            min_agent_hold_minutes(self.now_fn()),
        )
        self.enter_equity(
            broker_state=state,
            snapshot=snapshot,
            correlation_id=correlation_id,
            exit_plan=(
                f"AGENT_HOLD expected_hold_minutes={hold_minutes}; "
                f"stop_price={decision.stop_price}; "
                f"take_profit_price={decision.take_profit_price}; {reason}"
            ),
            stop_price=decision.stop_price,
            take_profit_price=decision.take_profit_price,
        )

    def _exit_agent_position(self, symbol: str, correlation_id: str) -> bool:
        for row in self.store.open_live_positions():
            if row["instrument"] != "equity" or str(row["symbol"]).upper() != symbol.upper():
                continue
            if not str(row.get("exit_plan") or "").startswith("AGENT_HOLD"):
                continue
            # While the extension review is still owed, the live daemon decides at the
            # first expiry; an EXIT from here must not race it.
            pending = self._extension_pending(row)
            if pending or not agent_hold_elapsed(row, self.now_fn()):
                self.store.append(
                    "LIVE_EXIT_DEFERRED",
                    correlation_id,
                    {
                        "position_id": row["position_id"],
                        "symbol": row["symbol"],
                        "reason": "HOLD_EXTEND_PENDING" if pending else "HOLD_NOT_ELAPSED",
                        "exit_plan": row.get("exit_plan"),
                    },
                )
                return False
            return self.exit_equity(
                LivePosition.from_row(row),
                reason="AI_EXIT",
                correlation_id=correlation_id,
            )
        return False

    def _entry_blocked_besides_cash(
        self,
        snapshot: MarketSnapshot,
        broker_state: dict[str, Any],
        correlation_id: str,
    ) -> bool:
        """True when this entry would fail for a reason other than having no cash."""
        facts = self.account_facts(broker_state)
        # The smallest buy that could be placed, so only cash can fail this probe.
        probe_notional = max(self.settings.min_equity_notional_usd, 1.0)
        cap = self.settings.max_equity_notional_usd
        if cap is not None:
            probe_notional = min(cap, probe_notional)
        verdict = self._gate(
            LiveIntent(
                action="ENTER",
                instrument="equity",
                symbol=snapshot.symbol,
                notional_usd=probe_notional,
                last_price=snapshot.last,
                spread_pct=_spread_pct(snapshot),
                quote_age_seconds=self._quote_age(snapshot),
            ),
            facts,
            correlation_id,
        )
        return any(code not in _CASH_BLOCK for code in verdict.reason_codes)

    def _fresh_entry_snapshot(
        self,
        decision: ScheduledTradingDecision,
        snapshot: MarketSnapshot,
        correlation_id: str,
    ) -> MarketSnapshot | None:
        """Reload the latest bar and refuse a buy the decision price no longer supports."""
        from trading.settings import load_settings

        bars = load_session_bars(
            self.feed,
            symbol=decision.symbol,
            local_day=self.risk.local_day(self.now_fn()),
            timezone=self.settings.timezone,
            limit=max(self.recent_bars, 2),
        )
        fresh = snapshot_from_bars(bars) or snapshot
        try:
            _, risk_settings = load_settings(self.root)
            decision_max_age = float(risk_settings.max_quote_age_seconds)
        except (OSError, ValueError):
            decision_max_age = float(self.settings.max_quote_age_seconds)
        max_age = min(float(self.settings.max_quote_age_seconds), decision_max_age)
        age = self._quote_age(fresh)
        spread = _spread_pct(fresh)
        reason = None
        if age > max_age:
            reason = "STALE_QUOTE"
        elif spread is None:
            reason = "EQUITY_SPREAD_MISSING"
        elif spread > self.settings.max_equity_spread_pct:
            reason = "EQUITY_SPREAD_TOO_WIDE"
        elif decision.max_limit_price is not None:
            executable = fresh.ask or fresh.last
            protective = fresh.bid or fresh.last
            if executable > decision.max_limit_price * 1.002:
                reason = "PRICE_ABOVE_LIMIT"
            elif decision.stop_price is None or decision.take_profit_price is None:
                reason = "STOP_TARGET_MISSING"
            elif decision.stop_price >= protective or decision.stop_price >= executable:
                reason = "STOP_NOT_BELOW_PRICE"
            elif decision.take_profit_price <= executable:
                reason = "TARGET_NOT_ABOVE_PRICE"
        if reason is None:
            return fresh
        self.store.append(
            "LIVE_ENTRY_SKIPPED",
            correlation_id,
            {
                "symbol": decision.symbol,
                "reason": reason,
                "quote_age_seconds": round(age, 3),
                "max_quote_age_seconds": max_age,
                "spread_pct": spread,
                "ask": fresh.ask,
                "last": fresh.last,
                "max_limit_price": decision.max_limit_price,
                "stop_price": decision.stop_price,
                "take_profit_price": decision.take_profit_price,
            },
        )
        return None

    def _quote_age(self, snapshot: MarketSnapshot) -> float:
        observed = snapshot.observed_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        return (self.now_fn() - observed).total_seconds()


def _spread_pct(snapshot: MarketSnapshot) -> float | None:
    bid, ask = sanitize_top_of_book(snapshot.bid, snapshot.ask, snapshot.last)
    if bid is None or ask is None:
        return None
    mid = (bid + ask) / 2
    if mid <= 0:
        return None
    return abs(ask - bid) / mid * 100


_AGENT_HOLD_MINUTES = re.compile(r"expected_hold_minutes=(\d+)")
_CASH_BLOCK = {
    "NOTIONAL_MISSING",
    "NOTIONAL_BELOW_MINIMUM",
    "INSUFFICIENT_SETTLED_CASH",
    "ALL_CHECKS_PASSED",
}


def _aware(value: str | datetime) -> datetime:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def first_hold_minutes(row: dict[str, Any]) -> int | None:
    """Minutes the agent chose at the buy. None for a lot the agent did not open."""
    plan = str(row.get("exit_plan") or "")
    if not plan.startswith("AGENT_HOLD"):
        return None
    match = _AGENT_HOLD_MINUTES.search(plan)
    return int(match.group(1)) if match else None


def first_hold_elapsed(row: dict[str, Any], now: datetime) -> bool:
    minutes = first_hold_minutes(row)
    if minutes is None:
        return False
    return _aware(now) >= _aware(str(row["opened_at"])) + timedelta(minutes=minutes)


def agent_hold_elapsed(row: dict[str, Any], now: datetime) -> bool:
    """True once an agent-opened live lot has run out of holding time.

    That is the minutes chosen at the buy, plus the extension granted at the one
    review, which counts from the moment of that review.
    """
    if not first_hold_elapsed(row, now):
        return False
    extend = int(row.get("hold_extend_minutes") or 0)
    decided_at = row.get("hold_extend_decided_at")
    if extend <= 0 or not decided_at:
        return True
    return _aware(now) >= _aware(str(decided_at)) + timedelta(minutes=extend)


def _sell_etf_lots_for_hold(
    trader: LiveTrader,
    *,
    moment: datetime,
    correlation_id: str,
    allow_unnamed: bool = False,
) -> bool:
    """Sell ETF lots so a single-stock hold can be bought.

    Cash is otherwise tied up in the old index lots. The hold symbol itself is
    never sold here. An unnamed account sells only when an agent entry needs the
    cash; the clock alone does not.
    """
    settings = trader.settings
    if not settings.symbol and not allow_unnamed:
        return False
    if settings.symbol and settings.symbol.upper() in {
        symbol.upper() for symbol in settings.etf_symbols
    }:
        return False
    if not trader.risk.entry_window_open(moment):
        return False
    blocked = {symbol.upper() for symbol in settings.etf_symbols}
    sold = False
    for row in trader.store.open_live_positions():
        if row["instrument"] != "equity":
            continue
        if str(row["symbol"]).upper() not in blocked:
            continue
        position = LivePosition.from_row(row)
        if trader.exit_equity(position, reason="ROTATE_TO_HOLD", correlation_id=correlation_id):
            sold = True
    return sold


def _open_hold_if_flat(
    trader: LiveTrader,
    *,
    bar: Bar,
    snapshot: MarketSnapshot,
    moment: datetime,
    correlation_id: str,
    broker_state: dict[str, Any] | None,
    link: BrokerLink,
) -> dict[str, Any] | None:
    """Buy the hold symbol once. Existing equity is left alone, with no bracket.

    An empty symbol, or one on the ETF list, buys nothing.
    """
    settings = trader.settings
    if not settings.symbol or bar.symbol != settings.symbol:
        return broker_state
    if bar.symbol.upper() in {symbol.upper() for symbol in settings.etf_symbols}:
        return broker_state
    if any(row["instrument"] == "equity" for row in trader.store.open_live_positions()):
        return broker_state
    if not trader.risk.entry_window_open(moment):
        return broker_state
    fetched = link.fetch(stage="pre_entry", correlation_id=correlation_id)
    if fetched is None:
        return None
    trader.enter_equity(
        broker_state=fetched,
        snapshot=snapshot,
        correlation_id=correlation_id,
        exit_plan="HOLD: single stock, no stop, no target, no flatten",
    )
    return None


def run_live_session(
    trader: LiveTrader,
    *,
    bars: Iterable[Bar],
    trigger: VwapReclaimTrigger,
    reconcile_interval_seconds: float = 900.0,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    link: BrokerLink | None = None,
) -> None:
    """Drive the live account off the local bar feed.

    Exits are evaluated on every bar because they are free and latency matters.
    The broker is refreshed on a slow timer and again immediately before any entry,
    since each round trip costs most of a minute. Histories are kept per symbol so a
    multi-name feed cannot corrupt VWAP snapshots.

    All broker reads go through `link`, which backs off during an outage and records
    it as one episode instead of one audit row per bar.
    """
    link = link or BrokerLink(
        trader.read_broker_state,
        emit=trader.store.append,
        errors=(BrokerError, CodexError),
        now_fn=lambda: now_fn().timestamp(),
    )
    broker_state: dict[str, Any] | None = None
    last_reconcile = 0.0
    histories: dict[str, list[Bar]] = {}

    for bar in bars:
        history = histories.setdefault(bar.symbol, [])
        history.append(bar)
        del history[: -trader.recent_bars]
        moment = now_fn()
        correlation_id = f"live:{bar.symbol}:{bar.timestamp.isoformat()}"

        snapshot = snapshot_from_bars(history)
        if snapshot is None:
            continue

        elapsed = moment.timestamp() - last_reconcile
        if broker_state is None or elapsed >= reconcile_interval_seconds:
            fetched = link.fetch(stage="reconcile", correlation_id=correlation_id)
            if fetched is None:
                # Stops and flat-time exits do not need a fresh broker read.
                trader.manage_open_positions(snapshot, correlation_id)
                broker_state = None
                continue
            broker_state = fetched
            marks = {symbol: bars_[-1].close for symbol, bars_ in histories.items() if bars_}
            trader.reconcile(broker_state, correlation_id, marks)
            last_reconcile = now_fn().timestamp()

        closed = trader.manage_open_positions(snapshot, correlation_id)
        if closed:
            # Position count and settled cash both changed; refetch before any entry.
            broker_state = None
            continue

        if trader.settings.strategy == "hold":
            if _sell_etf_lots_for_hold(trader, moment=moment, correlation_id=correlation_id):
                broker_state = None
                continue
            broker_state = _open_hold_if_flat(
                trader,
                bar=bar,
                snapshot=snapshot,
                moment=moment,
                correlation_id=correlation_id,
                broker_state=broker_state,
                link=link,
            )
            continue

        from trading.session import load_day_watch_entries

        entries = load_day_watch_entries(trader.risk.root, trader.risk.local_day(moment))
        if entries is None:
            continue
        watch_entry = next((e for e in entries if e.symbol == bar.symbol), None)
        if watch_entry is None:
            continue

        event = trigger.evaluate(snapshot)
        if event is None:
            continue

        trader.store.append("LIVE_TRIGGER", correlation_id, event)
        broker_state = link.fetch(stage="pre_entry", correlation_id=correlation_id)
        if broker_state is None:
            continue

        last_reconcile = now_fn().timestamp()
        # Prefer option when focus allows; equity when focus allows.
        opened = None
        if trader.settings.options_enabled and watch_entry.allows("option"):
            opened = trader.enter_option(
                broker_state=broker_state,
                snapshot=snapshot,
                correlation_id=correlation_id,
                option_type="call",
                exit_plan="0DTE/near-dated call; broker stop + option flat-time",
            )
        if opened is None and trader.settings.equity_enabled and watch_entry.allows("equity"):
            # Option hunt blocks the bar loop; reload latest bars from the feed so
            # equity fallback is not stuck on the pre-hunt snapshot age.
            refreshed_bars = load_session_bars(
                trader.feed,
                symbol=bar.symbol,
                local_day=trader.risk.local_day(now_fn()),
                timezone=trader.settings.timezone,
                limit=trader.recent_bars,
            )
            equity_snapshot = snapshot_from_bars(refreshed_bars) or snapshot
            if refreshed_bars:
                histories[bar.symbol] = list(refreshed_bars)
            trader.enter_equity(
                broker_state=broker_state,
                snapshot=equity_snapshot,
                correlation_id=correlation_id,
                exit_plan="deterministic stop / target; no EOD flatten",
            )
        broker_state = None


__all__ = ["LivePosition", "LiveTrader", "run_live_session"]
