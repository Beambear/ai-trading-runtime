# 实盘交易

账户号和限额写在本机的 `user/config/live.yaml`。公开样例是 `config/live.example.yaml`，其中 `enabled` 为 false。

## 下单约束

碎股使用 `type=market` 和 `regular_hours`，不能在券商挂驻留止损。止损价和止盈价由本地行情触发。

现金账户卖出后资金要到下一交易日才结算。如果账户是现金账户，把 `require_settled_cash` 设为 true。样例按可用现金立即能再买来写，因此该项为 false。操作者要按自己的账户类型设置。

价格监控走本地 Alpaca 行情。下单、平仓和对账走 Codex 调用 Robinhood MCP。决策调用不加载 MCP。订单参数由 Python 计算，成交后回读订单状态。

## 当前规则

以操作者自己的 `user/config/live.yaml` 为准。公开样例中的主要值：

| 参数 | 样例值 | 作用 |
|---|---|---|
| `strategy` | `hold` | 定时决策选择观察名单股票，并给出持有时间、止损和止盈 |
| `symbol` | 空 | 不按固定代码开盘买入 |
| `options_enabled` | `false` | 不开新的期权仓 |
| `max_equity_notional_usd` | 未设置 | 买入使用保留金以外的可用现金 |
| `min_equity_notional_usd` | 40 | 低于这个金额不下单 |
| `max_entries_per_day` | 10 | 每日开仓次数上限 |
| `min_cash_reserve_usd` | 5 | 保留现金 |
| `entry_start_time` / `entry_end_time` | 06:35 / 11:30 PT | 新开仓窗口 |
| `equity_flat_time` | 未设置 | 正股不在收盘强制平仓 |
| `hold_extend_enabled` | `true` | 第一次持有到期时允许续期一次 |

`etf_symbols` 中的标的不能新买。持有时间下限见 `src/trading/hold_policy.py`。

`var/KILL_SWITCH` 只拦开仓，不拦平仓。

## 启动

先做只读检查：

```bash
uv run trading-runtime live-state
```

确认账户、限额和纸面链路之后，再把 `enabled` 设为 true，并启动：

```bash
./scripts/run_live_daemon.sh
```

这个脚本会提交真钱订单，启动参数要求显式确认这是实盘。日志在 `var/logs/live.out.log` 和 `var/logs/live.err.log`。

## 数据

实盘和纸面分表保存：

- `live_positions`：实盘仓位、成本、止损、止盈、平仓原因和已实现盈亏
- `live_orders`：每一次真实下单尝试

`LiveTrader.reconcile()` 对比券商仓位和本地记录。不一致时写入 `LIVE_RECONCILE`。

## Codex 白名单

Robinhood MCP 工具在 `~/.codex/config.toml` 里授权。决策调用使用 `--ignore-user-config`，不加载这些工具。只有显式允许 MCP 的下单路径才能触达券商。

实盘下单使用 `place_equity_order`。期权工具只在打开期权交易时需要。
