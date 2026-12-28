#!/usr/bin/env bash
# server-monitor one-line installer (Linux/macOS), idempotent.
# curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sudo bash
set -euo pipefail
RAW="${SM_RAW:-https://raw.githubusercontent.com/iamnexa-us/server-monitor/main}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
for f in install.sh server-monitor.py VERSION SHA256SUMS; do
  curl -fsSL "$RAW/linux/$f" -o "$TMP/$f" || true
done
SM_REPO="$RAW/linux" bash "$TMP/install.sh" "$@"
