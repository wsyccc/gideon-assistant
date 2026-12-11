#!/usr/bin/env python3
"""Small Home Assistant exporter for system metrics and Claude subscription usage."""

from __future__ import annotations

import copy
import glob
import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import tempfile
import tomllib
import threading
import time
import urllib.error
import urllib.request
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
# The usage API returns 429 for subscription accounts most of the time, so it is only a supplement: low frequency (>= 10 min) and only with a valid existing access token
CLAUDE_POLL_INTERVAL = max(600.0, float(os.getenv("CLAUDE_USAGE_POLL_SECONDS", "900")))
CLAUDE_MAX_BACKOFF = max(CLAUDE_POLL_INTERVAL * 4, float(os.getenv("CLAUDE_USAGE_MAX_BACKOFF_SECONDS", "3600")))
CLAUDE_SESSIONS_POLL_INTERVAL = max(
    5.0, float(os.getenv("CLAUDE_SESSIONS_POLL_SECONDS", "10"))
)
CLAUDE_SESSION_ACTIVE_SECONDS = max(
    30.0, float(os.getenv("CLAUDE_SESSION_ACTIVE_SECONDS", "300"))
)
STATE_FILE = Path(os.getenv("CLAUDE_STATE_FILE", str(ROOT / "data" / "claude_usage.json")))
ALLOWED_ACCOUNTS = {"claude", "claude_all"}
CLAUDE_CONFIGS = {
    "claude": Path.home() / ".claude",
    "claude_all": Path.home() / ".claude_all",
}
IDENTITY_FILE = Path(
    os.getenv("CLAUDE_IDENTITY_FILE", str(ROOT / "data" / "claude_identity.json"))
)
# A profile answer is cached per access token (token_fp): a token belongs to one login
# for life, so the profile endpoint (same tight rate limit as usage) is asked once per token.
#: identity fields a snapshot is labelled with (⛔ token_fp: /status shows snapshot identities)
LABEL_KEYS = ("email", "account_uuid", "org_uuid", "org_name", "org_type")
# The exporter no longer refreshes tokens (refresh tokens rotate on each use, racing the CLI; the refresh endpoint also 429s for subscriptions)
# and no longer nags for re-login. Primary dashboard source = per-machine status-line pushes (claude_statusline.py); staleness is only stated on the dashboard.
HOST_LABEL = socket.gethostname().split(".")[0]
#: After this long without new data the dashboard note adds "no new session data since" (informational, not an error)
STALE_NOTE_SECONDS = 6 * 3600
#: If a window lags the latest update by this much, the note says separately where and how old it is (the latest update did not carry it)
WINDOW_LAG_NOTE_SECONDS = 600
#: Dashboard note strings below are shown to the family on the HA dashboard (Chinese by design).
NO_DATA_NOTE = "暂无数据:在装了状态栏推送的机器上开一次 Claude 会话就会更新"
RESERVED_NOTE = "到保留线(留给 owner)"
#: Quota-board cache TTL (HA scan_interval=5 s, see the model-accounts docs/integration/gideon.md §2)
BOARD_CACHE_TTL_S = 5.0
CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
CLAUDE_SESSIONS_URL = "https://api.anthropic.com/v1/code/sessions?limit=100"
CLAUDE_USER_AGENT = "claude-code/2.1.220"

state_lock = threading.RLock()
_board_cache: dict[str, Any] = {"at": 0.0, "data": None}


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
claude_usage: dict[str, Any] = {}
claude_poll: dict[str, Any] = {}
claude_sessions: dict[str, Any] = {}
claude_identity: dict[str, Any] = {}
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


def iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def trusted_snapshot(account: str, snapshot: Any) -> bool:
    """Reject a persisted snapshot that cannot be proven to be this account.

    Snapshots written before identity checking existed carry no identity, and a
    remote one may well be another login under the same directory name.
    """
    if not isinstance(snapshot, dict):
        return False
    identity = snapshot.get("identity")
    # Who the slot is NOW, read the same way accept_push does: the cached
    # claude_identity can still name the previous login after a re-login, which used to drop
    # the new account's pushes on restart until the next push arrived.
    known = (slot_identity(account) if account in CLAUDE_CONFIGS else None) or claude_identity.get(account)
    if isinstance(identity, dict) and isinstance(known, dict):
        if identity.get("account_uuid") and known.get("account_uuid"):
            return identity_matches(known, identity)
        return identity.get("org_uuid") == known.get("org_uuid")
    return snapshot.get("source") != "anthropic_oauth_usage_via_rusty"


