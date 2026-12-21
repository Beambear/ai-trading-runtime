# 运行手册

程序可以只跑纸面，也可以在 `user/config/live.yaml` 打开后下实盘订单。默认从纸面开始。

## 日常命令

在仓库根目录执行：

```bash
uv run trading-runtime health
uv run ruff check src tests
uv run pytest -q
uv run trading-runtime status
uv run trading-runtime kill-switch on
uv run trading-runtime kill-switch off
```

`health` 只做只读账户检查。

## 行情

```bash
./scripts/store_alpaca_credentials.sh
./scripts/run_alpaca_feed.sh
```

Alpaca 密钥保存在 macOS 钥匙串，名称是 `ALPACA_API_KEY` 和 `ALPACA_SECRET_KEY`。默认行情是 IEX。行情写入 `var/live_bars.jsonl`，心跳写入 `var/market_data_heartbeat.json`。

## 纸面

持有策略下，纸面进程只管理已有纸面仓位的止损、止盈和持有到期。新的纸面开仓由定时决策写入。`DECISION_MODE` 只在策略不是持有时决定分钟触发后的纸面决策。

## 审计

默认数据库是 `var/trading.db`。事件的 `payload_json` 保存当时的快照或决策。

```bash
sqlite3 var/trading.db \
  "select id,event_type,correlation_id,created_at from audit_log order by id desc limit 20;"
```

## LaunchAgent

先渲染模板，再自行复制和加载：

```bash
./scripts/render_launch_agents.sh
cp user/deploy/com.aitrading.market-data.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.aitrading.market-data.plist
```

纸面、定时决策、盘前、实盘和每日学习各有一份模板。实盘那一份只在纸面链路确认可用之后再加载。

停止示例：

```bash
launchctl bootout gui/$(id -u)/com.aitrading.paper
launchctl bootout gui/$(id -u)/com.aitrading.market-data
```
