# Sourced by every wrapper: shared runtime dir, Python, adb, timezone and device lock.
#   The code dir APPDIR is read-only; runtime data lives in AUTOCHECKIN_HOME (~/services/android-checkin on server):
#   state/, shots/, run.log, alex/claude_env.sh (private token / Bark, chmod 600, ⛔ never committed).
DIR="${DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
APPDIR="$(cd "$DIR/.." && pwd)"
export AUTOCHECKIN_HOME="${AUTOCHECKIN_HOME:-$HOME/services/android-checkin}"
[ -d "$AUTOCHECKIN_HOME" ] || AUTOCHECKIN_HOME="$APPDIR"          # fallback for the old layout
STATE_DIR="$AUTOCHECKIN_HOME/state"
RUN_LOG="$AUTOCHECKIN_HOME/run.log"
mkdir -p "$STATE_DIR" "$AUTOCHECKIN_HOME/shots"
[ -f "$AUTOCHECKIN_HOME/alex/claude_env.sh" ] && source "$AUTOCHECKIN_HOME/alex/claude_env.sh"
export TZ="${AUTOCHECKIN_TZ:-America/Vancouver}"                   # posting windows / log dates use local time
GIDEON_PY="$APPDIR/../../../bin/gideon-python"
if [ -z "${PY:-}" ]; then
  if [ -x "$GIDEON_PY" ] && "$GIDEON_PY" -c 'pass' 2>/dev/null; then PY="$GIDEON_PY"; else PY="/usr/bin/python3"; fi
fi
export ADB="${ADB:-$(command -v adb || echo "$HOME/opt/platform-tools/adb")}"
# Disable mDNS discovery: we connect to the phone by IP (state/adb_wifi.txt); by default adb listens on UDP 5353,
# which the network audit flags as a new externally listening port.
export ADB_MDNS=0
# adb typed bare by scripts / the supervisor agent goes through the code-gate shell (the SIM is receive-only); the Python framework uses the real path $ADB and applies the gate itself.
export GIDEON_REAL_ADB="${GIDEON_REAL_ADB:-$ADB}"
export PATH="$APPDIR/guardbin:$(dirname "$ADB"):$PATH"
# Device-level mutex: only one flow drives the phone at a time (phase1 / phase2 / manual debugging all use this lock).
device_lock() {   # $1 = max seconds to wait
  command -v flock >/dev/null 2>&1 || return 0
  exec 9>"$STATE_DIR/device.lock"
  flock -w "${1:-7200}" 9
}
