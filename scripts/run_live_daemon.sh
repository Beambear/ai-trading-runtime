#!/usr/bin/env bash
# Real money. This trades the configured Robinhood account.
# Start it only after the paper path is working and live.yaml is enabled.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

mkdir -p "$ROOT/var/logs"
printf '{"runtime":"live","started_at":"%s"}\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  > "$ROOT/var/live_runtime_state.json"

exec uv run trading-runtime live-daemon \
  --feed "$ROOT/var/live_bars.jsonl" \
  --database "$ROOT/var/trading.db" \
  --i-understand-this-is-real-money
