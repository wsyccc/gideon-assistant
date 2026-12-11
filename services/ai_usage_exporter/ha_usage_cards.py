#!/usr/bin/env python3
"""HA side: show "data from X · N min ago" on the quota dashboard. Run on the HA host with `sudo python3` (stdlib only).

  rest-yaml  <ai_usage_rest.yaml>   add two text sensors after the Claude sensors, sensor.claude_usage_note /
                                    sensor.claude_all_usage_note (reading /status claude.<account>.data_note); backs up first, idempotent;
                                    re-reads and compares before replacing; if someone saved meanwhile, redo on the new copy
  dashboard                         read mushroom-dashboard over the supervisor websocket -> patch the secondary of the 4 quota cards
                                    (add a data-note line; after a window reset say "reset at …, no new data since") -> save -> read back

The note wording is decided in the exporter (data_note); this only places it on the cards. After changing REST run `ha core check` + `rest.reload` (see README).
The HA host has no aiohttp / websocket library, so below is a minimal websocket client (approach: knowledge/gideon-ha/ha-dashboard-host-card.md).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import socket
import stat
import struct
import sys
import tempfile
import time

DASHBOARD = "mushroom-dashboard"
STORAGE = "/config/.storage/lovelace.mushroom_dashboard"   # backed up before saving
# Idempotency marker already embedded in deployed dashboards: keep verbatim (the id inside is data).
MARKER = "{# gideon:usage-note bl-8a06171b #}"
NOTE_SENSORS = {"claude": "sensor.claude_usage_note", "claude_all": "sensor.claude_all_usage_note"}
#: card entity -> (reset-time sensor, data-note sensor for that account)
CARDS = {
    "sensor.claude_5_hour_usage": ("sensor.claude_5_hour_reset", NOTE_SENSORS["claude"]),
    "sensor.claude_weekly_usage": ("sensor.claude_weekly_reset", NOTE_SENSORS["claude"]),
    "sensor.claude_all_5_hour_usage": ("sensor.claude_all_5_hour_reset", NOTE_SENSORS["claude_all"]),
    "sensor.claude_all_weekly_usage": ("sensor.claude_all_weekly_reset", NOTE_SENSORS["claude_all"]),
}
#: insert before this sensor; name quoted or not and any indentation are accepted (real HA file: 4 spaces unquoted; README example: 6 spaces quoted)
REST_ANCHOR_RE = re.compile(r'^( *)- name: "?Claude Active Sessions"?[ \t]*$', re.M)
#: (unique_id, name, account) -- each one checked separately; add only the missing ones
REST_SENSORS = (
    ("ai_usage_claude_note", "Claude Usage Note", "claude"),
    ("ai_usage_claude_all_note", "Claude All Usage Note", "claude_all"),
)


def rest_sensor_block(indent: str, unique_id: str, name: str, account: str) -> str:
    inner = indent + "  "
    return (indent + "- name: " + name + "\n"
            + inner + "unique_id: " + unique_id + "\n"
            + inner + 'value_template: "{{ value_json.claude.' + account + '.data_note }}"\n'
            + inner + "icon: mdi:information-outline\n")


# Card template text below is shown to the family on the HA dashboard (Chinese by design).
def secondary(usage: str, reset: str, note: str) -> str:
    return (
        MARKER + "\n"
        "{% set usage = states('" + usage + "') %}\n"
        "{% set reset = states('" + reset + "') %}\n"
        "{% set bad = ['unknown', 'unavailable', 'none', ''] %}\n"
        "{% if usage in bad %}\n"
        "  {% if reset not in bad and as_timestamp(reset, 0) < as_timestamp(now()) %}\n"
        "  已于 {{ as_timestamp(reset) | timestamp_custom('%m-%d %H:%M', true) }} 重置,之后还没有新数据\n"
        "  {% else %}\n"
        "  暂无额度数据\n"
        "  {% endif %}\n"
        "{% else %}\n"
        "  已使用 {{ usage | float(0) | round(0) }}%\n"
        "  {% if reset not in bad %}\n"
        "  重置：{{ as_timestamp(reset) | timestamp_custom('%m-%d %H:%M', true) }}\n"
        "  {% endif %}\n"
        "{% endif %}\n"
        "{{ states('" + note + "') }}"
    )


def _cards(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _cards(child)
    elif isinstance(value, list):
        for child in value:
            yield from _cards(child)


def patch_config(config: dict) -> tuple[set, int]:
    """-> (quota-entity cards found, cards changed). Idempotent: cards already on the target template are left alone."""
    found: set = set()
    changed = 0
    for card in _cards(config):
        if card.get("type") != "custom:mushroom-template-card" or card.get("entity") not in CARDS:
            continue
        found.add(card["entity"])
        reset, note = CARDS[card["entity"]]
        want = secondary(card["entity"], reset, note)
        if card.get("secondary") != want or card.get("multiline_secondary") is not True:
            card["secondary"] = want
            card["multiline_secondary"] = True
            changed += 1
    return found, changed


def patch_rest_yaml(text: str) -> tuple[str, bool]:
    # Only uncommented lines count (only whitespace allowed before the content)
    missing = [row for row in REST_SENSORS if not re.search(r"^[ \t]*unique_id: *" + row[0] + r"[ \t]*$", text, re.M)]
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


def update_dashboard(ws: WS, token: str) -> dict:
    """Read -> patch 4 quota cards -> re-read before saving; if it differs from the first read (someone saved another card in the UI meanwhile),
    do not save; redo on the new copy (a whole-config save would silently overwrite their change) -> save -> read back. HA lovelace/config/save has no If-Match,
    so the single round trip between "re-read -> save" can still collide; this is the narrowest window possible. The .storage copy (main) is backed up first.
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

    current, saved, found, changed = read(), None, set(), 0
    for _ in range(SAVE_ATTEMPTS):
        config = json.loads(json.dumps(current))
        found, changed = patch_config(config)
        if found != set(CARDS):
            raise RuntimeError("usage cards missing: %s — dashboard layout changed, fix by hand"
                               % sorted(set(CARDS) - found))
        if not changed:
            break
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
    return {"found": len(found), "changed": changed if saved is not None else 0,
            "verified": back_found == set(CARDS) and back_changed == 0,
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
        if os.path.exists(STORAGE):
            shutil.copy2(STORAGE, STORAGE + ".bak_" + time.strftime("%Y%m%d_%H%M%S"))
        result = update_dashboard(WS(), token)
        print(json.dumps(result))
        return 0 if result["verified"] else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
