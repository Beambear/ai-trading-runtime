#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

ALPACA_API_KEY="$(
  security find-generic-password -a "$USER" -s ALPACA_API_KEY -w
)" || {
  echo "Missing ALPACA_API_KEY in Keychain." >&2
  exit 2
}
ALPACA_SECRET_KEY="$(
  security find-generic-password -a "$USER" -s ALPACA_SECRET_KEY -w
)" || {
  echo "Missing ALPACA_SECRET_KEY in Keychain." >&2
  exit 2
}
export ALPACA_API_KEY ALPACA_SECRET_KEY

cd "$ROOT"
exec uv run trading-runtime market-data \
  --feed "${ALPACA_FEED:-iex}" \
  --output "$ROOT/var/live_bars.jsonl" \
  --heartbeat "$ROOT/var/market_data_heartbeat.json"
