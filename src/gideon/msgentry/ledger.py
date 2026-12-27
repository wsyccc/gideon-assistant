# -*- coding: utf-8 -*-
"""Shared processing record for family messages (design: docs/design/msg-entry.md).

Gmail / Klasso / chat-calendar each read the same thing and used to keep their own books and push separately (one event announced three times). This is the book they share:
- **matter**: several identity keys of one thing are grouped into one — `gmail.msg:<Message-ID>`, `gmail.thread:<X-GM-THRID>`,
  `klasso.conv:<conversation id>`, `klasso.msg:<conversation message id>`, `klasso.item:<klasso-watch push item key>`, `exs.item:<EXS notice id>`;
  each key records a processing state (who, how far). Keys belonging to two matters merge them.
- **snips**: each pushed message is recorded as its **whole text** normalised by `norm` (up to BODY_CAP chars) (pushed Klasso messages / Klasso notification e-mails pushed by the Gmail fallback);
  another path compares its own original by substring: the same only if the whole message is inside (⛔ not just the beginning: a new notice with the same opening and a changed date must not be swallowed).
- **Same full text (EXS ↔ Klasso)**: a school notice pasted verbatim into a Klasso conversation / Klasso pushed first and EXS arrived next day — the two normalised texts
  count as the same only if one contains the other and the shorter is at least `SAME_RATIO` of the longer (`same_text`; partial paste + teacher's own words, rewrites ⛔ don't count, better to push more).
- **Calendar changes by Gideon itself (own_cal)**: who, for which matter, which day / lesson changed; the calendar diff (caldiff) treats them as "ours", ⛔ not external changes.
Stored in `<state dir>/msgentry/ledger.json` (0600), cross-process flock; every `open_ledger()` reads the latest and writes back atomically on exit; entries older than KEEP_DAYS are purged.
Dev-session dry-run uses `snapshot_ledger()`: read once into memory, ⛔ no lock file / rename / write.
Only an idempotency / dedup record: losing it at worst falls back to each watcher's own dedup (may push more, never less).
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

KEEP_DAYS = 60
BODY_CAP = 6000                 # max chars compared per normalised message (truncating too short makes long notices with the same prefix and a changed date look identical)
SNIP_MIN = 24                   # shorter than this after normalising is not recorded ("OK" "Thanks!" collide too often)
LOCK_TIMEOUT_S = 30.0
OWN_CAP = 400
SNIP_CAP = 2000
NEAR_S = 36 * 3600              # cross-source match: not the same if the two records are further apart than this (quoted old messages / same class sending the same reminder a day later)
SKEW_S = 600                   # fallback records from before `mt` existed: still accepted if recorded at most this much before the message (clock skew between machines)
MSG_NEAR_S = 6 * 3600           # fallback mail time vs that Klasso message's send time: same message only within this (notification mail arrives in minutes; a next-day resend differs by ~24h)

# key prefixes (only these; a wrong prefix raises, ⛔ recording into a book nobody can find)
HANDOFF_PREFIX = "convo.handoff:"              # the result chat-calendar handed to the entry graph: recorded once the push succeeds
PREFIXES = ("gmail.msg:", "gmail.thread:", "klasso.conv:", "klasso.msg:", "klasso.item:", "exs.item:", HANDOFF_PREFIX)

# Same full text (cross-source: EXS notice ↔ Klasso message / Klasso notification-mail fallback). From real samples in the school content cache:
# one school notice pasted verbatim into a Klasso conversation = equal after normalising; a partial paste (about 1/3) + the teacher's own recap / rewrite = a different thing (each pushed).
SAME_RATIO = 0.8                # one contains the other and short ≥ this share of long (the Klasso notification mail adds a wrapper, still far above)
SAME_MIN = 120                  # shorter than this after normalising is not compared (sign-off boilerplate "contact me with questions, Many blessings" ≈ 60 chars, ⛔ matching on it)
CROSS_S = 7 * 86400             # how recent a record counts for cross-source same text (EXS runs daily at 10, possibly days before / a day after Klasso)

# key states: convo-said = chat-calendar put it into a pushed message; convo-quiet = chat-calendar judged there was nothing to say;
# seen = the Gmail watcher saw it (without the chat-calendar branch: muted / ad / sent by us…); pushed = pushed as a message
STATUSES = ("convo-said", "convo-quiet", "seen", "pushed")


class LedgerBusy(RuntimeError):
    """Lock not obtained (another process holds it too long): skip this work this round, retry next round."""


def default_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "msgentry" / "ledger.json"


def norm(text: str) -> str:
    """Normalise: NFKC, lowercase, keep only letters and digits (incl. Chinese). Mail line breaks / zero-width spaces / curly quotes / markdown marks don't affect comparison."""
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in t if ch.isalnum())


