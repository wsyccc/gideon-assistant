# -*- coding: utf-8 -*-
"""Gideon redacted "mistakebook" collector with 6 error signals (gathers data for a later Qwen4-35B-A3B PEFT LoRA distillation on Colab).

## 6 automatic error signals + positive sampling + offline blind audit + Feishu quick flag
- `exit_gate_cloud_pass`  (1) a code exit gate rejected the local answer, then a cloud tier passed it (deals / mail_accept / plainout / JSON checks)
- `owner_pushback`        (2) Alex naturally pushes back / corrects (escalate.py PUSHBACK_RE / repeat / after-gap)
- `high_revise_approved`  (3) a high.jsonl draft was rejected (concerns), then approved after revision
- `draft_edited`          (4) a write-operation draft was rewritten (gmail.send_reply / school.klasso_reply)
- `background_degraded`   (5) an unattended background task errored / was truncated / fell back to cloud
- `tool_loop_stalled`     (6) multi-round tool looping (>= 5 rounds or timeout fallback)
- `positive_sample`       clean high-quality answers sampled at 15-20% (default 18%) to prevent catastrophic forgetting
- `blind_audit`           weekly sample of 10-15 production Qwen4 answers blind-audited offline by a cloud high tier (capped at high, via the account pool)
- `feishu_flag`           Feishu quick-flag entry (Alex only, e.g. "标错 ..." / "/错题 ...", i.e. flag a mistake)
- `manual_record`         model mistakes Alex points out in the main session (`mistakebook record`)

What may enter training, correction and withdrawal and the export gate: `mbquality.py`; placeholders for third-party names / LAN IPs / schools and classes: `mbmask.py`.

## Zero overhead and safety invariants
- Redact-and-append only runs when a signal fires or a positive sample is drawn; otherwise zero disk I/O;
- mandatory multi-layer local masking before writing (address / postcode / phone / email / real names / accounts / token / password / JWT / PEM / Cookie),
  re-checked by `leak_categories` (anything still looking like a secret / PII is masked again or replaced with `<REDACTED_FALLBACK>`); plaintext secrets never reach disk;
- file mode `0600`, dir `0700`, `fcntl.flock` serialized appends; default path `~/.local/state/gideon/mistakebook/samples.jsonl`.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import REPO_ROOT, config_dir
from .base import state_dir
from . import high as H
from . import mbmask as MK
from . import modeltiers as MT

SIGNAL_EXIT_GATE = "exit_gate_cloud_pass"
SIGNAL_PUSHBACK = "owner_pushback"
SIGNAL_HIGH_REVISE = "high_revise_approved"
SIGNAL_DRAFT_EDITED = "draft_edited"
SIGNAL_BG_DEGRADED = "background_degraded"
SIGNAL_TOOL_LOOP = "tool_loop_stalled"
SIGNAL_POSITIVE = "positive_sample"
SIGNAL_BLIND_AUDIT = "blind_audit"
SIGNAL_FEISHU_FLAG = "feishu_flag"
SIGNAL_MANUAL = "manual_record"

AUTO_ERROR_SIGNALS = frozenset({
    SIGNAL_EXIT_GATE,
    SIGNAL_PUSHBACK,
    SIGNAL_HIGH_REVISE,
    SIGNAL_DRAFT_EDITED,
    SIGNAL_BG_DEGRADED,
    SIGNAL_TOOL_LOOP,
})
SIGNALS = AUTO_ERROR_SIGNALS | frozenset({
    SIGNAL_POSITIVE,
    SIGNAL_BLIND_AUDIT,
    SIGNAL_FEISHU_FLAG,
    SIGNAL_MANUAL,
})

PATH_ENV = "GIDEON_MISTAKEBOOK_PATH"
RATE_ENV = "GIDEON_MISTAKEBOOK_POSITIVE_RATE"
OFF_ENV = "GIDEON_MISTAKEBOOK_OFF"

DEFAULT_POSITIVE_RATE = 0.18
MIN_POSITIVE_RATE = 0.15
MAX_POSITIVE_RATE = 0.20
TOOL_LOOP_THRESHOLD = 5
DEFAULT_AUDIT_COUNT = 12
AUDIT_MIN_COUNT = 10
AUDIT_MAX_COUNT = 15
MAX_FIELD_CHARS = 8000

# ---------------------------------------------------------------- mandatory local redaction

_STREET = r"(?:st|street|ave|avenue|rd|road|dr|drive|blvd|boulevard|way|court|crt|ct|lane|ln|crescent|cres|place|pl|hwy)"
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"sk-ant-[A-Za-z0-9_-]{8,}|sk-proj-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{20,}|"
    r"ou_[0-9a-f]{16,}|on_[0-9a-f]{16,}|oc_[0-9a-f]{16,}|om_[0-9a-f]{16,})\b"
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_NA_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_PHONE_CN_RE = re.compile(r"(?<!\d)(?:\+?86[\s-]?)?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
_PHONE_PLAIN_RE = re.compile(r"(?<!\w)(?:1?[2-9]\d{2}[2-9]\d{6})(?!\w)")
_ADDR_EN_RE = re.compile(
    rf"(?<![A-Za-z0-9])\d{{1,6}}[A-Za-z]?\s+(?:[NSEW]\.?\s+)?[A-Za-z][A-Za-z.'-]*"
    rf"(?:\s+[A-Za-z][A-Za-z.'-]*){{0,2}}\s+{_STREET}(?![A-Za-z0-9])\.?",
    re.I,
)
_ADDR_POSTAL_RE = re.compile(r"\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]\s?\d[ABCEGHJ-NPRSTV-Z]\d\b", re.I)
_ADDR_UNIT_RE = re.compile(r"\b(?:apt\.?|apartment|unit|suite)\s*#?\s*\d+[a-z]?\b", re.I)
# Chinese address / account labels and kinship aliases below are parser vocab for Chinese text (kept by design).
_ADDR_CN_RE = re.compile(r"[\u4e00-\u9fff]{1,6}(?:路|街|大道|巷|弄|村|小区)\s*\d{1,5}\s*(?:号|栋|幢|单元|室)[\d号栋幢单元室-]*")
_CARD_NUM_RE = re.compile(r"(?<!\d)\d{4}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}(?!\d)")
_ACCT_LABEL_RE = re.compile(
    r"((?:账号|账户|户名|银行卡号?|卡号|微信号?|QQ号?|account(?:_id|\s+number)?|username|login)"
    r"[\"'”’`*_]{0,3}\s*(?:(?:是|为)\s*[:=：]?|[:=：])\s*)([^\s,;，；\n]+)",
    re.I,
)
_KNOWN_ACCT_IDS_RE = re.compile(
    r"\b(?:claude_all|codex_a|codex_b|dev_harness_token|gideon_rw|gideon_admin|your-github)\b",
    re.I,
)

# Cache of real-name / address literals read from config/actors.toml and config/idle.toml
_DYNAMIC_CACHE: dict[str, Any] = {"mtime": None, "names": (), "addresses": ()}
_GENERIC_ALIASES = frozenset({"爸爸", "爸", "妈妈", "妈", "老公", "老婆", "女儿", "闺女", "宝宝", "奶奶"})


def _load_dynamic_pii() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read real names / email prefixes / pickup addresses from config/actors.toml and config/idle.toml (read-only, cached by mtime)."""
    actors_path = REPO_ROOT / "config" / "actors.toml"
    idle_paths = (config_dir() / "idle.toml", REPO_ROOT / "config" / "idle.toml")
    mtimes = []
    for p in (actors_path, *idle_paths):
        try:
            mtimes.append((str(p), p.stat().st_mtime_ns))
        except OSError:
            mtimes.append((str(p), 0))
    key = tuple(mtimes)
    if _DYNAMIC_CACHE["mtime"] == key:
        return _DYNAMIC_CACHE["names"], _DYNAMIC_CACHE["addresses"]

    names: set[str] = set()
    try:
        raw = tomllib.loads(actors_path.read_text(encoding="utf-8"))
        for a in raw.get("actor") or ():
            for s in (a.get("name"), *(a.get("aliases") or ())):
                v = str(s or "").strip()
                if v and v not in _GENERIC_ALIASES and len(v) >= 3:
                    names.add(v)
        for acc in raw.get("account") or ():
            addr = str(acc.get("address") or "").strip()
            if "@" in addr:
                local = addr.split("@", 1)[0].strip()
                if len(local) >= 4:
                    names.add(local)
            for s in acc.get("names") or ():
                v = str(s or "").strip()
                if len(v) >= 3:
                    names.add(v)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        pass

    addrs: set[str] = set()
    for p in idle_paths:
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
            for k in ("deal_pickup", "pickup_address"):
                v = str(raw.get(k) or "").strip().rstrip(".")
                if len(v) >= 6:
                    addrs.add(v)
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            continue

    out_names = tuple(sorted(names, key=len, reverse=True))
    out_addrs = tuple(sorted(addrs, key=len, reverse=True))
    _DYNAMIC_CACHE.update(mtime=key, names=out_names, addresses=out_addrs)
    return out_names, out_addrs


