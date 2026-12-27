# -*- coding: utf-8 -*-
"""Qwen rate-limit fallback: family threads fall back to Codex -> Claude; for system threads Qwen is the last tier; never reply with technical class names."""
from __future__ import annotations

from feishu_bot import bot as B
from feishu_bot import test_sysbot as TS
from feishu_bot.test_bot import ev, run
from feishu_bot.test_bot import reg as _reg

reg = _reg           # Reuse the fixture (assignment keeps pytest's fixture marker)
dirs = TS.dirs


class LimitedLlm:
    def chat(self, *a, **k):
        from gideon.gateway.llm import LLMRateLimited
        raise LLMRateLimited("Qwen unavailable: rate_limited", "30")


def test_family_rate_limited_falls_to_codex(reg, tmp_path, monkeypatch):
    # Family thread (Elsa chat) Qwen rate-limited -> falls to Codex; remove the fallback / revert to only waiting for Qwen -> red
    from gideon.agents.base import AgentResult
    seen = []

    def fake_run(task, backends=None, chain=None):
        seen.append((task.prompt, chain))
        return AgentResult(ok=True, backend="codex", text="Mia 今天 3 点放学。password=hunter2")
    monkeypatch.setattr(B, "RUN_AGENT", fake_run)
    tag, fs, _ = run(ev(mid="om_q"), reg, LimitedLlm(), tmp=tmp_path)
    texts = [t for _, t in fs.replies]
    assert tag == "fallback-cloud" and chain_ok(seen) and "3 点放学" in texts[-1]
    assert not any("LLMRateLimited" in t or "处理出错" in t or "排上队" in t for t in texts)


def test_cloud_prompt_scrubs_secrets(monkeypatch):
    # Secrets are masked before going to the cloud; remove scrub -> red
    from feishu_bot import fallback as FB
    from gideon.agents.base import AgentResult
    seen = []
    FB.cloud_answer("家里 Wifi password=hunter2 Bearer abcdefgh12345678 怎么办",
                    lambda task, chain=None: seen.append(task.prompt) or AgentResult(ok=True, text="好"))
    assert "hunter2" not in seen[0] and "abcdefgh12345678" not in seen[0]


def test_system_qwen_last_does_not_redo_cloud(reg, dirs, monkeypatch):
    # System thread order Codex -> Claude -> Qwen: the investigation agent (first two tiers) produced nothing and Qwen is rate-limited -> say honestly it did not answer,
    # never re-narrate with plain-text Codex / Claude (that just "repeats the card"). Restoring cloud_answer -> red
    from gideon.agents.base import AgentResult
    from gideon.gateway.llm import LLMRateLimited
    seen = []

    class Limited:
        def chat(self, *a, **k):
            raise LLMRateLimited("rate", "9")
    monkeypatch.setattr(B, "RUN_AGENT", lambda task, backends=None, chain=None: seen.append(chain) or AgentResult(ok=True, text="复述"))
    tag, fs, _ = TS.run(TS.ev("这是啥"), TS.registry_with(), dirs, llm=Limited())
    assert tag == "llm-unavailable" and not seen
    assert "十分钟" in fs.replies[-1][1] and "LLMRateLimited" not in fs.replies[-1][1]


def chain_ok(seen):
    return bool(seen) and seen[0][1] == ("codex", "agy", "claude")       # cloud fallback chain = runner.CLOUD_CHAIN


def test_system_all_backends_fail_says_plain_when_to_retry(reg, dirs, monkeypatch):
    from gideon.agents.base import AgentResult
    from gideon.gateway.llm import LLMRateLimited

    class Limited:
        def chat(self, *a, **k):
            raise LLMRateLimited("rate", "9")
    monkeypatch.setattr(B, "RUN_AGENT", lambda task, backends=None, chain=None: AgentResult(ok=False))
    tag, fs, _ = TS.run(TS.ev("这是啥"), TS.registry_with(), dirs, llm=Limited())
    assert tag == "llm-unavailable" and "十分钟" in fs.replies[-1][1] and "LLMRateLimited" not in fs.replies[-1][1]
