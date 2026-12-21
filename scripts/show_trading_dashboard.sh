#!/usr/bin/env bash
# Human-readable trading dashboard. Writes Obsidian 今日看板 and prints to stdout.
# Local DB only by default (fast). Pass --broker to also hit Robinhood (~30–60s).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

OBSIDIAN="${OBSIDIAN_DASHBOARD:-}"
if [[ -z "$OBSIDIAN" && -f "$ROOT/user/config/dashboard_obsidian.txt" ]]; then
  OBSIDIAN="$(tr -d '\n' < "$ROOT/user/config/dashboard_obsidian.txt")"
fi
WITH_BROKER=0
if [[ "${1:-}" == "--broker" ]]; then
  WITH_BROKER=1
fi

uv run python - "$ROOT" "$OBSIDIAN" "$WITH_BROKER" <<'PY'
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

root = Path(sys.argv[1])
obsidian = Path(sys.argv[2]) if sys.argv[2] else None
with_broker = sys.argv[3] == "1"
db = root / "var/trading.db"
zone = ZoneInfo("America/Los_Angeles")
now = datetime.now(UTC).astimezone(zone)
local_day = now.date().isoformat()

con = sqlite3.connect(db)
con.row_factory = sqlite3.Row

def q(sql: str, args=()):
    return [dict(r) for r in con.execute(sql, args).fetchall()]

heartbeat = {}
hb_path = root / "var/market_data_heartbeat.json"
if hb_path.exists():
    heartbeat = json.loads(hb_path.read_text())

live_open = q(
    """
    SELECT instrument, symbol, quantity, entry_price, entry_cost_usd,
           stop_price, take_profit_price, opened_at
    FROM live_positions WHERE status='OPEN' ORDER BY opened_at
    """
)
live_closed = q(
    """
    SELECT instrument, symbol, quantity, entry_price, exit_price, exit_reason,
           realized_pnl, opened_at, closed_at
    FROM live_positions
    WHERE status='CLOSED' AND substr(opened_at,1,10)=?
    ORDER BY opened_at
    """,
    (local_day,),
)
# opened_at may be UTC ISO; also match the local calendar via closed_at
if not live_closed:
    live_closed = q(
        """
        SELECT instrument, symbol, quantity, entry_price, exit_price, exit_reason,
               realized_pnl, opened_at, closed_at
        FROM live_positions
        WHERE status='CLOSED' AND (
            opened_at LIKE ? OR closed_at LIKE ?
        )
        ORDER BY opened_at
        """,
        (local_day + "%", local_day + "%"),
    )

# Prefer Pacific day for live_stats-style counts using store logic approximation
live_pnl = sum(float(r["realized_pnl"] or 0) for r in live_closed)
# entries: positions opened this UTC date prefix matching Pacific day is imperfect;
# use live_stats via trading module for accuracy
sys.path.insert(0, str(root / "src"))
from trading.store import AuditStore
from trading.settings import load_live_settings

store = AuditStore(db)
live_settings = load_live_settings(root)
stats = store.live_stats(local_day)
# If UTC-dated rows miss Pacific morning, fall back to counting closed+open from query
entries = stats["entries_today"]

# Latest LIVE_RECONCILE for cash / unsettled without hitting the broker.
reconcile = q(
    """
    SELECT created_at, payload_json
    FROM audit_log
    WHERE event_type='LIVE_RECONCILE'
    ORDER BY id DESC LIMIT 1
    """
)
recon_cash = recon_bp = recon_unsettled = None
recon_at = ""
if reconcile:
    try:
        payload = json.loads(reconcile[0]["payload_json"])
        recon_cash = payload.get("cash")
        recon_bp = payload.get("buying_power")
        recon_unsettled = payload.get("unsettled_funds")
        recon_at = reconcile[0]["created_at"]
    except Exception:
        pass

