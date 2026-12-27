# -*- coding: utf-8 -*-
"""Qwen client: thin adapter over the `local_llm` `Client` (v0.5.1, pinned by git tag). Config `~/.config/gideon/gateway.toml`:

    base_url = "http://10.0.1.9:18080/v1"     # Friday's local_llm proxy (LAN address only; 127.0.0.1 refused)
    api_key_file = "~/.config/gideon/qwen.key"   # preferred: key file with mode 600 (otherwise refused); the key never goes in this file
    api_key_env = ""                             # fallback: environment variable name
    timeout_sec = 15                             # legacy embeddings path only; generation calls are bounded by per-call budget_s

Every call must carry priority / purpose / budget_s (the library has no defaults); retries happen inside the library within budget_s,
so this layer never wraps its own retries. Thinking tiers are read from server capabilities (`caps.thinking_efforts`), not hard-coded;
each call appends one usage line to Gideon's own log."""
from __future__ import annotations

import json
import os
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..core import turnlock
from .thinking import WORK

CONFIG = Path(os.path.expanduser("~/.config/gideon/gateway.toml"))


class LLMUnavailable(RuntimeError):
    pass


class LLMTruncated(LLMUnavailable):
    """Output hit the token limit with no tool call (partial content discarded). The runner consult loop reads this as "local model looping in its thinking"."""


class LLMRateLimited(LLMUnavailable):
    """Service busy / preempted / temporarily unavailable (library advice=defer_or_fallback): the library already retried within budget_s; degrade immediately."""

    def __init__(self, msg: str, retry_after: str = ""):
        super().__init__(msg)
        self.retry_after = retry_after


@dataclass
class LLMConfig:
    base_url: str
    model: str = ""                   # legacy field: unused for generation (the server pins the model); still read by the legacy embeddings path
    api_key_env: str = ""
    api_key_file: str = ""
    timeout_sec: float = 15           # legacy embeddings path only
    api: str = "local_llm"            # "openai" = any OpenAI-compatible server (gateway/plainclient.py), `model` is then required
    context_window: int = 32768       # only for api = "openai": such a server does not say how much it accepts

    @classmethod
    def load(cls, path: Path | None = None) -> "LLMConfig":
        path = path or CONFIG
        if not path.exists():
            raise LLMUnavailable(f"missing {path}: Qwen gateway not configured")
        d = tomllib.loads(path.read_text(encoding="utf-8"))
        return cls(base_url=d["base_url"].rstrip("/"), model=d.get("model", ""), api_key_env=d.get("api_key_env", ""),
                   api_key_file=d.get("api_key_file", ""), timeout_sec=float(d.get("timeout_sec", 15)),
                   api=d.get("api", "local_llm"), context_window=int(d.get("context_window", 32768)))

    def api_key(self) -> str:
        """Key: api_key_file takes precedence over api_key_env. The file must be mode 600 (looser / unreadable -> LLMUnavailable; the key never appears in the exception)."""
        if self.api_key_file:
            p = Path(os.path.expanduser(self.api_key_file))
            try:
                mode = p.stat().st_mode & 0o777
            except OSError as e:
                raise LLMUnavailable(f"key file not readable: {p} ({type(e).__name__})") from None
            if mode != 0o600:
                raise LLMUnavailable(f"key file mode is {oct(mode)}, must be 0o600; refusing: {p}")
            try:
                return p.read_text(encoding="utf-8").strip()
            except OSError as e:
                raise LLMUnavailable(f"key file could not be read: {p} ({type(e).__name__})") from None
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


PRIORITIES = ("interactive", "background")
DEFAULT_MAX_TOKENS = 4000         # limit for the answer itself; thinking adds THINK_TOKENS[tier] (thinking tokens count toward max_tokens)
#: Thinking tier -> extra tokens. Measured on Friday (Inkling 2 Mini), one email: medium thinking+answer p50≈700 / max ≈930,
#: high p50≈2200 / max ≈3800; with the old Qwen, xhigh capped at 4000 total truncated 39%. Inkling tokenizes the same input 17–29% longer.
THINK_TOKENS = {"medium": 4000, "high": 8000, "xhigh": 16000}
DEFAULT_BUDGET_S = 90.0
CALLER = "gideon"


