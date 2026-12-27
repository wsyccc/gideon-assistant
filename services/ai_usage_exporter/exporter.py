#!/usr/bin/env python3
"""Small Home Assistant exporter for system metrics and Claude subscription usage."""

from __future__ import annotations

import copy
import glob
import importlib.util
import json
import os
import socket
import subprocess
import tomllib
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psutil


# Runtime dir (.env secrets, data/ state): deployed outside the repo (server ~/services/ai_usage); code lives in the Gideon repo.
# AI_USAGE_HOME wins; else the default runtime dir if it exists; else the code dir (legacy layout).
_DEFAULT_HOME = Path.home() / "services" / "ai_usage"
ROOT = Path(os.environ.get("AI_USAGE_HOME") or (_DEFAULT_HOME if _DEFAULT_HOME.is_dir() else Path(__file__).resolve().parent))
# Source of truth for both auth tokens (AI_USAGE_TOKEN / CLAUDE_PUSH_TOKEN) = the NAS secrets table `ai-usage.env`;
# read from its 0600 local cache (rebuilt by `bin/gideon secret refresh`); runtime .env holds only non-secret settings. Cache wins on conflicts.
SECRET_ENV = Path(os.path.expanduser(os.environ.get("AI_USAGE_SECRET_ENV") or "~/.config/gideon/ai-usage.env"))


def load_dotenv(path: Path, override: bool = False) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] == value[-1:] and value[:1] in {"'", '"'}:
            value = value[1:-1]
        if override:
            os.environ[key] = value
        else:
            os.environ.setdefault(key, value)


load_dotenv(SECRET_ENV, override=True)   # cache overrides stale tokens left in the process env (same source as svchealth / statusline)
load_dotenv(ROOT / ".env")

LISTEN_HOST = os.getenv("AI_USAGE_HOST", "0.0.0.0")
PORT = int(os.getenv("AI_USAGE_PORT", "8765"))
READ_TOKEN = os.getenv("AI_USAGE_TOKEN", "")
PUSH_TOKEN = os.getenv("CLAUDE_PUSH_TOKEN", "")
POLL_INTERVAL = max(1.0, float(os.getenv("POLL_INTERVAL_SECONDS", "2")))
RUSTY_TARGET = os.getenv("RUSTY_SSH_TARGET", "rusty@10.0.1.8")
RUSTY_TIMEOUT = max(1.0, float(os.getenv("RUSTY_SSH_TIMEOUT_SECONDS", "3")))
CLAUDE_SESSIONS_POLL_INTERVAL = max(
    5.0, float(os.getenv("CLAUDE_SESSIONS_POLL_SECONDS", "10"))
)
CLAUDE_SESSION_ACTIVE_SECONDS = max(
    30.0, float(os.getenv("CLAUDE_SESSION_ACTIVE_SECONDS", "300"))
)
ALLOWED_ACCOUNTS = {"claude", "claude_all"}
# All quota reads go through the account-pool API (`usage_read` to read, `usage_report` to report). The exporter never reads
# local credential files, calls the vendor usage / profile APIs, refreshes tokens or stores quota snapshots: dashboard data
# is what the pool returns; status-line pushes from each machine are only forwarded to the pool (accept_push).
#: After this long without new data the dashboard note adds "no new session data since" (informational, not an error)
STALE_NOTE_SECONDS = 6 * 3600
#: Dashboard note strings below are shown to the family on the HA dashboard (Chinese by design).
NO_DATA_NOTE = "号池暂无数据:在装了状态栏推送的机器上开一次 Claude 会话就会更新"
#: Oldest status-line push still forwarded to the pool: `usage_report` takes no capture time, the pool books it on arrival,
#: so older ones (machine slept, long retry backoff) are not forwarded, lest stale numbers overwrite newer readings from
#: other machines; nothing is lost, the next render brings fresh numbers
PUSH_FORWARD_MAX_AGE_S = 300.0
#: Forwarding timeout: below the pusher's 3 s ship_local, or the pool books it while the pusher times out and retries (double booking; 409 / 503 never reach the pusher)
PUSH_FORWARD_TIMEOUT_S = 2.0
RESERVED_NOTE = "到保留线(留给 owner)"
#: Quota-board / usage cache TTL (HA scan_interval=5 s, see the model-accounts docs/integration/gideon.md §2)
BOARD_CACHE_TTL_S = 5.0
# Accounts are rarely enabled / disabled: a background thread asks, /status only reads the result, never waits on the reply path (the existing HA sensor times out after 3 s)
ACCOUNTS_POLL_S = 60.0
ACCOUNTS_TIMEOUT_S = 10.0
ACCOUNTS_STALE_S = 180.0                 # not updated for this long (thread stuck): not presented as current

state_lock = threading.RLock()
_board_cache: dict[str, Any] = {"at": 0.0, "data": None, "gen": 0}
_usage_cache: dict[str, Any] = {"at": 0.0, "data": None, "gen": 0}
account_state: dict[str, Any] = {"at": None, "error": "号清单还没读到(导出器刚启动)", "accounts": []}
#: One read lock per cache: only one request asks the pool at a time (single flight), the others wait and use the cache
_fetch_locks = {id(_board_cache): threading.Lock(), id(_usage_cache): threading.Lock()}


