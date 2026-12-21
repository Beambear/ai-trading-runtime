"""Deterministic gates that every live order must clear.

Nothing here consults an AI. The runtime computes an intent, this module either
approves it or returns reason codes, and rejected intents are never sent to the
broker. The per-trade limits below, not any daily loss line, decide how long a
small account survives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from trading.market_calendar import is_trading_day, session_close_time
from trading.session import entry_watchlist_reasons
from trading.settings import LiveSettings

Instrument = Literal["equity", "option"]
Action = Literal["ENTER", "EXIT"]


@dataclass(frozen=True)
class LiveIntent:
    action: Action
    instrument: Instrument
    symbol: str
    # Entry sizing. Equity uses notional dollars; options use premium per contract.
    notional_usd: float = 0.0
    premium_per_contract: float = 0.0
    contracts: int = 0
    # Equity / option screening inputs.
    last_price: float | None = None
    spread_pct: float | None = None
    # Contract screening inputs, options only.
    delta: float | None = None
    volume: int | None = None
    quote_age_seconds: float | None = None


@dataclass
class LiveVerdict:
    approved: bool
    reason_codes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LiveAccountFacts:
    cash: float
    buying_power: float
    unsettled_funds: float
    open_positions: int
    entries_today: int
    option_entries_today: int


class LiveRiskEngine:
    def __init__(self, root: Path, settings: LiveSettings, kill_switch_file: Path) -> None:
        self.root = root
        self.settings = settings
        self.kill_switch_file = kill_switch_file
        self.zone = ZoneInfo(settings.timezone)

    # -- session helpers -------------------------------------------------

    def local_now(self, now: datetime | None = None) -> datetime:
        moment = now or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(self.zone)

    def local_day(self, now: datetime | None = None) -> date:
        return self.local_now(now).date()

    def entry_window_open(self, now: datetime | None = None) -> bool:
        local = self.local_now(now)
        if not is_trading_day(local.date()):
            return False
        close = session_close_time(local.date(), self.settings.regular_close_time)
        end = min(self.settings.entry_end_time, close)
        return self.settings.entry_start_time <= local.time() <= end and local.time() < close

    def regular_session_open(self, now: datetime | None = None) -> bool:
        """True on an NYSE trading day inside that day's regular session."""
        local = self.local_now(now)
        if not is_trading_day(local.date()):
            return False
        close = session_close_time(local.date(), self.settings.regular_close_time)
        return self.settings.regular_open_time <= local.time() < close

    def minutes_until_regular_close(self, now: datetime | None = None) -> float:
        local = self.local_now(now)
        close_time = session_close_time(local.date(), self.settings.regular_close_time)
        close = datetime.combine(local.date(), close_time, self.zone)
        return max(0.0, round((close - local).total_seconds() / 60, 1))

    def must_flatten(self, instrument: Instrument, now: datetime | None = None) -> bool:
        """True once the forced-exit time for this instrument has passed.

        Options flatten at option_flat_time (Robinhood force-closes 0DTE at 12:45 PT).
        Equities have no EOD flatten unless equity_flat_time is set.
        """
        local = self.local_now(now)
        deadline = (
            self.settings.option_flat_time
            if instrument == "option"
            else self.settings.equity_flat_time
        )
        if deadline is None:
            return False
        return local.time() >= deadline

    def kill_switch_active(self) -> bool:
        return self.kill_switch_file.exists()

    # -- settled cash ----------------------------------------------------

    def spendable_cash(self, facts: LiveAccountFacts) -> float:
        """Cash that can fund an entry without risking a good-faith violation.

        On a cash account, sale proceeds stay unsettled for a day. Buying with them
        and then selling before settlement triggers a violation, so unsettled funds
        are excluded and a small reserve is held back.
        """
        available = min(facts.cash, facts.buying_power)
        if self.settings.require_settled_cash:
            available -= max(facts.unsettled_funds, 0.0)
        return available - self.settings.min_cash_reserve_usd

    # -- the gate --------------------------------------------------------

    def check(
        self,
        intent: LiveIntent,
        facts: LiveAccountFacts,
        *,
        now: datetime | None = None,
    ) -> LiveVerdict:
        reasons: list[str] = []
        local = self.local_now(now)

        if not self.settings.enabled:
            reasons.append("LIVE_TRADING_DISABLED")
        # An empty hold symbol means the triggered agent picks a watchlist stock.
        # A named symbol stays a single-name hold and is not taken from the watchlist.
        agent_names_equity = (
            self.settings.strategy == "hold"
            and not self.settings.symbol
            and intent.action == "ENTER"
            and intent.instrument == "equity"
        )
        if (
            not agent_names_equity
            and not self.settings.allow_any_symbol
            and intent.symbol != self.settings.symbol
        ):
            reasons.append("SYMBOL_NOT_ALLOWED")

        if intent.action == "ENTER":
            if self.settings.strategy != "hold" or agent_names_equity:
                reasons.extend(
                    entry_watchlist_reasons(
                        self.root,
                        intent.symbol,
                        instrument=intent.instrument,
                        trading_day=local.date(),
                    )
                )
            reasons.extend(self._check_entry(intent, facts, now=now))
        elif intent.action == "EXIT":
            # Exits are never blocked by the kill switch, budgets, or the clock.
            # Being unable to close a live position is the worst failure mode here.
            if intent.instrument == "option" and intent.contracts < 1:
                reasons.append("EXIT_CONTRACTS_MISSING")
            if intent.instrument == "equity" and intent.notional_usd <= 0:
                reasons.append("EXIT_QUANTITY_MISSING")
        else:
            reasons.append("UNKNOWN_ACTION")

        return LiveVerdict(
            approved=not reasons,
            reason_codes=reasons or ["ALL_CHECKS_PASSED"],
            details={
                "local_time": local.isoformat(),
                "spendable_cash": round(self.spendable_cash(facts), 2),
                "open_positions": facts.open_positions,
                "entries_today": facts.entries_today,
                "option_entries_today": facts.option_entries_today,
            },
        )

    def _check_entry(
        self,
        intent: LiveIntent,
        facts: LiveAccountFacts,
        *,
        now: datetime | None,
    ) -> list[str]:
        reasons: list[str] = []
        settings = self.settings

        if self.kill_switch_active():
            reasons.append("KILL_SWITCH_ACTIVE")
        if not self.entry_window_open(now):
            reasons.append("OUTSIDE_ENTRY_WINDOW")
        if self.must_flatten(intent.instrument, now):
            reasons.append("PAST_FLAT_TIME")
        if self._entry_count_blocked(intent, facts):
            reasons.append("MAX_ENTRIES_PER_DAY")

        if (
            intent.quote_age_seconds is not None
            and intent.quote_age_seconds > settings.max_quote_age_seconds
        ):
            reasons.append("STALE_QUOTE")

        if intent.instrument == "equity":
            blocked = {symbol.upper() for symbol in settings.etf_symbols}
            if intent.symbol.upper() in blocked:
                reasons.append("ETF_PROHIBITED")
            if not settings.equity_enabled:
                reasons.append("EQUITY_DISABLED")
            if intent.notional_usd <= 0:
                reasons.append("NOTIONAL_MISSING")
            elif intent.notional_usd < settings.min_equity_notional_usd:
                reasons.append("NOTIONAL_BELOW_MINIMUM")
            cap = settings.max_equity_notional_usd
            if cap is not None and intent.notional_usd > cap:
                reasons.append("EQUITY_NOTIONAL_ABOVE_CAP")
            if intent.notional_usd > self.spendable_cash(facts):
                reasons.append("INSUFFICIENT_SETTLED_CASH")
            if intent.last_price is None:
                reasons.append("PRICE_MISSING")
            else:
                if intent.last_price < settings.min_equity_price:
                    reasons.append("EQUITY_PRICE_TOO_LOW")
                if intent.last_price > settings.max_equity_price:
                    reasons.append("EQUITY_PRICE_TOO_HIGH")
            if intent.spread_pct is None:
                reasons.append("EQUITY_SPREAD_MISSING")
            elif intent.spread_pct > settings.max_equity_spread_pct:
                reasons.append("EQUITY_SPREAD_TOO_WIDE")
        else:
            reasons.extend(self._check_option_entry(intent, facts))

        return reasons

    def _equity_entries_today(self, facts: LiveAccountFacts) -> int:
        return max(0, int(facts.entries_today) - int(facts.option_entries_today))

    def _general_entries_used(self, facts: LiveAccountFacts) -> int:
        """Equity always uses the general pool; options spill here after dedicated slots."""
        dedicated = self.settings.extra_option_entries_per_day
        option_spill = max(0, int(facts.option_entries_today) - dedicated)
        return self._equity_entries_today(facts) + option_spill

    def _entry_count_blocked(self, intent: LiveIntent, facts: LiveAccountFacts) -> bool:
        """Options consume dedicated slots first, then the general max_entries pool."""
        settings = self.settings
        general_used = self._general_entries_used(facts)
        if intent.instrument == "equity":
            return general_used >= settings.max_entries_per_day

        # Option: fill extra_option_entries_per_day first; only then use general pool.
        if facts.option_entries_today < settings.extra_option_entries_per_day:
            return False
        return general_used >= settings.max_entries_per_day

    def _check_option_entry(self, intent: LiveIntent, facts: LiveAccountFacts) -> list[str]:
        reasons: list[str] = []
        settings = self.settings

        if not settings.options_enabled:
            reasons.append("OPTIONS_DISABLED")
        if facts.option_entries_today >= settings.max_option_entries_per_day:
            reasons.append("MAX_OPTION_ENTRIES_PER_DAY")
        if intent.contracts != 1:
            # One contract keeps the premium cap meaningful.
            reasons.append("OPTION_CONTRACTS_MUST_BE_ONE")
        if intent.premium_per_contract <= 0:
            reasons.append("PREMIUM_MISSING")

        total_premium = intent.premium_per_contract * 100 * max(intent.contracts, 0)
        if total_premium > settings.max_option_premium_usd:
            reasons.append("OPTION_PREMIUM_ABOVE_CAP")
        if total_premium > self.spendable_cash(facts):
            reasons.append("INSUFFICIENT_SETTLED_CASH")

        if intent.delta is None:
            reasons.append("DELTA_MISSING")
        elif not settings.option_min_delta <= abs(intent.delta) <= settings.option_max_delta:
            reasons.append("DELTA_OUTSIDE_BAND")

        if intent.volume is None:
            reasons.append("VOLUME_MISSING")
        elif intent.volume < settings.option_min_volume:
            reasons.append("OPTION_TOO_ILLIQUID")

        if intent.spread_pct is None:
            reasons.append("SPREAD_MISSING")
        elif intent.spread_pct > settings.option_max_spread_pct:
            reasons.append("OPTION_SPREAD_TOO_WIDE")

        return reasons

    # -- sizing helpers --------------------------------------------------

    def equity_entry_notional(self, facts: LiveAccountFacts) -> float:
        """Largest fractional-share notional this account may buy right now."""
        spendable = self.spendable_cash(facts)
        cap = self.settings.max_equity_notional_usd
        return max(0.0, spendable if cap is None else min(cap, spendable))

    def option_premium_budget(self, facts: LiveAccountFacts) -> float:
        return max(0.0, min(self.settings.max_option_premium_usd, self.spendable_cash(facts)))


__all__ = [
    "Action",
    "Instrument",
    "LiveAccountFacts",
    "LiveIntent",
    "LiveRiskEngine",
    "LiveVerdict",
]