def usage_log_path() -> Path:
    from ..agents.base import state_dir
    return state_dir() / "llm_usage.jsonl"


def record_usage(row: dict) -> None:
    """Library usage callback: one line per call (caller, purpose, tier, outcome, tokens, latency; no content) appended to Gideon's own log; write failures never affect the call."""
    try:
        p = usage_log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()), **row}, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def make_client(cfg: LLMConfig):
    def key(force: bool = False) -> str:
        try:
            return cfg.api_key()
        except LLMUnavailable:
            return ""
    if cfg.api == "openai":
        from .plainclient import PlainClient
        try:
            return PlainClient(cfg.base_url, cfg.model, key, context_window=cfg.context_window, on_record=record_usage)
        except ValueError as e:
            raise LLMUnavailable(str(e)) from None
    if cfg.api != "local_llm":
        raise LLMUnavailable(f'gateway.toml: api must be "local_llm" or "openai", got {cfg.api!r}')
    try:
        from local_llm.client import Client
    except ImportError:
        raise LLMUnavailable("local_llm not installed: run bin/gideon-venv ensure") from None
    return Client(base_url=cfg.base_url, key=key, caller=CALLER, on_record=record_usage)


def search_client():
    return make_client(LLMConfig.load())      # used by web search (connectors/web.py)