def _load_pusher():
    """Status-line push script (claude_statusline.py in this dir): pushes are parsed with its clean_limits / host_label / PUSHER_VERSION,
    one rule on both ends. Loaded by file path: the exporter runs as a script and tests load it by file, not via sys.path."""
    spec = importlib.util.spec_from_file_location(
        "ai_usage_claude_statusline", Path(__file__).resolve().parent / "claude_statusline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pusher = _load_pusher()
MACHINES_TOML = Path(__file__).resolve().parents[2] / "config" / "machines.toml"


def remote_hosts() -> dict[str, str]:
    """Machines with usage_metrics = true in machines.toml -> ssh targets (id -> target).

    rusty keeps the RUSTY_SSH_TARGET env override; if the registry cannot be read, fall back to rusty only.
    """
    try:
        rows = tomllib.loads(MACHINES_TOML.read_text(encoding="utf-8")).get("machine", [])
        found = {m["id"]: m["ssh"] for m in rows if m.get("usage_metrics") and m.get("ssh")}
    except (OSError, ValueError, KeyError):
        found = {}
    if not found:
        found = {"rusty": "rusty"}
    if "rusty" in found:
        found["rusty"] = RUSTY_TARGET
    return found


REMOTE_HOSTS = remote_hosts()
metrics: dict[str, Any] = {"ubuntu": None, **{h: None for h in REMOTE_HOSTS}}
# "<host>:<config_dir>" -> last statusline push from there (diagnostics, in memory)
claude_push: dict[str, Any] = {}
session_hosts: dict[str, Any] = {}
clients: dict[str, Any] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def epoch_iso(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):   # inf / huge values: one bad record must not 500 the whole /status
        return None


def _pool():
    """The pool MCP client (`gideon.agents.poolclient`): the repo's src is located from this file, not via sys.path."""
    import sys
    repo_src = str(Path(__file__).resolve().parents[2] / "src")
    if repo_src not in sys.path:
        sys.path.insert(0, repo_src)
    from gideon.agents import poolclient
    return poolclient


def fetch_model_accounts_board() -> dict[str, Any]:
    """Read the quota board over the pool MCP API (`pool_status family=board`), returned as-is `{generated_at, collectors, accounts}`.
    The exporter does not re-judge "stale / which entry" or compare against the 90% reserve line; pool unreachable -> raise PoolUnreachable (the caller puts it in error; no fallback to the NAS directly)."""
    return _pool().board()


def fetch_pool_usage() -> dict[str, Any]:
    """Per-account usage via the pool's `usage_read` (replaces reading local credentials + the vendor usage API); reads all three families, returns `quota`."""
    return _pool().usage_read()


def fetch_pool_accounts() -> dict[str, Any]:
    """Account enabled state via the pool's `account_list` (the account column of the model panel). Only the fields below,
    never the login-reason text (it contains token fingerprints)."""
    rows = []
    for row in _pool().account_list(timeout=ACCOUNTS_TIMEOUT_S):
        retire = row.get("retire") if isinstance(row.get("retire"), dict) else {}
        login = row.get("login") if isinstance(row.get("login"), dict) else {}
        rows.append({"name": row.get("name"), "family": row.get("family"), "enabled": row.get("enabled"),
                     "usable": row.get("usable"), "retiring": bool(row.get("retire")),
                     "retire_at": retire.get("at"), "login_ok": login.get("ok")})
    return {"accounts": rows}


def refresh_pool_accounts(*, now: float | None = None) -> None:
    """Ask for the account list once and record it in `account_state`; a failed read records only the reason, never keeps the old list."""
    t = time.monotonic() if now is None else now
    try:
        result = {"error": None, "accounts": fetch_pool_accounts()["accounts"]}
    except Exception as exc:   # deliberately broad: includes the pool client failing to load
        result = {"error": f"{type(exc).__name__}: {str(exc)[:200]}", "accounts": []}
    with state_lock:
        account_state.update(result, at=t)


def pool_accounts_view(*, now: float | None = None) -> dict[str, Any]:
    """For `/status`: reads the background result only, never asks the pool."""
    t = time.monotonic() if now is None else now
    with state_lock:
        seen = copy.deepcopy(account_state)
    at = seen.pop("at")
    if at is not None and t - at > ACCOUNTS_STALE_S:
        return {"error": f"号清单超过 {ACCOUNTS_STALE_S:.0f} 秒没更新", "accounts": []}
    return seen


def poll_pool_accounts() -> None:
    while True:
        refresh_pool_accounts()
        time.sleep(ACCOUNTS_POLL_S)


def invalidate(cache: dict[str, Any]) -> None:
    """Invalidate the cache (something was just booked in the pool): bump the generation so a half-read old result is not cached."""
    with state_lock:
        cache["gen"] = int(cache.get("gen") or 0) + 1
        cache["data"] = None


def _cached_pool_read(cache: dict[str, Any], fetch, *, now: float | None, force: bool) -> dict[str, Any]:
    """5 s cache + single flight + a read failure returns `{"error": ...}` (does not break `/status`)."""
    t = time.monotonic() if now is None else now

    def fresh() -> dict[str, Any] | None:
        with state_lock:
            cached = cache.get("data")
            if not force and cached is not None and (t - float(cache.get("at") or 0.0)) < BOARD_CACHE_TTL_S:
                return copy.deepcopy(cached)
        return None

    if (hit := fresh()) is not None:
        return hit
    with _fetch_locks[id(cache)]:
        if (hit := fresh()) is not None:       # someone else finished the read while we queued
            return hit
        with state_lock:
            gen = cache.get("gen")
        try:
            data = fetch()
            if not isinstance(data, dict):
                raise ValueError("pool reply not dict")
        except Exception as exc:   # deliberately broad: includes the pool client failing to load (ImportError etc.); /status must not break
            data = {"error": f"{type(exc).__name__}: {str(exc)[:200]}", "accounts": {}, "collectors": {}}
        with state_lock:
            if cache.get("gen") == gen:        # booked while reading -> this old result is not cached (next call reads afresh)
                cache["at"] = t
                cache["data"] = copy.deepcopy(data)
        return data


def load_model_accounts_board(*, now: float | None = None, force: bool = False) -> dict[str, Any]:
    """Quota-board read with a 5 s cache (HA scan_interval=5s); a read failure returns `{"error": ...}` instead of breaking `/status`."""
    return _cached_pool_read(_board_cache, fetch_model_accounts_board, now=now, force=force)


def load_pool_usage(*, now: float | None = None, force: bool = False) -> dict[str, Any]:
    """Pool usage read with a 5 s cache; a read failure returns `{"error": ..., "accounts": {}}`."""
    return _cached_pool_read(_usage_cache, fetch_pool_usage, now=now, force=force)


def _map_pool_window(cell: dict[str, Any] | None) -> dict[str, Any]:
    """One pool usage / board cell -> the legacy transitional `rate_limits.{five_hour,seven_day}` shape (reserved / null_reason passed through)."""
    if not isinstance(cell, dict):
        # null_reason surfaces on the HA dashboard (Chinese by design, matches the quota board's own reasons).
        return {"used_percentage": None, "resets_at": None, "resets_at_iso": None, "null_reason": "无数据"}
    resets = pusher.finite_epoch(cell.get("resets_at"))   # non-finite / non-number = absent (one bad record must not break /status)
    out: dict[str, Any] = {
        "used_percentage": pusher.finite_number(cell.get("used_pct")),
        "resets_at": resets,
        "resets_at_iso": epoch_iso(resets),
        "source": cell.get("source"),
        "captured_at_epoch": pusher.finite_epoch(cell.get("captured_at")),
        "null_reason": cell.get("null_reason"),
        "stale": bool(cell.get("stale")),
        "stale_reason": cell.get("stale_reason"),
        "primary_stale": bool(cell.get("primary_stale")),
    }
    if cell.get("before_reset") is not None:
        out["used_percentage_before_reset"] = cell.get("before_reset")
    if "reserved" in cell or "reserve_pct" in cell:
        out["reserved"] = bool(cell.get("reserved"))
        out["reserve_pct"] = cell.get("reserve_pct")
        out["reserve_note"] = cell.get("reserve_note") or (RESERVED_NOTE if cell.get("reserved") else None)
    return out


def account_for_session(session_id: str, home: Path = Path.home()) -> tuple[str | None, float | None]:
    for account, dirname in (("claude", ".claude"), ("claude_all", ".claude_all")):
        pattern = str(home / dirname / "projects" / "**" / f"{session_id}.jsonl")
        paths = glob.glob(pattern, recursive=True)
        if paths:
            return account, max(os.path.getmtime(path) for path in paths)
    return None, None


def local_process_sessions() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for process in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if process.info.get("name") != "claude":
                continue
            command = process.info.get("cmdline") or []
            session_id = None
            for index, argument in enumerate(command):
                if argument.startswith("--session-id=") or argument.startswith("--resume="):
                    session_id = argument.split("=", 1)[1]
                    break
                if argument in {"--session-id", "--resume"} and index + 1 < len(command):
                    session_id = command[index + 1]
                    break
            if not session_id:
                continue
            account, last_activity = account_for_session(session_id)
            if account and last_activity:
                found.append({
                    "account": account,
                    "session_id": session_id,
                    "last_activity_epoch": last_activity,
                })
        except (psutil.Error, OSError):
            continue
    return found


REMOTE_SESSIONS_SCRIPT = r'''import glob,json,os,re,subprocess,time
result=[]
pids=subprocess.run(["pgrep","-x","claude"],capture_output=True,text=True).stdout.split()
for pid in pids:
    command=subprocess.run(["ps","-p",pid,"-o","command="],capture_output=True,text=True).stdout
    match=re.search(r"(?:--session-id|--resume)(?:=|\s+)([0-9a-f-]{36})",command)
    if not match:
        continue
    sid=match.group(1)
    for account,dirname in (("claude",".claude"),("claude_all",".claude_all")):
        paths=glob.glob(os.path.expanduser("~/"+dirname+"/projects/**/"+sid+".jsonl"),recursive=True)
        if paths:
            result.append({"account":account,"session_id":sid,"last_activity_epoch":max(os.path.getmtime(p) for p in paths)})
            break
print(json.dumps(result,separators=(",",":")))'''


def remote_process_sessions() -> list[dict[str, Any]]:
    result = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", RUSTY_TARGET, "python3", "-"],
        input=REMOTE_SESSIONS_SCRIPT,
        capture_output=True,
        text=True,
        timeout=RUSTY_TIMEOUT + 2,
        check=True,
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, list):
        raise ValueError("remote session scan returned invalid JSON")
    return payload


