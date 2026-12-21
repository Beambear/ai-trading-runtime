# AI trading runtime

这是一套在 macOS 上运行的股票交易程序。行情来自 Alpaca，决策来自 Codex，实盘下单通过 Codex 调用 Robinhood MCP。风控、持仓和审计由本仓库的 Python 代码执行，记录在本地 SQLite。

程序可以只跑纸面，也可以在你自己的 Robinhood 账户上下真钱订单。默认应从纸面开始。它不是投资建议，也不保证收益。

## 架构

```text
Alpaca 一分钟 K 线
  → var/live_bars.jsonl
  → 盘前 Codex：当日观察名单
  → 定时 Codex：工作日 06:35 PT 起，之后每 30 分钟到 12:30
       决定 ENTER / WAIT / REJECT / EXIT
       买入时同时给出持有分钟数、止损价、止盈价
  → 硬风控
  → 纸面成交，以及在实盘打开时的 Robinhood 订单
  → 持有期间按该笔的止损价、止盈价退出；都未碰到则按持有时间退出
  → 第一次持有到期时可续期一次，续期时重设持有时间、止损和止盈
  → 收盘后学习进程写日记，并在隔离副本里验证代码改动
```

职责分开：

| 部分 | 做什么 |
|---|---|
| `src/trading/market_data.py` | 接收 Alpaca 分钟线并写入本地文件 |
| `src/trading/pre_market.py` | 开盘前生成观察名单和盘前笔记 |
| `src/trading/scheduled.py` | 按交易时段调用决策 |
| `src/trading/codex_adapter.py` | 调用 Codex，校验结构化决策；下单时经 MCP 访问 Robinhood |
| `src/trading/live_risk.py` | 实盘硬限制：现金、报价时效、价差、交易时段、禁止新买的 ETF |
| `src/trading/live.py` | 实盘开仓、平仓、止损止盈、续期和券商对账 |
| `src/trading/paper.py` | 纸面持仓和同样的出场规则 |
| `src/trading/learning.py` | 收盘后根据当日证据写学习笔记 |

决策模型看不到下单工具。真正下单的是运行时，而且每笔订单都会回读券商状态。碎股只能下市价单，不能在券商挂驻留止损，所以止损和止盈由本地行情触发。

当前实盘策略是持有：定时决策选择观察名单里的股票，并给出这笔交易自己的持有时间、止损价和止盈价。最短持有时间由代码按交易日执行，2026-12-21 之前为 60 分钟，从该日起为 30 分钟，最长 48 小时。持有时间未到时，提前的 `EXIT` 会被忽略。

## 目录

可以公开的部分：

| 路径 | 内容 |
|---|---|
| `src/`、`tests/`、`schemas/` | 程序、测试和决策格式 |
| `config/*.yaml` | 不含个人账户的公共配置 |
| `config/*.example.yaml` | 个人配置的空白样例 |
| `scripts/`、`deploy/` | 启动脚本和本机 LaunchAgent 模板 |
| `memory/trading_principles.md` | 决策时读取的交易原则 |
| `docs/` | 更细的运行说明 |

只留在本机、已被 git 忽略的部分：

| 路径 | 内容 |
|---|---|
| `user/config/` | 账户号、实盘开关、Obsidian 路径、学习进程开关 |
| `user/journal/` | 盘前笔记和每日学习笔记 |
| `user/learning/` | 学习提案、更新日志、实验结果和研究板 |
| `var/` | 行情文件、交易数据库、日志和运行状态 |

`deploy/` 里的 plist 是模板，路径写成 `__REPO_ROOT__`。用 `./scripts/render_launch_agents.sh` 生成带本机路径的副本，再自行决定是否加载。

## 初始化

需要 macOS、Python 3.12、`uv`、已登录的 Codex CLI，以及 Alpaca 行情密钥。实盘还需要 Robinhood 账户，并在 Codex 里完成 Robinhood MCP 登录。

### 1. 安装依赖

```bash
uv sync --all-extras
mkdir -p var/logs user/config user/journal user/learning
uv run ruff check src tests
uv run pytest -q
```

### 2. 放入个人配置

```bash
mkdir -p user/config user/journal user/learning
cp config/live.example.yaml user/config/live.yaml
cp config/learning_agent.example.yaml user/config/learning_agent.yaml
cp config/pre_market_agent.example.yaml user/config/pre_market_agent.yaml
cp config/launch_agents.example.yaml user/config/launch_agents.yaml
```

然后编辑这三个文件：

- `user/config/live.yaml`：填入 Robinhood 账户号。在你确认要实盘之前，保持 `enabled: false`。
- `user/config/learning_agent.yaml`：如需同步到 Obsidian，把 `obsidian_journal_dir` 改成库里的日记目录；不需要就保持 `null`。
- `user/config/pre_market_agent.yaml`：盘前笔记的 Obsidian 目录，同样可以留 `null`。

公共策略参数仍在 `config/`，例如 `config/risk.yaml`、`config/scheduled_strategy.yaml` 和 `config/experiments.yaml`。

### 3. Alpaca 行情

在 Alpaca 创建 API key。本程序只用它接收行情，不用 Alpaca 下单。

```bash
./scripts/store_alpaca_credentials.sh
```

密钥写入当前 macOS 用户的钥匙串，名称是 `ALPACA_API_KEY` 和 `ALPACA_SECRET_KEY`。默认行情是 IEX，不是全市场 SIP，成交量和价格可能不完整。

### 4. Codex 和 Robinhood MCP

```bash
codex login
codex mcp add robinhood-trading --url https://agent.robinhood.com/mcp/trading
codex mcp login robinhood-trading
codex mcp list
uv run trading-runtime health
```

`health` 只做只读账户检查。MCP 登录属于当前 macOS 用户，之后的 LaunchAgent 也要在同一用户下运行。

### 5. 先跑纸面

一个终端启动行情，另一个终端启动纸面和定时决策：

```bash
./scripts/run_alpaca_feed.sh
./scripts/run_paper_daemon.sh
./scripts/run_scheduled_codex.sh
```

盘前名单：

```bash
./scripts/run_pre_market.sh
```

查看状态：

```bash
uv run trading-runtime status
```

紧急停止开仓：

```bash
uv run trading-runtime kill-switch on
```

### 6. 实盘

只有在纸面链路确认可用、并且 `user/config/live.yaml` 里的账户号和限额都已核对之后，才把 `enabled` 改为 `true`，再启动：

```bash
./scripts/run_live_daemon.sh
```

这个脚本会提交真钱订单。启动参数要求显式确认这是实盘。

### 7. 开机常驻

`deploy/` 中的 plist 是模板。先渲染出带本机路径的副本，再自行复制和加载：

```bash
./scripts/render_launch_agents.sh
cp user/deploy/com.aitrading.market-data.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.aitrading.market-data.plist
```

行情、纸面、定时决策、盘前、实盘和每日学习各有一份 plist。实盘那一份不要在纸面验证完成前加载。Label 写在 `user/config/launch_agents.yaml`。

每日学习默认在 13:15 PT 运行。样例配置里 `production_changes_allowed` 为 `false`，学习进程只写提案，不改正在运行的代码。只有你自己的 `user/config/learning_agent.yaml` 打开这个开关时，通过测试的改动才会合入并重启交易进程。

## 更多说明

- [实盘规则](docs/LIVE_TRADING.md)
- [运行手册](docs/OPERATIONS.md)
- [macOS 准备](docs/MACOS_PREP.md)
- [当前架构笔记](docs/CURRENT_ARCHITECTURE.md)

本仓库使用 GPL-3.0 许可证，全文见 [LICENSE](LICENSE)。