class LocalLLM:
    """`chat(messages, tools, effort=medium) -> message dict` (shape shared by gateway / tool loop / runner), backed by local_llm.Client.
    Failure raises LLMUnavailable; "come back later" (advice=defer_or_fallback) raises LLMRateLimited so callers drop to the next tier.
    Truncated partial content is never returned as success."""

    def __init__(self, cfg: LLMConfig, *, priority: str = "interactive", purpose: str = "gideon.chat",
                 budget_s: float = DEFAULT_BUDGET_S, max_tokens: int = DEFAULT_MAX_TOKENS, client=None,
                 queue_max_s: float = 0.0, sleep=time.sleep, clock=time.monotonic):
        if priority not in PRIORITIES:
            raise ValueError(f"priority must be one of {PRIORITIES}, got {priority!r}")
        self.cfg, self.priority, self.purpose = cfg, priority, purpose
        self.budget_s, self.max_tokens = budget_s, max_tokens
        self.queue_max_s, self._sleep, self._clock = queue_max_s, sleep, clock
        self.client = client if client is not None else make_client(cfg)

    def thinking_for(self, effort: str | None) -> str:
        """Desired thinking tier (none = medium) -> a tier in server caps.thinking_efforts (`thinking.fit`: if unsupported, step down, then
        up, with a warning). Thinking is never off: minimal / low raise ValueError, a server with no tier >= medium raises LLMUnavailable;
        caps unreadable = send the requested tier (chat itself reports the specific reason)."""
        from .thinking import fit, normalize
        want = normalize(effort) or WORK
        try:
            caps = self.client.capabilities().thinking_efforts
        except (RuntimeError, ValueError, OSError):      # caps unreadable: chat itself reports the specific reason
            return want
        try:
            return fit(want, caps)
        except LookupError as e:
            raise LLMUnavailable(f"Qwen unavailable: {e}") from None

    @turnlock.released()          # don't block other threads while waiting for the model (message-queue worker thread)
    def chat(self, messages: list[dict], tools: list[dict], effort: str | None = WORK, *,
             priority: str | None = None, purpose: str | None = None, budget_s: float | None = None,
             queue_max_s: float | None = None, response_format: dict | None = None, catalog: bool = True) -> dict:
        """`response_format` = ask the engine to constrain output to a JSON schema (passed through by local_llm, only without tools; used by
        the runner for structured output). `queue_max_s` = how long this request is willing to queue (seconds, per request; defaults to the
        constructor value, 0 = no queueing). The server only honours the `X-Qwen-Max-Queue-S` header (local_llm sends it per call from
        budget_s; it can only shorten the server limit), so longer queueing is done here by retrying per Retry-After within the deadline;
        still busy at the deadline -> LLMRateLimited, and callers degrade (system: Codex -> Claude; family: keep waiting)."""
        from .capcatalog import inject      # capability catalog injected by code on every Qwen call, not left to the prompt
        if catalog:      # False = read-only family-member tier: the catalog lists out-of-tier capabilities and stored credential names
            messages = inject(messages, tools=bool(tools))     # no tools -> catalog is followed by a "no tools this time" note
        qmax = self.queue_max_s if queue_max_s is None else queue_max_s
        deadline = self._clock() + qmax
        while True:
            try:
                return self._chat_once(messages, tools, effort, priority=priority, purpose=purpose, budget_s=budget_s,
                                       response_format=response_format)
            except LLMRateLimited as e:
                try:
                    wait = min(max(float(e.retry_after or 0), 2.0), 15.0)
                except ValueError:
                    wait = 5.0
                if self._clock() + wait >= deadline:
                    raise
                self._sleep(wait)

    def max_tokens_for(self, messages, tools, thinking: str, base: int | None = None) -> int:
        """Answer limit + the tier's extra THINK_TOKENS, without overflowing the window: the library checks whether input fits in
        "window - max_tokens - margin" (if not, it refuses with context_overflow), so large prompts (Feishu up to ≈53k, audits ≈65k
        tokens) only get what's left of the window; never below self.max_tokens (worst case = previous behaviour). If estimation /
        caps fail -> add the full amount anyway. Trade-off: only the answer limit lets high / xhigh thinking exhaust the budget and
        truncate; adding fully may make the library reject the input. Both outcomes drop to the next tier; we avoid the more
        common one (truncation)."""
        base = self.max_tokens if base is None else base     # base: the call site's own answer limit (search tier 2048), default = constructor's
        want = base + THINK_TOKENS.get(thinking or "", 0)
        if want <= base:
            return base
        try:
            from local_llm.client import context as X
            est, _ = X.message_tokens(messages)
            if tools:
                est += X.estimate_tokens(json.dumps(tools, ensure_ascii=False))
            room = X.input_budget(0, window=int(self.client.capabilities().context_window)) - est
        except (RuntimeError, ValueError, OSError, TypeError, AttributeError):     # can't estimate: add anyway (see above)
            return want
        return max(base, min(want, room))

    def _chat_once(self, messages, tools, effort, *, priority, purpose, budget_s, response_format=None) -> dict:
        thinking = self.thinking_for(effort)
        r = self.client.chat(messages, purpose=purpose or self.purpose, max_tokens=self.max_tokens_for(messages, tools, thinking),
                             budget_s=budget_s or self.budget_s, priority=priority or self.priority,
                             thinking=thinking, tools=tools or None,
                             tool_choice="auto" if tools else None,
                             **({"response_format": response_format} if response_format else {}))
        if not r.ok:
            msg = f"Qwen unavailable: {r.failure}/{r.stop_reason}" + (f" ({r.detail[:120]})" if r.detail else "")
            if r.advice == "defer_or_fallback":
                raise LLMRateLimited(msg, str(r.retry_after_s or ""))
            raise LLMUnavailable(msg)
        if r.truncated and not r.tool_calls:
            raise LLMTruncated("Qwen output truncated at max_tokens (partial content discarded)")
        out: dict = {"role": "assistant", "content": r.text}
        if r.tool_calls:
            out["tool_calls"] = r.tool_calls
        return out


OpenAICompatLLM = LocalLLM          # legacy alias so old callers / tests need not change
