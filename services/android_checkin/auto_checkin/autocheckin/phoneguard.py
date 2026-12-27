"""MI 6 code gate: the mainland SIM receives only, never sends — `adb shell` commands pass here first.

⛔ answer key, dial / SMS intents, telephony service, writing the SMS store, changing system settings, reading SMS / call logs (except the guard service).
The hang-up key `KEYCODE_ENDCALL` is sent only by `end_ringing_call` in this file across the repo, after confirming on the spot that it is ringing.
Manual: docs/design/phone-guard.md. Standard library only (shared by the check-in framework / Muse / guard service / guardbin/adb).

**Allowlist, deny by default**: a command name not in `ALLOWED` is blocked; the families that can change things are further limited by subcommand;
constructs that can slip past parsing ($, backticks, subshells, redirect to file) block the whole line.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

# ---------------- command splitting ----------------


class _Unparsable(ValueError):
    pass


_REDIRECTS = ("2>/dev/null", ">/dev/null", "2>&1")


def split_commands(cmd: str) -> "list[list[str]]":
    """Split into commands (each = argument list) the way the phone's sh reads it. Unreadable / constructs that can hide commands -> _Unparsable."""
    segs: "list[list[str]]" = []
    words: "list[str]" = []
    word: "list[str]" = []
    started = False
    i, n = 0, len(cmd)

    def end_word():
        nonlocal started
        if started:
            words.append("".join(word))
        word.clear()
        started = False

    def end_seg():
        end_word()
        if words:
            segs.append(list(words))
        words.clear()

    while i < n:
        c = cmd[i]
        red = next((r for r in _REDIRECTS if cmd.startswith(r, i) and (r[0] == ">" or not started)), None)
        if red:
            end_word()
            i += len(red)
            continue
        if c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                raise _Unparsable("unclosed single quote")
            word.append(cmd[i + 1:j])
            started, i = True, j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and cmd[j] != '"':
                if cmd[j] in "$`":
                    raise _Unparsable("$ / backtick inside double quotes")
                if cmd[j] == "\\" and j + 1 < n:
                    j += 1
                    if cmd[j] == "\n":            # line continuation: the phone's sh removes it entirely
                        j += 1
                        continue
                    if cmd[j] not in '"\\$`':     # sh keeps the backslash before other characters
                        word.append("\\")
                word.append(cmd[j])
                j += 1
            if j >= n:
                raise _Unparsable("unclosed double quote")
            started, i = True, j + 1
            continue
        if c == "\\":
            if i + 1 >= n:
                raise _Unparsable("trailing backslash")
            if cmd[i + 1] != "\n":
                word.append(cmd[i + 1])
                started = True
            i += 2
            continue
        if c in " \t\r":
            end_word()
        elif c in ";&|\n":
            end_seg()
        elif c in "$`()<>" or (c == "#" and not started):
            raise _Unparsable(f"disallowed shell construct \"{c}\"")
        else:
            word.append(c)
            started = True
        i += 1
    end_seg()
    return segs


# ---------------- judging each command ----------------

#: read-only and cannot start other commands (arguments not checked further; touching SMS store files is blocked separately). Those that can write files / leak notification content have their own rules.
_READERS = frozenset("getprop cat ls stat date head tail grep echo sleep wc pidof ps true".split())
#: dumpsys only for these services (notification, or no service name = all, leaks SMS notification text)
_DUMP_SERVICES = frozenset("window power battery deviceidle telephony.registry display".split())
#: rm / mkdir / screenshot / UI dump may write only under these two places
_WRITABLE = ("/sdcard/", "/data/local/tmp/")

#: keys related to answering / hanging up / dialing (digits and names both recognized).
DENIED_KEYS = {5: "CALL", 6: "ENDCALL", 79: "HEADSETHOOK", 85: "MEDIA_PLAY_PAUSE",
               126: "MEDIA_PLAY", 127: "MEDIA_PAUSE", 231: "VOICE_ASSIST"}
_INPUT_SOURCES = frozenset("dpad gamepad touchscreen mouse stylus keyboard trackball touchpad touchnavigation "
                           "joystick rotaryencoder".split())
#: phone / SMS / blocker apps: must not be launched or stopped (spam.blocker's config is Alex's; stopping it stops call rejection).
PHONE_PKGS = frozenset(("com.android.dialer", "com.google.android.dialer", "com.android.messaging",
                        "com.google.android.apps.messaging", "com.android.phone", "com.android.server.telecom",
                        "com.android.providers.telephony", "com.android.mms", "spam.blocker"))
