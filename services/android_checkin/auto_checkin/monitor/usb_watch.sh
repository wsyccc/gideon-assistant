#!/bin/bash
# USB/adb connection monitor -- each run logs one line to state/usb_watch.log (cron every 5 minutes on server)
# and sends notifications on drop / recovery according to the rules below.
#
# Notification policy (see the "notifications" section below and monitor/phone_down.py):
#   - Drop: rule out the observer first (no alert right after server boot), then read the router device table; alert
#     once when the rules say so; then remind every 6 hours + warn before a check-in window.
#   - Recovery: only if the drop was alerted, send "recovered, it was X".
#   - Everything else only goes to usb_watch.log; the first run just records a baseline.
#   - Notification titles / bodies and the `why` cause texts are read by the family: Chinese by design.
#
# ★ Scheduler pitfall: scheduled jobs have a minimal PATH -> adb must be an absolute path, or it falsely reports DOWN.
# ★ On macOS the physical USB layer is checked with ioreg; drops are soft-retried first to rule out adb server blips.
DIR="$(cd "$(dirname "$0")/../alex" && pwd)"
source "$DIR/_env.sh"                              # runtime dir, adb, notify env (private env lives in the runtime dir)
LOG="$STATE_DIR/usb_watch.log"
STATEFILE="$STATE_DIR/usb_watch.state"
TS="$(date '+%F %T %Z')"
# The only MI 6 entry (adbdoor): reinstall the door if a platform-tools upgrade overwrote it (no-op on machines that never had it);
# this script only sends fixed read-only commands and talks to the real adb (so a manual in-session run is not refused and reported as offline)
"$PY" "$APPDIR/autocheckin/adbdoor.py" ensure "$HOME/opt/platform-tools/adb" >> "$LOG" 2>&1
if [ -x "$ADB.real" ]; then ADB="$ADB.real"; fi
now="${USB_WATCH_EPOCH:-$(date +%s)}"      # tests can inject the clock (replaying real logs)

push_send() {   # $1=title $2=body $3=category (config/notify.toml); via the executor notify.owner_push; failures never break the main flow
  if [ -n "${USB_WATCH_PUSH_STUB:-}" ]; then echo "$3|$1|${2//$'\n'/\\n}" >> "$USB_WATCH_PUSH_STUB"; return 0; fi   # for tests (body newlines recorded as \n)
  ( cd "$APPDIR" && "$PY" -c "
import sys
from autocheckin import notify
r = notify.push(sys.argv[1], sys.argv[2], sys.argv[3])
print('push:', r)
" "$1" "$2" "$3" ) >> "$LOG" 2>&1
}

# The phone address comes from one place: state/adb_wifi.txt (written by wifi-setup); PHONE_ADDR overrides
PHONE_ADDR="${PHONE_ADDR:-$(head -1 "${AUTOCHECKIN_WIFI_FILE:-$STATE_DIR/adb_wifi.txt}" 2>/dev/null | tr -d '[:space:]')}"
case "$PHONE_ADDR" in *:*) ;; ?*) PHONE_ADDR="$PHONE_ADDR:5555" ;; esac
connect_out=""
UNAME="${USB_WATCH_UNAME:-$(uname)}"   # tests can inject Linux / Darwin, independent of the test host

# macOS has no GNU timeout (calling it directly meant "command not found" and adb connect never ran);
# try timeout / gtimeout, else run bare (adb connect has its own connect timeout). USB_WATCH_NO_TIMEOUT=1 forces the bare branch (tests)
run_timeout() {
  local t="$1"; shift
  if [ -z "${USB_WATCH_NO_TIMEOUT:-}" ] && command -v timeout >/dev/null 2>&1; then timeout "$t" "$@"
  elif [ -z "${USB_WATCH_NO_TIMEOUT:-}" ] && command -v gtimeout >/dev/null 2>&1; then gtimeout "$t" "$@"
  else "$@"; fi
}

