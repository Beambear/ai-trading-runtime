#!/usr/bin/env bash
set -euo pipefail

read -r -p "Alpaca API key: " api_key
read -r -s -p "Alpaca secret key: " secret_key
echo

if [[ -z "$api_key" || -z "$secret_key" ]]; then
  echo "Both values are required." >&2
  exit 2
fi

security add-generic-password -a "$USER" -s ALPACA_API_KEY -w "$api_key" -U
security add-generic-password -a "$USER" -s ALPACA_SECRET_KEY -w "$secret_key" -U
echo "Stored Alpaca credentials in macOS Keychain."