_PRIVATE_FILES = re.compile(r"mmssms|calllog\.db|providers\.telephony", re.I)
_MEDIA_URI = "content://media/"
_SCAN = "android.intent.action.MEDIA_SCANNER_SCAN_FILE"


def _key(token: str) -> str:
    """One keyevent argument -> violation reason; empty = allowed."""
    try:
        code = int(token, 10)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
            return f"unrecognized key \"{token}\""
        name = token.upper().removeprefix("KEYCODE_")
        return f"phone key {name}" if name in DENIED_KEYS.values() else ""
    return f"phone key {DENIED_KEYS[code]}({code})" if code in DENIED_KEYS else ""


def _input_args(args: "list[str]") -> "list[str]":
    """Strip the source / display arguments after `input` -> [subcommand, args…]."""
    a = list(args)
    while a and (a[0] in _INPUT_SOURCES or a[0] == "-d"):
        a = a[2:] if a[0] == "-d" else a[1:]
    return a


def _input(args: "list[str]") -> str:
    a = _input_args(args)
    if not a or a[0] not in ("tap", "swipe", "text", "keyevent"):
        return f"input subcommand not in the allowlist: {a[:1]}"
    if a[0] == "keyevent":
        for t in a[1:]:
            if t in ("--longpress", "--doubletap"):
                continue
            if why := _key(t):
                return why
    return ""


def _am(args: "list[str]") -> str:
    if not args:
        return "am without a subcommand"
    sub, rest = args[0], args[1:]
    if sub == "force-stop":
        ok = len(rest) == 1 and rest[0] not in PHONE_PKGS
        return "" if ok else "stopping the phone / SMS / blocker apps is not allowed"
    if sub == "broadcast":
        ok = len(rest) == 4 and rest[0] == "-a" and rest[1] == _SCAN and rest[2] == "-d" and rest[3].startswith("file://")
        return "" if ok else "am broadcast is allowed only for the media scan"
    if sub == "start":
        i = 0
        while i < len(rest):
            if rest[i] in ("-W", "-S"):
                i += 1
            elif rest[i] == "-n" and i + 1 < len(rest) and rest[i + 1].split("/")[0] not in PHONE_PKGS:
                i += 2
            else:
                return "am start is allowed only with -n naming a non-phone app (no dial / SMS intents at all)"
        return ""
    return f"am subcommand not in the allowlist: {sub}"


def _monkey(args: "list[str]") -> str:
    ok = (len(args) == 5 and args[0] == "-p" and args[1] not in PHONE_PKGS
          and args[2:] == ["-c", "android.intent.category.LAUNCHER", "1"])
    return "" if ok else "monkey is allowed only as \"-p <non-phone app> -c LAUNCHER 1\" (random events would hit the answer key)"


def _content(args: "list[str]") -> str:
    if not args or args[0] not in ("query", "delete"):
        return f"content subcommand not in the allowlist: {args[:1]}"
    uris = [args[i + 1] for i, t in enumerate(args[:-1]) if t == "--uri"]
    if len(uris) != 1 or not uris[0].startswith(_MEDIA_URI) or ".." in uris[0]:
        return "content may only read / delete the media store (never SMS, call log or contacts)"
    return ""


def _settings(args: "list[str]") -> str:
    if args and args[0] in ("get", "list"):
        return ""
    ok = (len(args) == 4 and args[:2] == ["put", "system"] and args[2] in ("accelerometer_rotation", "user_rotation")
          and args[3].isdigit())
    return "" if ok else "settings is read-only, except writing the two portrait-lock keys"


def _svc(args: "list[str]") -> str:
    ok = len(args) == 3 and args[:2] == ["power", "stayon"]
    return "" if ok else "svc is allowed only for power stayon (data / phone switches are off limits)"


def _pm(args: "list[str]") -> str:
    return "" if args and args[0] in ("list", "path") else "pm is allowed only with list / path"


def _ime(args: "list[str]") -> str:
    return "" if args and args[0] in ("list", "enable", "set") else "ime is allowed only with list / enable / set"


def _writable(path: str) -> bool:
    return path.startswith(_WRITABLE) and ".." not in path


def _files(args: "list[str]") -> str:
    paths = [a for a in args if not a.startswith("-")]
    ok = paths and all(_writable(p) for p in paths)
    return "" if ok else "rm / mkdir may only touch paths under /sdcard and /data/local/tmp"


