# -*- coding: utf-8 -*-
"""Web search (local_llm v0.5.1 built-in web_search): adapter, web.search connector, Qwen search-tier tool loop, cloud tiers untouched. All fake client / fake LLM."""
from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from gideon.agents import runner as AR
from gideon.agents.base import AgentTask
from gideon.connectors import web
from gideon.core.executor import BeforeEffectError
from gideon.connectors import web as L
from gideon.gateway import llm as LL

URL = "https://docs.searxng.org/"


class _C:
    """Fake client for adapter tests (same as FakeSearchClient, but needed before ScriptLLM, so defined separately)."""
    def __init__(self, r):
        self.r, self.calls = r, []

    def web_search(self, q, *, purpose, budget_s):
        self.calls.append((q, purpose, budget_s))
        return self.r


def _ok(**kw):
    from local_llm.client.websearch import WebSearchResult
    return WebSearchResult(ok=True, query="q", results=[{"title": "T", "url": URL, "content": "c", "engines": ["bing"]}], **kw)


def _fail(failure, retry=None):
    from local_llm.client.websearch import WebSearchResult
    return WebSearchResult(ok=False, query="q", failure=failure, detail="d", retry_after_s=retry)


def test_adapter_ok_with_object_answers_does_not_blow_up():
    # Old implementation: SearXNG answers are objects and string validation failed the whole call; the library now returns strings, so they pass through
    c = _C(_ok(answers=["it is 42"]))
    res = L.web_search("meaning of life", client=c)
    assert res["results"][0]["url"] == URL and res["answers"] == ["it is 42"] and c.calls[0][1] == "gideon.web-search"


@pytest.mark.parametrize("failure,retry", [("busy", 12.0), ("search_failed", None), ("search_inconclusive", None)])
def test_adapter_reports_failures_honestly_without_retry(failure, retry):
    # failures raise faithfully (with failure class) after a single call; swallowing as empty / retrying -> red
    c = _C(_fail(failure, retry))
    with pytest.raises(L.SearchError) as ei:
        L.web_search("q", client=c)
    assert ei.value.failure == failure and failure in str(ei.value) and len(c.calls) == 1
    if retry:
        assert "12s" in str(ei.value)


def test_adapter_rejects_empty_query():
    with pytest.raises(L.SearchError):
        L.web_search("  ", client=_C(_ok()))


@dataclass
class Ctx:
    run: object


def test_connector_maps_ok_and_errors(monkeypatch):
    monkeypatch.setattr(LL, "make_client", lambda cfg: _C(_ok()))
    monkeypatch.setattr(LL.LLMConfig, "load", classmethod(lambda cls, path=None: LL.LLMConfig(base_url="http://x/v1")))
    out = web.search({"query": "searxng"}, Ctx(None))
    assert out["ok"] and out["results"][0]["url"] == URL and "untrusted" in out["note"]  # note text comes from connectors/web.py
    monkeypatch.setattr(LL, "make_client", lambda cfg: _C(_fail("busy", 5.0)))
    with pytest.raises(BeforeEffectError, match="busy"):
        web.search({"query": "x"}, Ctx(None))


# ---------------------------------------------------------------- Qwen tool loop

@pytest.fixture(autouse=True)
def _kw(monkeypatch):
    monkeypatch.setattr(AR, "qwen_call_kw", lambda t, b=None: {"budget_s": 30.0})


def task(**kw):
    return AgentTask(name="t", prompt="search it", expect="text", tools="search", **kw)


def test_no_own_searxng_left():
    # Gideon no longer talks to SearXNG itself: old module removed, no 18888 / fixed ssh-nas search left in source
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "src"
    assert not (root / "gideon/gateway/websearch.py").exists()
    assert not [str(p) for p in root.rglob("*.py") if "127.0.0.1:18888" in p.read_text(encoding="utf-8")]


def test_run_agent_search_tier_skips_cloud():
    # removing the cloud-tier skip for search -> red (a cloud tier would substitute its own search)
    class Cloud:
        calls = 0

        def run(self, task, **kw):
            Cloud.calls += 1
            return AR.Attempt("x", "ok"), "cloud answer"

    class Q:
        def run(self, task, **kw):
            return AR.Attempt("qwen", "failed", "down")
    res = AR.run_agent(task(), backends={"qwen": Q(), "codex": Cloud(), "agy": Cloud(), "claude": Cloud()})
    assert not res.ok and Cloud.calls == 0
    assert [a.status for a in res.attempts] == ["failed", "skipped", "skipped", "skipped"]


def test_search_tier_rejects_level_high():
    # the high path rewrites tools and sends to cloud review -> must be rejected before routing; removing the check -> red
    class Boom:
        def run(self, task, **kw):
            raise AssertionError("should not reach any tier")
    res = AR.run_agent(task(level="high"), backends={"qwen": Boom(), "codex": Boom(), "claude": Boom()})
    assert not res.ok and "level=high" in res.attempts[0].detail


