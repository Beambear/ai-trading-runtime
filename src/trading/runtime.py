"""Paper-only event pipeline. Real order placement is intentionally absent."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from datetime import UTC
from pathlib import Path

from trading.codex_adapter import CodexAdapter, CodexError
from trading.health import FailureTracker
from trading.indicators import build_snapshot
from trading.models import Bar, DecisionType, RiskStatus, TradingDecision, TriggerEvent
from trading.paper import PaperBroker
from trading.risk import RiskEngine
from trading.store import AuditStore
from trading.trigger import VwapReclaimTrigger


def execute_decision_cycle(
    *,
    store: AuditStore,
    risk: RiskEngine,
    paper: PaperBroker,
    decide: Callable[[TriggerEvent], TradingDecision],
    event: TriggerEvent,
    ai_health: FailureTracker | None = None,
) -> TradingDecision | None:
    """Run the paper decision, risk, and simulated execution pipeline."""
    store.append("TRIGGERED", event.event_id, event)
    try:
        decision = decide(event)
    except CodexError as exc:
        # Refine audit evidence only; preserve the adapter code and failure handling.
        detail = str(exc)
        audit_code = exc.code
        if exc.code == "PROCESS_FAILED" and re.search(
            r"\byou['’]ve hit your usage limit\b", detail, re.IGNORECASE
        ):
            audit_code = "USAGE_LIMIT_EXCEEDED"
        store.append(
            "AI_FAILED",
            event.event_id,
            {
                "failure_code": exc.code,
                "failure_items": [{"code": audit_code, "detail": detail}],
                "error": detail,
                "fallback": "REJECT",
            },
        )
        if ai_health is not None:
            ai_health.failure(exc.code, str(exc))
        return None

    if ai_health is not None:
        ai_health.success()
    store.append("AI_DECISION", event.event_id, decision)
    observed = event.created_at
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    open_positions, trades_today, realized_pnl = store.paper_stats(
        observed.astimezone(UTC).date().isoformat()
    )
    risk_decision = risk.check(
        decision,
        event.snapshot,
        open_positions=open_positions,
        trades_today=trades_today,
        realized_pnl_today=realized_pnl,
        expected_strategy_id=event.strategy_id,
    )
    store.append("RISK_DECISION", event.event_id, risk_decision)
    if risk_decision.status is not RiskStatus.APPROVED_PAPER:
        return decision

    if decision.decision is DecisionType.ENTER:
        paper.open(event, decision, event.snapshot)
    elif decision.decision is DecisionType.EXIT:
        paper.close_from_decision(event, decision, event.snapshot)
    return decision


class TradingRuntime:
    def __init__(
        self,
        store: AuditStore,
        trigger: VwapReclaimTrigger,
        risk: RiskEngine,
        paper: PaperBroker,
        decide: Callable[[TriggerEvent], TradingDecision],
        ai_health: FailureTracker | None = None,
        exits_only: bool = False,
    ) -> None:
        self.ai_health = ai_health
        self.store = store
        self.trigger = trigger
        self.risk = risk
        self.paper = paper
        self.decide = decide
        self.exits_only = exits_only
        self.bars: dict[str, list[Bar]] = {}

    def on_bar(self, bar: Bar) -> None:
        self.paper.manage_exits(bar)
        if self.exits_only:
            return
        history = self.bars.setdefault(bar.symbol, [])
        history.append(bar)
        history[:] = history[-2000:]
        if len(history) < 4:
            return

        snapshot = build_snapshot(history)
        self.store.append("MARKET_SNAPSHOT", bar.symbol, snapshot)
        event = self.trigger.evaluate(snapshot)
        if event is None:
            return

        execute_decision_cycle(
            store=self.store,
            risk=self.risk,
            paper=self.paper,
            decide=self.decide,
            event=event,
            ai_health=self.ai_health,
        )


def read_jsonl_bars(path: Path) -> Iterator[Bar]:
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                yield Bar.model_validate(json.loads(stripped))
            except Exception as exc:
                raise ValueError(f"invalid bar at {path}:{line_number}: {exc}") from exc


def follow_jsonl_bars(
    path: Path,
    poll_seconds: float = 1.0,
    *,
    start_at_end: bool = True,
) -> Iterator[Bar]:
    """Follow an append-only JSONL feed without replaying old bars after restart."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    with path.open(encoding="utf-8") as handle:
        if start_at_end:
            handle.seek(0, 2)
        while True:
            line = handle.readline()
            if not line:
                time.sleep(poll_seconds)
                continue
            stripped = line.strip()
            if stripped:
                yield Bar.model_validate(json.loads(stripped))


def codex_decider(
    adapter: CodexAdapter,
    principles_path: Path,
) -> Callable[[TriggerEvent], TradingDecision]:
    principles = principles_path.read_text(encoding="utf-8")

    def decide(event: TriggerEvent) -> TradingDecision:
        return adapter.decide(event, principles)

    return decide
