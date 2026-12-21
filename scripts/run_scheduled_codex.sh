#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

mkdir -p "$ROOT/var/logs"
printf '{"strategy_id":"spy_scheduled_codex","started_at":"%s"}\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  > "$ROOT/var/scheduled_runtime_state.json"

exec uv run trading-runtime scheduled-daemon \
  --feed "$ROOT/var/live_bars.jsonl" \
  --database "$ROOT/var/trading.db"
