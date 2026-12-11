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


def redact_text(text: str, *, extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = ()) -> str:
    """Mandatory local masking: address / postcode / phone / email / real names / accounts / token / password / JWT / PEM / Cookie."""
    s = str(text or "")
    if not s:
        return ""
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
    dyn_names, dyn_addrs = _load_dynamic_pii()
    for addr in (*extra_addresses, *dyn_addrs):
        s = _replace_word(s, addr, "<ADDRESS>")
    s = _ADDR_EN_RE.sub("<ADDRESS>", s)
    s = _ADDR_POSTAL_RE.sub("<ADDRESS>", s)
    s = _ADDR_UNIT_RE.sub("<ADDRESS>", s)
    s = _ADDR_CN_RE.sub("<ADDRESS>", s)
    # 5. Real names (longest first, so "Sam Lee" is not half-masked)
    for name in sorted({*dyn_names, *extra_names}, key=len, reverse=True):
        s = _replace_word(s, name, "<PERSON>")
    return s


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


def _safe_redact_str(text: str, *, clip: int = MAX_FIELD_CHARS,
                     extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = ()) -> str:
    out = redact_text(text[:clip * 2], extra_names=extra_names, extra_addresses=extra_addresses)[:clip]
    if leak_categories(out):
        out = redact_text(out, extra_names=extra_names, extra_addresses=extra_addresses)
        if leak_categories(out):
            return "<REDACTED_FALLBACK>"
    return out


def redact_value(val: Any, *, extra_names: Sequence[str] = (), extra_addresses: Sequence[str] = ()) -> Any:
    """Recursively redact any JSON structure (keys untouched; values get mandatory local masking + re-check)."""
    if isinstance(val, str):
        return _safe_redact_str(val, extra_names=extra_names, extra_addresses=extra_addresses)
    if isinstance(val, Mapping):
        return {str(k): redact_value(v, extra_names=extra_names, extra_addresses=extra_addresses)
                for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [redact_value(v, extra_names=extra_names, extra_addresses=extra_addresses) for v in val]
    return val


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
    clean = redact_value(sample_raw, extra_names=extra_names, extra_addresses=extra_addresses)
    # Stable id from redacted content and timestamp; never includes raw secrets
    digest = hashlib.sha256(
        json.dumps([clean["ts"], clean["signal"], clean["source"], clean["messages"], clean["final_answer"]],
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    clean["id"] = f"mb-{digest}"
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
    """Sample clean high-quality answers at 15-20% (returns None immediately on a miss: zero redaction / zero disk I/O)."""
    if not enabled(env) or not str(answer or "").strip():
        return None
    if not should_sample_positive(seed_key, rate=rate, env=env):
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
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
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
    return {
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


def flag_from_feishu(
    *,
    actor_id: str,
    text: str,
    thread_messages: Sequence[Mapping[str, Any]],
    target_reply: str = "",
    thread_key: str = "",
    message_id: str = "",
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
    msgs = [
        {"role": "assistant" if m.get("from_bot") else "user", "content": str(m.get("text") or "")}
        for m in thread_messages
        if str(m.get("text") or "").strip()
    ]
    qwen_out = target_reply
    if not qwen_out:
        for m in reversed(msgs):
            if m["role"] == "assistant":
                qwen_out = m["content"]
                break
    rec = safe_record(
        signal=SIGNAL_FEISHU_FLAG,
        source="feishu_bot",
        messages=msgs[-12:],
        qwen_output=qwen_out,
        final_answer=reason,
        reason=reason or "Alex Feishu quick flag",
        meta={"thread": thread_key, "message_id": message_id},
        path=path,
        now=now,
        env=env,
    )
    if rec is None:
        return True, "错题本当前已关闭或写入失败，本次未记入。", None
    return True, f"已记入错题本（{rec['id']}，已本地脱敏）。", rec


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
) -> dict[str, Any]:
    """Weekly sample of 10-15 production Qwen4 answers blind-audited offline by a cloud high tier (permanently capped at high, via the pool REVIEW_CHAIN)."""
    from .base import AgentTask
    from .runner import REVIEW_CHAIN, run_agent

    samples = load_samples(path, env=env)
    ap = audited_path(path, env=env)
    audited_ids = _load_audited(ap)
    picked = select_audit_candidates(samples, audited_ids, count=count, days=days, now=now)
    report: dict[str, Any] = {
        "candidates": len(picked),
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
        # Redact again before sending to the cloud audit (zero secrets leave the host even for old samples)
        traj = json.dumps(redact_value({
            "source": row.get("source"),
            "messages": row.get("messages"),
            "tools": row.get("tools"),
            "tool_results": row.get("tool_results"),
            "qwen_output": row.get("qwen_output"),
        }), ensure_ascii=False)[:10000]
        task = AgentTask(
            name="mistakebook-audit",
            prompt=AUDIT_PROMPT.format(trajectory=traj),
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
        if not res or not res.ok or verdict not in ("ok", "wrong"):
            report["failed"] += 1
            report["items"].append({"id": sid, "status": "failed", "detail": getattr(res, "summary", lambda: "failed")()})
            continue
        newly_audited.add(sid)
        report["audited"] += 1
        if verdict == "wrong":
            report["flagged"] += 1
            safe_record(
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
            )
            report["items"].append({"id": sid, "status": "wrong", "backend": res.backend, "reason": reason[:120]})
        else:
            report["ok"] += 1
            report["items"].append({"id": sid, "status": "ok", "backend": res.backend})

    if newly_audited:
        _save_audited(ap, audited_ids | newly_audited)
    return report
