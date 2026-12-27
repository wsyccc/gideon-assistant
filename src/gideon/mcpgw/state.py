# -*- coding: utf-8 -*-
"""Gateway local state: registered clients, authorization codes, tokens (sha256 only, ⛔ never plaintext), kill-switch flag, audit log.
State files are 600 and written atomically; the passphrase is stored only as an scrypt hash in a 600 file (the master copy is `mcp-gateway.pw` in the Synology secret table, see secretstore.KNOWN)."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

STATE_DIR = Path("~/.local/state/gideon/mcpgw").expanduser()
PW_FILE = Path("~/.config/gideon/mcp-gateway.pw").expanduser()
PROBE_TTL = 1800   # probe credential lifetime (s): enough for probe-daily's worst case of 4 rounds × 8 s timeout per item; deleted after use, this is only a backstop if the process is killed
#: renamed profiles (old → current): issued grants are recognized under the current name, so no re-authorization is needed
RENAMED_PROFILES = {"grok": "owner"}
_PROFILE_TABLES = ("codes", "tokens", "keys")


def sha(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.strip().split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}.{secrets.token_hex(4)}")   # per-process + random suffix so concurrent writes from threads in one process don't collide
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


class State:
    """Shared across processes: the `serve` process is resident while CLIs such as `bin/gideon-mcp revoke` modify the same state.json from other processes.
    ⛔ The in-memory self.d is not the source of truth: every write rereads from disk inside flock(state.lock), modifies and writes back atomically;
    before every token / client read, (mtime_ns, size, inode) tells whether another process changed the file, and if so it's reread
    (security review: CLI revocations used to miss the running service, and the service's next save would write revoked records back)."""
    def __init__(self, root: Path = STATE_DIR, now=time.time):
        self.root, self.now = Path(root), now
        self.lock = threading.RLock()
        self.path = self.root / "state.json"
        self.lock_path = self.root / "state.lock"
        self.kill_path = self.root / "KILL"
        self.audit_path = self.root / "audit.jsonl"
        self._seen = None
        self._load()

    def _stamp(self):
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _load(self) -> None:
        d = {"clients": {}, "codes": {}, "tokens": {}, "keys": {}, "probes": {}, "confirms": {}}
        stamp = self._stamp()
        if stamp is not None:
            try:
                d.update(json.loads(self.path.read_text("utf-8")))
            except (OSError, ValueError):
                pass   # corrupt file = treat as empty: all tokens invalid (the safe side), clients re-authorize
        self._stale_profiles = False
        for tab in _PROFILE_TABLES:
            for rec in d[tab].values():
                if rec.get("profile") in RENAMED_PROFILES:
                    rec["profile"] = RENAMED_PROFILES[rec["profile"]]
                    self._stale_profiles = True
        self.d, self._seen = d, stamp

    def migrate_profiles(self) -> bool:
        """Disk still holds old profile names → write back under current names (at serve start; reads already use current names, this only makes the file match). → whether written."""
        self._sync()
        if not self._stale_profiles:
            return False
        with self._tx():
            pass
        self._stale_profiles = False
        return True

    def _sync(self) -> None:
        """Before reading: reread if another process changed the file on disk."""
        with self.lock:
            if self._stamp() != self._seen:
                self._load()

    @contextlib.contextmanager
    def _tx(self):
        """Write transaction: in-process lock + cross-process flock; reread the latest from disk first, write back atomically after modifying."""
        with self.lock:
            self.root.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._load()
                yield
                self.save()
            finally:
                os.close(fd)   # closing the fd releases the flock

    def save(self) -> None:
        write_private(self.path, json.dumps(self.d, ensure_ascii=False))
        self._seen = self._stamp()

    # —— Kill-switch flag (file exists = off)
    def killed(self) -> bool:
        return self.kill_path.exists()

    @contextlib.contextmanager
    def _kill_lock(self):
        """kill / resume serialized across processes (a new kill landing between resume's timestamp write and flag deletion must not be deleted)."""
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / "kill.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def set_kill(self, on: bool, *, unless_resumed_after: int | None = None) -> bool:
        """→ whether it wrote. unless_resumed_after (ns): if a resume happened after this, **don't** kill (a restart's catch-up kill doesn't override a newer resume decision).
        The check and flag write, and resume's timestamp and flag deletion, are all inside kill.lock — ⛔ no check-then-write window."""
        with self._kill_lock():
            # ">": a same-instant emergency kill isn't refused (off is the safe direction); a Feishu millisecond click counts as the end of that millisecond (killswitch.click_ns), so a resume in the same millisecond doesn't veto it
            if on and unless_resumed_after is not None and self.resumed_at_ns() > unless_resumed_after:
                return False
            self._set_kill(on)
            return True

    def _set_kill(self, on: bool) -> None:
        if on:
            write_private(self.kill_path, str(int(self.now())))
        else:   # record the resume time first, then open the door (both inside the lock)
            write_private(self.root / "RESUMED", str(time.time_ns() if self.now is time.time else int(self.now() * 1e9)))
            self.kill_path.unlink(missing_ok=True)

    def resumed_at_ns(self) -> int:
        """Time (ns) of the latest resume; none / unreadable = 0 (unreadable still kills — off is the safe direction; known trade-off)."""
        try:
            return int((self.root / "RESUMED").read_text().strip())
        except (OSError, ValueError):
            return 0

    # —— Audit (one JSON line per call; no tokens, no long free text from parameters)
    def audit(self, **ev) -> None:
        ev = {"ts": int(self.now()), **ev}
        line = json.dumps(ev, ensure_ascii=False, default=str)[:4000]
        with self.lock:
            self.root.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    # —— Clients
    def add_client(self, name: str, redirect_uris: list[str], *, probe: str | None = None) -> dict | None:
        """probe = probe session id (return value of `probe_id`): clients registered this way are deleted with their grants at `end_probe`.
        The session is rechecked in the same transaction: ended / expired → not created, returns None (no orphans even if end_probe slips in between validation and persisting)."""
        with self._tx():
            if probe:
                rec = self.d.get("probes", {}).get(probe)
                if not rec or rec["exp"] <= self.now():
                    return None
            cid = "gc_" + secrets.token_urlsafe(18)
            c = {"id": cid, "name": name[:60], "redirect_uris": redirect_uris, "created": int(self.now()), **({"probe": probe} if probe else {})}
            self.d["clients"][cid] = c
            return c

    def client(self, cid: str) -> dict | None:
        self._sync()
        return self.d["clients"].get(cid)

    # —— Our own probe credential: the probe process obtains a one-time credential from local state, carries it only in memory, ⛔ never printed or logged;
    # on a valid credential the gateway marks the request's audit with probe, skips scan counting and global registration quota; after probing, end_probe deletes the credential + the clients it registered.
    def issue_probe(self, ttl: float = PROBE_TTL) -> str:
        tok = "gp_" + secrets.token_urlsafe(32)
        with self._tx():
            self._gc()
            self.d.setdefault("probes", {})[sha(tok)] = {"exp": self.now() + ttl, "created": int(self.now())}
            self._sweep_probe_clients()
        return tok

    def probe_id(self, tok: str) -> str | None:
        """Valid credential → session id (the credential's sha256); empty / unknown / expired → None."""
        if not tok:
            return None
        self._sync()
        h = sha(tok)
        rec = self.d.get("probes", {}).get(h)
        return h if rec and rec["exp"] > self.now() else None

    def end_probe(self, tok: str) -> int:
        """Delete the credential and the clients registered by this probe (with their codes / tokens) → number of clients deleted."""
        with self._tx():
            self._gc()
            self.d.setdefault("probes", {}).pop(sha(tok), None)
            return self._sweep_probe_clients()

    def _sweep_probe_clients(self) -> int:
        """Delete probe clients whose session no longer exists (ended / expired) — those left behind by a killed probe process are cleaned up next time.
        Callers run `_gc()` first (expired credentials already removed)."""
        live = set(self.d.get("probes", {}))
        dead = [k for k, c in self.d["clients"].items() if c.get("probe") and c["probe"] not in live]
        for k in dead:
            del self.d["clients"][k]
        for tab in ("tokens", "codes"):
            self.d[tab] = {h: v for h, v in self.d[tab].items() if v["client"] not in dead}
        return len(dead)

    def gc_idle_clients(self, max_age: float) -> int:
        """Clients registered more than max_age seconds ago without any token / code → deleted (keeps anonymous registrations from occupying max_clients for long)."""
        with self._tx():
            self._gc()
            self._sweep_probe_clients()
            live = ({v["client"] for v in self.d["tokens"].values()} | {v["client"] for v in self.d["codes"].values()}
                    | {v["client"] for v in self.d["keys"].values()})   # clients of long-lived keys are alive even without tokens
            dead = [k for k, c in self.d["clients"].items() if k not in live and c.get("created", 0) < self.now() - max_age]
            for k in dead:
                del self.d["clients"][k]
            return len(dead)

    # —— Authorization codes (single use, stored as sha256)
    def add_code(self, *, client: str, profile: str, challenge: str, redirect_uri: str, ttl: int) -> str:
        code = secrets.token_urlsafe(32)
        with self._tx():
            self._gc()
            self.d["codes"][sha(code)] = {"client": client, "profile": profile, "challenge": challenge,
                                          "redirect_uri": redirect_uri, "exp": self.now() + ttl}
        return code

    def redeem_code(self, code: str, client: str, redirect_uri, pkce, *, access_ttl: int, refresh_ttl: int) -> tuple[dict | None, dict | None]:
        """Code exchange: burn the code, validate (client still registered / matching callback / PKCE) and issue in one transaction → a client revoked midway gets no token.
        The code is always burned (even on validation failure). → (new token | None, code record | None)."""
        with self._tx():
            rec = self.d["codes"].pop(sha(code), None)
            if (not rec or rec["exp"] <= self.now() or rec["client"] != client or client not in self.d["clients"]
                    or rec["redirect_uri"] != redirect_uri or not pkce(rec["challenge"])):
                return None, None
            self._gc()
            return self._issue(client, rec["profile"], access_ttl, refresh_ttl, secrets.token_hex(8)), rec

    # —— token
    def _issue(self, client: str, profile: str, access_ttl: int, refresh_ttl: int, family: str) -> dict:
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        t = self.now()
        self.d["tokens"][sha(at)] = {"kind": "access", "client": client, "profile": profile, "family": family, "exp": t + access_ttl}
        self.d["tokens"][sha(rt)] = {"kind": "refresh", "client": client, "profile": profile, "family": family, "exp": t + refresh_ttl}
        return {"access_token": at, "refresh_token": rt, "token_type": "Bearer", "expires_in": access_ttl}

    def issue(self, *, client: str, profile: str, access_ttl: int, refresh_ttl: int, family: str = "") -> dict:
        with self._tx():
            self._gc()
            return self._issue(client, profile, access_ttl, refresh_ttl, family or secrets.token_hex(8))

    def lookup(self, tok: str, kind: str) -> dict | None:
        """access also accepts long-lived keys (`keys`, sha256 only, never expire; the returned record has key=True, other fields as for access tokens)."""
        self._sync()
        h = sha(tok)
        rec = self.d["tokens"].get(h)
        if rec and rec["kind"] == kind and rec["exp"] > self.now():
            return rec
        k = self.d["keys"].get(h) if kind == "access" else None
        if k and not k.get("pending"):
            return {"kind": "access", "client": k["client"], "profile": k["profile"], "family": k["client"], "key": True}
        return None

    def diagnose(self, tok: str, cleaned: str) -> str | None:
        """Category diagnosis on auth failure (category only, ⛔ never values / hashes / clients): whether an unrecognized tok as given
        is an expired access token / a refresh token sent as Bearer / an inactive key; or whether after stripping quotes / duplicate Bearer (cleaned)
        it matches a valid key / access token. ⛔ Audit only; cleaned is never used to authenticate."""
        self._sync()
        for t, tag in ((tok, ""), (cleaned, "clean_")):
            if not t or (tag and t == tok):
                continue
            h = sha(t)
            rec = self.d["tokens"].get(h)
            if rec:
                if rec["kind"] == "refresh":
                    return tag + "refresh_token"
                return tag + ("access" if rec["exp"] > self.now() else "expired_access")
            k = self.d["keys"].get(h)
            if k:
                return tag + ("pending_key" if k.get("pending") else "key")
        return None

    # —— Long-lived Bearer keys: issued by the admin from their own terminal, never expire; revocation = revoke_client / revoke_token
    def issue_key(self, *, profile: str, name: str, pending: bool = False, before=None) -> tuple[str, dict]:
        """→ (plaintext key, client record). The plaintext is returned to the caller once; only sha256 is on disk; the client record has static=True and no callback (can't do OAuth).
        pending=True → persisted but inactive until `activate_key`; before(cid, name) runs before persisting (audit precedes the key's existence).
        ⛔ Whether a profile may get keys isn't decided here; the caller (cli.issue_key) decides."""
        key, cid = "gk_" + secrets.token_urlsafe(32), "gk_" + secrets.token_urlsafe(12)
        if before:
            before(cid, name[:60])
        with self._tx():
            c = {"id": cid, "name": name[:60], "redirect_uris": [], "created": int(self.now()), "static": True}
            self.d["clients"][cid] = c
            self.d["keys"][sha(key)] = {"client": cid, "profile": profile, "created": int(self.now()), **({"pending": True} if pending else {})}
            return key, c

    def activate_key(self, cid: str) -> bool:
        with self._tx():
            hit = [v for v in self.d["keys"].values() if v["client"] == cid]
            for v in hit:
                v.pop("pending", None)
            return bool(hit)

    def rotate_refresh(self, tok: str, client: str, *, access_ttl: int, refresh_ttl: int) -> tuple[dict | None, dict | None, str]:
        """→ (new token, old record, reason). Consuming the old refresh and issuing the new token happen in one transaction:
        under concurrent replay, once the loser revokes the family, the winner can't issue a new token into the revoked family.
        A used refresh arriving again = replay → the whole family is revoked; client mismatch = refused (not consumed)."""
        with self._tx():
            rec = self.d["tokens"].get(sha(tok))
            if rec is None or rec["kind"] != "refresh":
                return None, None, "unknown"
            if rec["exp"] <= self.now():
                return None, None, "expired"
            if rec["client"] != client or client not in self.d["clients"]:
                return None, None, "client_mismatch"
            if rec.get("used"):
                self._revoke_family(rec["family"])
                return None, None, "replay"
            rec["used"] = True
            self._gc()
            return self._issue(rec["client"], rec["profile"], access_ttl, refresh_ttl, rec["family"]), dict(rec), "ok"

    def _revoke_family(self, fam: str) -> int:
        dead = [k for k, v in self.d["tokens"].items() if v["family"] == fam]
        for k in dead:
            del self.d["tokens"][k]
        return len(dead)

    def revoke_family(self, fam: str) -> int:
        with self._tx():
            return self._revoke_family(fam)

    def family_alive(self, fam: str) -> bool:
        """Whether this grant still has an unexpired token (/oauth/revoke and refresh replay revoke the family; the client registration stays)."""
        self._sync()
        t = self.now()
        return any(v["family"] == fam and v["exp"] > t for v in self.d["tokens"].values())

    # ---- in-flight confirmations: one card per app for the same thing ----
    def confirm_get(self, key: str) -> str:
        self._sync()
        rec = self.d["confirms"].get(key)
        return rec["task"] if rec and rec["exp"] > self.now() else ""

    def confirm_set(self, key: str, task: str, ttl: float) -> None:
        with self._tx():
            self.d["confirms"][key] = {"task": task, "exp": self.now() + ttl}

    def confirm_drop(self, key: str) -> None:
        with self._tx():
            self.d["confirms"].pop(key, None)

    def revoke_token(self, tok: str) -> bool:
        with self._tx():
            k = self.d["keys"].pop(sha(tok), None)   # a long-lived key submitted to /oauth/revoke: revoke it (along with the client registration)
            if k:
                self.d["clients"].pop(k["client"], None)
                return True
            rec = self.d["tokens"].get(sha(tok))
            return bool(rec) and self._revoke_family(rec["family"]) > 0

    def revoke_client(self, cid: str | None = None) -> int:
        """cid=None → revoke everything (including client registrations, unredeemed codes, long-lived keys). → number of tokens + keys revoked."""
        with self._tx():
            n = 0
            for k in [k for k, v in self.d["keys"].items() if cid is None or v["client"] == cid]:
                del self.d["keys"][k]
                n += 1
            for k in [k for k, v in self.d["tokens"].items() if cid is None or v["client"] == cid]:
                del self.d["tokens"][k]
                n += 1
            for k in [k for k, v in self.d["codes"].items() if cid is None or v["client"] == cid]:
                del self.d["codes"][k]
            for c in [c for c in self.d["clients"] if cid is None or c == cid]:
                del self.d["clients"][c]
            return n

    def _gc(self) -> None:
        t = self.now()
        self.d["codes"] = {k: v for k, v in self.d["codes"].items() if v["exp"] > t}
        self.d["tokens"] = {k: v for k, v in self.d["tokens"].items() if v["exp"] > t}
        self.d["probes"] = {k: v for k, v in self.d.get("probes", {}).items() if v["exp"] > t}
        self.d["confirms"] = {k: v for k, v in self.d.get("confirms", {}).items() if v["exp"] > t}


class RateLimiter:
    """Sliding window in memory; keys = ip:x / tok:y / loginfail:x ….
    ⛔ With too many keys only `ip:` keys are evicted by "oldest last hit", never a full clear: clearing lockout / registration / global counts = a brute-force bypass."""
    MAX_KEYS = 20000
    MAX_WINDOW = 3600.0   # longest window in use (registration, per hour)
    EVICTABLE = ("ip:",)

    def __init__(self, now=time.time):
        self.now, self.hits, self.lock = now, {}, threading.Lock()

    def allow(self, key: str, limit: int, window: float = 60.0) -> bool:
        return self.reserve(key, limit, window) is not None

    def reserve(self, key: str, limit: int, window: float = 60.0) -> float | None:
        """Atomically take a slot → return its timestamp (for undo); full → None."""
        t = self.now()
        with self.lock:
            q = [x for x in self.hits.get(key, []) if x > t - window]
            ok = len(q) < limit
            if ok:
                q.append(t)
            if q:
                self.hits[key] = q
            else:
                self.hits.pop(key, None)
            if len(self.hits) > self.MAX_KEYS:
                self._evict(t)
            return t if ok else None

    def _evict(self, t: float) -> None:
        # (1) any prefix: keys whose last hit is older than the longest window (1 h) are meaningless and cleared first; (2) if still over, evict `ip:` keys by oldest last hit
        self.hits = {k: v for k, v in self.hits.items() if v[-1] > t - self.MAX_WINDOW}
        if len(self.hits) > self.MAX_KEYS // 2:
            cand = sorted((v[-1], k) for k, v in self.hits.items() if k.startswith(self.EVICTABLE))
            for _, k in cand[: len(self.hits) - self.MAX_KEYS // 2]:
                del self.hits[k]

    def undo(self, key: str, stamp: float) -> None:
        """Give back the slot we took (by timestamp, ⛔ not "the latest slot": under concurrency the latest may be someone else's failure)."""
        with self.lock:
            q = self.hits.get(key)
            if q and stamp in q:
                q.remove(stamp)
                if not q:
                    del self.hits[key]

    def count(self, key: str, window: float = 60.0) -> int:
        t = self.now()
        with self.lock:
            return len([x for x in self.hits.get(key, []) if x > t - window])