def _dumpsys(args: "list[str]") -> str:
    activity = args[:1] == ["activity"] and (
        args[1:] in (["activities"], ["top"]) or args[1:] == ["provider", "com.android.providers.media.module"])
    if activity or args and args[0] in _DUMP_SERVICES:
        return ""
    return f"dumpsys may only read the UI / power / call-state services: {args[:2]}"


def _uiautomator(args: "list[str]") -> str:
    ok = args[:1] == ["dump"] and all(a == "--compressed" or _writable(a) for a in args[1:])
    return "" if ok else "uiautomator may only dump to /sdcard or /data/local/tmp"


def _screencap(args: "list[str]") -> str:
    ok = all(a in ("-p", "-d") or a.isdigit() or _writable(a) for a in args)
    return "" if ok else "screencap may only write to /sdcard or /data/local/tmp"


def _gzip(args: "list[str]") -> str:
    ok = all(re.fullmatch(r"-[1-9c]", a) for a in args)
    return "" if ok else "gzip is allowed only in a pipe (with a file name it replaces the original)"


def _ip(args: "list[str]") -> str:
    return "" if "show" in args else "ip is allowed only with show"


def _wm(args: "list[str]") -> str:
    return "" if args in (["size"], ["density"]) else "wm may only read size / density"


_RULES = {"input": _input, "am": _am, "monkey": _monkey, "content": _content, "settings": _settings,
          "svc": _svc, "pm": _pm, "ime": _ime, "rm": _files, "mkdir": _files, "ip": _ip, "wm": _wm,
          "dumpsys": _dumpsys, "uiautomator": _uiautomator, "screencap": _screencap, "gzip": _gzip}
ALLOWED = _READERS | frozenset(_RULES)
#: commands that touch the foreground UI: wait first during a call (`interactive`).
INTERACTIVE = frozenset(("input", "am", "monkey"))


#: a full-path command is accepted only from system directories (a same-named program could be placed in a writable one)
_SYSTEM_DIRS = ("/system/bin/", "/system/xbin/", "/vendor/bin/")


def _name(word: str) -> str:
    """Command name; with a path outside the system directories -> returned unchanged (fails the allowlist)."""
    for d in _SYSTEM_DIRS:
        if word.startswith(d):
            return word[len(d):]
    return word


def violation(cmd: str) -> str:
    """One `adb shell` command -> violation reason; empty = allowed."""
    try:
        segs = split_commands(cmd)
    except _Unparsable as e:
        return str(e)
    if not segs:
        return "empty command (no interactive shell)"
    if len(segs) > 1 and any(_name(w[0]) in INTERACTIVE for w in segs):
        return "input / am / monkey must be sent alone (chained with other commands, a call midway makes them tap the call screen)"
    for words in segs:
        head = words[0]
        if re.search(r"[*?\[\]{}~=]", head):
            return f"no wildcard / assignment in a command name: {head}"
        name, args = _name(head), words[1:]
        if name not in ALLOWED:
            return f"command not in the allowlist: {name}"
        if name != "input" and any(_PRIVATE_FILES.search(a) for a in args):
            return "SMS / call log database files are off limits"
        rule = _RULES.get(name)
        if rule and (why := rule(args)):
            return why
    return ""


#: phone / SMS / contacts screens: while on one, a single tap can dial or send
TELEPHONY_UI = re.compile(r"com\.android\.(?:dialer|messaging|mms|contacts|incallui|phone|server\.telecom)\b|"
                          r"com\.google\.android\.(?:dialer|contacts|apps\.messaging)\b")
#: keys that certainly press nothing on the page; anything else counts as a press (confirm is not only Enter: space and gamepad A too)
_SAFE_KEYS = {3: "HOME", 4: "BACK", 26: "POWER", 67: "DEL", 111: "ESCAPE", 112: "FORWARD_DEL", 120: "SYSRQ",
              122: "MOVE_HOME", 123: "MOVE_END", 187: "APP_SWITCH", 223: "SLEEP", 224: "WAKEUP"}
_SCREEN_OFF = (["223"], ["KEYCODE_SLEEP"], ["26"])     # 26 = screen-off fallback (power key)


def _confirm_key(token: str) -> bool:
    if token in ("--longpress", "--doubletap"):
        return False
    try:
        return int(token, 10) not in _SAFE_KEYS
    except ValueError:
        return token.upper().removeprefix("KEYCODE_") not in _SAFE_KEYS.values()


