#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

mkdir -p "$ROOT/var/logs"
exec uv run trading-runtime pre-market \
  --database "$ROOT/var/trading.db"
