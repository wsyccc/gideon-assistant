# -*- coding: utf-8 -*-
"""Semantic knowledge recall: vector blending, keyword fallback when unavailable, caching, HTTP client degradation.
Fake embedder throughout; no network."""
from __future__ import annotations

import json

import pytest

from gideon.dev import embed as E
from gideon.dev import knowledge as K


def card(slug, title):
    return K.Card(slug=slug, expert="x", kind="fact", title=title, summary=title, verified="", path=None)


CARDS = [card("a", "alpha apple"), card("b", "beta banana"), card("c", "gamma cherry")]


def fake(texts):
    return [[1.0, 0.0] if ("fruit" in t or "cherry" in t) else [0.0, 1.0] for t in texts]


def test_hybrid_finds_card_without_shared_keyword(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    assert K._rank(CARDS, "fruit", top=3) == []
    assert K._rank(CARDS, "fruit", top=3, embedder=fake)[0][1].slug == "c"


def test_unavailable_falls_back_to_keyword(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))

    def boom(_):
        raise E.EmbedUnavailable("down")
    assert [c.slug for _, c in K._rank(CARDS, "banana", top=3, embedder=boom)] == ["b"]


def test_cache_avoids_second_call(tmp_path):
    calls = []

    def emb(ts):
        calls.append(list(ts))
        return fake(ts)
    p = tmp_path / "e.json"
    E.embed_cached(["q", "t"], emb, p)
    E.embed_cached(["q", "t"], emb, p)
    assert len(calls) == 1


def test_http_embedder_degrades_without_config(monkeypatch):
    def no_cfg(cls, path=None):
        raise E.llm.LLMUnavailable("no cfg")
    monkeypatch.setattr(E.llm.LLMConfig, "load", classmethod(no_cfg))
    with pytest.raises(E.EmbedUnavailable):
        E.http_embedder()(["x"])


def _conn(status, payload=b""):
    class R:
        def __init__(self): self.status = status
        def read(self): return payload

    class Conn:
        def __init__(self, *a, **k): pass
        def request(self, *a, **k): pass
        def getresponse(self): return R()
        def close(self): pass
    return Conn


def test_http_embedder_parses_and_orders(monkeypatch):
    cfg = E.llm.LLMConfig(base_url="http://127.0.0.1:1/v1", model="m")
    monkeypatch.setattr(E.llm.LLMConfig, "api_key", lambda self: "")
    body = json.dumps({"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]}).encode()
    monkeypatch.setattr(E.http.client, "HTTPConnection", _conn(200, body))
    assert E.http_embedder(cfg)(["a", "b"]) == [[1.0], [2.0]]


def test_http_embedder_non_200_raises(monkeypatch):
    cfg = E.llm.LLMConfig(base_url="http://127.0.0.1:1/v1", model="m")
    monkeypatch.setattr(E.llm.LLMConfig, "api_key", lambda self: "")
    monkeypatch.setattr(E.http.client, "HTTPConnection", _conn(404))
    with pytest.raises(E.EmbedUnavailable):
        E.http_embedder(cfg)(["a"])
