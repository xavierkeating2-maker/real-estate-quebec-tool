#!/usr/bin/env bash
# Unload + remove the qc-screener launchd agents (nightly + weekly).
# Leaves data/logs/ and ~/.qc-screener.env untouched.
set -euo pipefail

LABELS=("com.qc-screener.nightly" "com.qc-screener.weekly")

for LABEL in "${LABELS[@]}"; do
    PLIST_DST="$HOME/Library/LaunchAgents/${LABEL}.plist"
    if [ -f "$PLIST_DST" ]; then
        launchctl unload "$PLIST_DST" 2>/dev/null || true
        rm "$PLIST_DST"
        echo "OK  Uninstalled $LABEL (plist removed, logs kept)"
    else
        echo "$LABEL is not installed (no plist at $PLIST_DST)."
    fi
done
