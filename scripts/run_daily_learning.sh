#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

mkdir -p "$ROOT/var/logs"
# Retention first; a failure here must never block the learning run.
uv run trading-runtime maintain --database "$ROOT/var/trading.db" || true
exec uv run trading-runtime daily-learning \
  --database "$ROOT/var/trading.db"
