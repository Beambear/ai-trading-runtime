"""Operator CLI for health checks, replay, and the paper feed daemon."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from trading.broker import BrokerError, codex_broker
from trading.codex_adapter import CodexAdapter, CodexError
from trading.health import FailureTracker, default_monitor
from trading.learning import DailyLearningAgent, collect_trading_evidence
from trading.live import LiveTrader, run_live_session
from trading.live_risk import LiveRiskEngine
from trading.market_data import MarketDataConfigError, run_alpaca_stream
from trading.models import (
    DecisionType,
    HoldExtensionDecision,
    Side,
    TradingDecision,
    TriggerEvent,
)
from trading.paper import PaperBroker
from trading.pre_market import (
    PreMarketAgent,
    collect_pre_market_evidence,
    load_pre_market_settings,
)
from trading.resilience import BrokerLink, CodexCooldown
from trading.risk import RiskEngine
from trading.runtime import (
    TradingRuntime,
    codex_decider,
    follow_jsonl_bars,
    read_jsonl_bars,
)
from trading.scheduled import ScheduledTradingScheduler
from trading.session import day_session_public, feed_symbols_for_today, load_day_watchlist
from trading.settings import (
    load_learning_settings,
    load_live_settings,
    load_scheduled_settings,
    load_settings,
)
from trading.store import AuditStore
from trading.trigger import VwapReclaimTrigger

ROOT = Path(__file__).resolve().parents[2]


def _build_runtime(
    root: Path,
    *,
    database: Path,
    decision_mode: str,
    replay: bool,
    ai_health: FailureTracker | None = None,
) -> tuple[AuditStore, TradingRuntime]:
    system, risk_settings = load_settings(root)
    store = AuditStore(database)
    trigger = VwapReclaimTrigger(use_market_clock=replay)
    risk = RiskEngine(root, system, risk_settings, use_market_clock=replay)

    if decision_mode == "codex":
        adapter = CodexAdapter(
            root,
            model=system.ai.model,
            timeout_seconds=system.ai.max_decision_latency_seconds,
            reasoning_effort=system.ai.reasoning_effort,
        )
        decide = codex_decider(adapter, root / "memory/trading_principles.md")
    elif decision_mode == "baseline":

        def decide(event: TriggerEvent) -> TradingDecision:
            return TradingDecision(
                decision=DecisionType.ENTER,
                confidence=1.0,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=Side.BUY,
                quantity=1,
                max_limit_price=event.snapshot.ask or event.snapshot.last,
                valid_for_seconds=30,
                reason_codes=["DETERMINISTIC_BASELINE"],
                thesis="Paper-only baseline enters every validated trigger.",
            )

    else:

        def decide(event: TriggerEvent) -> TradingDecision:
            return TradingDecision(
                decision=DecisionType.WAIT,
                confidence=1.0,
                strategy_id=event.strategy_id,
                symbol=event.snapshot.symbol,
                side=None,
                quantity=None,
                max_limit_price=None,
                valid_for_seconds=30,
                reason_codes=["AI_DISABLED"],
                thesis="Deterministic safe mode does not enter positions.",
            )

    from trading.settings import load_live_settings

    hold_mode = load_live_settings(root).strategy == "hold"
    return store, TradingRuntime(
        store,
        trigger,
        risk,
        PaperBroker(store, risk_settings, hold_mode=hold_mode),
        decide,
        ai_health=ai_health,
        exits_only=hold_mode,
    )


def command_health(args: argparse.Namespace) -> int:
    system, _ = load_settings(args.root)
    adapter = CodexAdapter(
        args.root,
        system.ai.model,
        timeout_seconds=args.timeout,
        reasoning_effort=system.ai.reasoning_effort,
    )
    try:
        result = adapter.robinhood_health()
    except CodexError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def command_replay(args: argparse.Namespace) -> int:
    store, runtime = _build_runtime(
        args.root,
        database=args.database,
        decision_mode=args.decision_mode,
        replay=True,
    )
    try:
        for bar in read_jsonl_bars(args.bars):
            runtime.on_bar(bar)
        summary = {
            event: store.count(event)
            for event in [
                "MARKET_SNAPSHOT",
                "TRIGGERED",
                "AI_DECISION",
                "AI_FAILED",
                "RISK_DECISION",
                "PAPER_FILL",
            ]
        }
        print(json.dumps(summary, indent=2))
    finally:
        store.close()
    return 0


def _idle_because_hold(root: Path, lane: str) -> int:
    """The production strategy is hold. Paper lanes must not keep opening scalps."""
    from trading.settings import load_live_settings

    if load_live_settings(root).strategy != "hold":
        return -1
    print(
        json.dumps({"status": "idle", "reason": "HOLD_STRATEGY", "lane": lane}),
        flush=True,
    )
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0


def command_daemon(args: argparse.Namespace) -> int:
    store, runtime = _build_runtime(
        args.root,
        database=args.database,
        decision_mode=args.decision_mode,
        replay=False,
        ai_health=FailureTracker(default_monitor(args.root, notify=True), "ai_paper"),
    )
    print(
        json.dumps(
            {
                "status": "running",
                "environment": "paper",
                "feed": str(args.feed),
                "decision_mode": args.decision_mode,
                "pre_market": day_session_public(args.root),
            }
        ),
        flush=True,
    )
    try:
        for bar in follow_jsonl_bars(args.feed):
            runtime.on_bar(bar)
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


def command_scheduled_daemon(args: argparse.Namespace) -> int:
    system, risk_settings = load_settings(args.root)
    scheduled_settings = load_scheduled_settings(args.root)
    # Equity-eligible day names only (option-only focus is live-lane).
    watchlist = load_day_watchlist(args.root, instrument="equity")
    session_public = day_session_public(args.root)
    if watchlist:
        for symbol in watchlist:
            if not risk_settings.allow_any_symbol and symbol not in risk_settings.allowed_symbols:
                raise ValueError(f"scheduled watchlist symbol is not risk-allowed: {symbol}")
    # Config symbol is fallback metadata only; runtime never invents SPY.

    store = AuditStore(args.database)
    adapter = CodexAdapter(
        args.root,
        model=system.ai.model,
        timeout_seconds=system.ai.max_decision_latency_seconds,
        reasoning_effort=system.ai.reasoning_effort,
    )
    principles = (args.root / "memory/trading_principles.md").read_text(encoding="utf-8")

    def decide(event: TriggerEvent, context: dict):
        return adapter.decide_scheduled(event, principles, context)

    live_settings = load_live_settings(args.root)
    live_apply = None
    if live_settings.enabled and live_settings.strategy == "hold" and not live_settings.symbol:
        live_broker = codex_broker(
            args.root,
            account_number=live_settings.account_number,
            model=system.ai.model,
            reasoning_effort=system.ai.reasoning_effort,
            timeout_seconds=240,
            verify_attempts=live_settings.order_verify_attempts,
            verify_delay_seconds=live_settings.order_verify_delay_seconds,
        )
        live_risk = LiveRiskEngine(
            args.root,
            live_settings,
            args.root / risk_settings.kill_switch_file,
        )
        trader = LiveTrader(
            root=args.root,
            settings=live_settings,
            store=store,
            broker=live_broker,
            risk=live_risk,
            feed=args.feed,
        )
        link = BrokerLink(
            trader.read_broker_state,
            emit=store.append,
            errors=(BrokerError, CodexError),
            health=default_monitor(args.root, notify=True),
        )

        def live_apply(decision, snapshot, correlation_id, trader=trader, link=link):
            trader.apply_agent_decision(decision, snapshot, correlation_id, link)

    scheduler = ScheduledTradingScheduler(
        root=args.root,
        settings=scheduled_settings,
        store=store,
        risk=RiskEngine(args.root, system, risk_settings),
        paper=PaperBroker(
            store,
            risk_settings,
            hold_mode=live_settings.strategy == "hold",
        ),
        decide=decide,
        feed=args.feed,
        ai_health=FailureTracker(default_monitor(args.root, notify=True), "ai_scheduled"),
        live_apply=live_apply,
    )
    print(
        json.dumps(
            {
                "status": "running",
                "environment": system.environment,
                "strategy_id": scheduled_settings.strategy_id,
                "timezone": scheduled_settings.timezone,
                "window": (
                    f"{scheduled_settings.start_time.isoformat(timespec='minutes')}-"
                    f"{scheduled_settings.end_time.isoformat(timespec='minutes')}"
                ),
                "watchlist": watchlist or [],
                "watchlist_ready": bool(watchlist),
                "pre_market": session_public,
                "fixed_interval_minutes": scheduled_settings.fixed_interval_minutes,
                "max_extra_chain_depth": scheduled_settings.max_extra_chain_depth,
                "max_invocations_per_day": scheduled_settings.max_invocations_per_day,
            }
        ),
        flush=True,
    )
    try:
        scheduler.run_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


def command_pre_market(args: argparse.Namespace) -> int:
    system, _ = load_settings(args.root)
    settings = load_pre_market_settings(args.root)
    local_day = (
        date.fromisoformat(args.trading_day)
        if args.trading_day
        else datetime.now(ZoneInfo(settings.timezone)).date()
    )
    if args.dry_run:
        evidence = collect_pre_market_evidence(
            args.root,
            args.database,
            local_day=local_day,
            timezone=settings.timezone,
            seed_symbols=system.symbols,
        )
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 0

    agent = PreMarketAgent(
        root=args.root,
        database=args.database,
        system=system,
        settings=settings,
    )
    try:
        result = agent.run(
            local_day,
            force=args.force,
            restart_feed=False if args.no_restart_feed else None,
        )
    except (CodexError, OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_daily_learning(args: argparse.Namespace) -> int:
    system, _ = load_settings(args.root)
    settings = load_learning_settings(args.root)
    local_day = (
        date.fromisoformat(args.trading_day)
        if args.trading_day
        else datetime.now(ZoneInfo(settings.timezone)).date()
    )
    if args.dry_run:
        evidence = collect_trading_evidence(
            args.database,
            local_day=local_day,
            timezone=settings.timezone,
        )
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 0

    agent = DailyLearningAgent(
        root=args.root,
        database=args.database,
        system=system,
        settings=settings,
    )
    try:
        result = agent.run(local_day, force=args.force)
    except (CodexError, OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def command_kill_switch(args: argparse.Namespace) -> int:
    _, risk = load_settings(args.root)
    path = args.root / risk.kill_switch_file
    if args.action == "on":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("active\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)
    print(json.dumps({"kill_switch": args.action, "path": str(path)}))
    return 0


def command_market_data(args: argparse.Namespace) -> int:
    system, _ = load_settings(args.root)
    symbols = feed_symbols_for_today(args.root, seed_symbols=system.symbols)
    print(
        json.dumps(
            {
                "status": "starting",
                "symbols": symbols,
                "feed": args.feed,
                "pre_market": day_session_public(args.root),
            },
            default=str,
        ),
        flush=True,
    )
    try:
        run_alpaca_stream(
            symbols,
            args.output,
            args.heartbeat,
            feed_name=args.feed,
        )
    except MarketDataConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    return 0


def _format_experiments(report: dict, ai_value: dict | None) -> str:
    data = report["data"]
    lines = [
        f"data: {data['bars']} bars, {data['trading_days']} days "
        f"({data['first_day']} .. {data['last_day']}), symbols={','.join(data['symbols'])}",
        f"per-variant alpha (Bonferroni): {report['alpha_per_variant']}",
        "",
        f"{'variant':<24}{'n':>5}{'win%':>7}{'mean%':>9}{'ci_lo%':>9}"
        f"{'rand%':>8}{'excess%':>9}{'exc_lo%':>9}{'h1%':>8}{'h2%':>8}  verdict",
    ]
    for name, entry in report["results"].items():
        st = entry["stats"]
        if not st.get("trades"):
            lines.append(f"{name:<24}{0:>5}  (no trades)  {entry['verdict']}")
            continue

        def fmt(value: object, width: int, digits: int = 3) -> str:
            return f"{'-':>{width}}" if value is None else f"{value:>{width}.{digits}f}"

        lines.append(
            f"{name:<24}{st['trades']:>5}{st['win_rate_pct']:>7.1f}"
            f"{fmt(st['mean_return_pct'], 9)}{fmt(st['mean_ci_lower_pct'], 9)}"
            f"{fmt(st.get('random_entry_mean_pct'), 8)}"
            f"{fmt(st.get('excess_vs_random_mean_pct'), 9)}"
            f"{fmt(st.get('excess_ci_lower_pct'), 9)}"
            f"{fmt(st['first_half_mean_pct'], 8)}{fmt(st['second_half_mean_pct'], 8)}"
            f"  {entry['verdict']}"
        )
    if ai_value and ai_value.get("status") == "ok":
        lines += [
            "",
            "AI decision value (same baseline exits applied to every triggered event):",
            f"  AI ENTER : {ai_value['enter']}",
            f"  AI skipped: {ai_value['skip']}",
            f"  advantage {ai_value['ai_advantage_mean_pct']}% per trade "
            f"(95% lower bound {ai_value['ai_advantage_ci_lower_pct']}%) "
            f"-> {ai_value['reading']}",
        ]
    return "\n".join(lines)


def command_backtest(args: argparse.Namespace) -> int:
    """Replay rule variants over the stored bar feed. Deterministic; no AI, no orders."""
    from trading.backtest import ai_decision_value, load_bars, load_experiments, run_experiments

    experiments = load_experiments(args.experiments)
    bars = load_bars(args.bars)
    report = run_experiments(experiments, bars)
    ai_value = (
        ai_decision_value(args.database, bars, experiments.baseline) if args.ai_value else None
    )
    if ai_value is not None:
        report["ai_decision_value"] = ai_value
    print(_format_experiments(report, ai_value))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(f"\nsaved {args.output}")
    return 0


def command_maintain(args: argparse.Namespace) -> int:
    """Log truncation and audit-noise retention. Real events are never deleted."""
    from trading.maintain import prune_audit_noise, rotate_logs

    backup = None
    if args.backup:
        backup = args.root / "var" / "backups" / f"trading-{datetime.now(UTC):%Y%m%d-%H%M%S}.db"
    result = {
        "logs_truncated_bytes": rotate_logs(args.root / "var" / "logs"),
        "audit": prune_audit_noise(args.database, backup_to=backup, vacuum=args.vacuum),
    }
    print(json.dumps(result, indent=2))
    return 0


def command_status(args: argparse.Namespace) -> int:
    system, risk = load_settings(args.root)
    runtime_state_path = args.root / "var/runtime_state.json"
    runtime_state = (
        json.loads(runtime_state_path.read_text(encoding="utf-8"))
        if runtime_state_path.exists()
        else {"decision_mode": "unknown", "started_at": None}
    )
    result: dict = {
        "environment": system.environment,
        "decision_mode": runtime_state["decision_mode"],
        "runtime_started_at": runtime_state["started_at"],
        "kill_switch": (args.root / risk.kill_switch_file).exists(),
        "database": str(args.database),
        "market_data": {"status": "missing"},
    }
    components = default_monitor(args.root).snapshot()
    result["health"] = {
        "components": components,
        "degraded": [c["component"] for c in components if c["status"] != "OK"],
        "codex_cooldown_seconds": round(
            CodexCooldown(args.root / "var" / "codex_cooldown.json").remaining(), 1
        ),
    }
    learning_state_path = args.root / "var/daily_learning_state.json"
    if learning_state_path.exists():
        result["daily_learning"] = json.loads(learning_state_path.read_text(encoding="utf-8"))
    from trading.session import day_session_guidance, day_session_public

    session_public = day_session_public(args.root)
    if session_public is not None:
        result["pre_market"] = {
            **session_public,
            "news_summary": (session_public.get("news_summary") or "")[:500],
            "rationale": (session_public.get("rationale") or "")[:500],
            "guidance_ready": day_session_guidance(args.root) is not None,
        }
    else:
        result["pre_market"] = {"status": "missing"}
    if args.heartbeat.exists():
        heartbeat = json.loads(args.heartbeat.read_text(encoding="utf-8"))
        received_at = datetime.fromisoformat(heartbeat["received_at"])
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=UTC)
        age_seconds = max(0.0, (datetime.now(UTC) - received_at.astimezone(UTC)).total_seconds())
        heartbeat["age_seconds"] = round(age_seconds, 1)
        heartbeat["status"] = "fresh" if age_seconds <= system.data.quote_stale_seconds else "stale"
        result["market_data"] = heartbeat

    if args.database.exists():
        with AuditStore(args.database) as store:
            open_positions, trades_today, realized_pnl = store.paper_stats(
                datetime.now(UTC).date().isoformat()
            )
            result["paper"] = {
                "open_positions": open_positions,
                "closed_trades_today": trades_today,
                "realized_pnl_today": round(realized_pnl, 2),
                "triggers": store.count("TRIGGERED"),
                "ai_failures": store.count("AI_FAILED"),
            }
            result["scheduled"] = {
                "pending_invocations": store.pending_scheduled_count(),
                "next_due_at": store.next_pending_scheduled_due(),
            }
            # Local DB only — no Robinhood round trip. For broker cash/buying power
            # use `live-state` (≈30–60s).
            try:
                from trading.settings import load_live_settings

                live_settings = load_live_settings(args.root)
                local_day = (
                    datetime.now(UTC)
                    .astimezone(ZoneInfo(live_settings.timezone))
                    .date()
                    .isoformat()
                )
                live_stats = store.live_stats(local_day)
                live_open = store.open_live_positions()
                result["live"] = {
                    "enabled": live_settings.enabled,
                    "options_enabled": live_settings.options_enabled,
                    "account_number_last4": live_settings.account_number[-4:],
                    "local_day": local_day,
                    "open_positions": live_stats["open_positions"],
                    "entries_today": live_stats["entries_today"],
                    "max_entries_per_day": live_settings.max_entries_per_day,
                    "realized_pnl_today": round(live_stats["realized_pnl_today"], 4),
                    "open": [
                        {
                            "instrument": row["instrument"],
                            "symbol": row["symbol"],
                            "quantity": row["quantity"],
                            "entry_price": row["entry_price"],
                            "entry_cost_usd": row["entry_cost_usd"],
                            "stop_price": row["stop_price"],
                            "take_profit_price": row["take_profit_price"],
                        }
                        for row in live_open
                    ],
                }
            except Exception as exc:  # noqa: BLE001 — status must stay available
                result["live"] = {"status": "unavailable", "error": str(exc)}
    print(json.dumps(result, indent=2))
    return 0


def _build_live(root: Path, database: Path, timeout: int) -> tuple[AuditStore, LiveTrader]:
    system, risk_settings = load_settings(root)
    live_settings = load_live_settings(root)
    store = AuditStore(database)
    broker = codex_broker(
        root,
        account_number=live_settings.account_number,
        model=system.ai.model,
        reasoning_effort=system.ai.reasoning_effort,
        timeout_seconds=timeout,
        verify_attempts=live_settings.order_verify_attempts,
        verify_delay_seconds=live_settings.order_verify_delay_seconds,
    )
    risk = LiveRiskEngine(root, live_settings, root / risk_settings.kill_switch_file)
    # The hold-extension review is a plain decision call: no broker tools.
    decision_adapter = CodexAdapter(
        root,
        model=system.ai.model,
        timeout_seconds=system.ai.max_decision_latency_seconds,
        reasoning_effort=system.ai.reasoning_effort,
    )
    principles = (root / "memory/trading_principles.md").read_text(encoding="utf-8")

    def extend_decider(context: dict) -> HoldExtensionDecision:
        return decision_adapter.decide_hold_extension(context, principles)

    trader = LiveTrader(
        root=root,
        settings=live_settings,
        store=store,
        broker=broker,
        risk=risk,
        feed=root / "var/live_bars.jsonl",
        extend_decider=extend_decider,
    )
    return store, trader


def command_live_state(args: argparse.Namespace) -> int:
    """Read live balances and positions, reconcile, and print. Places no orders."""
    store, trader = _build_live(args.root, args.database, args.timeout)
    correlation_id = f"live-state:{datetime.now(UTC).isoformat()}"
    try:
        state = trader.read_broker_state()
    except (BrokerError, CodexError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        store.close()
        return 1

    # A fresh trader has no prior reads, so this never closes or adopts anything:
    # confirmation needs consecutive reads inside one long-lived daemon.
    trader.reconcile(state, correlation_id)
    facts = trader.account_facts(state)
    snapshot = trader.snapshot()
    local = trader.risk.local_now()
    print(
        json.dumps(
            {
                "ok": True,
                "local_time": local.isoformat(),
                "entry_window_open": trader.risk.entry_window_open(),
                "kill_switch_active": trader.risk.kill_switch_active(),
                "pre_market": day_session_public(args.root, trader.risk.local_day()),
                "account": {
                    "cash": facts.cash,
                    "buying_power": facts.buying_power,
                    "unsettled_funds": facts.unsettled_funds,
                    "spendable_cash": round(trader.risk.spendable_cash(facts), 2),
                },
                "positions": {
                    "broker_equity": state.get("equity_positions"),
                    "broker_options": state.get("option_positions"),
                    "local_open": trader.store.open_live_positions(),
                },
                "today": trader.store.live_stats(trader.risk.local_day().isoformat()),
                "budgets": {
                    "equity_entry_notional": round(trader.risk.equity_entry_notional(facts), 2),
                    "option_premium_budget": round(trader.risk.option_premium_budget(facts), 2),
                },
                "snapshot": snapshot.model_dump(mode="json") if snapshot else None,
            },
            indent=2,
            default=str,
        )
    )
    store.close()
    return 0


def command_live_daemon(args: argparse.Namespace) -> int:
    """Trade the live account autonomously off the local bar feed."""
    if not args.i_understand_this_is_real_money:
        print("Refusing to start: pass --i-understand-this-is-real-money")
        return 2

    store, trader = _build_live(args.root, args.database, args.timeout)
    if not trader.settings.enabled:
        print("Live trading is disabled in user/config/live.yaml")
        store.close()
        return 2

    trigger = VwapReclaimTrigger()
    pre_market = day_session_public(args.root)
    store.append(
        "LIVE_DAEMON_START",
        f"live-daemon:{datetime.now(UTC).isoformat()}",
        {
            "account_number": trader.settings.account_number,
            "symbol": trader.settings.symbol,
            "equity_notional_cap": trader.settings.max_equity_notional_usd,
            "options_enabled": trader.settings.options_enabled,
            "entry_window": [
                str(trader.settings.entry_start_time),
                str(trader.settings.entry_end_time),
            ],
            "pre_market": pre_market,
        },
    )
    print(
        json.dumps(
            {
                "status": "running",
                "environment": "live",
                "feed": str(args.feed),
                "pre_market": pre_market,
            },
            default=str,
        ),
        flush=True,
    )
    link = BrokerLink(
        trader.read_broker_state,
        emit=store.append,
        errors=(BrokerError, CodexError),
        health=default_monitor(args.root, notify=True),
    )
    try:
        run_live_session(
            trader,
            bars=follow_jsonl_bars(args.feed),
            trigger=trigger,
            reconcile_interval_seconds=args.reconcile_seconds,
            link=link,
        )
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Paper-only AI trading runtime")
    parser.set_defaults(root=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)

    health = sub.add_parser("health", help="read-only Codex → Robinhood MCP check")
    health.add_argument("--timeout", type=int, default=180)
    health.set_defaults(func=command_health)

    replay = sub.add_parser("replay", help="replay JSONL bars through the pipeline")
    replay.add_argument("bars", type=Path)
    replay.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    replay.add_argument(
        "--decision-mode",
        choices=["safe", "baseline", "codex"],
        default="safe",
    )
    replay.set_defaults(func=command_replay)

    daemon = sub.add_parser("daemon", help="follow an append-only JSONL bar feed")
    daemon.add_argument("--feed", type=Path, default=ROOT / "var/live_bars.jsonl")
    daemon.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    daemon.add_argument(
        "--decision-mode",
        choices=["safe", "baseline", "codex"],
        default="safe",
    )
    daemon.set_defaults(func=command_daemon)

    scheduled = sub.add_parser(
        "scheduled-daemon",
        help="run the Pacific-time scheduled Codex paper strategy",
    )
    scheduled.add_argument("--feed", type=Path, default=ROOT / "var/live_bars.jsonl")
    scheduled.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    scheduled.set_defaults(func=command_scheduled_daemon)

    learning = sub.add_parser(
        "daily-learning",
        help="summarize the Pacific trading day and generate isolated improvement proposals",
    )
    learning.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    learning.add_argument("--trading-day", help="Pacific trading day in YYYY-MM-DD format")
    learning.add_argument("--dry-run", action="store_true", help="collect evidence without Codex")
    learning.add_argument("--force", action="store_true", help="replace an existing daily journal")
    learning.set_defaults(func=command_daily_learning)

    pre_market = sub.add_parser(
        "pre-market",
        help="06:15 PT brief: news, key times, and today's ≤6 watchlist for all lanes",
    )
    pre_market.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    pre_market.add_argument("--trading-day", help="Pacific trading day in YYYY-MM-DD format")
    pre_market.add_argument("--dry-run", action="store_true", help="collect evidence without Codex")
    pre_market.add_argument("--force", action="store_true", help="replace an existing day session")
    pre_market.add_argument(
        "--no-restart-feed",
        action="store_true",
        help="skip launchctl kickstart of market-data after writing the session",
    )
    pre_market.set_defaults(func=command_pre_market)

    maintain = sub.add_parser(
        "maintain", help="truncate oversized logs and prune audit noise (never real events)"
    )
    maintain.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    maintain.add_argument("--backup", action="store_true", help="copy the DB before pruning")
    maintain.add_argument("--vacuum", action="store_true", help="VACUUM afterwards (locks the DB)")
    maintain.set_defaults(func=command_maintain)

    backtest = sub.add_parser(
        "backtest",
        help="replay entry/exit rule variants over var/live_bars.jsonl (deterministic, no orders)",
    )
    backtest.add_argument("--bars", type=Path, default=ROOT / "var/live_bars.jsonl")
    backtest.add_argument("--experiments", type=Path, default=ROOT / "config/experiments.yaml")
    backtest.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    backtest.add_argument("--ai-value", action="store_true", help="also score the AI's decisions")
    backtest.add_argument("--output", type=Path, help="write the full JSON report here")
    backtest.set_defaults(func=command_backtest)

    kill = sub.add_parser("kill-switch", help="activate or clear the hard kill switch")
    kill.add_argument("action", choices=["on", "off"])
    kill.set_defaults(func=command_kill_switch)

    market = sub.add_parser("market-data", help="stream official Alpaca minute bars")
    market.add_argument("--feed", choices=["iex", "sip"], default="iex")
    market.add_argument("--output", type=Path, default=ROOT / "var/live_bars.jsonl")
    market.add_argument("--heartbeat", type=Path, default=ROOT / "var/market_data_heartbeat.json")
    market.set_defaults(func=command_market_data)

    status = sub.add_parser("status", help="show local feed, risk, and paper state")
    status.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    status.add_argument("--heartbeat", type=Path, default=ROOT / "var/market_data_heartbeat.json")
    status.set_defaults(func=command_status)

    live_state = sub.add_parser(
        "live-state",
        help="read-only live account, position, and budget report (places no orders)",
    )
    live_state.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    live_state.add_argument("--timeout", type=int, default=240)
    live_state.set_defaults(func=command_live_state)

    live_daemon = sub.add_parser(
        "live-daemon",
        help="trade the live Robinhood agentic account from the local bar feed (REAL money)",
    )
    live_daemon.add_argument("--feed", type=Path, default=ROOT / "var/live_bars.jsonl")
    live_daemon.add_argument("--database", type=Path, default=ROOT / "var/trading.db")
    live_daemon.add_argument("--timeout", type=int, default=240)
    live_daemon.add_argument("--reconcile-seconds", type=float, default=900.0)
    live_daemon.add_argument(
        "--i-understand-this-is-real-money",
        action="store_true",
        dest="i_understand_this_is_real_money",
    )
    live_daemon.set_defaults(func=command_live_daemon)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
