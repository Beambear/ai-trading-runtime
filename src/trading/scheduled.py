"""Persistent Pacific-time scheduler for watchlist Codex decisions."""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from trading.codex_adapter import CodexError
from trading.health import FailureTracker
from trading.indicators import build_snapshot
from trading.market_calendar import is_trading_day
from trading.models import (
    Bar,
    DecisionType,
    MarketSnapshot,
    ScheduledTradingDecision,
    TriggerEvent,
)
from trading.paper import PaperBroker
from trading.quotes import sanitize_top_of_book
from trading.risk import RiskEngine
from trading.runtime import execute_decision_cycle
from trading.session import day_session_guidance, load_day_watchlist
from trading.settings import ScheduledStrategySettings, load_live_settings
from trading.store import AuditStore

ScheduledDecider = Callable[[TriggerEvent, dict], ScheduledTradingDecision]
Clock = Callable[[], datetime]


def fixed_slots_for_day(
    local_day: date,
    settings: ScheduledStrategySettings,
) -> list[datetime]:
    """First decision at start_time; later decisions stay on the interval grid.

    A start of 06:35 with a 30-minute interval yields 06:35, then 07:00, 07:30,
    and so on through end_time. A start already on the grid keeps the old spacing.
    """
    zone = ZoneInfo(settings.timezone)
    start = datetime.combine(local_day, settings.start_time, zone)
    end = datetime.combine(local_day, settings.end_time, zone)
    settle = timedelta(seconds=settings.settle_seconds)
    interval = settings.fixed_interval_minutes
    slots = [start + settle]
    start_minute = start.hour * 60 + start.minute
    if start_minute % interval == 0:
        current = start + timedelta(minutes=interval)
    else:
        next_grid = ((start_minute // interval) + 1) * interval
        midnight = datetime.combine(local_day, datetime.min.time(), zone)
        current = midnight + timedelta(minutes=next_grid)
    while current <= end:
        slots.append(current + settle)
        current += timedelta(minutes=interval)
    return slots


def load_session_bars(
    path: Path,
    *,
    symbol: str,
    local_day: date,
    timezone: str,
    limit: int,
) -> list[Bar]:
    if not path.exists():
        return []
    zone = ZoneInfo(timezone)
    bars: deque[Bar] = deque(maxlen=limit)
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                bar = Bar.model_validate(json.loads(stripped))
            except Exception as exc:
                raise ValueError(f"invalid bar at {path}:{line_number}: {exc}") from exc
            timestamp = bar.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            if bar.symbol == symbol and timestamp.astimezone(zone).date() == local_day:
                bars.append(bar)
    return list(bars)


def snapshot_from_bars(bars: list[Bar]) -> MarketSnapshot | None:
    if not bars:
        return None
    if len(bars) >= 2:
        return build_snapshot(bars)
    latest = bars[-1]
    bid, ask = sanitize_top_of_book(latest.bid, latest.ask, latest.close)
    return MarketSnapshot(
        symbol=latest.symbol,
        market_timestamp=latest.timestamp,
        observed_at=latest.received_at or latest.timestamp,
        last=latest.close,
        bid=bid,
        ask=ask,
    )


class ScheduledTradingScheduler:
    def __init__(
        self,
        *,
        root: Path,
        settings: ScheduledStrategySettings,
        store: AuditStore,
        risk: RiskEngine,
        paper: PaperBroker,
        decide: ScheduledDecider,
        feed: Path,
        clock: Clock | None = None,
        ai_health: FailureTracker | None = None,
        live_apply: Callable[[ScheduledTradingDecision, MarketSnapshot, str], None] | None = None,
    ) -> None:
        self.ai_health = ai_health
        self.root = root
        self.settings = settings
        self.store = store
        self.risk = risk
        self.paper = paper
        self.decide = decide
        self.feed = feed
        self.zone = ZoneInfo(settings.timezone)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.live_apply = live_apply

    def _day_bounds_utc(self, local_day: date) -> tuple[datetime, datetime]:
        start = datetime.combine(local_day, datetime.min.time(), self.zone)
        end = start + timedelta(days=1)
        return start.astimezone(UTC), end.astimezone(UTC)

    def _watchlist_symbols(self, local_day: date) -> list[str]:
        """Equity-eligible day-watch names. Option-only names are skipped (paper lane)."""
        return load_day_watchlist(self.root, local_day, instrument="equity") or []

    def prepare_fixed_invocations(self, now: datetime) -> int:
        local_now = now.astimezone(self.zone)
        local_day = local_now.date()
        if local_day.weekday() not in self.settings.weekdays or not is_trading_day(local_day):
            return 0
        symbols = self._watchlist_symbols(local_day)
        if not symbols:
            return 0
        inserted = 0
        grace = timedelta(seconds=self.settings.catch_up_grace_seconds)
        for due_local in fixed_slots_for_day(local_day, self.settings):
            due = due_local.astimezone(UTC)
            slot_name = due_local.strftime("%Y-%m-%dT%H:%M")
            missed = due < now - grace
            for symbol in symbols:
                key = f"{self.settings.strategy_id}:fixed:{slot_name}:{symbol}"
                invocation_id = str(uuid5(NAMESPACE_URL, key))
                if self.store.enqueue_scheduled_invocation(
                    invocation_id=invocation_id,
                    idempotency_key=key,
                    strategy_id=self.settings.strategy_id,
                    symbol=symbol,
                    kind="FIXED",
                    chain_id=invocation_id,
                    parent_id=None,
                    depth=0,
                    due_at=due.isoformat(),
                    status="SKIPPED" if missed else "PENDING",
                    error="MISSED_FIXED_SLOT" if missed else None,
                ):
                    inserted += 1
        return inserted

    def _context(
        self,
        row: dict,
        now: datetime,
        bars: list[Bar],
    ) -> dict:
        local_day = now.astimezone(self.zone).date()
        window_end = datetime.combine(local_day, self.settings.end_time, self.zone) + timedelta(
            seconds=self.settings.settle_seconds
        )
        open_positions, trades_today, realized_pnl = self.store.paper_stats(
            now.astimezone(UTC).date().isoformat()
        )
        try:
            live_settings = load_live_settings(self.root)
            live_on = live_settings.enabled and live_settings.strategy == "hold"
        except (OSError, ValueError):
            live_on = False
        live_day = now.astimezone(self.zone).date().isoformat()
        live_stats = self.store.live_stats(live_day) if live_on else None
        return {
            "paper_only": not live_on,
            "invocation": {
                "id": row["invocation_id"],
                "kind": row["kind"],
                "depth": row["depth"],
                "due_at": row["due_at"],
                "actual_time": now.isoformat(),
                "actual_time_pacific": now.astimezone(self.zone).isoformat(),
            },
            "schedule": {
                "timezone": self.settings.timezone,
                "window_start": self.settings.start_time.isoformat(timespec="minutes"),
                "window_end": self.settings.end_time.isoformat(timespec="minutes"),
                "max_extra_chain_depth": self.settings.max_extra_chain_depth,
                "max_invocations_per_day": self.settings.max_invocations_per_day,
                "remaining_extra_depth": max(
                    0,
                    self.settings.max_extra_chain_depth - int(row["depth"]),
                ),
                "minutes_until_window_end": max(
                    0,
                    round((window_end - now.astimezone(self.zone)).total_seconds() / 60, 1),
                ),
            },
            "paper_account": {
                "open_positions": open_positions,
                "closed_trades_today": trades_today,
                "realized_pnl_today": realized_pnl,
                "positions": self.store.open_paper_positions(),
            },
            "live_account": (
                {
                    "open_positions": live_stats["open_positions"],
                    "entries_today": live_stats["entries_today"],
                    "realized_pnl_today": live_stats["realized_pnl_today"],
                    "positions": [
                        {
                            "symbol": row["symbol"],
                            "quantity": row["quantity"],
                            "entry_price": row["entry_price"],
                            "entry_cost_usd": row["entry_cost_usd"],
                            "stop_price": row["stop_price"],
                            "opened_at": row["opened_at"],
                            "exit_plan": row["exit_plan"],
                        }
                        for row in self.store.open_live_positions()
                        if row["instrument"] == "equity"
                    ],
                }
                if live_stats is not None
                else None
            ),
            "market": {
                "local_trading_day": local_day.isoformat(),
                "bar_count": len(bars),
                "recent_bars": [bar.model_dump(mode="json") for bar in bars[-30:]],
            },
            "pre_market_guidance": day_session_guidance(self.root, local_day),
        }

    def _skip_invocation(self, row: dict, reason: str, **details: object) -> None:
        self.store.append(
            "SCHEDULED_AI_SKIPPED",
            row["invocation_id"],
            {"reason": reason, "kind": row["kind"], **details},
        )
        self.store.finish_scheduled_invocation(
            row["invocation_id"],
            status="SKIPPED",
            error=reason,
        )

    def _parent_market_timestamp(self, parent_id: str | None) -> datetime | None:
        if not parent_id:
            return None
        snapshot = self.store.triggered_snapshot(parent_id)
        if snapshot is None or "market_timestamp" not in snapshot:
            return None
        value = datetime.fromisoformat(str(snapshot["market_timestamp"]))
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def _snapshot_age_seconds(self, snapshot: MarketSnapshot, now: datetime) -> float:
        observed = snapshot.observed_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        return max(0.0, (now.astimezone(UTC) - observed.astimezone(UTC)).total_seconds())

    def _schedule_extra(
        self,
        row: dict,
        decision: ScheduledTradingDecision,
        now: datetime,
    ) -> None:
        request = decision.next_extra_run
        if not request.enabled:
            return
        assert request.delay_minutes is not None
        due = now + timedelta(minutes=request.delay_minutes)
        local_day = now.astimezone(self.zone).date()
        window_end = datetime.combine(local_day, self.settings.end_time, self.zone) + timedelta(
            seconds=self.settings.settle_seconds
        )
        decline_reason: str | None = None
        next_depth = int(row["depth"]) + 1
        if due.astimezone(self.zone) > window_end:
            decline_reason = "OUTSIDE_SCHEDULE_WINDOW"
        elif next_depth > self.settings.max_extra_chain_depth:
            decline_reason = "MAX_EXTRA_CHAIN_DEPTH"
        else:
            day_start, day_end = self._day_bounds_utc(local_day)
            count = self.store.scheduled_invocation_count(
                day_start.isoformat(),
                day_end.isoformat(),
            )
            if count >= self.settings.max_invocations_per_day:
                decline_reason = "MAX_DAILY_SCHEDULED_INVOCATIONS"

        if decline_reason:
            self.store.append(
                "SCHEDULED_EXTRA_DECLINED",
                row["invocation_id"],
                {
                    "reason": decline_reason,
                    "requested_delay_minutes": request.delay_minutes,
                    "requested_reason": request.reason,
                },
            )
            return

        invocation_id = str(uuid4())
        key = f"{row['invocation_id']}:extra"
        inserted = self.store.enqueue_scheduled_invocation(
            invocation_id=invocation_id,
            idempotency_key=key,
            strategy_id=self.settings.strategy_id,
            symbol=row["symbol"],
            kind="EXTRA",
            chain_id=row["chain_id"],
            parent_id=row["invocation_id"],
            depth=next_depth,
            due_at=due.astimezone(UTC).isoformat(),
        )
        if inserted:
            self.store.append(
                "SCHEDULED_EXTRA_ENQUEUED",
                row["invocation_id"],
                {
                    "invocation_id": invocation_id,
                    "symbol": row["symbol"],
                    "due_at": due.astimezone(UTC).isoformat(),
                    "delay_minutes": request.delay_minutes,
                    "reason": request.reason,
                    "depth": next_depth,
                },
            )

    def _run_invocation(self, row: dict, now: datetime) -> None:
        local_day = now.astimezone(self.zone).date()
        if not is_trading_day(local_day):
            self._skip_invocation(row, "EXCHANGE_HOLIDAY")
            return
        allowed = self._watchlist_symbols(local_day)
        if not allowed:
            self._skip_invocation(row, "NO_DAY_SESSION")
            return
        if row["symbol"] not in allowed:
            self._skip_invocation(row, "NOT_IN_DAY_WATCHLIST")
            return
        if row["kind"] == "FIXED":
            cancelled = self.store.cancel_pending_extra_invocations(
                strategy_id=self.settings.strategy_id,
                symbol=row["symbol"],
                reason="SUPERSEDED_BY_FIXED",
                except_invocation_id=row["invocation_id"],
            )
            if cancelled:
                self.store.append(
                    "SCHEDULED_EXTRA_CANCELLED",
                    row["invocation_id"],
                    {
                        "cancelled_count": cancelled,
                        "reason": "SUPERSEDED_BY_FIXED",
                    },
                )

        bars = load_session_bars(
            self.feed,
            symbol=row["symbol"],
            local_day=local_day,
            timezone=self.settings.timezone,
            limit=self.settings.recent_bars,
        )
        snapshot = snapshot_from_bars(bars)
        if snapshot is None:
            self._skip_invocation(row, "NO_MARKET_DATA")
            return

        age_seconds = self._snapshot_age_seconds(snapshot, now)
        max_age = float(self.risk.rules.max_quote_age_seconds)
        if age_seconds > max_age:
            self._skip_invocation(
                row,
                "STALE_MARKET_SNAPSHOT",
                snapshot_age_seconds=round(age_seconds, 3),
                max_quote_age_seconds=max_age,
                market_timestamp=snapshot.market_timestamp.isoformat(),
                observed_at=snapshot.observed_at.isoformat(),
            )
            return

        parent_market_timestamp = self._parent_market_timestamp(row.get("parent_id"))
        if (
            row["kind"] == "EXTRA"
            and parent_market_timestamp is not None
            and snapshot.market_timestamp <= parent_market_timestamp
        ):
            self._skip_invocation(
                row,
                "UNCHANGED_MARKET_SNAPSHOT",
                parent_market_timestamp=parent_market_timestamp.isoformat(),
                market_timestamp=snapshot.market_timestamp.isoformat(),
            )
            return

        event = TriggerEvent(
            event_id=row["invocation_id"],
            trigger_id=f"{self.settings.strategy_id}:{row['kind'].lower()}:{row['depth']}",
            strategy_id=self.settings.strategy_id,
            created_at=now,
            snapshot=snapshot,
            reason_codes=["SCHEDULED_FIXED" if row["kind"] == "FIXED" else "SCHEDULED_EXTRA"],
        )
        context = self._context(row, now, bars)
        context["freshness"] = {
            "snapshot_age_seconds": round(age_seconds, 3),
            "max_quote_age_seconds": max_age,
            "age_basis": "observed_at",
            "parent_market_timestamp": (
                parent_market_timestamp.isoformat() if parent_market_timestamp else None
            ),
        }

        def decide_event(trigger: TriggerEvent) -> ScheduledTradingDecision:
            scheduled_decision = self.decide(trigger, context)
            if scheduled_decision.decision is DecisionType.ENTER:
                request = scheduled_decision.next_extra_run
                assert request.delay_minutes is not None
                due = now + timedelta(minutes=request.delay_minutes)
                if int(row["depth"]) >= self.settings.max_extra_chain_depth:
                    raise CodexError("scheduled ENTER rejected: no remaining extra review depth")
                flat_time = self.risk.rules.paper_flat_time
                if flat_time is not None:
                    window_end = datetime.combine(local_day, flat_time, self.zone)
                    if due.astimezone(self.zone) > window_end:
                        raise CodexError(
                            "scheduled ENTER rejected: first position review "
                            "is after paper flat time"
                        )
            return scheduled_decision

        decision = execute_decision_cycle(
            store=self.store,
            risk=self.risk,
            paper=self.paper,
            decide=decide_event,
            event=event,
            ai_health=self.ai_health,
        )
        if decision is None:
            self.store.finish_scheduled_invocation(
                row["invocation_id"],
                status="FAILED",
                error="AI_FAILED",
            )
            return
        if not isinstance(decision, ScheduledTradingDecision):
            self.store.finish_scheduled_invocation(
                row["invocation_id"],
                status="FAILED",
                error="INVALID_SCHEDULED_DECISION",
            )
            return
        self.store.finish_scheduled_invocation(
            row["invocation_id"],
            status="COMPLETED",
            decision=decision,
        )
        if self.live_apply is not None and decision.decision in {
            DecisionType.ENTER,
            DecisionType.EXIT,
        }:
            try:
                self.live_apply(decision, snapshot, row["invocation_id"])
            except Exception as exc:
                self.store.append(
                    "LIVE_AGENT_APPLY_FAILED",
                    row["invocation_id"],
                    {"error": str(exc), "symbol": decision.symbol},
                )
        self._schedule_extra(row, decision, self.clock())

    def _flatten_open_paper(self, now: datetime) -> list[str]:
        """EOD paper flatten using latest feed closes when available."""
        local_day = now.astimezone(self.zone).date()
        last_prices: dict[str, float] = {}
        for raw in self.store.open_paper_positions():
            symbol = raw["symbol"]
            if symbol in last_prices:
                continue
            bars = load_session_bars(
                self.feed,
                symbol=symbol,
                local_day=local_day,
                timezone=self.settings.timezone,
                limit=1,
            )
            if bars:
                last_prices[symbol] = bars[-1].close
        return self.paper.flatten_due(now, last_prices=last_prices)

    def run_due(self, now: datetime | None = None) -> int:
        current = now or datetime.now(UTC)
        self._flatten_open_paper(current)
        grace = timedelta(seconds=self.settings.catch_up_grace_seconds)
        self.store.skip_pending_scheduled_before((current - grace).isoformat())
        completed = 0
        while True:
            row = self.store.claim_due_scheduled_invocation(current.isoformat())
            if row is None:
                return completed
            try:
                self._run_invocation(row, current)
            except Exception as exc:
                self.store.append(
                    "SCHEDULED_RUNTIME_FAILED",
                    row["invocation_id"],
                    {"error": str(exc), "kind": row["kind"]},
                )
                self.store.finish_scheduled_invocation(
                    row["invocation_id"],
                    status="FAILED",
                    error=str(exc)[:1000],
                )
            completed += 1
            current = self.clock()

    def run_forever(self) -> None:
        self.store.recover_running_scheduled_invocations()
        while True:
            now = self.clock()
            self.prepare_fixed_invocations(now)
            if self.run_due(now):
                continue
            next_due_raw = self.store.next_pending_scheduled_due()
            sleep_seconds = 30.0
            if next_due_raw:
                next_due = datetime.fromisoformat(next_due_raw)
                if next_due.tzinfo is None:
                    next_due = next_due.replace(tzinfo=UTC)
                sleep_seconds = min(
                    sleep_seconds,
                    max(0.25, (next_due.astimezone(UTC) - self.clock()).total_seconds()),
                )
            time.sleep(sleep_seconds)
