# -*- coding: utf-8 -*-
"""Third-party adapters (rule code.third-party-via-adapters): one module per library / protocol; business code calls only these stable functions.

Before any adapter is imported, LangSmith / LangChain tracing is forced off (langgraph depends on langsmith; overrides any true in the env):
state holds conversations / questions, ⛔ leaving the machine (rule safety.secrets-stay-on-host). Three layers:
1. tracing switches all false;
2. report endpoints all point at a discard port on loopback — even if code turns tracing on via tracing_context / callbacks, nothing leaves.
   Business code ⛔ import langsmith / langchain* (tests/test_flowgraph.py scans the repo), so the way to enable tracing can't get in;
3. loopback is added to NO_PROXY / no_proxy: with HTTP(S)_PROXY set, requests / httpx go to the proxy even for 127.0.0.1,
   so a body containing conversations would reach the proxy machine first. No env proxy → untouched; only defined variables are extended (both
   present → each separately, case precedence unchanged; neither → set both; set but empty → copy the other first);
   a value that is just `*` (no proxy at all) is left alone — urllib only honours the whole string `*`,
   appending would send other hosts through the proxy again. Blind spot: a proxy set only in macOS system settings (no env var) isn't covered —
   mac is for development only and requests honours the system exception list; production (Linux) has only env vars.
"""
from __future__ import annotations

import os
from collections.abc import MutableMapping

TRACING_ENV = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")
ENDPOINT_ENV = ("LANGSMITH_ENDPOINT", "LANGCHAIN_ENDPOINT")
BLACKHOLE = "http://127.0.0.1:9"                 # discard port: unreachable, data stays local
NO_PROXY_ENV = ("no_proxy", "NO_PROXY")
PROXY_ENV = tuple(f"{s}_proxy" for s in ("http", "https", "all")) + tuple(f"{s}_PROXY" for s in ("HTTP", "HTTPS", "ALL"))
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


def bypass_proxy_for_loopback(environ: MutableMapping[str, str]) -> None:
    """Add LOOPBACK_HOSTS to no_proxy / NO_PROXY in environ (in place; see point 3 of the module docstring)."""
    if not any(environ.get(k, "").strip() for k in PROXY_ENV):
        return       # no env proxy → leave alone: on macOS, once no_proxy exists urllib stops reading the system proxy settings
    defined = [k for k in NO_PROXY_ENV if k in environ]
    for key in defined or NO_PROXY_ENV:
        own = environ.get(key, "")
        if not own.strip():      # set but empty: requests falls back to the other one, urllib / httpx treat it as absent → copy first
            own = next((environ[k] for k in NO_PROXY_ENV if environ.get(k, "").strip()), "")
        hosts = [h.strip() for h in own.split(",") if h.strip()]
        if hosts != ["*"]:       # urllib / requests only honour a bare `*`; with `*,foo` they still proxy → append
            hosts += [h for h in LOOPBACK_HOSTS if h not in hosts]
        environ[key] = ",".join(hosts)


for _k in TRACING_ENV:
    os.environ[_k] = "false"
for _k in ENDPOINT_ENV:
    os.environ[_k] = BLACKHOLE
bypass_proxy_for_loopback(os.environ)