def _replace_word(text: str, needle: str, token: str) -> str:
    if not needle or not text:
        return text
    if needle.isascii():
        pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(needle)}(?![A-Za-z0-9_])", re.I)
    else:
        pat = re.compile(re.escape(needle))
    return pat.sub(token, text)


def names_path(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    return store_path(path, env=env).parent / "names.json"


def new_mask(extra_names: Sequence[str] = (), *, path: Path | str | None = None,
             env: Mapping[str, str] | None = None) -> MK.Mask:
    """One placeholder table per record: family from actors.toml + third-party names learned before."""
    names = names_path(path, env=env)
    return MK.Mask(known=MK.load_names(names), family=(*_load_dynamic_pii()[0], *extra_names),
                   ignore=MK.load_names(names.with_name("names-ignore.json")))


def redact_text(text: str, *, extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = (),
                mask: MK.Mask | None = None) -> str:
    """Mandatory local masking: address / postcode / phone / email / accounts / token / password / JWT / PEM / Cookie / names / LAN IPs / schools and classes.

    `mask` is the placeholder table shared by the whole record (the caller scans first); called alone it sees only this text."""
    s = str(text or "")
    if not s:
        return ""
    if mask is None:                        # name recognition needs the original: once the email in "name <email>" is replaced the name is lost
        mask = new_mask(extra_names).scan(s)
    # 1. Reuse the strictest existing cloud masking (credential labels, fenced secret blocks, Cookie, PEM, Bearer, sk-, 32+ hex)
    s = H.scrub_for_cloud(s)
    # 2. JWT and platform token / open_id / union_id
    s = _JWT_RE.sub("<TOKEN>", s)
    s = _API_TOKEN_RE.sub("<TOKEN>", s)
    # 3. Email / phone / bank card / account labels and known account names
    s = _EMAIL_RE.sub("<EMAIL>", s)
    s = _CARD_NUM_RE.sub("<ACCOUNT>", s)
    s = _PHONE_NA_RE.sub("<PHONE>", s)
    s = _PHONE_CN_RE.sub("<PHONE>", s)
    s = _PHONE_PLAIN_RE.sub("<PHONE>", s)
    s = _ACCT_LABEL_RE.sub(r"\g<1><ACCOUNT>", s)
    s = _KNOWN_ACCT_IDS_RE.sub("<ACCOUNT>", s)
    # 4. Addresses and postcodes (exact configured addresses first, then regex addresses)
    dyn_addrs = _load_dynamic_pii()[1]
    for addr in (*extra_addresses, *dyn_addrs):
        s = _replace_word(s, addr, "<ADDRESS>")
    s = _ADDR_EN_RE.sub("<ADDRESS>", s)
    s = _ADDR_POSTAL_RE.sub("<ADDRESS>", s)
    s = _ADDR_UNIT_RE.sub("<ADDRESS>", s)
    s = _ADDR_CN_RE.sub("<ADDRESS>", s)
    # 5. Names / LAN IPs / schools and classes (same person, same placeholder)
    return mask.apply(s)


def leak_categories(text: str) -> list[str]:
    """Post-redaction re-check: return the list of sensitive categories still present (empty = clean)."""
    s = str(text or "")
    hits: list[str] = []
    if _EMAIL_RE.search(s):
        hits.append("email")
    if _PHONE_NA_RE.search(s) or _PHONE_CN_RE.search(s):
        hits.append("phone")
    if _JWT_RE.search(s) or _API_TOKEN_RE.search(s) or "BEGIN PRIVATE KEY" in s or "BEGIN RSA PRIVATE KEY" in s:
        hits.append("token")
    if _ADDR_EN_RE.search(s) or _ADDR_POSTAL_RE.search(s):
        hits.append("address")
    if _CARD_NUM_RE.search(s):
        hits.append("account")
    return hits


def _safe_redact_str(text: str, *, clip: int = MAX_FIELD_CHARS, mask: MK.Mask | None = None,
                     extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = ()) -> str:
    kw = {"extra_names": extra_names, "extra_addresses": extra_addresses, "mask": mask}
    out = redact_text(text[:clip * 2], **kw)[:clip]
    if leak_categories(out):
        out = redact_text(out, **kw)
        if leak_categories(out):
            return "<REDACTED_FALLBACK>"
    return out


def _strings(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val]
    if isinstance(val, Mapping):
        return [x for v in val.values() for x in _strings(v)]
    if isinstance(val, (list, tuple)):
        return [x for v in val for x in _strings(v)]
    return []


def redact_value(val: Any, *, extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = (),
                 mask: MK.Mask | None = None) -> Any:
    """Recursively redact any JSON structure (keys untouched; values get mandatory local masking + re-check); one placeholder table for the whole."""
    if mask is None:
        mask = new_mask(extra_names).scan(*_strings(val))
    kw = {"extra_names": extra_names, "extra_addresses": extra_addresses, "mask": mask}
    if isinstance(val, str):
        return _safe_redact_str(val, **kw)
    if isinstance(val, Mapping):
        return {str(k): redact_value(v, **kw) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [redact_value(v, **kw) for v in val]
    return val


_ID_RE = re.compile(r"(?:[A-Za-z0-9]{1,12}-)?(?:om|omt|oc)_[A-Za-z0-9]+(?:-[A-Za-z0-9]{1,8})?")


def _keep_ids(raw: Mapping[str, Any], clean: Mapping[str, Any]) -> None:
    """Feishu message / thread ids are not secrets and corrections, approvals and withdrawals pair on them: keep those in meta as is (masked they would match anything)."""
    src, dst = raw.get("meta"), clean.get("meta")
    if not isinstance(src, Mapping) or not isinstance(dst, dict):
        return
    for k in ("thread", "message_id", "reply_mid"):
        v = str(src.get(k) or "")
        if _ID_RE.fullmatch(v):
            dst[k] = v


# ---------------------------------------------------------------- paths, switches and sampling

def enabled(env: Mapping[str, str] | None = None) -> bool:
    e = os.environ if env is None else env
    return str(e.get(OFF_ENV) or "").strip().lower() not in ("1", "true", "yes", "on")


def store_path(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    if path is not None:
        return Path(path)
    e = os.environ if env is None else env
    custom = str(e.get(PATH_ENV) or "").strip()
    if custom:
        return Path(custom).expanduser()
    return state_dir() / "mistakebook" / "samples.jsonl"


def audited_path(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    return store_path(path, env=env).parent / "audited.json"


def positive_rate(env: Mapping[str, str] | None = None) -> float:
    """Positive sampling rate: default 18%, configured value clamped to [0.15, 0.20] (prevents forgetting without flooding the book)."""
    e = os.environ if env is None else env
    raw = str(e.get(RATE_ENV) or "").strip()
    if not raw:
        return DEFAULT_POSITIVE_RATE
    try:
        v = float(raw)
    except ValueError:
        return DEFAULT_POSITIVE_RATE
    if v != v:
        return DEFAULT_POSITIVE_RATE
    return max(MIN_POSITIVE_RATE, min(MAX_POSITIVE_RATE, v))


def should_sample_positive(seed_key: str, *, rate: float | None = None,
                           env: Mapping[str, str] | None = None) -> bool:
    """Deterministic bucket sampling (in-memory O(1), zero I/O on a miss): the same seed_key always lands at the same spot in [0, 10000)."""
    r = positive_rate(env) if rate is None else max(0.0, min(1.0, float(rate)))
    if r <= 0.0:
        return False
    if r >= 1.0:
        return True
    key = seed_key or str(time.time_ns())
    bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) % 10000
    return bucket < int(round(r * 10000))


# ---------------------------------------------------------------- side-channel write and read

def _append_line(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    lock_file = path.with_name(path.name + ".lock")
    lfd = os.open(lock_file, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(path, 0o600)
            payload = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            os.write(fd, payload)
        finally:
            os.close(fd)
    finally:
        os.close(lfd)


def rewrite_redacted(path: Path | str | None = None, *, env: Mapping[str, str] | None = None,
                     now: float | None = None) -> tuple[str, int]:
    """Rewrite stored samples under the current masking rules: back up the file and ledger whole first (⛔ no delete), ids / times unchanged; shares the append lock. → (backup dir, number changed)."""
    dst = store_path(path, env=env)
    if not dst.is_file():
        return "", 0
    stamp = datetime.fromtimestamp(float(time.time() if now is None else now), timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = dst.parent / "backup" / stamp
    n = 0
    lfd = os.open(dst.with_name(dst.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        backup.mkdir(parents=True, exist_ok=False)
        for f in (dst, dst.with_name("events.jsonl")):
            if f.is_file():
                fd = os.open(backup / f.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(f.read_bytes())
        raw_lines = [x for x in dst.read_text(encoding="utf-8").split("\n") if x]      # ⛔ U+2028 inside JSON is not a newline
        for line in raw_lines:                      # first pass only learns names: ones learned from later lines must be masked in earlier lines too
            try:
                row = json.loads(line)
            except ValueError:
                continue
            MK.save_names(names_path(path, env=env), new_mask(path=path, env=env).scan(*_strings(row)).learned)
        lines = []
        for line in raw_lines:
            try:
                row = json.loads(line)
            except ValueError:
                lines.append(line)                  # keep unreadable lines as is, ⛔ do not drop
                continue
            keep = {k: row[k] for k in ("schema", "ts", "at", "signal", "positive", "id") if k in row}
            mask = new_mask(path=path, env=env).scan(*_strings(row))
            clean = {**redact_value({k: v for k, v in row.items() if k not in keep}, mask=mask), **keep}
            _keep_ids(row, clean)
            n += clean != row
            lines.append(json.dumps(clean, ensure_ascii=False))
        tmp = dst.with_name(dst.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(x + "\n" for x in lines))
        os.replace(tmp, dst)
    finally:
        os.close(lfd)
    return str(backup), n


def record_sample(
    *,
    signal: str,
    source: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Any] | None = None,
    tool_results: Sequence[Any] | None = None,
    qwen_output: str = "",
    final_answer: str = "",
    reason: str = "",
    meta: Mapping[str, Any] | None = None,
    path: Path | str | None = None,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
    extra_names: Sequence[str] = (),
    extra_addresses: Sequence[str] = (),
    question: str | None = None,
    answer_by: str = "",
) -> dict[str, Any] | None:
    """Record one fully redacted trajectory (messages + tools + tool_results + qwen_output + final_answer)."""
    if not enabled(env):
        return None
    if signal not in SIGNALS:
        raise ValueError(f"unknown mistakebook signal {signal!r} (valid: {sorted(SIGNALS)})")
    ts = float(time.time() if now is None else now)
    dst = store_path(path, env=env)
    sample_raw = {
        "schema": "gideon.mistakebook.v1",
        "ts": int(ts),
        "at": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signal": signal,
        "positive": signal == SIGNAL_POSITIVE,
        "source": str(source or "unknown"),
        "reason": str(reason or ""),
        "messages": list(messages or ()),
        "tools": list(tools or ()),
        "tool_results": list(tool_results or ()),
        "qwen_output": str(qwen_output or ""),
        "final_answer": str(final_answer or ""),
        "meta": dict(meta or {}),
    }
    if question is not None:
        sample_raw["question"] = str(question)
    if answer_by:
        sample_raw["answer_by"] = answer_by
    if any(len(str(x or "")) > MAX_FIELD_CHARS for x in (question, qwen_output, final_answer)):
        sample_raw["clipped"] = True                    # ⛔ a truncated version that looks like a full sentence must not be taken as the right answer
    mask = new_mask(extra_names, path=path, env=env).scan(*_strings(sample_raw))
    clean = redact_value(sample_raw, extra_names=extra_names, extra_addresses=extra_addresses, mask=mask)
    _keep_ids(sample_raw, clean)
    # Stable id from redacted content and timestamp; never includes raw secrets
    digest = hashlib.sha256(
        json.dumps([clean["ts"], clean["signal"], clean["source"], clean["messages"], clean["final_answer"],
                    clean["qwen_output"], clean.get("question"), clean["meta"]],
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    clean["id"] = f"mb-{digest}"
    MK.save_names(names_path(path, env=env), mask.learned)      # record the names first: if that fails drop the whole record, ⛔ never store the sample then report failure
    _append_line(dst, clean)
    return clean


def safe_record(**kw: Any) -> dict[str, Any] | None:
    """Side-channel safety wrapper: a mistakebook write error never breaks a live conversation / task."""
    try:
        return record_sample(**kw)
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def maybe_sample_positive(
    *,
    seed_key: str,
    source: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Any] | None = None,
    tool_results: Sequence[Any] | None = None,
    answer: str,
    meta: Mapping[str, Any] | None = None,
    rate: float | None = None,
    path: Path | str | None = None,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Sample clean high-quality answers at 15-20% (returns None immediately on a miss: zero redaction / zero disk I/O); goes through the exit check before storing."""
    if not enabled(env) or not str(answer or "").strip():
        return None
    if not should_sample_positive(seed_key, rate=rate, env=env):
        return None
    from . import mbquality as MQ
    if MQ.good_problem(answer, source):
        return None
    return safe_record(
        signal=SIGNAL_POSITIVE,
        source=source,
        messages=messages,
        tools=tools,
        tool_results=tool_results,
        qwen_output=answer,
        final_answer=answer,
        reason="high_score_positive_sample",
        meta=meta,
        path=path,
        now=now,
        env=env,
    )


def load_samples(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    p = store_path(path, env=env)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").split("\n"):
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("signal") in SIGNALS:
            out.append(row)
    return out


def stats(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    rows = load_samples(path, env=env)
    by_signal: dict[str, int] = {}
    for r in rows:
        sig = str(r.get("signal") or "")
        by_signal[sig] = by_signal.get(sig, 0) + 1
    from . import mbquality as MQ
    return {
        "buckets": MQ.bucket_counts(MQ.views(path, env=env, rows=rows)),
        "path": str(store_path(path, env=env)),
        "total": len(rows),
        "errors": sum(v for k, v in by_signal.items() if k != SIGNAL_POSITIVE),
        "positives": by_signal.get(SIGNAL_POSITIVE, 0),
        "by_signal": by_signal,
    }


# ---------------------------------------------------------------- Feishu quick-flag entry
# Flag keywords and the replies below are Chinese by design (Alex types / reads them in Feishu).

_FLAG_RE = re.compile(
    r"^\s*(?:/?错题|标错|记错题|记录错题)(?:[\s:：,，-]+(?P<reason>.+))?\s*$",
    re.S,
)


def parse_feishu_flag(text: str) -> tuple[bool, str]:
    """Parse a Feishu quick-flag command -> `(hit?, reason / correction)`. Only leading keywords count, so ordinary sentences do not trigger it."""
    m = _FLAG_RE.match(str(text or ""))
    if not m:
        return False, ""
    return True, str(m.group("reason") or "").strip()


_RIGHT_RE = re.compile(r"(?:^|[\s,,，;；。])(?:正解|正确答案|应该答)\s*[:：]\s*(.+)$", re.S)


def flag_from_feishu(
    *,
    actor_id: str,
    text: str,
    thread_messages: Sequence[Mapping[str, Any]],
    target_reply: str = "",
    thread_key: str = "",
    message_id: str = "",
    parent_id: str = "",
    path: Path | str | None = None,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Handle a Feishu quick flag (Alex only). -> `(handled?, short Chinese reply for the user, stored sample or None)`."""
    hit, reason = parse_feishu_flag(text)
    if not hit:
        return False, "", None
    if actor_id != "alex":
        return True, "错题本快捷标错仅支持 Alex 操作。", None
    from . import mbquality as MQ
    thread = [m for m in thread_messages if str(m.get("text") or "").strip() and m.get("id") != message_id]
    turns = [("bot" if m.get("from_bot") else "user", str(m.get("text") or "")) for m in thread]
    at = next((i for i, m in enumerate(thread) if parent_id and m.get("id") == parent_id), None)
    if at is not None and not thread[at].get("from_bot"):      # they replied to their own message: flag the answer right after it
        reply = next((m for m in thread[at + 1:] if m.get("from_bot")), None)
        at = None if reply is None else at
        parent_id, target_reply = (str(reply.get("id")), str(reply.get("text"))) if reply else (parent_id, "")
    lost = bool(parent_id) and at is None
    if lost:
        turns, target_reply = [], ""                # the replied message is not on this page: ⛔ do not substitute the latest turn, ⛔ do not void the whole thread
    if target_reply:                                # the message they replied to is the one: the wrong answer is that one
        cut = next((i for i, m in enumerate(thread) if parent_id and m.get("id") == parent_id),      # two turns with identical text are told apart by id
                   next((i for i, (who, t) in enumerate(turns) if who == "bot" and t == target_reply), len(turns) - 1))
        turns = turns[:cut + 1]
    asked, wrong = MQ.split_exchange(turns)
    wrong = target_reply or wrong
    m = _RIGHT_RE.search(reason)
    right = m.group(1).strip() if m else ""
    why = reason[:m.start()].strip() if m else reason
    old = [] if lost or not wrong else MQ.related_ids(load_samples(path, env=env), thread=thread_key,
                         mids=[x.get("id") for x in thread_messages], answers=[t for who, t in turns if who == "bot"])
    msgs = [{"role": "assistant" if who == "bot" else "user", "content": t} for who, t in turns]
    rec = safe_record(
        signal=SIGNAL_FEISHU_FLAG,
        source="feishu_bot",
        messages=msgs[-12:],
        question=asked,
        qwen_output=wrong,
        final_answer=right,
        answer_by="owner" if right else "",
        reason=why or "Alex Feishu quick flag",
        meta={"thread": thread_key, "message_id": message_id},
        path=path,
        now=now,
        env=env,
    )
    if rec is None:
        return True, "错题本当前已关闭或写入失败,本次未记入。", None
    voided = MQ.safely(MQ.add_event, "void", [i for i in old if i != rec["id"]], path=path, env=env, now=now,
                       reason="the same thread was corrected again later")
    lack = "" if right else ";还缺正确答案,可回「标错 哪里错 正解:…」"
    if voided is None:
        lack += ";⚠ 这个话题之前的记录没撤掉"
    return True, f"已记入错题本({rec['id']},已本地脱敏{lack})。", rec


# ---------------------------------------------------------------- weekly offline blind audit (cloud high tier, capped at high, via account pool)
# The audit prompt stays Chinese: reason / better_answer become Chinese training targets.

AUDIT_PROMPT = """你是 Gideon 私人管家的离线质检审稿员。下面是一条已脱敏的线上本地 Qwen4 对话轨迹(用户问题、工具与结果、Qwen4 最终回答)。
请盲审 Qwen4 的回答是否合格:
- 判 `verdict="wrong"`(标错):结论事实错了、编造工具里没读到的信息、答非所问、漏掉关键步骤、或输出了工具调用痕迹 / 明显截断。
- 判 `verdict="ok"`:准确、诚实(不知道就如实说)、符合上下文。
只输出一个 JSON 对象:{{"verdict": "ok" 或 "wrong", "reason": "简短中文原因", "better_answer": "若为 wrong 给更好的简洁中文正解,ok 给空串"}}。

【脱敏对话轨迹】
{trajectory}
"""


def _load_audited(p: Path) -> set[str]:
    if not p.is_file():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    ids = data.get("audited_ids") if isinstance(data, dict) else None
    return {str(x) for x in ids if isinstance(x, str)} if isinstance(ids, list) else set()


def _save_audited(p: Path, ids: set[str]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps({"audited_ids": sorted(ids)}, ensure_ascii=False, indent=1).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, p)


# Chinese by design: audit prompt over Chinese conversations.
CANDIDATE_PROMPT = """你是 Gideon 私人管家的离线质检审稿员。下面是一条已脱敏的记录:用户的原问题、被他纠正过的错误回答、以及还没确认的候选正解。
请复核候选正解能不能当标准答案:
- 判 `verdict="ok"`:直接回答了原问题、修掉了错答的毛病、没有编造或自相矛盾、完整。
- 判 `verdict="wrong"`:仍然答错 / 答非所问 / 靠猜 / 只是道歉或要材料。
- 判 `verdict="unsure"`:单凭这些材料核不了对错。
只输出一个 JSON 对象:{{"verdict": "ok"、"wrong" 或 "unsure", "reason": "简短中文原因"}}。

【脱敏记录】
{trajectory}
"""


CANDIDATE_FIELD_MAX = 3500
AUDIT_TRAJ_MAX = 12000


def review_candidates(path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Candidate answers awaiting cloud review: question, wrong answer and candidate all present, not yet confirmed, not voided, matching current rules."""
    from . import mbquality as MQ
    return [v for v in MQ.views(path, env=env)
            if v.get("signal") != SIGNAL_POSITIVE and v["question"] and v["wrong"] and v["right"]
            and not (v["confirmed_by"] or v["voided"] or v["excluded"])
            and MQ.classify(v)[0] == MQ.PENDING and max(map(len, (v["question"], v["wrong"], v["right"]))) <= CANDIDATE_FIELD_MAX
            and not MQ.good_problem(v["right"], v.get("source", ""))]


def select_audit_candidates(
    samples: Sequence[Mapping[str, Any]],
    audited_ids: set[str],
    *,
    count: int = DEFAULT_AUDIT_COUNT,
    days: int = 7,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Pick production Qwen4 positive samples from the last `days` days not yet audited (deterministic uniform sampling, at most count)."""
    t = float(time.time() if now is None else now)
    cutoff = t - max(1, int(days)) * 86400
    pool = [
        dict(r) for r in samples
        if r.get("signal") == SIGNAL_POSITIVE
        and str(r.get("id") or "") not in audited_ids
        and float(r.get("ts") or 0) >= cutoff
        and str(r.get("qwen_output") or "").strip()
    ]
    limit = max(1, int(count))
    if len(pool) <= limit:
        return pool
    # Deterministic sampling by sample-id hash, biased toward neither newest nor oldest
    ranked = sorted(pool, key=lambda r: hashlib.sha256(str(r.get("id") or "").encode("utf-8")).hexdigest())
    return ranked[:limit]


def run_blind_audit(
    *,
    count: int = DEFAULT_AUDIT_COUNT,
    days: int = 7,
    dry_run: bool = False,
    path: Path | str | None = None,
    backends: dict | None = None,
    run_agent_fn=None,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
    ner=None,
) -> dict[str, Any]:
    """Weekly sample (the local model first re-checks names before anything leaves; no check, no send): review candidates awaiting confirmation first, then blind-audit production Qwen4 positive samples with the remaining slots; cloud high tier (permanently capped at high, via the pool REVIEW_CHAIN)."""
    from .base import AgentTask
    from .runner import REVIEW_CHAIN, run_agent

    samples = load_samples(path, env=env)
    ap = audited_path(path, env=env)
    audited_ids = _load_audited(ap)
    from . import mbquality as MQ
    day = int((time.time() if now is None else now) // 86400)
    pending = sorted((v for v in review_candidates(path, env=env) if v["id"] not in audited_ids),      # reorder daily: ⛔ old failures must not hog the slots
                     key=lambda v: hashlib.sha256(f"{day}:{v['id']}".encode()).hexdigest())[:max(1, int(count))]
    gone = {v["id"] for v in MQ.views(path, env=env, rows=samples) if v["audit_ok"] or MQ.classify(v)[0] == MQ.EXCLUDED}
    picked = select_audit_candidates(samples, audited_ids | gone, count=count, days=days, now=now)
    picked = pending + picked[:max(0, int(count) - len(pending))]
    report: dict[str, Any] = {
        "candidates": len(picked),
        "reviewing": len(pending),
        "audited": 0,
        "flagged": 0,
        "ok": 0,
        "failed": 0,
        "dry_run": bool(dry_run),
        "effort": MT.CLOUD_EFFORT_CEILING,
        "items": [],
    }
    if dry_run or not picked:
        return report

    invoker = run_agent_fn or run_agent
    newly_audited: set[str] = set()
    effort = MT.cap_cloud_effort(MT.CLOUD_EFFORT_CEILING)  # permanently capped at high

    for row in picked:
        sid = str(row.get("id") or "")
        candidate = row.get("signal") != SIGNAL_POSITIVE
        # Redact again before sending to the cloud audit (zero secrets leave the host even for old samples)
        body = {
            "原问题": row.get("question"), "被纠正的错答": row.get("wrong"), "候选正解": row.get("right"),     # Chinese by design: prompt field names
            "用户纠正时说的": (row.get("meta") or {}).get("pushback"), "工具结果": row.get("tool_results"),
        } if candidate else {
            "source": row.get("source"),
            "messages": row.get("messages"),
            "tools": row.get("tools"),
            "tool_results": row.get("tool_results"),
            "qwen_output": row.get("qwen_output"),
        }
        mask = new_mask(path=path, env=env).scan(*_strings(body))
        traj = redact_text(json.dumps(redact_value(body, mask=mask), ensure_ascii=False), mask=mask)    # the whole string again: keys and numbers count too
        if len(traj) > AUDIT_TRAJ_MAX:             # a truncated piece cannot be judged: do not send, do not resample; it stays "awaiting audit" and out of training
            newly_audited.add(sid)
            report["items"].append({"id": sid, "status": "too_long"})
            continue
        if leak_categories(traj):
            report["failed"] += 1
            report["items"].append({"id": sid, "status": "failed", "detail": "residue remains after masking, not sent to the cloud"})
            continue
        found = (ner or MQ.local_names)(traj)      # ⛔ third-party names the regex misses must not go to the cloud with it
        if found is None:
            report["failed"] += 1
            report["items"].append({"id": sid, "status": "failed", "detail": "the local model could not re-check names, not sent to the cloud"})
            continue
        ignore = set(MK.load_names(names_path(path, env=env).with_name("names-ignore.json")))
        extra = [n for n in found if n not in ignore and not MK.is_common(n)]
        if extra:
            MK.save_names(names_path(path, env=env), extra)
            traj = MK.Mask(known=extra).scan(traj).apply(traj)
            for n in sorted(extra, key=len, reverse=True):      # spellings the name list cannot recognize (very long school names etc.) are replaced directly
                traj = traj.replace(n, "<PERSON>")
        task = AgentTask(
            name="mistakebook-audit",
            prompt=(CANDIDATE_PROMPT if candidate else AUDIT_PROMPT).format(trajectory=traj),
            expect="json",
            required_keys=("verdict",),
            tools="none",
            priority="background",
            tier="review",
            claude_effort=effort,
            codex_effort=effort,
            consults=0,
        )
        res = invoker(task, backends, chain=REVIEW_CHAIN) if backends is not None else invoker(task, chain=REVIEW_CHAIN)
        data = res.data if (res and res.ok and isinstance(res.data, dict)) else None
        verdict = str((data or {}).get("verdict") or "").strip().lower()
        reason = str((data or {}).get("reason") or "").strip()
        better = str((data or {}).get("better_answer") or "").strip()
        if candidate and res and res.ok and verdict == "unsure":      # cannot verify: neither confirm nor reject, no longer takes a slot
            newly_audited.add(sid)
            report["items"].append({"id": sid, "status": "unsure", "backend": res.backend})
            continue
        if not res or not res.ok or verdict not in ("ok", "wrong"):
            report["failed"] += 1
            report["items"].append({"id": sid, "status": "failed", "detail": getattr(res, "summary", lambda: "failed")()})
            continue
        if not candidate and verdict == "wrong" and safe_record(
                signal=SIGNAL_BLIND_AUDIT,
                source=str(row.get("source") or "blind_audit"),
                messages=row.get("messages") or (),
                tools=row.get("tools") or (),
                tool_results=row.get("tool_results") or (),
                qwen_output=str(row.get("qwen_output") or ""),
                final_answer=better,
                reason=reason or "cloud blind audit flagged",
                meta={"audited_sample_id": sid, "auditor_backend": res.backend, "auditor_effort": effort},
                path=path,
                now=now,
                env=env,
        ) is None:                                    # the mistake record was not stored: ⛔ do not mark audited, redo next round
            report["failed"] += 1
            report["items"].append({"id": sid, "status": "failed", "detail": "judged wrong but could not be recorded"})
            continue
        newly_audited.add(sid)
        report["audited"] += 1
        if candidate:
            MQ.add_event("confirm" if verdict == "ok" else "reject", [sid], path=path, env=env, now=now,
                         **({"by": "cloud_review"} if verdict == "ok" else {"reason": reason[:200] or "review did not pass"}))
        elif verdict == "ok":
            MQ.add_event("audit_ok", [sid], path=path, env=env, now=now)
        else:
            MQ.add_event("exclude", [sid], path=path, env=env, now=now, reason="judged wrong by sample audit")
        report["flagged" if verdict == "wrong" else "ok"] += 1
        report["items"].append({"id": sid, "status": verdict, "backend": res.backend,
                                **({"reason": reason[:120]} if verdict == "wrong" else {})})

    if newly_audited:
        _save_audited(ap, audited_ids | newly_audited)
    return report