def _presses(cmd: str, verbs: "tuple[str, ...]") -> bool:
    """Judge by the parsed arguments (quotes / escapes removed like the phone's sh); unreadable counts as yes."""
    try:
        inputs = [_input_args(w[1:]) for w in split_commands(cmd) if _name(w[0]) == "input"]
    except _Unparsable:
        return True
    return any(a[:1] and (a[0] in verbs or a[0] == "keyevent" and any(map(_confirm_key, a[1:]))) for a in inputs)


def presses_screen(cmd: str) -> bool:
    """Does this command "press" something on the current page (tap / swipe / typing / confirm key)."""
    return _presses(cmd, ("tap", "swipe", "text"))


def taps_or_types(cmd: str) -> bool:
    """Same, but swipes don't count (a swipe can close a pulled-down shade; a tap is what calls back)."""
    return _presses(cmd, ("tap", "text"))


def screen_off_only(cmd: str) -> bool:
    """Only turning the screen off: must always be possible (the screen is turned off even if call state is unreadable at wrap-up); it cannot dial / answer."""
    try:
        segs = split_commands(cmd)
    except _Unparsable:
        return False
    return len(segs) == 1 and segs[0][:2] == ["input", "keyevent"] and segs[0][2:] in _SCREEN_OFF


def interactive(cmd: str) -> bool:
    """Does this command touch the foreground UI (tap / key / typing / start or stop an app). Unreadable counts as yes."""
    try:
        return any(_name(w[0]) in INTERACTIVE for w in split_commands(cmd))
    except _Unparsable:
        return True


# ---------------- violation records ----------------


def record(state_dir: Path, cmd: str, why: str) -> None:
    """Record one violation (⛔ typed text is masked: may be a PIN / private); a write failure does not stop the exception."""
    try:          # mask using the parsed arguments (regex misses text split by quotes / escapes); if unparsable keep only the first word
        safe = "; ".join(" ".join(w[:w.index("text") + 1] + ["***"] if "text" in w else w)
                         for w in split_commands(cmd))[:300]
    except _Unparsable:
        safe = f"{(cmd.split() or [''])[0][:40]} …(unparsable, original not recorded)"
    try:
        d = Path(state_dir) / "phone"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "violations.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(time.time()), "why": why, "cmd": safe}, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------- call state and hang-up ----------------

#: probe commands run on the phone (fixed literals).
CALL_PROBE = "dumpsys telephony.registry | grep mCallState"
IDLE, RINGING, OFFHOOK = 0, 1, 2


def parse_call_state(text: str) -> "int|None":
    """One line per SIM: any ringing = ringing; else any in call = in call; no line read = None (can't tell)."""
    got = set(re.findall(r"\bmCallState=(\S+)", text or ""))
    if "1" in got:
        return RINGING
    if not got or got - {"0", "2"}:           # unrecognized value ⛔ treated as idle
        return None
    return OFFHOOK if "2" in got else IDLE


#: check ringing and send hang-up in one command on the phone (two adb round trips could see a changed state; a stray hang-up turns the screen off / goes home)
END_RINGING = ("dumpsys telephony.registry | grep -q mCallState=1 && input keyevent KEYCODE_ENDCALL "
               "&& echo SENT; true")


def end_ringing_call(shell) -> bool:
    """Hang up the ringing call (not sent unless ringing). `shell(cmd)->str` is the low-level runner that does **not** pass the gate. -> whether it was sent."""
    return "SENT" in (shell(END_RINGING) or "")


# ---------------- read-only queries for the guard service only (SMS / call log) ----------------

_SMS = "content://sms/inbox"
_CALLS = "content://call_log/calls"


def _since(last_id: int, last_date: int) -> str:
    # _id is reused after the largest row is deleted, so include the time; callers give a lookback window and dedupe by (_id, date).
    return f'--where "_id>{int(last_id)} OR date>{int(last_date)}"'


def sms_list_cmd(last_id: int = 0, last_date: int = 0) -> str:
    return (f'content query --uri {_SMS} --projection _id:date:address {_since(last_id, last_date)} '
            '--sort "_id ASC"')


def sms_body_cmd(sms_id: int, date: int) -> str:
    return f'content query --uri {_SMS} --projection body --where "_id={int(sms_id)} AND date={int(date)}"'


def calls_cmd(last_id: int = 0, last_date: int = 0) -> str:
    return (f'content query --uri {_CALLS} --projection _id:date:type:duration:call_screening_app_name:number '
            f'{_since(last_id, last_date)} --sort "_id ASC"')