def update_session_host(host: str, sessions: list[dict[str, Any]]) -> None:
    clean = []
    for item in sessions:
        if not isinstance(item, dict) or item.get("account") not in ALLOWED_ACCOUNTS:
            continue
        try:
            last_activity = float(item.get("last_activity_epoch"))
        except (TypeError, ValueError):
            continue
        clean.append({
            "account": item["account"],
            "session_id": str(item.get("session_id", ""))[:80],
            "last_activity_epoch": last_activity,
        })
    with state_lock:
        session_hosts[host] = {"reported_at_epoch": time.time(), "sessions": clean}


def poll_process_sessions() -> None:
    while True:
        try:
            update_session_host(socket.gethostname(), local_process_sessions())
        except Exception:
            pass
        try:
            update_session_host("rusty", remote_process_sessions())
        except Exception:
            pass
        time.sleep(CLAUDE_SESSIONS_POLL_INTERVAL)


def aggregate_process_sessions() -> dict[str, Any]:
    now = time.time()
    report_ttl = max(30.0, CLAUDE_SESSIONS_POLL_INTERVAL * 3)
    cutoff = now - CLAUDE_SESSION_ACTIVE_SECONDS
    with state_lock:
        reports = copy.deepcopy(session_hosts)

    result = {
        account: {"ids": set(), "hosts": {}}
        for account in ALLOWED_ACCOUNTS
    }
    for host, report in reports.items():
        if now - float(report.get("reported_at_epoch", 0)) > report_ttl:
            continue
        host_counts = {account: 0 for account in ALLOWED_ACCOUNTS}
        for item in report.get("sessions", []):
            account = item.get("account")
            if account not in ALLOWED_ACCOUNTS:
                continue
            if float(item.get("last_activity_epoch", 0)) < cutoff:
                continue
            session_id = str(item.get("session_id") or f"{host}:unknown")
            before = len(result[account]["ids"])
            result[account]["ids"].add(session_id)
            if len(result[account]["ids"]) > before:
                host_counts[account] += 1
        for account, count in host_counts.items():
            result[account]["hosts"][host] = count

    return {
        account: {
            "active": len(data["ids"]),
            "active_by_host": data["hosts"],
            "active_window_seconds": CLAUDE_SESSION_ACTIVE_SECONDS,
            "active_source": "live_process_and_transcript_activity",
        }
        for account, data in result.items()
    }


