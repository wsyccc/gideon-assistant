#!/usr/bin/env python3
"""HA side: the studio "AI quota" cards. Run on the HA host with `sudo python3` (stdlib only).

  rest-yaml  <ai_usage_rest.yaml>   add sensors: two text sensors sensor.claude_usage_note / sensor.claude_all_usage_note
                                    (claude.<account>.data_note) and sensor.ai_quota (attributes = quota.accounts from /status);
                                    backs up first, idempotent; re-reads and compares before replacing; if someone saved meanwhile, redo on the new copy
  dashboard                         read mushroom-dashboard over the supervisor websocket -> patch the 4 Claude quota cards,
                                    add the Codex / agy cards under "AI 额度" -> save -> read back

"How much is used / is there a 5-hour window" is decided in the exporter (same data the "Gideon models" panel reads); this only lays it out;
"read N minutes ago" is computed live from read_at. After changing REST run `ha core check` + `rest.reload` (see README).
The HA host has no aiohttp / websocket library, so below is a minimal websocket client (approach: knowledge/gideon-ha/ha-dashboard-host-card.md).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import socket
import stat
import struct
import sys
import tempfile
import time

DASHBOARD = "mushroom-dashboard"
STORAGE = "/config/.storage/lovelace.mushroom_dashboard"   # backed up before saving
# Idempotency marker embedded in deployed dashboards: keep verbatim (the id inside is data).
MARKER = "{# gideon:quota bl-48374d7d #}"
QUOTA_SENSOR = "sensor.ai_quota"
QUOTA_UNIQUE_ID = "ai_usage_quota"                          # its unique_id in the entity registry
QUOTA_HEADING = "AI 额度"                                   # the studio section holding the quota cards (Chinese by design: HA UI)
TEMPLATE_CARD = "custom:mushroom-template-card"
#: Claude card entity (tap for history) -> (account in quota, window, icon colour when usage is low)
CARDS = {
    "sensor.claude_5_hour_usage": ("claude:claude", "5h", "green"),
    "sensor.claude_weekly_usage": ("claude:claude", "7d", "green"),
    "sensor.claude_all_5_hour_usage": ("claude:claude_all", "5h", "blue"),
    "sensor.claude_all_weekly_usage": ("claude:claude_all", "7d", "blue"),
}
#: one card per provider family (accounts come and go with the pool, never hard-code cards per account): (family, card title)
FAMILY_CARDS = (("codex", "Codex"), ("agy", "agy"))
WANTED = set(CARDS) | {family for family, _ in FAMILY_CARDS}
#: insert before this sensor; name quoted or not and any indentation are accepted (real HA file: 4 spaces unquoted; README example: 6 spaces quoted)
REST_ANCHOR_RE = re.compile(r'^( *)- name: "?Claude Active Sessions"?[ \t]*$', re.M)


def _note_lines(account: str) -> tuple:
    return ('value_template: "{{ value_json.claude.' + account + '.data_note }}"', "icon: mdi:information-outline")


#: (unique_id, name, body lines) -- each one checked separately; add only the missing ones
REST_SENSORS = (
    ("ai_usage_claude_note", "Claude Usage Note", _note_lines("claude")),
    ("ai_usage_claude_all_note", "Claude All Usage Note", _note_lines("claude_all")),
    (QUOTA_UNIQUE_ID, "AI Quota", (
        'value_template: "{{ \'error\' if value_json.quota.error else \'ok\' }}"',
        'availability: "{{ value_json.quota is defined }}"',
        'json_attributes_path: "$.quota"',
        "json_attributes:",
        "  - accounts",
        "icon: mdi:robot")),
)


def rest_sensor_block(indent: str, unique_id: str, name: str, lines: tuple) -> str:
    inner = indent + "  "
    return indent + "- name: " + name + "\n" + "".join(
        inner + line + "\n" for line in ("unique_id: " + unique_id, *lines))


# Chinese by design: card template text is read by the family on the HA dashboard.
#: "read N minutes ago" uses the same bands as the exporter's `age_text` / the panel's `core._age` (tests check); sep in line: newline on Claude cards, · on family cards
MACROS = MARKER + """
{%- macro age(t) -%}
{%- set s = [as_timestamp(now()) - t, 0] | max -%}
{%- if s < 120 -%}刚刚{%- elif s < 3600 -%}{{ (s // 60) | int }} 分钟前{%- elif s < 172800 -%}{{ (s // 3600) | int }} 小时前{%- else -%}{{ (s // 86400) | int }} 天前{%- endif -%}读的
{%- endmacro -%}
{%- macro line(w, sep) -%}
{{- w['text'] -}}
{%- if w['reset_at'] -%}{{ sep }}{{ '已于 ' if w['reset_at'] <= as_timestamp(now()) else '' }}{{ w['reset_at'] | timestamp_custom('%m-%d %H:%M', true) }} 重置{%- endif -%}
{%- if w['read_at'] -%}{{ sep }}{{ age(w['read_at']) }}{%- endif -%}
{%- endmacro -%}
{%- set state = states('""" + QUOTA_SENSOR + """') -%}
{%- set accounts = state_attr('""" + QUOTA_SENSOR + """', 'accounts') if state == 'ok' else {} -%}
{%- set accounts = accounts or {} -%}
"""
UNREADABLE = ("{%- if state != 'ok' -%}"
              "{{ '号池读不到额度' if state == 'error' else '读不到用量导出器' }}")


def _window(account: str, window: str) -> str:
    return ("{%- set a = accounts.get('" + account + "') -%}"
            "{%- set w = (a['windows'] if a else []) | selectattr('key', 'eq', '" + window + "') | list -%}")


def _color(low: str) -> str:
    return ("{% if u < 0 %}grey{% elif u >= 90 %}red{% elif u >= 70 %}orange{% elif u >= 40 %}yellow"
            "{% else %}" + low + "{% endif %}")


def claude_card(entity: str) -> dict:
    """The fields to change on a Claude card (title, icon, tap action untouched)."""
    account, window, low = CARDS[entity]
    return {
        "secondary": MACROS + _window(account, window) + UNREADABLE
        + "{%- elif not w -%}号池里没有这个号{%- else -%}{{ line(w[0], '\\n') }}{%- endif -%}",
        "icon_color": MARKER + "{% set accounts = state_attr('" + QUOTA_SENSOR + "', 'accounts') or {} %}"
        + _window(account, window)
        + "{% set u = w[0]['used'] if w and w[0]['used'] is not none else -1 %}" + _color(low),
        "multiline_secondary": True,
    }


def _family_rows(family: str) -> str:
    return "accounts.values() | selectattr('family', 'eq', '" + family + "')"


def _family_tag(family: str) -> str:
    """Fixed marker of a family card (Jinja comment, not shown): cards are recognised by it, not by the hand-editable title / filter."""
    return "{# gideon:quota-family " + family + " #}"


def family_card(family: str, title: str) -> dict:
    rows = _family_rows(family)
    return {
        "type": TEMPLATE_CARD, "entity": QUOTA_SENSOR, "primary": title,
        "secondary": MACROS + _family_tag(family) + UNREADABLE + "{%- else -%}{%- set rows = " + rows + " | list -%}"
        "{%- if not rows -%}号池里没有这一家的号{%- endif -%}"
        "{%- for a in rows -%}{{ '\\n\\n' if not loop.first else '' }}{{ a['name'] }}"
        "{%- for w in a['windows'] -%}{{ '\\n' }}{{ w['label'] }} {{ line(w, ' · ') }}"
        "{%- else -%}{{ '\\n' }}还没有读数{%- endfor -%}"
        "{%- endfor -%}{%- endif -%}",
        "icon": "mdi:robot-outline",
        "icon_color": MARKER + "{% set accounts = state_attr('" + QUOTA_SENSOR + "', 'accounts') or {} %}"
        "{% set used = " + rows + " | map(attribute='windows') | sum(start=[]) | map(attribute='used')"
        " | reject('none') | list %}{% set u = used | max if used else -1 %}" + _color("green"),
        "multiline_secondary": True, "fill_container": True, "tap_action": {"action": "more-info"},
    }


def _cards(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _cards(child)
    elif isinstance(value, list):
        for child in value:
            yield from _cards(child)


def _apply(card: dict, want: dict) -> int:
    if all(card.get(key) == value for key, value in want.items()):
        return 0
    card.update(want)
    return 1


def _is_quota_stack(card: dict) -> bool:
    return card.get("type") == "vertical-stack" and any(
        isinstance(c, dict) and c.get("type") == "heading" and c.get("heading") == QUOTA_HEADING
        for c in card.get("cards") or [])


def _is_family_card(card: dict, family: str) -> bool:
    """Is this the family card this script installed: it must carry this script's marker (never overwrite hand-made cards), then the family marker (recognised and written back even if the bound entity was edited);
    no family marker = installed by the previous version: entity must match and the filter identifies it (hand-edited quotes / spaces accepted); the family marker is written next time."""
    if card.get("type") != TEMPLATE_CARD:
        return False
    text = str(card.get("secondary"))
    if "gideon:quota bl-48374d7d" not in text:
        return False
    tag = re.search(r"gideon:quota-family\s+(\w+)", text)
    if tag:
        return tag.group(1) == family
    return card.get("entity") == QUOTA_SENSOR and re.search(r"""selectattr\(\s*['"]family['"]\s*,\s*['"]eq['"]\s*,\s*['"]""" + family + r"""['"]""",
                     text) is not None


def patch_config(config: dict) -> tuple[set, int]:
    """-> (cards found / installed, cards changed); complete = `WANTED`. Idempotent: cards already on the target template are left alone; family cards are recognised by marker, never appended twice."""
    found: set = set()
    changed = 0
    for card in _cards(config):
        if card.get("type") != TEMPLATE_CARD or card.get("entity") not in CARDS:
            continue
        found.add(card["entity"])
        changed += _apply(card, claude_card(card["entity"]))
    stacks = [c for c in _cards(config) if _is_quota_stack(c)]
    for family, title in FAMILY_CARDS:
        want = family_card(family, title)
        mine = [c for c in _cards(config) if _is_family_card(c, family)]   # search the whole dashboard: a moved card isn't appended again
        if mine:
            changed += sum(_apply(c, want) for c in mine)                  # copies are updated and read back together
        elif len(stacks) == 1:                # none / several = layout changed, don't guess where to put it
            stacks[0]["cards"].append(want)
            changed += 1
        else:
            continue
        found.add(family)
    return found, changed


def patch_rest_yaml(text: str) -> tuple[str, bool]:
    # Only uncommented lines count (only whitespace allowed before the content)
    missing = [row for row in REST_SENSORS
               if not re.search(r"""^[ \t]*unique_id: *(["']?)""" + row[0] + r"""\1[ \t]*(?:[ \t]#.*)?$""", text, re.M)]
    if not missing:
        return text, False
    anchors = list(REST_ANCHOR_RE.finditer(text))
    if len(anchors) != 1:
        raise ValueError("anchor '- name: Claude Active Sessions' found %d times, expected 1" % len(anchors))
    anchor = anchors[0]
    block = "".join(rest_sensor_block(anchor.group(1), *row) for row in missing)
    return text[:anchor.start()] + block + text[anchor.start():], True


# ---------------------------------------------------------------- minimal websocket client


class WS:
    def __init__(self, host: str = "supervisor", port: int = 80, path: str = "/core/websocket", sock=None):
        self.sock = sock or socket.create_connection((host, port), timeout=30)
        if sock is None:
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((
                "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, key)).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.sock.recv(1)
                if not chunk:
                    raise ConnectionError("handshake closed")
                head += chunk
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                raise ConnectionError("handshake failed: %r" % head[:80])

    def send(self, obj: dict) -> None:
        self._frame(0x1, json.dumps(obj).encode())

    def _frame(self, opcode: int, data: bytes) -> None:
        header = bytearray([0x80 | opcode])
        if len(data) < 126:
            header.append(0x80 | len(data))
        elif len(data) < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", len(data))
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", len(data))
        mask = os.urandom(4)
        self.sock.sendall(bytes(header) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("socket closed")
            out += chunk
        return out

    def recv(self) -> dict:
        message = b""
        while True:
            first, second = self._exact(2)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._exact(8))[0]
            payload = self._exact(length)
            opcode = first & 0x0F
            if opcode == 0x8:
                raise ConnectionError("server closed")
            if opcode == 0x9:  # ping -> pong echoing the payload (RFC 6455 §5.5.3); the server drops the connection if heartbeats go unanswered
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:  # unsolicited pong: ignore
                continue
            message += payload
            if first & 0x80:
                return json.loads(message.decode())


def call(ws: WS, msg_id: int, **body) -> dict:
    ws.send(dict(body, id=msg_id))
    while True:
        reply = ws.recv()
        if reply.get("id") == msg_id:
            if not reply.get("success"):
                raise RuntimeError("%s failed: %s" % (body.get("type"), reply.get("error")))
            return reply


SAVE_ATTEMPTS = 3


def backup_storage(config: dict, path: str = STORAGE) -> str | None:
    """Save a copy of the dashboard storage file's envelope + `config` (the version read from HA that is about to be replaced; disk may lag HA's memory)
    (unique name, 0600); no such file = None, unreadable = raise (do not save). Restore = save the backup's `data.config` back via
    lovelace/config/save; never overwrite .storage while HA is running."""
    if not os.path.exists(path):
        return None
    doc = json.loads(read_snapshot(path)[1])
    doc["data"]["config"] = config
    return write_backup(path, json.dumps(doc, ensure_ascii=False, indent=2).encode())


def check_quota_sensor(ws: WS, ids) -> None:
    """Cards read `QUOTA_SENSOR` by entity id: if it is missing (renamed), someone else's (ours got a suffix), disabled or has no data now (REST config removed,
    registry entry left; exporter unreadable), raise; never save cards that read no data."""
    entry = call(ws, next(ids), type="config/entity_registry/get", entity_id=QUOTA_SENSOR)["result"]
    if (not isinstance(entry, dict) or entry.get("unique_id") != QUOTA_UNIQUE_ID
            or entry.get("platform") != "rest" or entry.get("disabled_by")):
        raise RuntimeError("%s is not the enabled REST sensor %s — fix it in HA, nothing saved"
                           % (QUOTA_SENSOR, QUOTA_UNIQUE_ID))
    states = call(ws, next(ids), type="get_states")["result"]
    live = next((s for s in states or [] if s.get("entity_id") == QUOTA_SENSOR), {})
    state, accounts = live.get("state"), (live.get("attributes") or {}).get("accounts")
    if state not in ("ok", "error") or not isinstance(accounts, dict):   # error = pool unreadable, the sensor itself is serving data
        raise RuntimeError("%s has no data (state=%s, accounts=%s) — check the REST config / exporter, rerun later;"
                           " nothing saved" % (QUOTA_SENSOR, state, type(accounts).__name__))


def update_dashboard(ws: WS, token: str, backup=lambda config: None) -> dict:
    """Read -> patch / add quota cards -> back up -> re-read before saving; if it differs from the first read (someone saved another card in the UI meanwhile),
    do not save; redo on the new copy (a whole-config save would silently overwrite their change) -> save -> read back. HA lovelace/config/save has no If-Match,
    so the single round trip between "re-read -> save" can still collide; this is the narrowest window possible, put nothing else in it. `backup(current)` is called before the re-read:
    it saves only if the re-read still equals what we hold, so the last backup is the replaced version (including others' changes meanwhile); if it raises, nothing is saved.
    First verifies `QUOTA_SENSOR` is our sensor (`check_quota_sensor`).
    Read-back equals what we saved -> `readback_matches_saved`; otherwise (someone saved after us) it is verified as long as the quota cards are still right."""
    if ws.recv().get("type") != "auth_required":
        raise RuntimeError("unexpected greeting")
    ws.send({"type": "auth", "access_token": token})
    if ws.recv().get("type") != "auth_ok":
        raise RuntimeError("auth failed")
    ids = iter(range(1, 100))      # HA requires increasing ids within one connection

    def read() -> dict:
        result = call(ws, next(ids), type="lovelace/config", url_path=DASHBOARD)["result"]
        return result if isinstance(result, dict) else {}

    check_quota_sensor(ws, ids)
    current, saved, found, changed, kept = read(), None, set(), 0, None
    for _ in range(SAVE_ATTEMPTS):
        config = json.loads(json.dumps(current))
        found, changed = patch_config(config)
        if found != WANTED:
            raise RuntimeError("usage cards missing: %s — dashboard layout changed, fix by hand"
                               % sorted(WANTED - found))
        if not changed:
            kept = None            # nothing to change this time: don't point at a snapshot left by an abandoned attempt
            break
        kept = backup(current)
        latest = read()
        if latest != current:      # someone saved meanwhile: never overwrite with the old copy; redo on the new one
            current = latest
            continue
        call(ws, next(ids), type="lovelace/config/save", url_path=DASHBOARD, config=config)
        saved = config
        break
    else:
        raise RuntimeError("dashboard kept changing while patching (%d tries); nothing saved, rerun later" % SAVE_ATTEMPTS)
    readback = read()
    back_found, back_changed = patch_config(json.loads(json.dumps(readback)))
    verified = back_found == WANTED and back_changed == 0
    if saved is not None:
        try:
            check_quota_sensor(ws, ids)        # sensor renamed / disabled while saving: cards saved but read nothing, don't report success
        except RuntimeError:
            verified = False
    return {"found": len(found), "changed": changed if saved is not None else 0, "backup": kept,
            "verified": verified,
            "readback_matches_saved": None if saved is None else readback == saved}


class FileChanged(RuntimeError):
    """The file to replace differs from what was read (saved meanwhile / swapped / symlink retargeted / moved): not replaced; caller redoes on the new copy."""


def file_sig(st: os.stat_result) -> tuple:
    """Same version of the same file: inode + size + mtime / ctime (in-place edits and chmod / chown all bump ctime) + mode and owner."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_uid, st.st_gid)


#: Blocking open would hang forever if the target were swapped for a FIFO with no writer; O_NONBLOCK has no effect on regular files
READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0)


def read_snapshot(path: str) -> tuple[str, bytes, tuple]:
    """-> (real path after resolving symlinks, raw bytes, file_sig right after reading): checked before replacing (atomic_write expect).
    Regular files only; anything else raises."""
    real = os.path.realpath(path)
    with os.fdopen(os.open(real, READ_FLAGS), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise RuntimeError(real + " is not a regular file")
        raw = handle.read()
        return real, raw, file_sig(os.fstat(handle.fileno()))


def unchanged(link: str, real: str, raw: bytes, sig: tuple) -> bool:
    """real still holds raw; both the fd we read and the file now at the path are still the snapshot version (same file_sig, incl. file type);
    link still points to real. Comparing content alone is not enough: an editor may rename-save a new version while we read, rewrite an already-read part
    in place, or swap in a same-content file with different permissions, and the read would still be raw. Moved / unreadable = cannot prove unchanged = changed."""
    try:
        with os.fdopen(os.open(real, READ_FLAGS), "rb") as handle:
            if handle.read() != raw or file_sig(os.fstat(handle.fileno())) != sig:
                return False
        return file_sig(os.stat(real)) == sig and os.path.realpath(link) == real
    except OSError:
        return False


def as_text(raw: bytes) -> str:
    """Same reading as open(path, encoding="utf-8").read() (newlines normalized to \\n), but compares against the bytes from that same read."""
    return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8").read()


def write_backup(path: str, raw: bytes) -> str:
    """Save the original as <path>.bak_<time>[_n]: O_EXCL picks an unused name (another attempt / run in the same second never overwrites a backup);
    always 0600 (only ever narrower than the original: copying mode bits would drop the original ACL or carry over loosened permissions; restore uses sudo anyway)."""
    stamp = path + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
    for n in range(100):
        backup = stamp if n == 0 else "%s_%d" % (stamp, n)
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        return backup
    raise RuntimeError("no free backup name next to " + stamp)


def atomic_write(path: str, text: str, expect: tuple[str, bytes, tuple] | None = None) -> None:
    """Write fully to a temp file in the same dir, fsync -> copy the original mode / owner -> os.replace: a power cut / full disk mid-write leaves
    either the old file or the new one, never an empty / truncated HA REST config.

    With expect (the three values from read_snapshot): at the last moment before replacing, re-check via unchanged (content, file_sig, symlink target);
    on mismatch (incl. moved) raise FileChanged and do not replace (otherwise someone else's edit would be overwritten whole while read-back reports success).
    HA's file editor takes no lock, so the instant between "check -> os.replace" can still collide; this is the narrowest possible without locking."""
    link = path
    path = os.path.realpath(path)          # for a symlink, replace its target; never turn the symlink itself into a regular file
    directory = os.path.dirname(path)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        if expect is None:
            raise
        raise FileChanged(link + " disappeared since it was read") from None
    fd, temp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, info.st_mode & 0o7777)
        if hasattr(os, "chown"):
            try:
                os.chown(temp, info.st_uid, info.st_gid)
            except PermissionError:   # not running as root: owner is ourselves already
                pass
        # Slow steps (full write / fsync) come first; replace immediately after the check
        if expect is not None and (path != expect[0] or not unchanged(link, *expect)):
            raise FileChanged(link + " changed since it was read")
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def update_rest_yaml(path: str) -> dict:
    """Read -> add sensors -> back up -> replace, re-reading and comparing before replacing (atomic_write expect); if saved meanwhile, redo on the new copy;
    if it keeps changing for SAVE_ATTEMPTS attempts, write nothing and raise (same as update_dashboard). The backup holds the bytes read this time = the original actually replaced;
    the returned backup refers only to that one. Backups of abandoned attempts are kept (not deleted: deleting by path could hit someone else's file if a parent
    symlink is retargeted / a name swapped; an extra 0600 old copy is harmless)."""
    for _ in range(SAVE_ATTEMPTS):
        real, raw, sig = read_snapshot(path)
        new, changed = patch_rest_yaml(as_text(raw))
        if not changed:                 # includes finding on retry that another run already installed it
            return {"changed": False}
        backup = write_backup(path, raw)
        try:
            atomic_write(path, new, expect=(real, raw, sig))
        except FileChanged:
            continue
        back = open(path, encoding="utf-8").read()
        return {"changed": True, "backup": backup,
                "verified": back == new and patch_rest_yaml(back)[1] is False}
    raise RuntimeError("%s kept changing while patching (%d tries); nothing written, rerun later" % (path, SAVE_ATTEMPTS))


def main(argv: list[str]) -> int:
    if argv[:1] == ["rest-yaml"] and len(argv) == 2:
        result = update_rest_yaml(argv[1])
        print(json.dumps(result))
        return 0 if result["changed"] is False or result["verified"] else 1
    if argv == ["dashboard"]:
        token = open("/run/s6/container_environment/SUPERVISOR_TOKEN").read().strip()  # credgate: ok — the HA host's own supervisor token, read only on HA, never persisted or sent elsewhere (same as node/ha_*.py)
        result = update_dashboard(WS(), token, backup=backup_storage)
        print(json.dumps(result))
        return 0 if result["verified"] else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
