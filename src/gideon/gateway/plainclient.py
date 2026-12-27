# -*- coding: utf-8 -*-
"""Client for any OpenAI-compatible model server (Ollama, LM Studio, llama.cpp, vLLM ...), used when `gateway.toml` says `api = "openai"`.

It offers the two calls `LocalLLM` needs from `local_llm.Client`: `capabilities()` and `chat()`. A plain server has no queue and no
declared thinking tiers, so there is no retry here and `reasoning_effort` is not sent. Failures come back in the result, never as
invented text."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

THINKING = ("medium", "high")      # accepted, not forwarded: whether the model thinks is the server's own setting
BUSY = (429, 502, 503, 504)


@dataclass
class Caps:
    context_window: int
    thinking_efforts: tuple[str, ...] = THINKING


@dataclass
class Result:
    ok: bool
    text: str = ""
    tool_calls: list = field(default_factory=list)
    truncated: bool = False
    failure: str = ""
    stop_reason: str = ""
    detail: str = ""
    advice: str = ""
    retry_after_s: str = ""


class PlainClient:
    def __init__(self, base_url: str, model: str, key: Callable[[], str] = lambda: "", *, context_window: int = 32768,
                 on_record: Callable[[dict], None] | None = None, opener=urllib.request.urlopen):
        if not model:
            raise ValueError('gateway.toml: api = "openai" needs model = "<name on the server>"')
        self.base_url, self.model, self.key = base_url.rstrip("/"), model, key
        self.window, self.on_record, self._open = context_window, on_record, opener

    def capabilities(self) -> Caps:
        return Caps(self.window)

    def chat(self, messages: list[dict], *, purpose: str, max_tokens: int, budget_s: float, priority: str = "", thinking: str = "",
             tools: list | None = None, tool_choice: str | None = None, response_format: dict | None = None) -> Result:
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": False}
        for k, v in (("tools", tools), ("tool_choice", tool_choice), ("response_format", response_format)):
            if v:
                body[k] = v
        headers = {"Content-Type": "application/json"}
        if self.key():
            headers["Authorization"] = "Bearer " + self.key()
        t0 = time.monotonic()
        r = self._send(urllib.request.Request(self.base_url + "/chat/completions", json.dumps(body).encode(), headers), budget_s)
        if self.on_record:
            self.on_record({"purpose": purpose, "model": self.model, "outcome": "ok" if r.ok else r.failure,
                            "latency_ms": int((time.monotonic() - t0) * 1000)})
        return r

    def _send(self, req, budget_s: float) -> Result:
        try:
            with self._open(req, timeout=budget_s) as resp:
                choice = json.load(resp)["choices"][0]
            msg = choice["message"]
            calls = msg.get("tool_calls") or []
            for c in calls:                       # some servers send the arguments as an object instead of JSON text
                if not isinstance(c["function"].get("arguments"), str):
                    c["function"]["arguments"] = json.dumps(c["function"].get("arguments") or {}, ensure_ascii=False)
            return Result(True, text=msg.get("content") or "", tool_calls=calls, truncated=choice.get("finish_reason") == "length",
                          stop_reason=str(choice.get("finish_reason") or ""))
        except urllib.error.HTTPError as e:
            return Result(False, failure="http", stop_reason=str(e.code), detail=e.read(300).decode("utf-8", "replace"),
                          advice="defer_or_fallback" if e.code in BUSY else "", retry_after_s=(e.headers or {}).get("Retry-After") or "")
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as e:
            return Result(False, failure="unreachable" if isinstance(e, OSError) else "bad_reply", stop_reason=type(e).__name__, detail=str(e))
