# -*- coding: utf-8 -*-
"""Embedding client for semantic knowledge-card search: the local model host's qwen-proxy /v1/embeddings
(OpenAI-compatible, Qwen3-Embedding-0.6B, dim 1024), reusing gateway.toml's base_url and the gideon key. Stdlib only;
does not import the dev harness.

Any unavailability (not configured / timeout / non-200 / bad format) raises EmbedUnavailable and the caller falls
back to keyword-only, ⛔ never surfaced to the user as an error. Card vectors are cached by text sha256 in
<state dir>/embeddings.json, so unchanged cards are not re-embedded.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import urllib.parse
from pathlib import Path
from typing import Callable

from gideon.gateway import llm

BATCH = 16      # measured: the proxy returns 400 for 64 inputs per call; 16 is stable
MODEL = "Qwen3-Embedding-0.6B"
Embedder = Callable[[list[str]], list[list[float]]]


class EmbedUnavailable(RuntimeError):
    pass


def cache_path() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "embeddings.json"


def http_embedder(cfg: "llm.LLMConfig | None" = None, model: str = "", timeout: float = 0) -> Embedder:
    """timeout > 0 = max wait per network operation (for call sites where someone is waiting); default max(configured, 30)."""
    def run(texts: list[str]) -> list[list[float]]:
        try:
            c = cfg or llm.LLMConfig.load()
            key = c.api_key()
            u = urllib.parse.urlsplit(c.base_url + "/embeddings")
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(u.hostname, u.port, timeout=timeout or max(c.timeout_sec, 30))
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = "Bearer " + key
            try:
                conn.request("POST", u.path, body=json.dumps({"model": model or MODEL, "input": texts}).encode(),
                             headers=headers)
                r = conn.getresponse()
                if r.status != 200:
                    raise EmbedUnavailable(f"embeddings HTTP {r.status}")
                data = json.loads(r.read())["data"]
            finally:
                conn.close()
            vecs = [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
            if len(vecs) != len(texts) or not all(vecs):
                raise EmbedUnavailable("embeddings returned the wrong number of vectors")
            return vecs
        except EmbedUnavailable:
            raise
        except Exception as e:      # missing config / network / JSON shape: degrade uniformly
            raise EmbedUnavailable(type(e).__name__) from None
    return run


def cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _h(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def embed_cached(texts: list[str], embedder: Embedder, path: Path | None = None) -> list[list[float]]:
    """Fill missing vectors in batches; cache read/write failures do not affect the result."""
    path = path or cache_path()
    try:
        cache = json.loads(path.read_text())
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    miss = sorted({t for t in texts if _h(t) not in cache})
    for i in range(0, len(miss), BATCH):
        chunk = miss[i:i + BATCH]
        for t, v in zip(chunk, embedder(chunk)):
            cache[_h(t)] = v
    if miss:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cache))
            tmp.replace(path)
        except OSError:
            pass
    return [cache[_h(t)] for t in texts]
