#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
cd "$ROOT"

# Hold strategy: this process only manages paper exits. DECISION_MODE applies
# only when the live strategy is not hold.
DECISION_MODE="${DECISION_MODE:-safe}"
case "$DECISION_MODE" in
  safe|baseline|codex) ;;
  *)
    echo "Invalid DECISION_MODE: $DECISION_MODE" >&2
    exit 2
    ;;
esac
printf '{"decision_mode":"%s","started_at":"%s"}\n' \
  "$DECISION_MODE" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  > "$ROOT/var/runtime_state.json"
exec uv run trading-runtime daemon \
  --feed "$ROOT/var/live_bars.jsonl" \
  --database "$ROOT/var/trading.db" \
  --decision-mode "$DECISION_MODE"
