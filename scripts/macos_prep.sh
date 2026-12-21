#!/usr/bin/env bash
# macOS trading host prep. Re-run after OS updates.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="${HOME}/.local/bin:${PATH}"

echo "==> macOS prep (project: $ROOT)"

if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="${HOME}/.local/bin:${PATH}"
fi

echo "==> Python 3.12 via uv"
uv python install 3.12
cd "$ROOT"
uv sync --all-extras

mkdir -p var/logs memory var/run
touch var/logs/.gitkeep

echo "==> Codex CLI"
if command -v codex >/dev/null 2>&1; then
  codex --version
  codex mcp list || true
else
  echo "Codex is not installed. Install and authenticate it before running health checks."
fi

echo "==> Shell PATH for uv"
ZPROFILE="${HOME}/.zprofile"
LINE='export PATH="$HOME/.local/bin:$PATH"'
if [[ -f "$ZPROFILE" ]] && grep -Fq '.local/bin' "$ZPROFILE"; then
  echo "PATH already configured in .zprofile"
else
  printf '\n# uv (ai-trading-runtime)\n%s\n' "$LINE" >> "$ZPROFILE"
  echo "Appended uv PATH to ~/.zprofile"
fi

echo "==> Power settings (requires admin password once)"
if [[ "${SKIP_PMSET:-}" != "1" ]]; then
  sudo pmset -c sleep 0 displaysleep 0 disksleep 0 standby 0 powernap 0 autorestart 1 || true
  sudo systemsetup -setrestartpowerfailure on 2>/dev/null || true
  sudo systemsetup -setusingnetworktime on 2>/dev/null || true
fi

echo "==> Prevent sleep while trading service runs (LaunchAgent helper)"
PLIST_ID="${CAFFEINATE_LABEL:-}"
if [[ -z "$PLIST_ID" ]]; then
  PLIST_ID="$(
    uv run python - "$ROOT" <<'PY'
from pathlib import Path
import sys
from trading.settings import load_launch_agent_settings
print(load_launch_agent_settings(Path(sys.argv[1])).caffeinate)
PY
  )"
fi
PLIST="${HOME}/Library/LaunchAgents/${PLIST_ID}.plist"
mkdir -p "${HOME}/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_ID}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-dims</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/${PLIST_ID}" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl enable "gui/$(id -u)/${PLIST_ID}"
echo "Loaded ${PLIST_ID} (caffeinate -dims)"

echo ""
echo "==> Manual steps (cannot automate):"
echo "  1. Codex CLI: stay logged in; robinhood-trading MCP must show enabled + OAuth."
echo "  2. System Settings → Energy: prevent sleep on power adapter (verify)."
echo "  3. Optional: UPS; FileVault unlock at boot if using headless restart."
echo ""
echo "==> Verify Robinhood MCP through Codex (read-only):"
echo "  cd $ROOT && uv run trading-runtime health"