# ---- sample the current connection state (on drop: reconnect + adb connect up to 3 times) ----
# reconnect only resets existing transports; after a network drop resets a transport the adb server gives up, so adb connect is required
state="$("$ADB" get-state 2>/dev/null)"
if [ "$state" != "device" ]; then
  for i in 1 2 3; do
    sleep "${USB_WATCH_RETRY_SLEEP:-2}"
    # ping first to wake the phone (fresh server ARP table empty, a dozing phone often ignores the first packets)
    if [ "$UNAME" != "Darwin" ] && [ -n "$PHONE_ADDR" ]; then ping -c 2 -W 1 "${PHONE_ADDR%%:*}" >/dev/null 2>&1; fi
    "$ADB" reconnect >/dev/null 2>&1
    if [ -n "$PHONE_ADDR" ]; then
      connect_out="$(run_timeout 15 "$ADB" connect "$PHONE_ADDR" 2>&1 | tr '\n' ' ')"
    fi
    state="$("$ADB" get-state 2>/dev/null)"
    [ "$state" = "device" ] && break
  done
fi

why=""
if [ "$state" = "device" ]; then
  cur="UP"
  wf="$("$ADB" shell dumpsys power 2>/dev/null | grep -o 'mWakefulness=[A-Za-z]*' | head -1)"
  chg="$("$ADB" shell dumpsys deviceidle 2>/dev/null | grep -o 'mCharging=[a-z]*' | head -1)"
  idle="$("$ADB" shell dumpsys deviceidle 2>/dev/null | grep -o 'mState=[A-Z]*' | head -1)"
  up="$("$ADB" shell cat /proc/uptime 2>/dev/null | awk '{printf "%dh", $1/3600}')"
  echo "$TS  adb=UP    $wf $chg $idle phone_uptime=$up" >> "$LOG"
  [ -z "${USB_WATCH_NO_POWER:-}" ] && "$PY" "$APPDIR/monitor/power_watch.py" >> "$LOG" 2>&1
else
  cur="DOWN"
  if [ "$UNAME" != "Darwin" ]; then
    usb="WiFi_only(no_USB_on_server)"
    # Wi-Fi case: give the real cause (never "replug USB")
    case "$connect_out" in
      # only describe what was observed; whether the phone is dead / off Wi-Fi is decided by phone_down.py after reading the router
      *"No route to host"*) why="adb connect ${PHONE_ADDR} 报 No route to host(服务器这边找不到手机的地址)" ;;
      *refused*|*"timed out"*|*"Connection reset"*) why="手机在网但 ${PHONE_ADDR} 端口连不上(${connect_out}):adb tcpip 5555 失效(手机重启后要 USB 重开)" ;;
      *unauthorized*) why="手机未授权本机 adb 密钥:亮屏点「允许」" ;;
      *) if [ "$state" = "unauthorized" ]; then why="手机未授权本机 adb 密钥:亮屏点「允许」"
         else why="adb connect ${PHONE_ADDR:-<无地址>} 无结果(${connect_out:-无输出},state=${state:-none})"; fi ;;
    esac
  elif ioreg -p IOUSB -l -w 0 2>/dev/null | grep -q '"USB Product Name" = "MI 6"'; then
    usb="USB_present(adbd_down)"; why="USB 在但 adbd 掉了,可能要拔插 USB"
  else
    usb="USB_GONE(enumeration_lost)"; why="USB 物理掉枚举,可能要拔插 USB"
  fi
  echo "$TS  adb=DOWN(state='${state:-none}')  $usb  $why" >> "$LOG"
fi

# ---- notifications: rule out the observer, then read the router, only then conclude -- rules and texts live in monitor/phone_down.py ----
# State file "UP|DOWN <since> <last_alert|-> <prewarned_window_key|-> <alerted 0|1>"; missing column 5 = old format, treated as alerted (1).
#   DOWN not yet alerted (alerted=0): ask `phone_down.py down --kind first` every round -- no alert within 30 min of
#     server boot; router sees the phone -> alert after 30 min ("probably still on Wi-Fi"); router does not -> only then
#     "may be dead / off Wi-Fi"; a window opening within 30 min stops the wait.
#   DOWN already alerted: remind every 6 hours + one warning 30 minutes before a window.
#   Recovery: send "recovered, it was X" only if the drop was alerted; otherwise just log.
# Bodies are fixed conclusion / what happened / what to do / details texts that pass the plain-language gate without
# model rewriting; times are local.
prev="$(cut -d' ' -f1 "$STATEFILE" 2>/dev/null)"
prev_epoch="$(cut -d' ' -f2 "$STATEFILE" 2>/dev/null)"
last_alert="$(cut -d' ' -f3 "$STATEFILE" 2>/dev/null)"
prewarn="$(cut -d' ' -f4 "$STATEFILE" 2>/dev/null)"
alerted="$(cut -d' ' -f5 "$STATEFILE" 2>/dev/null)"
[ -z "$alerted" ] && alerted=1
CAUSEFILE="$STATE_DIR/usb_watch.cause"
REMIND_SEC="${USB_WATCH_REMIND_SEC:-21600}"
srv_up="${USB_WATCH_SERVER_UPTIME-}"
if [ -z "$srv_up" ] && [ "$UNAME" != "Darwin" ] && [ -r /proc/uptime ]; then srv_up="$(cut -d. -f1 /proc/uptime)"; fi