def cpu_temp_fields(value: float | None, reason: str | None) -> dict[str, Any]:
    """cpu_temp_c is null (never 0) when unreadable; cpu_temp_error says why."""
    if value is None or not (0 < value < 150):
        return {"cpu_temp_c": None, "cpu_temp_error": reason or "unreadable"}
    return {"cpu_temp_c": round(value, 1), "cpu_temp_error": None}


def _num(values: dict[str, list[str]], key: str) -> float | None:
    try:
        return float(values[key][0])
    except (KeyError, IndexError, ValueError):
        return None


def gpu_fields(ratio: float | None, temp: float | None, power: float | None,
               reason: str | None) -> dict[str, Any]:
    """GPU metrics (macmon hosts): null when unreadable (never 0), with the reason in gpu_error."""
    out: dict[str, Any] = {
        "gpu_percent": round(ratio * 100, 1) if ratio is not None and 0 <= ratio <= 1.5 else None,
        "gpu_temp_c": round(temp, 1) if temp is not None and 0 < temp < 150 else None,
        "gpu_power_w": round(power, 2) if power is not None and 0 <= power < 1000 else None,
    }
    missing = all(v is None for v in out.values())
    out["gpu_error"] = (reason or "unreadable") if missing else None
    return out


def local_cpu_temp() -> dict[str, Any]:
    """Hottest Package/Core reading from coretemp (Linux)."""
    try:
        sensors = psutil.sensors_temperatures()
    except (AttributeError, OSError) as exc:
        return cpu_temp_fields(None, f"sensors_unavailable: {exc}"[:120])
    readings = sensors.get("coretemp") or []
    values = [r.current for r in readings if r.current is not None]
    if not values:
        return cpu_temp_fields(None, "no_coretemp_sensor")
    return cpu_temp_fields(max(values), None)


def local_metrics() -> dict[str, Any]:
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    memory_used = memory.total - memory.available
    return {
        "host": socket.gethostname(),
        "available": True,
        "timestamp": now_iso(),
        "cpu_percent": round(psutil.cpu_percent(interval=None), 1),
        **local_cpu_temp(),
        "memory_percent": round(memory.percent, 1),
        "memory_used_gb": round(memory_used / 1024**3, 2),
        "memory_total_gb": round(memory.total / 1024**3, 2),
        "storage_percent": round(disk.percent, 1),
        "storage_used_gb": round(disk.used / 1024**3, 2),
        "storage_total_gb": round(disk.total / 1024**3, 2),
    }


REMOTE_COMMAND = r'''LC_ALL=C; export LC_ALL
top -l 1 -n 0 | awk '/CPU usage/ {print "CPU " $3 " " $5 " " $7}'
vm_stat | awk '
  /page size of/ {gsub("[^0-9]", "", $8); page=$8}
  /Anonymous pages:/ {gsub("[.]", "", $3); anonymous=$3}
  /Pages wired down:/ {gsub("[.]", "", $4); wired=$4}
  /Pages occupied by compressor:/ {gsub("[.]", "", $5); compressed=$5}
  END {printf "MEM_USED_BYTES %.0f\n", (anonymous+wired+compressed)*page}'
echo "MEM_TOTAL_BYTES $(sysctl -n hw.memsize)"
df -k /System/Volumes/Data | awk 'NR==2 {print "DISK_KB " $2 " " $4}'
MACMON=$(command -v macmon || ls /opt/homebrew/bin/macmon 2>/dev/null)
if [ -z "$MACMON" ]; then echo "CPU_TEMP_ERR macmon_not_installed"
else
  OUT=$("$MACMON" pipe -s 1 2>/dev/null | python3 -c 'import sys,json
d=json.loads(sys.stdin.readline())
t=d.get("temp") or {}
for k,v in (("CPU_TEMP",t.get("cpu_temp_avg")),("GPU_TEMP",t.get("gpu_temp_avg")),("GPU_POWER",d.get("gpu_power")),("GPU_RATIO",d.get("gpu_active_ratio"))):
    print(k, v if v is not None else "")' 2>/dev/null)
  if [ -n "$OUT" ]; then echo "$OUT"; else echo "CPU_TEMP_ERR macmon_failed"; fi
fi
echo "HOST $(hostname)"'''