recon_line = "_无 LIVE_RECONCILE_"
if recon_at:
    parts = [f"更新 `{recon_at}`"]
    if recon_cash is not None:
        parts.append(f"现金 ${float(recon_cash):.2f}")
    if recon_bp is not None:
        parts.append(f"购买力 ${float(recon_bp):.2f}")
    if recon_unsettled is not None:
        parts.append(f"未结算 **${float(recon_unsettled):.2f}**")
    recon_line = " · ".join(parts)

from trading.session import day_session_public, format_watchlist_line, load_day_session
session = load_day_session(root)
public = day_session_public(root)
if public and public.get("labels"):
    watch_line = f"`{public['status']}` · {', '.join(public['labels'])}"
    equity = ", ".join(public.get("equity_symbols") or []) or "_无_"
    option = ", ".join(public.get("option_symbols") or []) or "_无_"
    focus_detail = f"正股可用：{equity} · 期权可用：{option}"
elif session and session.status in {"ready", "fallback"} and session.watchlist:
    watch_line = f"`{session.status}` · {format_watchlist_line(session.watchlist)}"
    focus_detail = "_名单未就绪或不足 2 只_"
else:
    watch_line = "_无盘前名单（开仓将被拒绝）_"
    focus_detail = "_无_"

paper_open = q(
    """
    SELECT symbol, quantity, entry_price, stop_price, take_profit_price, opened_at
    FROM paper_positions WHERE status='OPEN'
    """
)
paper_closed = q(
    """
    SELECT symbol, quantity, entry_price, exit_price, exit_reason, realized_pnl,
           opened_at, closed_at
    FROM paper_positions
    WHERE status='CLOSED' AND (opened_at LIKE ? OR closed_at LIKE ?)
    ORDER BY opened_at
    """,
    (f"%{local_day}%", f"%{local_day}%"),
)
# paper dates are often UTC Z — use paper_stats UTC day as well
open_n, trades_n, paper_pnl = store.paper_stats(datetime.now(UTC).date().isoformat())

# Also try Pacific-dated paper via ISO containing the local day string after tz convert — skip, use UTC stats
paper_closed_display = paper_closed or q(
    """
    SELECT symbol, quantity, entry_price, exit_price, exit_reason, realized_pnl,
           opened_at, closed_at
    FROM paper_positions
    WHERE status='CLOSED' AND substr(closed_at,1,10)=?
    ORDER BY opened_at
    """,
    (datetime.now(UTC).date().isoformat(),),
)

scheduled = q(
    """
    SELECT kind, status, COUNT(*) AS n
    FROM scheduled_invocations
    WHERE due_at LIKE ?
    GROUP BY kind, status
    ORDER BY kind, status
    """,
    (local_day + "%",),
)

recent_live = q(
    """
    SELECT created_at, event_type, substr(payload_json,1,160) AS payload
    FROM audit_log
    WHERE event_type LIKE 'LIVE_%'
    ORDER BY id DESC LIMIT 8
    """
)

services = []
import subprocess
try:
    out = subprocess.check_output(["launchctl", "list"], text=True)
    for line in out.splitlines():
        if "ai-trading" in line:
            services.append(line.strip())
except Exception:
    services = ["(launchctl unavailable)"]

broker_block = ""
if with_broker:
    try:
        from trading.broker import codex_broker
        from trading.live_risk import LiveRiskEngine, LiveAccountFacts
        from trading.settings import load_settings

        system, risk_settings = load_settings(root)
        broker = codex_broker(
            root,
            account_number=live_settings.account_number,
            model=system.ai.model,
            reasoning_effort=system.ai.reasoning_effort,
            timeout_seconds=240,
            verify_attempts=live_settings.order_verify_attempts,
            verify_delay_seconds=live_settings.order_verify_delay_seconds,
        )
        state = broker.account_state()
        facts = LiveAccountFacts(
            cash=float(state.get("cash") or 0),
            buying_power=float(state.get("buying_power") or 0),
            unsettled_funds=float(state.get("unsettled_funds") or 0),
            open_positions=len(state.get("equity_positions") or [])
            + len(state.get("option_positions") or []),
            entries_today=stats["entries_today"],
            option_entries_today=stats["option_entries_today"],
        )
        risk = LiveRiskEngine(root, live_settings, root / risk_settings.kill_switch_file)
        broker_block = f"""
## 券商实时

| 项 | 值 |
|---|---|
| 现金 | ${facts.cash:.2f} |
| 购买力 | ${facts.buying_power:.2f} |
| 未结算 | ${facts.unsettled_funds:.2f} |
| 可花（扣储备） | ${risk.spendable_cash(facts):.2f} |
| 券商持仓 | equity={state.get('equity_positions')} options={state.get('option_positions')} |
"""
    except Exception as exc:
        broker_block = f"\n## 券商实时\n\n读取失败：`{exc}`\n"