judge() {   # call phone_down.py -> act / jcause / ptitle / pbody; if it crashes, fall back to a neutral text (still pushed, no cause)
  local out
  out="$(cd "$APPDIR" && "$PY" "$APPDIR/monitor/phone_down.py" "$@" 2>>"$LOG")"
  act="$(sed -n '1p' <<<"$out" | cut -d' ' -f1)"
  jcause="$(sed -n '1p' <<<"$out" | cut -d' ' -f2)"
  ptitle="$(sed -n '2p' <<<"$out")"
  pbody="$(sed -n '3,$p' <<<"$out")"
  if [ -z "$act" ]; then
    act="push"; jcause="-"; ptitle="⚠️ 打卡手机连不上"
    pbody="结论:打卡手机连不上了,原因还没判断出来。
发生了什么:服务器连不上手机,判断原因的那一步出错了。
要你做什么:方便时看一眼手机是否有电、连着 Wi-Fi。
细节:${why}"
  fi
}

if [ -z "$prev" ]; then
  echo "$cur $now $now - 1" > "$STATEFILE"        # first run: baseline only, no notification
  exit 0
fi
if [ "$cur" = "UP" ]; then
  if [ "$prev" = "DOWN" ]; then
    if [ "$alerted" = 1 ]; then
      judge up --now "$now" --since "${prev_epoch:-$now}" --cause "$(cat "$CAUSEFILE" 2>/dev/null)"
      push_send "$ptitle" "$pbody" checkin.ok
    else
      echo "$TS  recovered: no alert was sent during the drop, no recovery notice (cause $(cat "$CAUSEFILE" 2>/dev/null))" >> "$LOG"
    fi
    echo "UP $now - - 0" > "$STATEFILE"
  fi
  exit 0
fi

# ---- cur = DOWN ----
if [ "$prev" != "DOWN" ]; then
  prev_epoch="$now"; last_alert="-"; prewarn="-"; alerted=0
fi
since="${prev_epoch:-$now}"
usbflag=""; [ "$UNAME" = "Darwin" ] && usbflag="--usb"
wkey="$(cd "$APPDIR" && "$PY" -m autocheckin next-window --within 30 ${USB_WATCH_NOW:+--now "$USB_WATCH_NOW"} 2>/dev/null)"
wnew=""; [ -n "$wkey" ] && [ "$prewarn" != "$(date +%F)-$wkey" ] && wnew="$wkey"
if [ "$alerted" != 1 ]; then
  judge down $usbflag --kind first --now "$now" --since "$since" --uptime "$srv_up" --ip "$PHONE_ADDR" --tech "$why" --window "$wnew"
  if [ "$act" = "push" ]; then
    push_send "$ptitle" "$pbody" phone.offline
    echo "$jcause" > "$CAUSEFILE"
    alerted=1; last_alert="$now"
    [ -n "$wnew" ] && prewarn="$(date +%F)-$wnew"
  else
    echo "$TS  drop not alerted yet (${jcause}): server up ${srv_up:-?} s, unreachable for $(( (now - since) / 60 )) min" >> "$LOG"
  fi
else
  la="$last_alert"; case "$la" in ''|-) la="$since" ;; esac
  if [ $(( now - la )) -ge "$REMIND_SEC" ]; then
    judge down $usbflag --kind remind --now "$now" --since "$since" --uptime "$srv_up" --ip "$PHONE_ADDR" --tech "$why"
    push_send "$ptitle" "$pbody" phone.offline
    last_alert="$now"
  fi
  if [ -n "$wnew" ]; then
    judge down $usbflag --kind prewarn --now "$now" --since "$since" --uptime "$srv_up" --ip "$PHONE_ADDR" --tech "$why" --window "$wnew"
    push_send "$ptitle" "$pbody" phone.offline
    last_alert="$now"; prewarn="$(date +%F)-$wnew"
  fi
fi
echo "DOWN $since ${last_alert:--} ${prewarn:--} $alerted" > "$STATEFILE"
exit 0
