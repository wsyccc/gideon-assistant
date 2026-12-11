#!/bin/bash
# Usage: alex_phase2_py.sh <app>
# Started by the python gate when due: claude_alex runs and supervises this app's phase 2 (screenshot + upload).
APP_NAME="$1"
[[ -n "$APP_NAME" ]] || { echo "usage: alex_phase2_py.sh <app>"; exit 2; }
DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/_env.sh"
KLOG="$STATE_DIR/alex_${APP_NAME}_phase2_$(date +%Y%m%d).log"

# Cheap device probe before starting alex: no device -> don't waste a model run; preflight alerts via Bark, we just skip
cd "$APPDIR" || exit 1
if ! "$PY" -m autocheckin preflight "$APP_NAME" phase2 >> "$KLOG" 2>&1; then
  echo "[$(date '+%F %T')] alex_phase2[$APP_NAME] no device, skipped (alex not started)" >> "$RUN_LOG"
  exit 0
fi

device_lock 7200 || { echo "[$(date '+%F %T')] alex_phase2[$APP_NAME] timed out waiting for device lock, skipped" >> "$RUN_LOG"; exit 1; }
RUN_START=$(date +%s.%N)   # start of this run (sub-second, so shots left by a previous run in the same second are excluded): failure notices only attach this app's screenshots taken after it (lock held until script exit)
{
  echo "===== alex_phase2[$APP_NAME] $(date '+%F %T') ====="
  "$PY" -m autocheckin.alex_agent "$APP_NAME" phase2 \
    "$DIR/prompts/${APP_NAME}_phase2.md" ALEX_PHASE2_OK
  echo "===== alex agent session ended, exit code $? ====="
} >> "$KLOG" 2>&1

# alex session over (diagnosis done), fallback screen-off: on success the flow already did it (idempotent); on failure do it here
adb shell svc power stayon false >/dev/null 2>&1
adb shell input keyevent 223 >/dev/null 2>&1
sleep 1   # verify the screen really slept: if 223 was ignored (still Awake), send POWER (26) as fallback
adb shell dumpsys power 2>/dev/null | grep -q "mWakefulness=Awake" && adb shell input keyevent 26 >/dev/null 2>&1

cd "$APPDIR" || exit 1
if grep -q "ALEX_PHASE2_OK" "$KLOG"; then
  echo "[$(date '+%F %T')] alex_phase2[$APP_NAME] succeeded, weekly check-in complete ✅" >> "$RUN_LOG"
  "$PY" -m autocheckin notify "$APP_NAME" phase2 ok >> "$KLOG" 2>&1
else
  echo "[$(date '+%F %T')] alex_phase2[$APP_NAME] success not confirmed, see $KLOG" >> "$RUN_LOG"
  # --msg is the Chinese notification text sent to the owner.
  "$PY" -m autocheckin notify "$APP_NAME" phase2 fail --since "$RUN_START" \
    --msg "截图上传失败,claude_alex 介入后仍未搞定,需人工看看" >> "$KLOG" 2>&1
  exit 1
fi
