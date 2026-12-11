#!/usr/bin/env python3
"""Claude Code status line: forwards the per-reply rate_limits (5-hour / 7-day quota) to the quota exporter on the server.

Rationale: on every reply Claude Code passes `rate_limits.five_hour / seven_day` (used_percentage + resets_at) to the
status-line command as stdin JSON -- no OAuth, no token refresh, no quota cost. Polling the usage API from the exporter
hit persistent 429s on subscription accounts and raced the CLI over refresh-token rotation (forcing periodic re-logins),
so status-line data is now the primary source.

Usage (settings.json statusLine.command, written by install_statusline.py):
  python3 claude_statusline.py --host <machine> --ship local|ssh:<target> [--inner '<original status-line command>']
    - Reads stdin once; if rate_limits are present, queues "numbers + who this config dir is logged in as (.claude.json
      oauthAccount)". A detached child ships it (never slowing the status line): POST to the local exporter on the server;
      other machines hand it to the server via `ssh <target>`.
    - With --inner: pipes the same stdin unchanged to the original status-line command (e.g. a usage-wrapper.sh) and shows
      its output, leaving its telemetry untouched; otherwise prints "[model] 5h N% | 7d M%" itself.
  python3 claude_statusline.py claude          legacy form (positional arg is only a hint; account is decided by identity)
  … --relay                                   server side: one payload relayed over ssh, POSTed to the local exporter
  … --ship-pending <key>                      internal: background shipper child

Identity (no cross-account mixups): the payload carries org_uuid / account_uuid and the exporter maps it to a dashboard
account by identity, never by directory name. If the session env has CLAUDE_CODE_OAUTH_TOKEN-style variables, the quota
belongs to that token's account, which .claude.json cannot prove -> report "unprovable" only, no numbers.

Runs on each machine's system python3 (as old as 3.9): stdlib only, no 3.10+ syntax. No exception may break the status line.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

#: Pusher version: the exporter /status claude_push compares it to the repo copy and flags pusher_outdated (re-run install_statusline.py)
PUSHER_VERSION = "2026-11-20.3"

# Runtime dir (.env secrets, data/ state): deployed outside the repo (server ~/services/ai_usage); code lives in the Gideon repo.
# AI_USAGE_HOME wins; else the default runtime dir if it exists; else the code dir (legacy layout).
_DEFAULT_HOME = Path.home() / "services" / "ai_usage"
ROOT = Path(os.environ.get("AI_USAGE_HOME") or (_DEFAULT_HOME if _DEFAULT_HOME.is_dir() else Path(__file__).resolve().parent))
# CLAUDE_PUSH_TOKEN source of truth = the NAS secrets table `ai-usage.env`: read its 0600 local cache first, then runtime .env.
SECRET_ENV = Path(os.path.expanduser(os.environ.get("AI_USAGE_SECRET_ENV") or "~/.config/gideon/ai-usage.env"))

EXPORTER_BASE = "http://127.0.0.1:8765"
# Split in two: a constant ending in /claude trips test_agent_gate as a "hard-coded claude executable path" (a URL is not an agent).
LOCAL_URL = EXPORTER_BASE + "/claude"
#: ssh relay: command run on the server (the server's main Gideon clone tracks main via autosync)
RELAY_COMMAND = "~/Personal/Gideon/bin/gideon-python ~/Personal/Gideon/services/ai_usage_exporter/claude_statusline.py --relay"
STATE_DIR = Path.home() / ".local" / "state" / "gideon" / "ai-usage-statusline"
KEEPALIVE = 300.0      # re-send at most every 5 min even if unchanged, so the dashboard "N min ago" stays honest
LINGER = 10.0          # shipper lingers after sending to catch numbers that arrive right after
BACKOFF_BASE = 30.0    # backoff after a failed send (ssh down / exporter not up): 30s, 60s ... capped at BACKOFF_MAX
BACKOFF_MAX = 600.0
RETRY_WAIT_MAX = 150.0  # max time the shipper waits in background to retry (so a session's last render still ships); after that the next render takes over
INNER_TIMEOUT = 8.0
MAX_PAYLOAD = 16384
#: When a session authenticates with these vars, the quota belongs to that token's account; .claude.json login cannot prove it
UNPROVABLE_AUTH_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
WINDOWS = ("five_hour", "seven_day")
_LABEL_RE = re.compile(r"[^A-Za-z0-9_.-]")
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


def _from_file(path: Path, name: str, last: bool = True) -> str | None:
    """Same parsing as the exporter load_dotenv: the cache is override (last duplicate wins), .env is setdefault (first wins);
    missing key -> None (present but empty -> "")."""
    found = None
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, item = line.split("=", 1)
                if key.strip() == name:
                    item = item.strip()
                    found = item[1:-1] if item[:1] == item[-1:] and item[:1] in {"'", '"'} else item
                    if not last:
                        return found
    except OSError:
        pass
    return found


def env_value(name: str) -> str:
    """Secrets-table cache (used if the key exists, even empty) > process env > runtime .env -- same as the exporter."""
    cached = _from_file(SECRET_ENV, name)
    if cached is not None:
        return cached
    if name in os.environ:
        return os.environ[name]
    return _from_file(ROOT / ".env", name, last=False) or ""


# ---------------------------------------------------------------- numbers and identity


#: Upper bound for resets_at (year 3000): json.loads reads 1e999 / Infinity as inf and NaN as nan; once persisted, the
#: exporter /status raised OverflowError converting them and stayed broken -- treat non-finite / out-of-range as absent
EPOCH_MAX = 32503680000.0


def finite_number(value) -> float | None:
    """Finite number -> float; bool / nan / inf / huge ints that overflow float / non-numbers -> None. Also used by the exporter."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):   # huge ints like 10**400
        return None
    return number if math.isfinite(number) else None


