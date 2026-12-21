#!/usr/bin/env bash
# Render deploy/*.plist templates with this checkout's path.
# Writes into user/deploy by default. Does not copy into LaunchAgents or load anything.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/user/deploy}"
mkdir -p "$OUT"
for src in "$ROOT"/deploy/*.plist; do
  name="$(basename "$src")"
  sed -e "s|__REPO_ROOT__|${ROOT}|g" -e "s|__HOME__|${HOME}|g" "$src" > "$OUT/$name"
  echo "wrote $OUT/$name"
done
echo "Rendered templates only. Review them, then copy into ~/Library/LaunchAgents/ yourself."