def remote_metrics(previous: dict[str, Any] | None, target: str = "", host_id: str = "rusty") -> dict[str, Any]:
    target = target or RUSTY_TARGET
    started = time.monotonic()
    args = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-o", "ConnectionAttempts=1", "-o", "ServerAliveInterval=5",
        "-o", "ControlMaster=auto", "-o", "ControlPersist=60",
        "-o", "ControlPath=/tmp/ai-usage-ssh-%C", target, REMOTE_COMMAND,
    ]
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=RUSTY_TIMEOUT, check=True
        )
        values: dict[str, list[str]] = {}
        for line in result.stdout.splitlines():
            key, _, rest = line.partition(" ")
            values[key] = rest.split()

        idle = float(values["CPU"][2].rstrip("%"))
        memory_used = int(float(values["MEM_USED_BYTES"][0]))
        memory_total = int(values["MEM_TOTAL_BYTES"][0])
        disk_total = int(values["DISK_KB"][0]) * 1024
        # APFS containers share space: / is the read-only system volume (~13GB), data lives in /System/Volumes/Data;
        # used% = 1 - available/total (df Used covers only this volume, not other volumes in the container)
        disk_avail = int(values["DISK_KB"][1]) * 1024
        disk_used = disk_total - disk_avail
        disk_percent = disk_used / disk_total * 100
        temp = cpu_temp_fields(
            float(values["CPU_TEMP"][0]) if "CPU_TEMP" in values else None,
            " ".join(values.get("CPU_TEMP_ERR", [])) or "no_output",
        )
        gpu = gpu_fields(_num(values, "GPU_RATIO"), _num(values, "GPU_TEMP"), _num(values, "GPU_POWER"),
                         " ".join(values.get("CPU_TEMP_ERR", [])) or "no_output")
        return {
            "host": " ".join(values.get("HOST", [host_id])),
            "available": True,
            "timestamp": now_iso(),
            "latency_ms": round((time.monotonic() - started) * 1000),
            "cpu_percent": round(100.0 - idle, 1),
            **temp,
            **gpu,
            "memory_percent": round(memory_used / memory_total * 100, 1),
            "memory_used_gb": round(memory_used / 1024**3, 2),
            "memory_total_gb": round(memory_total / 1024**3, 2),
            "storage_percent": round(disk_percent, 1),
            "storage_used_gb": round(disk_used / 1024**3, 2),
            "storage_total_gb": round(disk_total / 1024**3, 2),
        }
    except (subprocess.SubprocessError, KeyError, ValueError, IndexError) as exc:
        stale = dict(previous or {})
        stale.update({
            "host": stale.get("host", host_id),
            "available": False,
            **cpu_temp_fields(None, "ssh_failed"),
            **gpu_fields(None, None, None, "ssh_failed"),
            "error": str(exc),
            "last_attempt": now_iso(),
        })
        return stale


def poll_metrics() -> None:
    psutil.cpu_percent(interval=None)
    while True:
        loop_started = time.monotonic()
        try:
            ubuntu = local_metrics()
        except Exception as exc:  # keep the remote collector alive independently
            ubuntu = {"host": socket.gethostname(), "available": False, "error": str(exc)}
        remote: dict[str, Any] = {}
        for host_id, target in REMOTE_HOSTS.items():
            with state_lock:
                previous = metrics.get(host_id)
            try:
                remote[host_id] = remote_metrics(previous, target, host_id)
            except Exception as exc:  # one failing remote must not take down the other hosts
                remote[host_id] = {"host": host_id, "available": False, "error": str(exc),
                                   **cpu_temp_fields(None, "collect_failed"),
                                   **gpu_fields(None, None, None, "collect_failed")}
        with state_lock:
            metrics["ubuntu"] = ubuntu
            metrics.update(remote)
        remaining = POLL_INTERVAL - (time.monotonic() - loop_started)
        if remaining > 0:
            time.sleep(remaining)


