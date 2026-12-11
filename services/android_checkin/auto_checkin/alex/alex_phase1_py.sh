#!/bin/bash
# Usage: alex_phase1_py.sh <app>   (app = wukong | wandou)
# Started on schedule: claude_alex runs and supervises this app's phase 1; on success phase 2 is scheduled per config.
APP_NAME="$1"
[[ -n "$APP_NAME" ]] || { echo "usage: alex_phase1_py.sh <app>"; exit 2; }
DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/_env.sh"
KLOG="$STATE_DIR/alex_${APP_NAME}_phase1_$(date +%Y%m%d).log"

# Random in-window delay: the scheduler fires at window start; a random sleep spreads posts across the window (not on the hour)
cd "$APPDIR" || exit 1
DELAY=$("$PY" -m autocheckin phase1-delay "$APP_NAME" 2>/dev/null || echo 0)
echo "[$(date '+%F %T')] alex_phase1[$APP_NAME] starting after random window delay of $((DELAY/60)) min" >> "$RUN_LOG"
sleep "$DELAY"

# Cheap device probe before starting alex: no device -> don't waste a model run; preflight alerts via Bark, we just skip
if ! "$PY" -m autocheckin preflight "$APP_NAME" phase1 >> "$KLOG" 2>&1; then
  echo "[$(date '+%F %T')] alex_phase1[$APP_NAME] no device, skipped (alex not started)" >> "$RUN_LOG"
  exit 0
fi

device_lock 7200 || { echo "[$(date '+%F %T')] alex_phase1[$APP_NAME] timed out waiting for device lock, skipped" >> "$RUN_LOG"; exit 1; }
RUN_START=$(date +%s.%N)   # start of this run (sub-second, so shots left by a previous run in the same second are excluded): failure notices only attach this app's screenshots taken after it (lock held until script exit)
{
  echo "===== alex_phase1[$APP_NAME] $(date '+%F %T') ====="
  "$PY" -m autocheckin.alex_agent "$APP_NAME" phase1 \
    "$DIR/prompts/${APP_NAME}_phase1.md" ALEX_PHASE1_OK
  echo "===== alex agent session ended, exit code $? ====="
} >> "$KLOG" 2>&1

# alex session over (diagnosis done), fallback screen-off: on success the flow already did it (idempotent); on failure do it here
adb shell svc power stayon false >/dev/null 2>&1
adb shell input keyevent 223 >/dev/null 2>&1
sleep 1   # verify the screen really slept: if 223 was ignored (still Awake), send POWER (26) as fallback
adb shell dumpsys power 2>/dev/null | grep -q "mWakefulness=Awake" && adb shell input keyevent 26 >/dev/null 2>&1

# Success check + schedule phase 2 (delay_after_share or next_day_at, per app config)
cd "$APPDIR" && "$PY" -m autocheckin after-phase1 "$APP_NAME" >> "$KLOG" 2>&1
rc=$?
echo "[$(date '+%F %T')] alex_phase1[$APP_NAME] after-phase1 rc=$rc" >> "$RUN_LOG"
# phase1 success is an intermediate step (no notice); failure = still not posted after alex -> push failure notice
# (--msg is the Chinese notification text sent to the owner)
if [ $rc -ne 0 ]; then
  "$PY" -m autocheckin notify "$APP_NAME" phase1 fail --since "$RUN_START" \
    --msg "分享朋友圈失败,claude_alex 介入后仍未搞定,phase2 未预约,需人工看看" >> "$KLOG" 2>&1
fi
exit $rc