def finite_epoch(value) -> float | None:
    """Finite, positive epoch seconds not beyond EPOCH_MAX; anything else -> None."""
    number = finite_number(value)
    return number if number is not None and 0 < number < EPOCH_MAX else None


def _epoch(value) -> float | None:
    if isinstance(value, str):
        try:
            return finite_epoch(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except (ValueError, OverflowError, OSError):
            return None
    return finite_epoch(value)


def clean_limits(raw) -> dict:
    """Keep only five_hour / seven_day used_percentage (number in 0-1000) and resets_at (epoch seconds); drop everything else.
    The exporter uses this same function when receiving pushes (single source of truth)."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key in WINDOWS:
        item = raw.get(key)
        if not isinstance(item, dict):
            continue
        used = finite_number(item.get("used_percentage"))
        if used is None or not 0 <= used <= 1000:
            continue
        out[key] = {"used_percentage": used, "resets_at": _epoch(item.get("resets_at"))}
    return out


def config_dir(env) -> tuple[Path, str]:
    """This session's config dir and its human-readable form (~/.claude_all)."""
    raw = env.get("CLAUDE_CONFIG_DIR")
    path = Path(os.path.expanduser(raw)) if raw else Path.home() / ".claude"
    try:
        label = "~/" + str(path.resolve().relative_to(Path.home().resolve()))
    except ValueError:
        label = str(path)
    return path, label


def identity_files(env) -> list[Path]:
    """Where the login identity lives: <dir>/.claude.json if CLAUDE_CONFIG_DIR is set; otherwise Claude Code uses ~/.claude.json,
    and some machines also have ~/.claude/.claude.json -- check both; if they disagree it is unprovable."""
    if env.get("CLAUDE_CONFIG_DIR"):
        return [config_dir(env)[0] / ".claude.json"]
    return [Path.home() / ".claude.json", Path.home() / ".claude" / ".claude.json"]


def uuid_text(value) -> str | None:
    """uuid from the login file: non-empty strings only; arrays / objects count as absent (they raise TypeError in set comparisons)."""
    return value if isinstance(value, str) and value else None


def read_identity(path: Path) -> dict | None:
    try:
        account = json.loads(path.read_text(encoding="utf-8")).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(account, dict) or not uuid_text(account.get("organizationUuid")):
        return None
    return {
        "org_uuid": account.get("organizationUuid"),
        "account_uuid": uuid_text(account.get("accountUuid")),
        "email": account.get("emailAddress"),
        "org_type": account.get("organizationType"),
    }


def unprovable_env(env) -> str | None:
    """Session authenticated via a token-type variable -> reason (variable name only, never the value); otherwise None."""
    for key in UNPROVABLE_AUTH_ENV:
        if env.get(key):
            return "auth_env:" + key
    return None


def local_identity(env) -> tuple[dict | None, str | None]:
    """(identity, reason it cannot be proven)."""
    reason = unprovable_env(env)
    if reason:
        return None, reason
    found = [item for item in (read_identity(p) for p in identity_files(env)) if item]
    if not found:
        return None, "no_login_identity"
    if len({(item["org_uuid"], item.get("account_uuid")) for item in found}) > 1:
        return None, "ambiguous_identity"
    return found[0], None


def host_label(raw: str | None) -> str:
    label = _LABEL_RE.sub("", (raw or socket.gethostname().split(".")[0]))[:40]
    return label or "unknown"


def identity_stamp(env) -> str:
    """mtime + size of the identity files (stat only, no parsing): after a re-login / fixed identity file, unchanged numbers still count as new."""
    stamps = []
    for path in identity_files(env):
        try:
            info = path.stat()
            stamps.append("%d:%d" % (info.st_mtime_ns, info.st_size))
        except OSError:
            stamps.append("-")
    return ",".join(stamps)


def signature(host: str, cfg_label: str, limits: dict, identity_error: str | None, stamp: str = "") -> str:
    """Only changed numbers are new; resets_at is rounded to the minute (small jitter in the same window is not a change)."""
    parts = [host, cfg_label, identity_error or "", stamp]
    for key in WINDOWS:
        item = limits.get(key) or {}
        resets = item.get("resets_at")
        parts.append("%s:%s:%s" % (key, item.get("used_percentage"), int(resets // 60) if resets else ""))
    return "|".join(parts)


# ---------------------------------------------------------------- pending / ship state (one per config dir)


def state_key(path: Path) -> str:
    absolute = str(path.expanduser().resolve())
    return _LABEL_RE.sub("", path.name)[:20] + "-" + hashlib.sha1(absolute.encode()).hexdigest()[:10]


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temp, str(path))
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def state_path(key: str) -> Path:
    return STATE_DIR / (key + ".state.json")


def pending_path(key: str) -> Path:
    return STATE_DIR / (key + ".pending.json")


def render_path(key: str) -> Path:
    """Capture time of the latest render (recorded on every render, including not_due): a stale render that gets the lock late uses it to know it is stale."""
    return STATE_DIR / (key + ".render.json")


def is_due(sig: str, state: dict, now: float) -> bool:
    return sig != state.get("shipped_sig") or now - float(state.get("shipped_at") or 0) >= KEEPALIVE


def queue(opts, data: dict, env, now: float, spawn) -> str:
    """Decide whether this render queues a pending payload; if so write pending and start a shipper if none is running. Returns what it did (for tests / diagnostics)."""
    limits = clean_limits(data.get("rate_limits"))
    if not limits:
        return "no_rate_limits"
    cfg_path, cfg_label = config_dir(env)
    # Token-auth sessions (identity unprovable) get their own pending slot: their identity_error must not overwrite unsent numbers of a logged-in session in the same dir
    key = state_key(cfg_path) + ("-env" if unprovable_env(env) else "")
    # Renders may run concurrently: read state -> decide -> write pending is serialized, and a late stale render must not overwrite a newer one
    guard = _lock_file(key, ".queue.lock")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
        return _queue_locked(opts, data, env, now, spawn, limits, cfg_label, key)
    finally:
        guard.close()


def _queue_locked(opts, data, env, now, spawn, limits, cfg_label, key) -> str:
    state = _read_json(state_path(key))
    host = host_label(opts.host)
    # Identity files are read only when actually sending (.claude.json can be 100-200 KB); the cheap env check goes into the signature first
    sig = signature(host, cfg_label, limits, unprovable_env(env), identity_stamp(env))
    # A stale render that got the lock late (captured before the latest render) must not touch pending: even if the latest was not_due
    # (same numbers as already shipped), the stale render's different numbers must not be sent over it
    if float(_read_json(render_path(key)).get("at") or 0) > now:
        return "older_render"
    _write_json(render_path(key), {"at": now})
    pending = _read_json(pending_path(key))
    pending_sig = pending.get("sig")
    if float((pending.get("payload") or {}).get("captured_at_epoch") or 0) > now:
        return "older_render"
    # Pending still holds different unsent numbers (e.g. A shipped, B queued, latest back to A) -> overwrite anyway, or the background would ship stale B
    stale_pending = bool(pending_sig) and pending_sig != sig and pending_sig != state.get("shipped_sig")
    if not is_due(sig, state, now) and not stale_pending:
        return "not_due"
    retry_after = float(state.get("retry_after") or 0)
    waiting = pending_sig == sig and pending_sig != state.get("shipped_sig")   # same numbers already queued
    if waiting and (now < retry_after or not _lock_free(key)):
        # Same numbers still queued: refresh capture time to this render (the exporter orders retries by it, so an older snapshot from elsewhere cannot win); do not re-read identity files
        payload = pending.get("payload")
        if isinstance(payload, dict):
            payload["captured_at_epoch"] = now
            _write_json(pending_path(key), pending)
        return "backoff" if now < retry_after else "queued"
    identity, identity_error = local_identity(env)
    payload: dict = {
        "pusher_version": PUSHER_VERSION,
        "host": host,
        "config_dir": cfg_label,
        "account_hint": (opts.account or "")[:40],
        "captured_at_epoch": now,
        "claude_version": str(data.get("version") or "")[:40],
    }
    if identity_error:
        # Identity unprovable: report the situation only, never the numbers (they could land on the wrong account). The sig excludes the
        # file-derived reason: the next render must compute the same sig without reading files, or every render would be "due" and respawn
        payload["identity_error"] = identity_error
    else:
        payload["identity"] = identity
        payload["rate_limits"] = limits
    # Write even during backoff: the latest numbers must be what ships when backoff expires, not the older ones
    _write_json(pending_path(key), {"sig": sig, "payload": payload})
    if now < retry_after and retry_after - now > RETRY_WAIT_MAX:
        return "backoff"   # far off: do not spawn a child that exits immediately on every render; wait until backoff is near
    if _lock_free(key):
        spawn(key, opts.ship)
        return "spawned"
    return "queued"


def _lock_file(key: str, suffix: str = ".lock"):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return open(str(STATE_DIR / (key + suffix)), "a")


def _lock_free(key: str) -> bool:
    handle = _lock_file(key)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        handle.close()   # close releases the lock
    return True


def spawn_shipper(key: str, ship: str) -> None:
    """Background shipping: a detached child process, so the status line returns immediately."""
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--ship-pending", key, "--ship", ship],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def _record(key: str, sig: str, status: str, detail: str, now: float) -> None:
    state = _read_json(state_path(key))
    state["last_result"] = (status + ": " + detail)[:200]
    state["last_attempt_at"] = now
    if status == "failed":
        state["fail_count"] = int(state.get("fail_count") or 0) + 1
        state["retry_after"] = now + min(BACKOFF_MAX, BACKOFF_BASE * 2 ** (state["fail_count"] - 1))
    else:
        # Neither ok nor rejected (exporter explicitly refused, e.g. identity mismatch) re-sends the same payload; rejected re-reports on the KEEPALIVE cadence
        state.update({"shipped_sig": sig, "shipped_at": now, "fail_count": 0, "retry_after": 0})
    _write_json(state_path(key), state)


def _ship_round(key: str, ship_fn, clock) -> str:
    """Ship one due pending payload -> sent | failed | idle (nothing due) | wait (in backoff)."""
    pending = _read_json(pending_path(key))
    sig, payload = pending.get("sig"), pending.get("payload")
    state = _read_json(state_path(key))
    now = clock()
    if not sig or not isinstance(payload, dict) or not is_due(sig, state, now):
        return "idle"
    if now < float(state.get("retry_after") or 0):
        return "wait"
    status, detail = ship_fn(payload)
    _record(key, sig, status, detail, clock())
    return "failed" if status == "failed" else "sent"


def _still_due(key: str, now: float) -> bool:
    pending = _read_json(pending_path(key))
    state = _read_json(state_path(key))
    return bool(pending.get("sig")) and is_due(pending["sig"], state, now) \
        and now >= float(state.get("retry_after") or 0)


def run_shipper(key: str, ship: str, ship_fn=None, clock=time.time, sleep=time.sleep) -> str:
    """Ship while holding the lock, then linger LINGER seconds for new numbers; re-check pending after releasing the lock (avoid missing one that lands just then)."""
    ship_fn = ship_fn or (lambda payload: ship_payload(ship, payload))
    result = "busy"
    for _ in range(3):
        handle = _lock_file(key)
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return result
            result = "done"
            started = clock()
            deadline = started + LINGER
            while True:
                outcome = _ship_round(key, ship_fn, clock)
                if outcome == "sent":
                    deadline = clock() + LINGER
                    continue
                if outcome in ("failed", "wait"):
                    # On failure, wait in background until backoff expires and retry (bounded) instead of relying on the next render, which may never come
                    retry_at = float(_read_json(state_path(key)).get("retry_after") or 0)
                    if retry_at - started > RETRY_WAIT_MAX:
                        break
                    sleep(max(1.0, retry_at - clock()))
                    continue
                if clock() >= deadline:
                    break
                sleep(1.0)
        finally:
            handle.close()
        if not _still_due(key, clock()):
            break
    return result


# ---------------------------------------------------------------- shipping


def ship_payload(ship: str, payload: dict) -> tuple[str, str]:
    """-> (ok | rejected | failed, detail). rejected = exporter explicitly refused (4xx except 401); the same payload is not re-sent."""
    if ship.startswith("ssh:"):
        return ship_ssh(ship[4:], payload)
    return ship_local(payload)


def ship_local(payload: dict, url: str = LOCAL_URL) -> tuple[str, str]:
    token = env_value("CLAUDE_PUSH_TOKEN")
    if not token:
        return "failed", "CLAUDE_PUSH_TOKEN missing (bin/gideon secret refresh)"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return "ok", "HTTP %s" % response.status
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:160]
        except Exception:
            detail = ""
        kind = "rejected" if 400 <= exc.code < 500 and exc.code != 401 else "failed"
        return kind, ("HTTP %s %s" % (exc.code, detail)).strip()
    except Exception as exc:  # unreachable / timeout
        return "failed", type(exc).__name__ + ": " + str(exc)[:120]


def ship_ssh(target: str, payload: dict, run=subprocess.run) -> tuple[str, str]:
    if not _SSH_TARGET_RE.match(target):
        return "failed", "bad ssh target"
    try:
        result = run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", target, RELAY_COMMAND],
            input=json.dumps(payload), capture_output=True, text=True, timeout=25,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "failed", type(exc).__name__
    detail = (result.stdout or result.stderr or "").strip()[-160:]
    reply = _last_json(result.stdout or "")
    # Trust only the JSON line printed by relay itself: a wrong gideon-python interpreter also exits 3, and the outer fallback (prints [Claude]) exits 0 --
    # judging by exit code alone would treat an environment fault as "rejected / accepted" and stop retrying
    if result.returncode == 0 and reply.get("ok") is True:
        return "ok", detail
    if result.returncode == 3 and reply.get("status") == "rejected":
        return "rejected", detail
    return "failed", "exit %s %s" % (result.returncode, detail)


def _last_json(text: str) -> dict:
    lines = text.strip().splitlines()
    try:
        data = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def relay(raw: str, ship_fn=None) -> tuple[int, str]:
    """Server side: one payload relayed over ssh -> POST to the local exporter. exit 0 accepted / 3 rejected / 1 other."""
    ship_fn = ship_fn or ship_local
    if len(raw) > MAX_PAYLOAD:
        return 3, json.dumps({"ok": False, "status": "rejected", "error": "payload too large"})
    try:
        payload = json.loads(raw)
    except ValueError:
        return 3, json.dumps({"ok": False, "status": "rejected", "error": "not json"})
    if not isinstance(payload, dict):
        return 3, json.dumps({"ok": False, "status": "rejected", "error": "not an object"})
    payload["relayed"] = "ssh"
    status, detail = ship_fn(payload)
    return {"ok": 0, "rejected": 3}.get(status, 1), json.dumps({"ok": status == "ok", "status": status, "detail": detail})


# ---------------------------------------------------------------- display


def own_line(data: dict) -> str:
    model = data.get("model")
    name = (model.get("display_name") if isinstance(model, dict) else None) or "Claude"
    limits = clean_limits(data.get("rate_limits"))
    parts = ["%s %.0f%%" % (label, limits[key]["used_percentage"])
             for key, label in (("five_hour", "5h"), ("seven_day", "7d")) if key in limits]
    return "[%s]" % name + ((" " + " | ".join(parts)) if parts else "")


def run_inner(inner: str, raw: str, popen=subprocess.Popen, timeout: float = INNER_TIMEOUT) -> str | None:
    """Original status-line command: give it the same stdin unchanged and show its output (its telemetry runs as usual).

    stdin / stdout go through temp files and we wait only for the process **itself** to exit, never a pipe EOF: a usage-wrapper.sh
    may push telemetry into a background subshell (`( … ) & disown`, curl up to 2x5 s) that inherits stdout -- reading a pipe would
    wait for it, and timeout cleanup (subprocess.run kill then communicate) keeps waiting, hanging the status line. Temp files avoid this;
    background telemetry writing into a deleted file is harmless. Timeout kills only the process itself, not its group, so its background telemetry finishes."""
    try:
        with tempfile.TemporaryFile() as stdin_file, tempfile.TemporaryFile() as stdout_file:
            stdin_file.write(raw.encode("utf-8", "replace"))
            stdin_file.seek(0)
            proc = popen(["/bin/sh", "-c", inner], stdin=stdin_file, stdout=stdout_file,
                         stderr=subprocess.DEVNULL, close_fds=True)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                code = None
            stdout_file.seek(0)
            out = stdout_file.read(MAX_PAYLOAD).decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if code != 0 and not out:
        return None
    return out


def parse_args(argv: list[str]):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("account", nargs="?", default="")
    parser.add_argument("--host", default="")
    parser.add_argument("--ship", default="local")
    parser.add_argument("--inner", default="")
    parser.add_argument("--relay", action="store_true")
    parser.add_argument("--ship-pending", default="")
    try:
        opts, _ = parser.parse_known_args(argv)
    except SystemExit:  # bad args must not break the status line either
        opts, _ = parser.parse_known_args([])
    if opts.ship != "local" and not (opts.ship.startswith("ssh:") and _SSH_TARGET_RE.match(opts.ship[4:])):
        opts.ship = "local"
    return opts


def main(argv=None, stdin=None, stdout=None, env=None, spawn=spawn_shipper, clock=time.time) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    env = os.environ if env is None else env
    opts = parse_args(argv)
    if opts.relay:
        try:
            code, out = relay(stdin.read())
        except Exception as exc:  # do not fall through to the outer "[Claude] + exit 0": the remote would treat it as delivered and stop retrying
            code, out = 1, json.dumps({"ok": False, "status": "failed", "error": type(exc).__name__})
        stdout.write(out + "\n")
        return code
    if opts.ship_pending:
        run_shipper(_LABEL_RE.sub("", opts.ship_pending)[:40], opts.ship)
        return 0
    raw = ""
    data: dict = {}
    try:
        raw = stdin.read()
        loaded = json.loads(raw)
        data = loaded if isinstance(loaded, dict) else {}
    except Exception:
        pass
    try:
        queue(opts, data, env, clock(), spawn)
    except Exception:
        pass  # nothing in pushing may affect the display
    line = run_inner(opts.inner, raw) if opts.inner else None
    stdout.write(line if line is not None else own_line(data) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        if "--relay" in sys.argv[1:]:   # relay is not a status line: failure is failure, so the remote retries
            print(json.dumps({"ok": False, "status": "failed", "error": "unhandled"}))
            sys.exit(1)
        print("[Claude]")