def accept_push(payload: dict[str, Any], now: float | None = None, report=None) -> tuple[int, dict[str, Any]]:
    """Status-line push from a machine -> validate, forward to the pool's `usage_report` -> (HTTP status, body).

    The exporter no longer stores usage or identifies accounts: the pusher reads the login e-mail from its own `.claude.json`,
    the pool identifies the account by it and books it; unknown -> `recorded: 0` (= 409 identity_mismatch, the pusher treats
    it as rejected and does not resend). Pool unreachable = 503 (pusher retries with backoff; no local snapshot).
    Too old ones (sent after the machine slept) are not forwarded, lest old numbers be booked as new. `report` is for test doubles.
    """
    now = time.time() if now is None else now
    host = pusher.host_label(str(payload.get("host") or "") or "unknown")
    config_dir = str(payload.get("config_dir") or "")[:80]
    version = str(payload.get("pusher_version") or "")[:40]
    diag: dict[str, Any] = {
        "host": host, "config_dir": config_dir or None, "at": now,
        "pusher_version": version or None, "pusher_outdated": version != pusher.PUSHER_VERSION,
        "relayed": payload.get("relayed") == "ssh",
    }

    def done(code: int, body: dict[str, Any], result: str) -> tuple[int, dict[str, Any]]:
        diag["result"] = result[:160]
        with state_lock:
            claude_push[f"{host}:{config_dir}"] = diag
        return code, body

    if payload.get("identity_error"):
        # The pusher could not prove whose numbers these are and sent none; record why.
        return done(200, {"ok": True, "stored": []},
                    "identity unprovable: " + str(payload["identity_error"])[:60])
    identity = payload.get("identity")
    email = str((identity or {}).get("email") or "").strip().lower() if isinstance(identity, dict) else ""
    if not email:
        return done(400, {"error": "identity required"}, "rejected: no identity")
    limits = pusher.clean_limits(payload.get("rate_limits"))
    if not limits:
        return done(400, {"error": "no supported rate limit windows"}, "rejected: no rate limit windows")
    # finite only: JSON NaN / 1e999 would otherwise be stored and break /status
    captured = pusher.finite_epoch(payload.get("captured_at_epoch"))
    if captured is None:
        return done(400, {"error": "invalid captured_at_epoch"}, "rejected: bad captured_at_epoch")
    if captured < now - 8 * 86400:
        return done(400, {"error": "captured_at_epoch too old"}, "rejected: too old")
    if captured < now - PUSH_FORWARD_MAX_AGE_S:
        # too old: not forwarded (includes a pusher clock slower than the exporter's: the age in the diagnostic tells skew from backlog)
        return done(200, {"ok": True, "stored": []}, f"stale ({int(now - captured)}s old): not forwarded to pool")
    try:
        pool = _pool()
        reply = (report or pool.usage_report)(host, limits, login_email=email, timeout=PUSH_FORWARD_TIMEOUT_S)
    except Exception as exc:   # deliberately broad: every failure leaves its reason in claude_push; no local snapshot
        if type(exc).__name__ == "PoolUnreachable":     # pool temporarily unreachable: pusher retries with backoff
            return done(503, {"error": "pool_unavailable"}, "pool unreachable: not forwarded")
        # auth / tool error / client load failure: not transient, but not this record's fault -> 502 (pusher retries it as failed), reason kept in diagnostics
        return done(502, {"error": "pool_error"}, f"pool {type(exc).__name__}: not forwarded")
    account = str((reply or {}).get("account") or "")
    if not account or not (reply or {}).get("recorded"):
        return done(409, {"error": "identity_mismatch"},
                    "rejected by pool: " + str((reply or {}).get("why") or "not recorded")[:100])
    invalidate(_usage_cache)   # just booked: the next /status reads afresh
    return done(200, {"ok": True, "stored": [account]}, "forwarded to pool: " + account)


# age_text / data_note produce the Chinese dashboard notes the family reads on HA (Chinese by design).
def age_text(seconds: float) -> str:
    if seconds < 120:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def data_note(snapshot: dict[str, Any], now: float) -> str:
    """The dashboard line "data from the pool · N min ago"; long-stale data is stated plainly, never as an error or a login nag."""
    captured = float(snapshot.get("captured_at_epoch") or 0)
    if not captured:
        return snapshot.get("pool_error_note") or NO_DATA_NOTE
    age = max(0.0, now - captured)
    note = f"来自号池 · {age_text(age)}"
    if age >= STALE_NOTE_SECONDS:
        note += ",之后没有新会话数据"
    return note


def _pool_claude_rows(usage: Any) -> dict[str, dict[str, Any]]:
    """The account list from `usage_read` -> `{name: row}` (Claude subscription accounts `claude:<name>` only)."""
    rows = usage.get("accounts") if isinstance(usage, dict) else None
    out: dict[str, dict[str, Any]] = {}
    for row in rows if isinstance(rows, list) else ():
        name = str(row.get("account") or "") if isinstance(row, dict) else ""
        if name.startswith("claude:") and row.get("family") == "claude":
            out[name.split(":", 1)[1]] = row
    return out


