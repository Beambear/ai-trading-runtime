# macOS 准备

程序在 macOS 上运行 Python 常驻服务、Codex CLI 和 Robinhood MCP。

## 准备脚本

在仓库根目录执行：

```bash
chmod +x scripts/macos_prep.sh
./scripts/macos_prep.sh
```

脚本会安装 `uv` 和 Python 3.12，同步依赖，创建运行目录，把 `~/.local/bin` 写入 `~/.zprofile`，并安装一个防止睡眠的 LaunchAgent。电源设置需要管理员密码。

设置 `SKIP_PMSET=1` 可以跳过电源修改。

## 需要手动完成

```bash
codex login
codex mcp add robinhood-trading --url https://agent.robinhood.com/mcp/trading
codex mcp login robinhood-trading
codex mcp list
```

`codex mcp list` 应显示 `robinhood-trading` 已启用，并且已经完成 OAuth。

Codex 登录属于当前 macOS 用户。LaunchAgent 也要在同一用户下运行。如果开启了 FileVault，断电重启后需要先登录，服务才会启动。

接电源时，系统设置里应避免自动睡眠。可选配 UPS。

实盘使用你自己的 Robinhood 账户。公开样例关闭期权。先跑纸面。

## 验证

```bash
uv run trading-runtime health
```

这个命令只读账户，不下单。

## 下一步

按根目录 `README.md` 放入个人配置，先跑纸面。确认行情、决策和审计都正常之后，再打开实盘。
