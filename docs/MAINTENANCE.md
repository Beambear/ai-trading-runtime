# 维护与运维

在仓库根目录执行命令。公开模板使用 `com.aitrading.*`。如果实际 Label 不同，以 `user/config/launch_agents.yaml` 为准。

## 查看状态

```bash
uv run trading-runtime status
uv run trading-runtime health --timeout 120
```

开盘后 `market_data.status` 应为 `fresh`。闭市且尚未收到任何 bar 时，`missing` 是正常的。`kill_switch` 正常为 false。

```bash
launchctl print gui/$(id -u)/com.aitrading.market-data | grep -E 'state =|pid =|last exit code'
launchctl print gui/$(id -u)/com.aitrading.paper | grep -E 'state =|pid =|last exit code'
launchctl print gui/$(id -u)/com.aitrading.scheduled-codex | grep -E 'state =|pid =|last exit code'
launchctl print gui/$(id -u)/com.aitrading.live | grep -E 'state =|pid =|last exit code'
```

行情、纸面、定时决策和已启用的实盘进程应为 `running`。盘前在工作日 06:15 运行，每日学习在 13:15 PT 运行。

`last exit code = 143` 如果紧跟 `kickstart -k`，表示旧进程被正常结束。

## 日志

```bash
tail -f var/logs/market-data.err.log
tail -f var/logs/paper-runtime.err.log
tail -f var/logs/scheduled-codex.err.log
tail -f var/logs/live.err.log
tail -f var/logs/daily-learning.err.log
tail -f var/logs/pre-market.err.log
```

## 审计

```bash
sqlite3 var/trading.db '
SELECT id,event_type,correlation_id,created_at
FROM audit_log
ORDER BY id DESC
LIMIT 30;'
```

纸面仓位在 `paper_positions`，实盘仓位在 `live_positions`。持有中的仓位应带有买入时的止损、止盈和持有计划。

## Kill switch

```bash
uv run trading-runtime kill-switch on
uv run trading-runtime kill-switch off
```

Kill switch 禁止新开仓，行情采集和已有仓位的退出继续运行。

## 启动与停止

先渲染模板：

```bash
./scripts/render_launch_agents.sh
```

重启示例：

```bash
launchctl kickstart -k gui/$(id -u)/com.aitrading.market-data
launchctl kickstart -k gui/$(id -u)/com.aitrading.paper
launchctl kickstart -k gui/$(id -u)/com.aitrading.scheduled-codex
launchctl kickstart -k gui/$(id -u)/com.aitrading.live
```

手动运行一次：

```bash
uv run trading-runtime pre-market
uv run trading-runtime daily-learning
uv run trading-runtime daily-learning --dry-run
```

学习日记在 `user/journal/daily-learning/`。提案在 `user/learning/proposals/`。是否把通过测试的改动写入运行树，由 `user/config/learning_agent.yaml` 的 `production_changes_allowed` 决定。公开样例里这项是 false。

定时决策的时间窗在 `config/scheduled_strategy.yaml`：工作日 06:35 到 12:30 PT，每 30 分钟一次。

## 测试

```bash
uv sync --all-extras
uv run ruff check src tests
uv run pytest -q
```

## 备份

```bash
mkdir -p backups
sqlite3 var/trading.db ".backup 'backups/trading.db'"
```

运行期间不要删除 `var/trading.db` 和 `var/live_bars.jsonl`。

## 常见故障

行情不是 `running` 时，检查 `var/logs/market-data.err.log` 和钥匙串里的 Alpaca 密钥，然后重启行情服务。

`AI_FAILED` 持续增加时，检查 `codex login`、`codex mcp list` 和对应错误日志。需要暂停开仓时打开 kill switch。

Codex 与 Robinhood 的登录属于当前 macOS 用户。LaunchAgent 也要在同一用户下运行。
