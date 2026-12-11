#!/bin/bash
# Run by cron every 10 minutes: poll each app's phase-2 schedule and run phase 2 under alex when due and the phone is online;
# also check phase-1 window opening (local time, see phase1_start in apps/*.json).
DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/_env.sh"
cd "$APPDIR" || exit 1
"$PY" -m autocheckin phase1-tick >> "$STATE_DIR/gate.log" 2>&1
"$PY" -m autocheckin gate >> "$STATE_DIR/gate.log" 2>&1
