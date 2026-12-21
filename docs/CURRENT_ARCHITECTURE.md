# 当前运行架构

系统在 macOS 上运行。行情来自 Alpaca IEX。决策来自 Codex。实盘下单通过 Codex 调用 Robinhood MCP。风控、持仓和审计由本仓库代码执行，记录在 `var/trading.db`。

纸面和实盘是两条并行账本。纸面成交不发送到券商。实盘只在 `user/config/live.yaml` 的 `enabled` 为 true 时下单。

## 数据流

```text
Alpaca IEX 一分钟 K 线
  → var/live_bars.jsonl
  → 盘前：当日观察名单
  → 定时 Codex：观察名单上的决策
  → 硬风控
  → 纸面成交；实盘打开时同时下 Robinhood 订单
  → 止损、止盈或持有到期后退出
  → 收盘后学习进程写日记，并在隔离副本里验证改动
```

决策调用带 `--ignore-user-config`，看不到 Robinhood MCP。下单由运行时发起，每笔订单都会回读券商状态。

## 常驻与定时任务

模板使用这些 Label。如果实际 Label 不同，写在 `user/config/launch_agents.yaml`。

| 任务 | Label | 作用 |
|---|---|---|
| 行情 | `com.aitrading.market-data` | 把 Alpaca 分钟线写入 `var/live_bars.jsonl` |
| 纸面 | `com.aitrading.paper` | 维护纸面仓位，并按持有、止损、止盈出场 |
| 定时决策 | `com.aitrading.scheduled-codex` | 工作日 06:35 PT 第一次决策，之后每 30 分钟到 12:30 |
| 盘前 | `com.aitrading.pre-market` | 工作日 06:15 PT 生成观察名单 |
| 实盘 | `com.aitrading.live` | 实盘开仓、平仓、对账 |
| 每日学习 | `com.aitrading.daily-learning` | 13:15 写日记并验证隔离改动 |

盘前名单最多 6 只，每只带 `focus=equity|option|both`。隔夜仍持有的正股会加入当天名单，标记 `held: true`。没有当日名单时，新开仓被拒绝。

## 持有策略

实盘策略是持有。`user/config/live.yaml` 里的 `symbol` 留空。定时决策选择观察名单中的股票，并在买入时给出：

- `expected_hold_minutes`
- `stop_price`
- `take_profit_price`

持有时间下限由 `src/trading/hold_policy.py` 按美西交易日计算：2026-12-21 之前为 60 分钟，从该日起为 30 分钟。上限 2880 分钟，也就是买入后 48 小时。持有时间未到时，提前的 `EXIT` 会被忽略。价格先碰到该笔的止损或止盈，就按那个价格卖。

第一次持有到期时，如果 `hold_extend_enabled` 为 true，系统再问一次是否续期。续期必须重新给出持有时间、止损和止盈，新价格替换买入时的价位。续期后的持有到期即卖出，不再第二次续期。

新买入只发生在 `entry_start_time` 到 `entry_end_time`。`etf_symbols` 里的标的不能新买；已有 ETF 仓位只在现金不够支付一笔观察名单买入时卖出。单笔买入使用保留金以外的可用现金，低于 `min_equity_notional_usd` 不下单。`options_enabled` 为 false 时不开期权。

纸面使用同一套持有时钟、止损和止盈。纸面配置里的百分比止损止盈只在仓位没有带上决策价格时使用。

## 决策与风控

定时决策输出 `ENTER`、`WAIT`、`REJECT` 或 `EXIT`，格式见 `schemas/scheduled_trading_decision.schema.json`。模型名和推理强度在 `config/system.yaml`。

实盘硬限制在 `user/config/live.yaml`，由 `src/trading/live_risk.py` 执行。纸面硬限制在 `config/risk.yaml`。`var/KILL_SWITCH` 存在时禁止新开仓，已有仓位仍可平仓。

券商读数先核对账户号和现金是否可信，再与本地仓位对账。对不上的读取按故障处理，不据此平掉本地仓位。

## 学习与回放

学习进程把日记写到 `user/journal/daily-learning/`，提案写到 `user/learning/proposals/`。`production_changes_allowed` 为 false 时只保留提案。为 true 且隔离环境中的 ruff 与 pytest 通过时，改动写入运行树；随后完整测试失败则回滚。

`trading-runtime backtest` 用 `config/experiments.yaml` 对本地行情做确定性回放。改变进出场规则的想法先写成参数变体，再看回放结果。

## 限制

- 默认行情是 IEX，不是全市场 SIP。
- 碎股只能下市价单，止损和止盈由本地行情触发。
- 告警是本机通知和 `var/logs/alerts.log`。
- 没有 Web UI。