def fmt_rows(rows, cols):
    if not rows:
        return "_无_\n"
    lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join(["---"] * len(cols)) + " |"]
    for r in rows:
        lines.append("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |")
    return "\n".join(lines) + "\n"

hb_age = ""
if heartbeat.get("received_at"):
    try:
        received = datetime.fromisoformat(heartbeat["received_at"])
        if received.tzinfo is None:
            received = received.replace(tzinfo=UTC)
        hb_age = f"{(datetime.now(UTC) - received.astimezone(UTC)).total_seconds():.0f}s ago"
    except Exception:
        hb_age = "?"

md = f"""---
title: 今日看板
updated: {now.isoformat(timespec='seconds')}
tags: [dashboard]
---

# 今日看板

> 自动生成 · {now.strftime('%Y-%m-%d %H:%M:%S %Z')}  
> 刷新：在仓库根目录执行 `./scripts/show_trading_dashboard.sh`  
> 含券商现金：`./scripts/show_trading_dashboard.sh --broker`（约 30–60 秒）

## 一句话

- **盘前观察名单**：{watch_line}
- **focus 拆分**：{focus_detail}
- **实盘持仓**：{len(live_open)} · 今日开仓 {entries}/{live_settings.max_entries_per_day} · 已实现 PnL **{stats['realized_pnl_today']:.4f}**
- **实盘账户（最近 RECONCILE）**：{recon_line}
- **模拟盘持仓**：{open_n} · 今日平仓 {trades_n} · 已实现 PnL **{paper_pnl:.2f}**
- **行情**：{heartbeat.get('symbol','?')} bar `{heartbeat.get('bar_timestamp','?')}`（{hb_age or 'no heartbeat'}）
- **期权实盘**：{'开' if live_settings.options_enabled else '关'}
- **Kill switch**：{'ON' if (root / 'var/KILL_SWITCH').exists() else 'off'}

{broker_block}

## 实盘持仓

{fmt_rows(live_open, ['instrument','symbol','quantity','entry_price','entry_cost_usd','stop_price','take_profit_price','opened_at'])}

## 实盘今日已平

{fmt_rows(live_closed, ['instrument','symbol','quantity','entry_price','exit_price','exit_reason','realized_pnl','opened_at','closed_at'])}

## 模拟盘今日已平

{fmt_rows(paper_closed_display, ['symbol','quantity','entry_price','exit_price','exit_reason','realized_pnl','opened_at','closed_at'])}

## 定时 Codex（今日）

{fmt_rows(scheduled, ['kind','status','n'])}

## 最近实盘事件

{fmt_rows(recent_live, ['created_at','event_type','payload'])}

## 服务

```
{chr(10).join(services)}
```

## 自己查的命令

```bash
cd {root}
./scripts/show_trading_dashboard.sh          # 刷新本页（本地，快）
./scripts/show_trading_dashboard.sh --broker # 加上券商现金
uv run trading-runtime status                # JSON 总览（含 live 本地摘要）
uv run trading-runtime live-state            # 券商真实账户（慢）
```
"""

print(md)
store.close()
con.close()
if obsidian is not None:
    obsidian.parent.mkdir(parents=True, exist_ok=True)
    obsidian.write_text(md, encoding="utf-8")
    print(f"\n--- wrote {obsidian} ---", file=sys.stderr)
PY