def body_key(text: str) -> str:
    """Comparison string of a message: the whole normalised text (up to BODY_CAP); too short → "" (not recorded, ⛔ matching others with it)."""
    n = norm(text)
    return n[:BODY_CAP] if len(n) >= SNIP_MIN else ""


def same_text(a: str, b: str) -> bool:
    """Whether two normalised bodies are the same message: both long enough, one contains the other, short ≥ SAME_RATIO of long.
    Either reaching BODY_CAP (truncated when recorded / very long) → no: after truncation only "same beginning" remains and a long newsletter with a changed date would be swallowed."""
    a, b = str(a or ""), str(b or "")
    if len(a) >= BODY_CAP or len(b) >= BODY_CAP:
        return False
    lo, hi = (a, b) if len(a) <= len(b) else (b, a)
    return len(lo) >= SAME_MIN and lo in hi and len(lo) >= SAME_RATIO * len(hi)


_KEY_OK = re.compile(r"^(?:%s)\S" % "|".join(re.escape(p) for p in PREFIXES))


def _check_key(k: str) -> str:
    if not _KEY_OK.match(str(k)):
        raise ValueError(f"unknown ledger key prefix: {k!r} (only {', '.join(PREFIXES)})")
    return str(k)


def _ts(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _same_msg(rec: dict, when: float | None) -> bool:
    """A fallback record's mail time `mt` within MSG_NEAR_S of this message's send time (same one); unknown message time = old rule (NEAR_S only).
    Records from before the upgrade have no mt: a fallback can only cover messages sent before it was recorded — record time ts not earlier than the message (SKEW_S skew), at most NEAR_S later;
    ⛔ treating them as timeless (during the 36-hour transition a next-day resend of the same line would still be cancelled)."""
    if when is None:
        return True
    mt = rec.get("mt")
    if isinstance(mt, (int, float)):
        return abs(float(mt) - float(when)) <= MSG_NEAR_S
    ts = rec.get("ts")
    return not isinstance(ts, (int, float)) or -SKEW_S <= float(ts) - float(when) <= NEAR_S


def _sanitize(d: dict) -> dict:
    """Valid JSON with broken entries (hand edit / old version): drop the bad entries, ⛔ raising on every prune / query."""
    out: dict = {"matters": {}, "keys": {}, "own_cal": [], "snips": []}
    matters = d.get("matters") if isinstance(d.get("matters"), dict) else {}
    for mid, m in matters.items():
        if not isinstance(m, dict):
            continue
        rec = {"created": _ts(m.get("created")), "ts": _ts(m.get("ts") or m.get("created")), "source": str(m.get("source") or "")}
        for k in ("items", "parts", "pushed"):
            v = m.get(k) if isinstance(m.get(k), dict) else {}
            rec[k] = {str(a): b for a, b in v.items() if isinstance(b, dict)}
        out["matters"][str(mid)] = rec
    keys = d.get("keys") if isinstance(d.get("keys"), dict) else {}
    out["keys"] = {str(k): v for k, v in keys.items() if isinstance(v, str) and v in out["matters"] and _KEY_OK.match(str(k))}
    for name in ("own_cal", "snips"):
        out[name] = [x for x in d.get(name) if isinstance(x, dict)] if isinstance(d.get(name), list) else []
    out["snips"] = [{**s, "ref": str(s.get("ref") or "") if isinstance(s.get("ref"), (str, int, float)) else ""}
                    for s in out["snips"] if isinstance(s.get("s"), str) and s["s"]]
    return out


class Ledger:
    """An open ledger (only used inside the with block of `open_ledger()` / `memory_ledger()`)."""

    def __init__(self, data: dict, now: float):
        clean = _sanitize(data)
        data.clear()
        data.update(clean)
        self.d = data
        self.now = now

    # ------------------------------------------------------------ matters and keys

    def find(self, keys) -> str:
        """If any of these keys already belongs to a matter → its id; none → ""."""
        for k in keys:
            m = self.d["keys"].get(_check_key(k))
            if m and m in self.d["matters"]:
                return m
        return ""

    def _blank(self, source: str) -> dict:
        return {"created": self.now, "ts": self.now, "source": source, "items": {}, "parts": {}, "pushed": {}}

    def _new(self, source: str) -> str:
        n = len(self.d["matters"])
        while f"m{int(self.now * 1000):x}{n:03d}" in self.d["matters"]:
            n += 1
        mid = f"m{int(self.now * 1000):x}{n:03d}"
        self.d["matters"][mid] = self._blank(source)
        return mid

    def matter(self, keys, *, source: str) -> str:
        """Find or create a matter and attach all these keys. Keys spread over several matters → merge into the first (states / pending results / push records move over)."""
        keys = [_check_key(k) for k in keys]
        found: list[str] = []
        for k in keys:
            m = self.d["keys"].get(k)
            if m in self.d["matters"] and m not in found:
                found.append(m)
        mid = found[0] if found else self._new(source)
        m = self.d["matters"][mid]
        for other in found[1:]:
            o = self.d["matters"].pop(other)
            for part in ("items", "parts", "pushed"):
                for k, v in o.get(part, {}).items():
                    if not m[part].get(k):
                        m[part][k] = v
            for k, v in list(self.d["keys"].items()):
                if v == other:
                    self.d["keys"][k] = mid
        m["ts"] = self.now
        for k in keys:
            self.d["keys"][k] = mid
            m["items"].setdefault(k, {})
        return mid

    def _m(self, mid: str) -> dict:
        """The matter for this id; a missing one is created empty (⛔ KeyError in later nodes)."""
        return self.d["matters"].setdefault(mid, self._blank(""))

    def get(self, mid: str) -> dict:
        return self.d["matters"].get(mid) or {}

    def item(self, key: str) -> dict:
        mid = self.d["keys"].get(_check_key(key))
        return dict(((self.get(mid).get("items") or {}).get(key) or {})) if mid else {}

    def status(self, key: str) -> str:
        return str(self.item(key).get("status") or "")

    def mark(self, key: str, status: str, *, by: str, source: str = "", **info) -> str:
        if status not in STATUSES:
            raise ValueError(f"unknown processing status: {status}")
        mid = self.matter([key], source=source or by)
        self.d["matters"][mid]["items"][key] = {"status": status, "by": by, "ts": self.now, **info}
        return mid

    def put_part(self, mid: str, name: str, part: dict) -> None:
        """Record a branch result / composed message before pushing: on push failure reuse it as-is next round (⛔ rerunning the branch: changed text makes the executor refuse the replay)."""
        self._m(mid)["parts"][name] = {**part, "ts": self.now}

    def part(self, mid: str, name: str) -> dict | None:
        p = (self.get(mid).get("parts") or {}).get(name)
        return {k: v for k, v in p.items() if k != "ts"} if isinstance(p, dict) else None

    def drop_part(self, mid: str, name: str) -> None:
        (self.get(mid).get("parts") or {}).pop(name, None)

    def drop_drafts(self, mid: str, source: str) -> None:
        """Drop one source's stored branch result on this matter (after another source has said it, ⛔ composing it again on retry). The composed one (msg@) stays:
        the source resends with the same request_id; different text is refused by the executor and even its own summary couldn't go out."""
        (self.get(mid).get("parts") or {}).pop(f"convo@{source}", None)

    def forget(self, prefix: str) -> int:
        """For manual replay: delete keys starting with prefix (and their state in the matter). → how many. A matter left without keys is deleted too (stored drafts / push records not orphaned)."""
        _check_key(prefix)
        gone = [k for k in self.d["keys"] if k.startswith(prefix)]
        for k in gone:
            mid = self.d["keys"].pop(k)
            (self.get(mid).get("items") or {}).pop(k, None)
            if mid not in self.d["keys"].values():
                self.d["matters"].pop(mid, None)
        return len(gone)

    def record_push(self, mid: str, rid: str, *, by: str, status: str) -> None:
        self._m(mid)["pushed"][rid or "-"] = {"by": by, "status": status, "ts": self.now}

    # ------------------------------------------------------------ bodies (cross-source matching)

    def add_snips(self, texts, *, by: str, ref: str = "") -> int:
        """by = who pushed (klasso / gmail-fallback); texts = each message's original (whole normalised; short ones skipped); ref = conversation / post id. → number recorded."""
        have = {(s.get("by"), s.get("s"), s.get("ref")): s for s in self.d["snips"]}
        n = 0
        for t in texts:
            s = body_key(t)
            if not s:
                continue
            if (by, s, ref) in have:
                have[(by, s, ref)]["ts"] = self.now             # same text pushed again: refresh the time (⛔ stale evidence letting another path push again)
                continue
            rec = {"s": s, "by": by, "ref": ref, "ts": self.now}
            self.d["snips"].append(rec)
            have[(by, s, ref)] = rec
            n += 1
        return n

    def _near(self, s: dict, at: float | None) -> bool:
        return at is None or abs(float(s.get("ts") or 0) - at) <= NEAR_S

    def snip_hit(self, text: str, *, by: str, refs=(), at: float | None = None) -> dict | None:
        """A message pushed by path `by` appears whole in text (normalised) → that record; with refs only ref in them (same conversation);
        with at only records within NEAR_S of it (old messages quoted in mail / same reminder a day later ⛔ don't count). None → None."""
        n = norm(text)
        if not n:
            return None
        want = {str(r) for r in refs or () if r}
        for s in reversed(self.d["snips"]):
            if s.get("by") == by and s["s"] in n and (not want or str(s.get("ref") or "") in want) and self._near(s, at):
                return dict(s)
        return None

    def covered(self, texts, *, by: str, ref: str = "", at: float | None = None, msg_at=None) -> bool:
        """Whether all these originals were already pushed by path `by` (each whole normalised text inside some recorded body). Too short to tell = not covered (better push more).
        With ref only compare bodies recorded under that conversation; with at only ones within NEAR_S (another class's same template / an earlier same reminder ⛔ don't count).
        msg_at = send time of each original (aligned with texts, None = unknown): for records with mail time `mt`, the two must be within MSG_NEAR_S
        (a teacher resending the same line next day in the same conversation ⛔ must not be cancelled by the previous day's fallback mail); either missing → old NEAR_S rule."""
        recs = [s for s in self.d["snips"] if s.get("by") == by and (not ref or ref in str(s.get("ref") or "").split())
                and self._near(s, at)]
        keys = [body_key(t) for t in texts]
        whens = list(msg_at or ())
        return bool(keys) and all(k and any(k in s["s"] and _same_msg(s, whens[i] if i < len(whens) else None) for s in recs)
                                  for i, k in enumerate(keys))

    def same_hit(self, text: str, *, by, at: float | None = None, window: float = CROSS_S) -> dict | None:
        """A record pushed by `by` (one or several paths) with the same full text as text (`same_text`) and within window of at → that record; else None.
        For cross-source use (EXS notice ↔ Klasso message / notification-mail fallback): only the whole same message, ⛔ fragments (a one-line reminder contained in a long newsletter ≠ same)."""
        n = norm(text)
        srcs = {by} if isinstance(by, str) else set(by)
        if len(n) < SAME_MIN:
            return None
        for s in reversed(self.d["snips"]):
            if s.get("by") in srcs and (at is None or abs(_ts(s.get("ts")) - at) <= window) and same_text(s["s"], n):
                return dict(s)
        return None

    def add_body(self, text: str, *, by: str, ref: str = "", cap: int = 12000, at: float | None = None) -> None:
        """Record a whole original normalised (Klasso notification mail pushed by the Gmail fallback): the Klasso path compares each whole message to see whether it is covered.
        at = mail time (stored as `mt`, checked by the Klasso path against the message send time); same text and conversation with mail times more than MSG_NEAR_S apart get a separate record (a next-day resend is another mail)."""
        n = norm(text)[:cap]
        if len(n) < SNIP_MIN:
            return
        old = next((s for s in self.d["snips"] if s.get("by") == by and s.get("s") == n and s.get("ref") == ref
                    and (_same_msg(s, at) if at is not None else not isinstance(s.get("mt"), (int, float)))), None)
        # at unknown (unreadable mail Date): merge only into records without mt either; ⛔ refreshing another day's ts while keeping its mt (today's wouldn't match and be pushed again)
        if old is not None:
            old["ts"] = self.now                                # same text fallback again: refresh time
            if at is not None and not isinstance(old.get("mt"), (int, float)):
                old["mt"] = float(at)                           # same mail from before the upgrade (record time matches): fill in mail time
        else:
            self.d["snips"].append({"s": n, "by": by, "ref": ref, "ts": self.now, **({"mt": float(at)} if at is not None else {})})

    # ------------------------------------------------------------ calendar changes by Gideon itself

    def add_own(self, *, rid: str, op: str, day: str, summary: str, source: str, by: str,
                start: str = "", uid: str = "", matter: str = "", new_day: str = "") -> None:
        """Record a calendar change we wrote successfully (deduplicated by request_id: replaying one write isn't recorded twice).
        day = original day (cancel / move) or the new event's day; new_day = day moved to (recorded if any, so it's still recognised as ours after the original day passes)."""
        if any(o.get("rid") == rid for o in self.d["own_cal"]):
            return
        self.d["own_cal"].append({"rid": rid, "op": op, "day": day, "start": start, "summary": summary,
                                  "uid": uid, "source": source, "by": by, "matter": matter, "ts": self.now,
                                  **({"new_day": new_day} if new_day else {})})

    def own(self, *, since_days: int = KEEP_DAYS) -> list[dict]:
        lo = self.now - since_days * 86400
        return [dict(o) for o in self.d["own_cal"] if _ts(o.get("ts")) >= lo]

    # ------------------------------------------------------------ cleanup

    def prune(self) -> None:
        lo = self.now - KEEP_DAYS * 86400
        for m in [m for m, v in self.d["matters"].items() if _ts(v.get("ts") or v.get("created")) < lo]:
            self.d["matters"].pop(m, None)
        self.d["keys"] = {k: m for k, m in self.d["keys"].items() if m in self.d["matters"]}
        self.d["own_cal"] = [o for o in self.d["own_cal"] if _ts(o.get("ts")) >= lo][-OWN_CAP:]
        self.d["snips"] = [s for s in self.d["snips"] if _ts(s.get("ts")) >= lo][-SNIP_CAP:]


def _read(path: Path) -> dict | None:
    """→ ledger dict; none → {}; unreadable → None."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeDecodeError):
        return None
    return d if isinstance(d, dict) else None


def _write(path: Path, data: dict) -> None:
    """Atomic write, 0600 (holds family message bodies and calendar lines, ⛔ readable by other local users via umask)."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def open_ledger(path: Path | None = None, *, now: float | None = None, timeout_s: float = LOCK_TIMEOUT_S, sleep=time.sleep):
    """`with open_ledger() as lg:` — cross-process exclusive lock, read latest; written back atomically only if the block ends normally (exception = no write).
    Lock not obtained within timeout_s → LedgerBusy. An unreadable file is moved to `.bad-<time>` as evidence, start from empty (push more, never less)."""
    path = Path(path or default_path())
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as lk:
        waited = 0.0
        while True:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if waited >= timeout_s:
                    raise LedgerBusy(f"ledger lock not obtained within {timeout_s:.0f}s") from None
                sleep(0.2)
                waited += 0.2
        d = _read(path)
        if d is None:
            bad = path.with_suffix(f".bad-{int(time.time())}")
            os.replace(path, bad)
            print(f"ledger unreadable, moved to {bad.name}, starting empty")
            d = {}
        lg = Ledger(d, time.time() if now is None else float(now))
        lg.prune()                                 # purge before use: expired matters ⛔ used to judge dups
        yield lg
        _write(path, lg.d)


def memory_ledger(now: float | None = None, data: dict | None = None):
    """An in-process ledger (tests / old callers not using the shared record / dry-run snapshot): returns a no-arg function, each call → context manager, one dict shared across calls."""
    box: dict = data if data is not None else {}

    @contextmanager
    def _open():
        lg = Ledger(box, time.time() if now is None else float(now))
        lg.prune()
        yield lg
    return _open


def snapshot_ledger(path: Path | None = None, now: float | None = None):
    """Dev-session dry-run: read the real ledger into memory once (⛔ no lock / rename / write), then read and write this copy as usual within the process."""
    d = _read(Path(path or default_path()))
    return memory_ledger(now, copy.deepcopy(d) if d else {})