def _claude_view(name: str, row: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
    """One pool usage row -> the legacy transitional key `claude.<name>` (existing HA sensors unchanged; the exporter does not re-judge expiry or compare against 90)."""
    if row is None or not isinstance(row.get("windows"), dict):
        note = f"号池读不到:{error}" if error else None
        return {"account": name, "source": "unavailable", "captured_at_epoch": 0, "pool_error_note": note,
                "rate_limits": {w: {"used_percentage": None, "resets_at": None, "resets_at_iso": None}
                                for w in ("five_hour", "seven_day")}}
    windows = row["windows"]
    reserve = row.get("reserve") if isinstance(row.get("reserve"), dict) else None
    reserved = bool((reserve or {}).get("reserved")) or any(
        bool((windows.get(k) or {}).get("reserved")) for k in ("5h", "7d") if isinstance(windows.get(k), dict))
    caps = [e for c in windows.values() if isinstance(c, dict) and (e := pusher.finite_epoch(c.get("captured_at")))]
    view: dict[str, Any] = {
        "account": name, "source": "model_accounts",
        "captured_at_epoch": max(caps) if caps else 0,
        "rate_limits": {"five_hour": _map_pool_window(windows.get("5h")), "seven_day": _map_pool_window(windows.get("7d"))},
        "plan": row.get("plan"), "line": row.get("line"),
        "reserved": reserved,
        "reserve_note": ((reserve or {}).get("note")
                         or ((windows.get("7d") or {}).get("reserve_note") if isinstance(windows.get("7d"), dict) else None)
                         or (RESERVED_NOTE if reserved else None)),
    }
    if reserve is not None:
        view["reserve"] = copy.deepcopy(reserve)
    return view


# ---------------- quota display: the two HA places (model panel, studio card) read the same judgement ----------------
QUOTA_FAMILIES = ("claude", "codex", "agy")
WINDOW_LABELS = {"5h": "5 小时", "7d": "7 天", "5h@gemini": "Gemini 5 小时", "7d@gemini": "Gemini 7 天",
                 "5h@claude_gpt": "Claude/GPT 5 小时", "7d@claude_gpt": "Claude/GPT 7 天"}
#: Windows a plan simply does not have (per the pool's `plans.PLANS[*].no_windows`; a `no_windows` on the pool row wins)
PLAN_NO_WINDOWS = {"claude-ultra": ("5h",)}


def _no_five_hour(row: dict[str, Any], windows: dict[str, Any]) -> dict[str, Any] | None:
    """Does this account have no 5-hour window: cannot say so = None; can = the reading cell it rests on ({} if from plan registry / pool statement).
    Readings always win; never conclude from "nothing read this time"."""
    five, week = windows.get("5h"), windows.get("7d")
    if isinstance(five, dict) and pusher.finite_number(five.get("used_pct")) is not None:
        return None
    declared = row.get("no_windows")
    if isinstance(declared, list):
        return {} if "5h" in declared else None
    if "5h" in PLAN_NO_WINDOWS.get(str(row.get("plan") or ""), ()):
        return {}
    # codex readings have one source: the pool's full-package read of app-server (source X1; windows the server has all come back in the same package). The pool ledger keeps the latest entry per
    # account x window x source and does not prune (`windows` is not a single reply): once a 5h was read the key stays (temporarily missing / expired = key present, usage empty).
    # So 7d from the full read with the "5h" key absent = the server never gave a 5h window. A failed full read is recorded under window `all`; an X1 7d cell means a read succeeded;
    # do not also require a 7d percentage (the pool clears usage on a 7d reset, and the card would fall back to "no reading yet")
    if row.get("family") == "codex" and "5h" not in windows and isinstance(week, dict) and week.get("source") == "X1":
        return week
    return None


def _quota_window(key: str, cell: Any, *, absent: dict[str, Any] | None, held: bool, now: float) -> dict[str, Any]:
    out: dict[str, Any] = {"key": key, "label": WINDOW_LABELS[key], "used": None, "text": "",
                           "reset_at": None, "read_at": None}
    if absent is not None:
        out["text"] = f"这个号没有 {WINDOW_LABELS[key]}窗"
        if absent.get("stale"):             # based on an old reading (the plan may have changed since): mark it and give the read time
            out["text"] += "(旧读数)"
            out["read_at"] = pusher.finite_epoch(absent.get("captured_at")) or None
        return out
    cell = cell if isinstance(cell, dict) else {}
    used = pusher.finite_number(cell.get("used_pct"))
    out["reset_at"] = pusher.finite_epoch(cell.get("resets_at")) or None
    out["read_at"] = pusher.finite_epoch(cell.get("captured_at")) or None
    if used is not None:
        out["used"] = max(0, round(used))
        out["text"] = f"已用 {out['used']}%" + ("(旧读数)" if cell.get("stale") else "")
    elif out["reset_at"] and out["reset_at"] <= now:
        out["text"] = "重置后还没有新读数"
    else:
        reason = str(cell.get("null_reason") or "")[:60]
        out["text"] = "还没有读数" + (f":{reason}" if reason else "")
    if held or cell.get("reserved"):      # written with or without a percentage
        out["text"] += "(到保留线,留给 owner)"
    return out


def _account_held(row: dict[str, Any], windows: dict[str, Any]) -> set[str]:
    """When the account says it hit the reserve line (`reserve.reserved`) but no cell carries `reserved`, which windows to mark (pool names none = all); never drop it."""
    reserve = row.get("reserve")
    if not isinstance(reserve, dict) or not reserve.get("reserved"):
        return set()
    if any(isinstance(c, dict) and c.get("reserved") for k, c in windows.items() if k in WINDOW_LABELS):
        return set()              # only displayed cells count; marks on other windows (7d_oi etc.) still go through the account-level notice
    named = reserve.get("windows")
    shown = {k for k in named if isinstance(k, str) and k in WINDOW_LABELS} if isinstance(named, list) else set()
    if shown:
        return shown
    # none named: existing cells + placeholders that will be added (agy only gets them when it has no reading cell at all)
    return set(windows) | ({"5h", "7d"} if row.get("family") != "agy" or _no_cells(windows) else set())


def _no_cells(windows: dict[str, Any]) -> bool:
    return not any(k in windows for k in WINDOW_LABELS)


def quota_view(usage: Any, *, error: str | None, now: float) -> dict[str, Any]:
    """`usage_read` -> `{error, accounts:{account id:{family, name, windows:[...]}}}`. "Read N minutes ago" is computed by the display from `read_at`
    (as text here, the HA recorder would store a new attribute every minute)."""
    rows = usage.get("accounts") if isinstance(usage, dict) else None
    accounts: dict[str, Any] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("family") not in QUOTA_FAMILIES:
            continue
        aid, family = str(row.get("account") or ""), row["family"]
        windows = row.get("windows") if isinstance(row.get("windows"), dict) else {}
        absent = None if family == "agy" else _no_five_hour(row, windows)
        held = _account_held(row, windows)
        failed = windows.get("all")          # a failed full read is recorded under `all`: only its reason is borrowed for cells without a reading
        missing = {"null_reason": failed.get("null_reason")} if isinstance(failed, dict) else None
        fill = family != "agy" or (missing is not None and _no_cells(windows))      # add 5h / 7d placeholders
        accounts[aid] = {"family": family, "name": aid.partition(":")[2], "windows": [
            _quota_window(key, windows.get(key, missing), absent=absent if key == "5h" else None,
                          held=key in held, now=now)
            for key in WINDOW_LABELS if key in windows or key in held or (fill and key in ("5h", "7d"))]}
    return {"error": error, "accounts": accounts}


def public_snapshot() -> dict[str, Any]:
    with state_lock:
        hosts = copy.deepcopy(metrics)
        client_status = copy.deepcopy(clients)
    process_sessions = aggregate_process_sessions()
    session_status = {account: {"account": account, **process_sessions[account]} for account in ALLOWED_ACCOUNTS}
    pool_usage = load_pool_usage()
    rows = _pool_claude_rows(pool_usage)
    pool_error = pool_usage.get("error") if isinstance(pool_usage, dict) else None
    now = time.time()
    usage: dict[str, Any] = {}
    for name in sorted(ALLOWED_ACCOUNTS):
        account = usage[name] = _claude_view(name, rows.get(name), pool_error)
        account["data_note"] = (account.get("reserve_note") or RESERVED_NOTE) if account.get("reserved") else data_note(account, now)
        account["age_seconds"] = round(max(0.0, now - float(account.get("captured_at_epoch") or 0)), 1)
    # pool just failed: do not ask a second time (HA polls every 5 s; one outage must not stack two timeouts); same error if the board cannot be read
    board = ({"error": pool_error, "accounts": {}, "collectors": {}} if pool_error
             else load_model_accounts_board())
    board_accounts = board.get("accounts") if isinstance(board, dict) and isinstance(board.get("accounts"), dict) else {}
    # pass through API key credit_est.lots[*] (only the pool's computed fields, shown as-is; never compute used or the next period in the exporter / templates)
    credit_lots = {
        acct_id: copy.deepcopy(row["credit_est"]["lots"])
        for acct_id, row in board_accounts.items()
        if isinstance(row, dict) and isinstance(row.get("credit_est"), dict)
        and isinstance(row["credit_est"].get("lots"), list)
    }
    with state_lock:
        pushes = copy.deepcopy(claude_push)
    for item in pushes.values():
        item["at_iso"] = epoch_iso(item.get("at"))
        item["age_seconds"] = round(max(0.0, now - float(item.get("at") or 0)), 1)
    return {
        "timestamp": now_iso(), "hosts": hosts, "claude": usage,
        "model_accounts": board,
        "credit_lots": credit_lots,
        "pool_accounts": pool_accounts_view(),
        "usage_pool": {"ok": not pool_error, "error": pool_error, "generated_at": pool_usage.get("generated_at")},
        "quota": quota_view(pool_usage, error=pool_error, now=now),
        "claude_sessions": session_status,
        "claude_push": pushes,
        "clients": client_status,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "AIUsageExporter/1.0"

    def authorized(self, token: str) -> bool:
        return bool(token) and self.headers.get("Authorization") == f"Bearer {token}"

    def respond(self, status: int, body: Any) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self.respond(200, {"ok": True})
            return
        if path != "/status":
            self.respond(404, {"error": "not_found"})
            return
        if not self.authorized(READ_TOKEN):
            self.respond(401, {"error": "unauthorized"})
            return
        client_ip = self.client_address[0]
        with state_lock:
            previous = clients.get(client_ip, {})
            clients[client_ip] = {
                "last_seen": now_iso(),
                "requests_since_start": int(previous.get("requests_since_start", 0)) + 1,
            }
        self.respond(200, public_snapshot())

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path not in {"/claude", "/sessions"}:
            self.respond(404, {"error": "not_found"})
            return
        if not self.authorized(PUSH_TOKEN):
            self.respond(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 2 or length > 65536:
                raise ValueError("invalid content length")
            payload = json.loads(self.rfile.read(length))
            if path == "/sessions":
                host = str(payload.get("host", "")).strip()[:80]
                sessions = payload.get("sessions")
                if not host or not isinstance(sessions, list):
                    raise ValueError("invalid host or sessions")
                update_session_host(host, sessions)
                self.respond(200, {"ok": True})
                return
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            self.respond(*accept_push(payload))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.respond(400, {"error": str(exc)})

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def main() -> None:
    if not READ_TOKEN or not PUSH_TOKEN:
        raise SystemExit("AI_USAGE_TOKEN and CLAUDE_PUSH_TOKEN must be set (secret cache ~/.config/gideon/ai-usage.env: bin/gideon secret refresh)")
    threading.Thread(target=poll_metrics, name="metrics-poller", daemon=True).start()
    threading.Thread(target=poll_process_sessions, name="process-sessions-poller", daemon=True).start()
    threading.Thread(target=poll_pool_accounts, name="pool-accounts-poller", daemon=True).start()
    server = ThreadingHTTPServer((LISTEN_HOST, PORT), Handler)
    print(f"AI usage exporter listening on {LISTEN_HOST}:{PORT}; polling every {POLL_INTERVAL}s", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