def sane_snapshot(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Drop non-finite numbers a pre-fix exporter may have persisted.

    `json.loads` turns 1e999 / Infinity into inf and NaN into nan; one such value kept the
    /status endpoint failing, and reloading it after a restart kept it failing. No finite
    capture time → the snapshot says nothing; a bad percentage / reset time → null.
    """
    captured = pusher.finite_epoch(snapshot.get("captured_at_epoch"))
    if captured is None:
        return None
    clean = dict(snapshot, captured_at_epoch=captured)
    if "received_at_epoch" in clean:
        clean["received_at_epoch"] = pusher.finite_epoch(clean.get("received_at_epoch"))
    limits = {}
    raw = snapshot.get("rate_limits")
    for window, item in (raw.items() if isinstance(raw, dict) else ()):
        if isinstance(item, dict):
            limits[window] = dict(item, used_percentage=pusher.finite_number(item.get("used_percentage")),
                                  resets_at=pusher.finite_epoch(item.get("resets_at")))
            if "captured_at_epoch" in item:   # per-window capture time (store_snapshot)
                limits[window]["captured_at_epoch"] = pusher.finite_epoch(item.get("captured_at_epoch")) or 0.0
    clean["rate_limits"] = limits
    return clean


def load_usage() -> None:
    global claude_usage
    try:
        loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            kept = {
                account: sane_snapshot(snapshot)
                for account, snapshot in loaded.items()
                if trusted_snapshot(account, snapshot)
            }
            claude_usage = {account: snapshot for account, snapshot in kept.items() if snapshot}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        claude_usage = {}


def save_usage() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".claude_usage_", dir=STATE_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(claude_usage, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, STATE_FILE)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def load_identity() -> None:
    global claude_identity
    try:
        loaded = json.loads(IDENTITY_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            claude_identity = loaded
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        claude_identity = {}


def save_identity() -> None:
    IDENTITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(IDENTITY_FILE, claude_identity, mode=0o600)


def atomic_json_write(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def oauth_credentials(config_dir: Path) -> tuple[dict[str, Any], dict[str, Any], Path]:
    path = config_dir / ".credentials.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("credentials file is not a JSON object")
    oauth = document.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        raise ValueError("claudeAiOauth credentials not found")
    return document, oauth, path


def http_json(request: urllib.request.Request, timeout: float = 10) -> dict[str, Any]:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("unexpected JSON response")
    return result


class TokenUnavailable(ValueError):
    """No usable access token in the login credentials.

    Not a failure to back off on or alert about: the exporter never refreshes
    tokens; it waits for statusline pushes or for the CLI to refresh its own login.
    """


def get_access_token(config_dir: Path) -> str:
    """Return the current access token, strictly read-only.

    The exporter used to refresh tokens itself. Anthropic rotates the refresh token on
    every use, so that raced the CLI's own refreshes, and the token endpoint keeps
    returning 429 to subscription accounts — the panel ended up asking the owner to log
    in again every few days. Now a valid token is used as-is and anything else means
    "don't query": never refresh, never write .credentials.json.
    """
    try:
        _, oauth, _ = oauth_credentials(config_dir)
    except (OSError, ValueError) as exc:
        raise TokenUnavailable(f"login credentials unreadable ({type(exc).__name__}); not querying") from exc
    token = oauth.get("accessToken")
    expires_at = float(oauth.get("expiresAt") or 0) / 1000
    if not token:
        raise TokenUnavailable("no access token in login credentials; not refreshing")
    if expires_at and expires_at <= time.time() + 60:
        raise TokenUnavailable("access token expired; not refreshing (statusline pushes are the main source)")
    return token


def parse_reset_epoch(value: Any) -> float | None:
    """Usage-API reset time → finite epoch seconds, else None (same check as statusline pushes)."""
    return pusher._epoch(value)


def profile_identity(raw: dict[str, Any]) -> dict[str, Any]:
    """Reduce an OAuth profile response to the fields that identify the account."""
    account_info = raw.get("account") or {}
    organization = raw.get("organization") or {}
    org_uuid = organization.get("uuid")
    if not org_uuid:
        raise ValueError("profile response has no organization uuid")
    return {
        "email": account_info.get("email"),
        "account_uuid": account_info.get("uuid"),
        "org_uuid": org_uuid,
        "org_name": organization.get("name"),
        "org_type": organization.get("organization_type"),
    }


def identity_env(config_dir: Path) -> dict[str, str]:
    """The env a Claude session in `config_dir` runs with, for the pusher's identity readers: the
    default ~/.claude runs without CLAUDE_CONFIG_DIR (its login is in ~/.claude.json)."""
    return {} if config_dir == Path.home() / ".claude" else {"CLAUDE_CONFIG_DIR": str(config_dir)}


def offline_identity(config_dir: Path) -> dict[str, Any] | None:
    """Read the logged-in account straight from Claude Code's own config.

    `.claude.json` records `oauthAccount` at login time, so this works while the
    OAuth token is expired or rate limited. Same files and rule as the pusher and
    slot_identity: the default ~/.claude also reads ~/.claude.json, and
    two files naming different logins → None (unprovable), never one of them.
    """
    found = []
    for path in pusher.identity_files(identity_env(config_dir)):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        account_info = document.get("oauthAccount") if isinstance(document, dict) else None
        if not isinstance(account_info, dict) or not pusher.uuid_text(account_info.get("organizationUuid")):
            continue
        found.append({
            "email": account_info.get("emailAddress"),
            "account_uuid": pusher.uuid_text(account_info.get("accountUuid")),
            "org_uuid": account_info.get("organizationUuid"),
            "org_name": account_info.get("organizationName"),
            "org_type": account_info.get("organizationType"),
            "source": "local_config",
        })
    if not found or len({(item["org_uuid"], item["account_uuid"]) for item in found}) > 1:
        return None
    return found[0]


def fetch_account_identity(config_dir: Path, token: str | None = None) -> dict[str, Any]:
    token = token or get_access_token(config_dir)
    request = urllib.request.Request(
        CLAUDE_PROFILE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": CLAUDE_USER_AGENT,
            "Accept": "application/json",
        },
    )
    return profile_identity(http_json(request))


def token_fingerprint(token: Any) -> str | None:
    """One-way short digest of an access token, binding a cached profile answer to the token it was
    asked with. ⛔ The token itself is never stored; the digest stays in the 600 identity cache."""
    return hashlib.sha256(token.encode()).hexdigest()[:16] if isinstance(token, str) and token else None


def current_token(config_dir: Path) -> str | None:
    """The access token now in the dir's login credentials, expired or not (only to fingerprint it)."""
    try:
        return oauth_credentials(config_dir)[1].get("accessToken") or None
    except (OSError, ValueError):
        return None


def token_identity(account: str, config_dir: Path, token: str) -> dict[str, Any]:
    """Whose login `token` is: the profile endpoint's answer for this very token.

    Not `.claude.json` and not a cache keyed by the account: the login file and the credentials can
    name different logins, and a re-login can land between reading one and the other — the usage
    numbers of one login would be labelled as another and pass the slot check. Cached per token
    (token_fp); raises when the endpoint cannot be asked (rate limited …) = nothing proves whose.
    """
    fp = token_fingerprint(token)
    with state_lock:
        cached = claude_identity.get(account)
    if isinstance(cached, dict) and fp and cached.get("token_fp") == fp:
        return cached
    identity = fetch_account_identity(config_dir, token)
    identity["checked_at_epoch"] = time.time()
    if not identity.get("account_uuid"):
        return identity   # proves nothing (matches no slot); ⛔ cache it: ask again next time
    identity["token_fp"] = fp
    with state_lock:
        claude_identity[account] = identity
        save_identity()
    return identity


def sync_identity_cache() -> None:
    """Startup: a cached identity that is no longer the login in the config dir gives way to the
    offline one. Same login = org AND account uuid: re-logging into another member of
    the same team org keeps the org_uuid. The richer API record is kept while it is the same login."""
    with state_lock:
        for account, config_dir in CLAUDE_CONFIGS.items():
            local = offline_identity(config_dir)
            # org-only file: proves no login, keeps the token-bound profile record slot_identity can use
            if local and local.get("account_uuid") and not identity_matches(local, claude_identity.get(account)):
                local["checked_at_epoch"] = 0.0  # let the poller enrich it via the API
                claude_identity[account] = local
        save_identity()


def fetch_model_accounts_board(*, cli=None) -> dict[str, Any]:
    """Read-only load of the account-pool quota board from the NAS (`model_accounts.quotaboard.load`), returned as-is `{generated_at, collectors, accounts}`.
    The exporter does not re-judge "stale / which entry" or compare against the 90% reserve line itself."""
    import sys
    repo_src = str(Path(__file__).resolve().parents[2] / "src")
    if repo_src not in sys.path:
        sys.path.insert(0, repo_src)
    from gideon.agents import poolhost as PH
    PH.ensure_installed()
    from model_accounts import quotaboard as QB
    return QB.load(cli or PH.PgCli(read_only=True))


def load_model_accounts_board(*, now: float | None = None, force: bool = False) -> dict[str, Any]:
    """Quota-board read with a 5 s cache (HA scan_interval=5s); a read failure returns `{"error": ...}` instead of breaking `/status`."""
    t = time.monotonic() if now is None else now
    with state_lock:
        cached = _board_cache.get("data")
        if not force and cached is not None and (t - float(_board_cache.get("at") or 0.0)) < BOARD_CACHE_TTL_S:
            return copy.deepcopy(cached)
    try:
        board = fetch_model_accounts_board()
        if not isinstance(board, dict):
            raise ValueError("board not dict")
    except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
        board = {"error": f"{type(exc).__name__}: {str(exc)[:200]}", "accounts": {}, "collectors": {}}
    with state_lock:
        _board_cache["at"] = t
        _board_cache["data"] = copy.deepcopy(board)
    return board


def _map_board_window(cell: dict[str, Any] | None) -> dict[str, Any]:
    """One quota-board cell -> the legacy transitional `rate_limits.{five_hour,seven_day}` shape (reserved / null_reason passed through)."""
    if not isinstance(cell, dict):
        # null_reason surfaces on the HA dashboard (Chinese by design, matches the quota board's own reasons).
        return {"used_percentage": None, "resets_at": None, "resets_at_iso": None, "null_reason": "无数据"}
    resets = cell.get("resets_at")
    out: dict[str, Any] = {
        "used_percentage": cell.get("used_pct"),
        "resets_at": resets,
        "resets_at_iso": epoch_iso(resets),
        "source": cell.get("source"),
        "captured_at_epoch": cell.get("captured_at"),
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


def fetch_claude_sessions(account: str, config_dir: Path) -> dict[str, Any]:
    """Fetch account-visible cloud and Remote Control Claude Code sessions.

    This is the endpoint used by Claude Code's Remote Control UI. Ordinary local
    sessions are only visible after Remote Control is enabled for that session.
    """
    token = get_access_token(config_dir)
    request = urllib.request.Request(
        CLAUDE_SESSIONS_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "User-Agent": CLAUDE_USER_AGENT,
            "Accept": "application/json",
        },
    )
    raw = http_json(request)
    items = raw.get("data")
    if not isinstance(items, list):
        raise ValueError("code sessions response has no data list")

    visible = [item for item in items if isinstance(item, dict)]
    online = [
        item for item in visible
        if item.get("status") == "active"
        and item.get("connection_status") == "connected"
    ]
    cutoff = time.time() - CLAUDE_SESSION_ACTIVE_SECONDS
    active = [
        item for item in visible
        if item.get("status") == "active"
        and (iso_epoch(item.get("last_event_at")) or 0) >= cutoff
    ]
    working = [item for item in active if item.get("status_bucket") == "working"]

    environment_counts: dict[str, int] = {}
    for item in online:
        kind = str(item.get("environment_kind") or "unknown")
        environment_counts[kind] = environment_counts.get(kind, 0) + 1

    return {
        "account": account,
        "source": "anthropic_code_sessions_internal_api",
        "scope": "cloud_and_remote_control",
        "captured_at": now_iso(),
        "registered": len(visible),
        "online": len(online),
        "active": len(active),
        "active_window_seconds": CLAUDE_SESSION_ACTIVE_SECONDS,
        "working": len(working),
        "online_by_environment": environment_counts,
        "ok": True,
    }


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


def normalize_claude_usage(account: str, raw: dict[str, Any], source: str,
                           captured_at: float | None = None) -> dict[str, Any]:
    """`captured_at` = when the request was SENT: the numbers can be no newer
    than that, so a statusline push that arrives while the request is in flight is newer
    and must win the newest-wins comparison."""
    limits: dict[str, Any] = {}
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        item = raw.get(key)
        if isinstance(item, dict):
            limits[key] = {
                "used_percentage": pusher.finite_number(item.get("utilization")),
                "resets_at": parse_reset_epoch(item.get("resets_at")),
            }
    if not any(key in limits for key in ("five_hour", "seven_day")):
        raise ValueError("usage response has no 5-hour or 7-day window")
    return {
        "account": account,
        "source": source,
        "captured_at_epoch": time.time() if captured_at is None else captured_at,
        "rate_limits": limits,
    }


# Read-only on purpose: the same account can be logged in on both hosts, and the
# refresh token rotates on every use, so refreshing here would invalidate the other
# host's credentials. If the remote token is expired we simply give up. Nobody here
# refreshes any more: each CLI refreshes its own login when it is used.
REMOTE_USAGE_SCRIPT = r'''import json, sys, time, urllib.error, urllib.request
from pathlib import Path
account = sys.argv[1]
path = Path.home() / ("." + account) / ".credentials.json"
credentials = json.loads(path.read_text())
oauth = credentials.get("claudeAiOauth", {})
token = oauth.get("accessToken")
expires_at = float(oauth.get("expiresAt") or 0) / 1000
if not token:
    raise SystemExit("access token unavailable")
if expires_at and expires_at <= time.time():
    raise SystemExit("remote access token expired; not refreshing to protect token rotation")
def call(url):
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1.220",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)
print(json.dumps({
    "usage": call("https://api.anthropic.com/api/oauth/usage"),
    "profile": call("https://api.anthropic.com/api/oauth/profile"),
}, separators=(",", ":")))
'''


class IdentityMismatch(ValueError):
    """These numbers belong to a different login than the panel slot (remote host's config dir,
    or a usage-API answer that is not the slot's current login)."""


def store_polled(account: str, snapshot: dict[str, Any]) -> None:
    """Store one usage snapshot. Newest wins per window."""
    with state_lock:
        if store_snapshot(account, snapshot):
            save_usage()


def poll_claude_sessions() -> None:
    backoff = {account: CLAUDE_SESSIONS_POLL_INTERVAL for account in CLAUDE_CONFIGS}
    next_attempt = {account: 0.0 for account in CLAUDE_CONFIGS}
    while True:
        now = time.monotonic()
        for account, config_dir in CLAUDE_CONFIGS.items():
            if now < next_attempt[account]:
                continue
            try:
                snapshot = fetch_claude_sessions(account, config_dir)
                with state_lock:
                    claude_sessions[account] = snapshot
                backoff[account] = CLAUDE_SESSIONS_POLL_INTERVAL
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                backoff[account] = (
                    min(CLAUDE_MAX_BACKOFF, backoff[account] * 2)
                    if retryable else CLAUDE_SESSIONS_POLL_INTERVAL
                )
                with state_lock:
                    previous = claude_sessions.get(account, {})
                    claude_sessions[account] = {
                        **previous,
                        "account": account,
                        "ok": False,
                        "last_attempt": now_iso(),
                        "http_status": exc.code,
                        "error": "rate_limited" if exc.code == 429 else "oauth_http_error",
                        "next_poll_seconds": backoff[account],
                    }
            except Exception as exc:
                backoff[account] = min(CLAUDE_MAX_BACKOFF, backoff[account] * 2)
                with state_lock:
                    previous = claude_sessions.get(account, {})
                    claude_sessions[account] = {
                        **previous,
                        "account": account,
                        "ok": False,
                        "last_attempt": now_iso(),
                        "error": str(exc)[:200],
                        "next_poll_seconds": backoff[account],
                    }
            next_attempt[account] = time.monotonic() + backoff[account]
        time.sleep(1)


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


def identity_matches(expected: Any, got: Any) -> bool:
    """Same login? org_uuid AND account_uuid must both be present and equal: two members
    of one team org share the org_uuid but not the quota, so org alone proves nothing."""
    if not isinstance(expected, dict) or not isinstance(got, dict):
        return False
    return all(expected.get(key) and expected.get(key) == got.get(key) for key in ("org_uuid", "account_uuid"))


def slot_identity(account: str) -> dict[str, Any] | None:
    """Who the panel's `account` is: this server's own login in that config dir, read
    offline exactly like the pusher does (default ~/.claude also checks ~/.claude.json).
    Two disagreeing files → nobody (refuse everything). No offline login, or one without an
    account_uuid → the profile answer recorded for the token now in the dir (token_fp; same org and
    email as the file, if it names them); a record for another / no token proves nothing."""
    config_dir = CLAUDE_CONFIGS[account]
    local, problem = pusher.local_identity(identity_env(config_dir))
    if problem == "ambiguous_identity":
        return None
    if local and local.get("account_uuid"):
        return local
    fp = token_fingerprint(current_token(config_dir))
    with state_lock:
        cached = claude_identity.get(account)
    if isinstance(cached, dict) and fp and cached.get("token_fp") == fp and (not local or (
            cached.get("org_uuid") == local.get("org_uuid")
            and (not local.get("email") or cached.get("email") == local.get("email")))):
        return cached
    return local


def store_snapshot(account: str, incoming: dict[str, Any]) -> bool:
    """Merge one statusline push or usage-API snapshot into `claude_usage[account]`; caller holds
    state_lock. → stored anything?

    Newest wins PER WINDOW: every window keeps its own captured_at_epoch /
    source_host / source_kind. A push or API answer that lacks a window keeps that window's last
    value under its own (older) capture time, so it is never shown as freshly updated, and a later-
    arriving update for that window alone is not refused because the snapshot as a whole looks
    newer. Mixing only happens for the same login (org + account uuid).

    Only the login now in the slot is stored: `incoming` must match slot_identity —
    org_uuid AND account_uuid, the same anchor accept_push routes by — or IdentityMismatch, nothing
    stored. Every writer (push, local usage API, Rusty fallback) passes this one check. What is there
    from any other (previous) login is then not this slot's any more and is replaced outright, even
    if captured later.
    """
    slot = slot_identity(account) if account in CLAUDE_CONFIGS else None
    if not identity_matches(slot, incoming.get("identity")):
        got = incoming.get("identity") if isinstance(incoming.get("identity"), dict) else {}
        whom = f"{slot.get('email')} ({slot.get('org_type')})" if isinstance(slot, dict) else "unprovable"
        raise IdentityMismatch(f"{account} slot is {whom}; got {got.get('email') or 'no identity'} "
                               f"({got.get('org_type')}) from {incoming.get('source_host') or '?'}")
    old = claude_usage.get(account) or {}
    captured = float(incoming["captured_at_epoch"])
    origin = {"source_host": incoming.get("source_host"), "source_kind": incoming.get("source_kind")}
    fresh = {window: {"used_percentage": item.get("used_percentage"), "resets_at": item.get("resets_at"),
                      "captured_at_epoch": captured, **origin}
             for window, item in (incoming.get("rate_limits") or {}).items() if isinstance(item, dict)}
    if not identity_matches(old.get("identity"), incoming.get("identity")):
        claude_usage[account] = dict(incoming, rate_limits=fresh)
        return True
    old_at = float(old.get("captured_at_epoch") or 0)
    old_host, old_kind = snapshot_origin(old)
    merged: dict[str, Any] = {}
    for window, item in (old.get("rate_limits") or {}).items():
        if isinstance(item, dict):
            merged[window] = {"captured_at_epoch": old_at, "source_host": old_host, "source_kind": old_kind, **item}
    newer = False
    for window, item in fresh.items():
        if window in merged and captured < float(merged[window].get("captured_at_epoch") or 0):
            continue
        merged[window] = item
        newer = True
    if not newer:
        return False
    newest = max(merged.values(), key=lambda item: float(item.get("captured_at_epoch") or 0))
    base = incoming if float(newest.get("captured_at_epoch") or 0) <= captured else old
    claude_usage[account] = dict(base, rate_limits=merged, identity=incoming.get("identity") or old.get("identity"),
                                 captured_at_epoch=float(newest.get("captured_at_epoch") or 0),
                                 source_host=newest.get("source_host"), source_kind=newest.get("source_kind"))
    return True


def accept_push(payload: dict[str, Any], now: float | None = None) -> tuple[int, dict[str, Any]]:
    """Store one statusline push → (HTTP status, body).

    Routed by the login identity the pusher read from its own `.claude.json`, ⛔ never by
    the config-dir name: the same directory name holds different accounts on different
    machines, and server's ~/.claude_all once pushed as "claude". No identity, or one
    that is neither panel account → rejected; the numbers never land on the wrong account.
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
    if not isinstance(identity, dict) or not identity.get("org_uuid"):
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
    captured = min(captured, now)  # a fast clock on the pushing host must not pin newer data out
    slots = [account for account in sorted(CLAUDE_CONFIGS) if identity_matches(slot_identity(account), identity)]
    if not slots:
        return done(409, {"error": "identity_mismatch"},
                    f"rejected: {identity.get('email')} is not a panel account")
    clean_identity = {key: identity.get(key) for key in ("email", "account_uuid", "org_uuid", "org_type")}
    stored: list[str] = []
    relogged: list[str] = []
    with state_lock:
        for account in slots:
            incoming = {
                "account": account, "source": "statusline", "source_kind": "statusline",
                "source_host": host, "config_dir": config_dir or None,
                "captured_at_epoch": captured, "received_at_epoch": now,
                "claude_version": str(payload.get("claude_version") or "")[:40] or None,
                "rate_limits": limits, "identity": clean_identity,
            }
            try:
                if store_snapshot(account, incoming):
                    stored.append(account)
            except IdentityMismatch:   # the dir was re-logged between routing above and this store
                relogged.append(account)
        if stored:
            save_usage()
    if not stored and relogged:   # the numbers are no panel login's any more: rejected, not "sent"
        return done(409, {"error": "identity_mismatch"}, "rejected: slot re-logged: " + ",".join(relogged))
    return done(200, {"ok": True, "stored": stored},
                ("stored: " + ",".join(stored)) if stored else "older than current data")


def snapshot_origin(snapshot: dict[str, Any]) -> tuple[str | None, str]:
    """(which machine, statusline | oauth_usage), including legacy snapshots saved before statusline pushes existed."""
    host, kind = snapshot.get("source_host"), snapshot.get("source_kind")
    if host and kind:
        return str(host), str(kind)
    source = str(snapshot.get("source") or "")
    if source == "anthropic_oauth_usage_local":
        return HOST_LABEL, "oauth_usage"
    if source == "anthropic_oauth_usage_via_rusty":
        return "rusty", "oauth_usage"
    if source in ("", "unavailable"):
        return None, ""
    return source.split(".")[0], "statusline"  # old pushes carried the pushing hostname as source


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
    """The dashboard line "data from X · N min ago"; long-stale data is stated plainly, never as an error or a login nag."""
    captured = float(snapshot.get("captured_at_epoch") or 0)
    host, kind = snapshot_origin(snapshot)
    if not captured or not host:
        return NO_DATA_NOTE
    age = max(0.0, now - captured)
    note = f"来自 {host}{' 用量接口' if kind == 'oauth_usage' else ''} · {age_text(age)}"
    if age >= STALE_NOTE_SECONDS:
        note += ",之后没有新会话数据"
    # A window the latest update left out keeps an older value: say how old, ⛔ don't pass it off as new
    for window, label in (("five_hour", "5 小时"), ("seven_day", "7 天")):
        item = (snapshot.get("rate_limits") or {}).get(window)
        if not isinstance(item, dict) or item.get("used_percentage") is None:
            continue
        at = float(item.get("captured_at_epoch") or captured)
        if captured - at >= WINDOW_LAG_NOTE_SECONDS:
            note += f"({label}窗口 来自 {item.get('source_host') or host} · {age_text(max(0.0, now - at))})"
    return note


def public_snapshot() -> dict[str, Any]:
    with state_lock:
        usage = copy.deepcopy(claude_usage)
        hosts = copy.deepcopy(metrics)
        poll_status = copy.deepcopy(claude_poll)
        session_status = copy.deepcopy(claude_sessions)
        client_status = copy.deepcopy(clients)
    process_sessions = aggregate_process_sessions()
    for account in ALLOWED_ACCOUNTS:
        item = session_status.setdefault(account, {"account": account})
        # Keep Anthropic's Remote Control values as diagnostics, but do not use
        # them as the displayed activity count: ordinary local and -p sessions
        # are not represented there.
        item["anthropic_registered"] = item.pop("registered", 0)
        item["anthropic_online"] = item.pop("online", 0)
        item["anthropic_working"] = item.pop("working", 0)
        item.update(process_sessions[account])
    for name in ALLOWED_ACCOUNTS:
        # An account with no trustworthy snapshot must still render as "no data"
        # rather than break HA templates or, worse, keep another account's numbers.
        if name not in usage:
            usage[name] = {
                "account": name,
                "source": "unavailable",
                "captured_at_epoch": 0,
                "rate_limits": {
                    window: {"used_percentage": None, "resets_at": None}
                    for window in ("five_hour", "seven_day")
                },
            }
    board = load_model_accounts_board()
    board_accounts = board.get("accounts") if isinstance(board, dict) and isinstance(board.get("accounts"), dict) else {}
    now = time.time()
    for name, account in usage.items():
        b_row = board_accounts.get(f"claude:{name}") if isinstance(board_accounts.get(f"claude:{name}"), dict) else None
        if b_row is not None and isinstance(b_row.get("windows"), dict):
            # Legacy transitional keys are mapped from the quota board (the 16 existing HA sensors need no change; no separate staleness / 90% check here)
            bw = b_row["windows"]
            rl = account.setdefault("rate_limits", {})
            rl["five_hour"] = _map_board_window(bw.get("5h"))
            rl["seven_day"] = _map_board_window(bw.get("7d"))
            if isinstance(b_row.get("reserve"), dict):
                account["reserve"] = copy.deepcopy(b_row["reserve"])
            reserved = bool((b_row.get("reserve") or {}).get("reserved")) or any(
                bool((bw.get(k) or {}).get("reserved")) for k in ("5h", "7d") if isinstance(bw.get(k), dict)
            )
            account["reserved"] = reserved
            account["reserve_note"] = (
                (b_row.get("reserve") or {}).get("note")
                or ((bw.get("7d") or {}).get("reserve_note") if isinstance(bw.get("7d"), dict) else None)
                or (RESERVED_NOTE if reserved else None)
            )
            account["source"] = "model_accounts"
            caps = [float(c["captured_at"]) for c in bw.values() if isinstance(c, dict) and c.get("captured_at")]
            if caps:
                account["captured_at_epoch"] = max(caps)
        else:
            for window in ("five_hour", "seven_day"):
                # HA templates read both windows by path: a missing one must be a null, not absent.
                item = account.setdefault("rate_limits", {}).setdefault(window, {"used_percentage": None, "resets_at": None})
                if isinstance(item, dict):
                    resets = item.get("resets_at")
                    item["resets_at_iso"] = epoch_iso(resets)
                    if isinstance(resets, (int, float)) and resets <= now and item.get("used_percentage") is not None:
                        item["used_percentage_before_reset"] = item["used_percentage"]
                        item["used_percentage"] = None
                        item["window_reset"] = True
        account["source_host"], account["source_kind"] = snapshot_origin(account)
        if account.get("reserved"):
            account["data_note"] = account.get("reserve_note") or RESERVED_NOTE
        else:
            account["data_note"] = data_note(account, now)
        identity = account.get("identity") or slot_identity(name) or {}
        account["account_email"] = identity.get("email")
        account["account_org"] = identity.get("org_name")
        account["account_org_type"] = identity.get("org_type")
        account["age_seconds"] = round(
            max(0.0, now - float(account.get("captured_at_epoch") or 0)), 1
        )
    # Pass through API key credit_est.lots[*] (display the quota board's computed fields as-is; never compute used / next period in the exporter or template)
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
        "claude_poll": poll_status, "claude_sessions": session_status,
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
    load_identity()  # must precede load_usage(): it decides which snapshots are trusted
    sync_identity_cache()
    load_usage()
    threading.Thread(target=poll_metrics, name="metrics-poller", daemon=True).start()
    threading.Thread(target=poll_claude_sessions, name="claude-sessions-poller", daemon=True).start()
    threading.Thread(target=poll_process_sessions, name="process-sessions-poller", daemon=True).start()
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
