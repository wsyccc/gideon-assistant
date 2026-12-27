# -*- coding: utf-8 -*-
"""runner.run_structured: pydantic validation → re-ask once with reasons → still invalid fails explicitly. All fake run_agent / fake Qwen, no network."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from gideon.agents import runner as AR
from gideon.agents import structured as S
from gideon.agents.base import AgentResult, AgentTask, Attempt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))


class Verdict(BaseModel):
    level: int
    reason: str
    tags: list[str] = []


def task(**kw) -> AgentTask:
    return AgentTask(name="t-struct", prompt="judge this", **kw)


class Fake:
    """Fake run_agent: hands out outs in order (dict = valid JSON; str = that tier's failure status), recording each task and kwargs."""

    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, t, **kw):
        self.calls.append((t, kw))
        out = self.outs.pop(0)
        if isinstance(out, str):
            return AgentResult(ok=False, attempts=[Attempt("codex", out, "no JSON containing ['level', 'reason']" if out == "invalid_output" else "x")])
        return AgentResult(ok=True, backend="codex", text=str(out), data=out, attempts=[Attempt("codex", "ok")])


def test_valid_first_time_returns_object_and_asks_once():
    # Red if: a valid answer is asked again / the returned object isn't the validated pydantic one (defaults not filled, types not converted)
    f = Fake({"level": "3", "reason": "ok"})
    r = S.run_structured(task(), Verdict, run_fn=f)
    assert r.ok and isinstance(r.value, Verdict) and r.value.level == 3 and r.value.tags == []
    assert r.asks == 1 and r.retries == 0 and r.kind == "" and r.errors == [] and len(f.calls) == 1


def test_invalid_then_valid_reasks_once_with_the_error_reason_in_prompt():
    # Red if: invalid isn't re-asked / the re-ask lacks the error reason (field path + reason) / loses the original prompt
    f = Fake({"level": "high", "reason": "x"}, {"level": 2, "reason": "x"})
    r = S.run_structured(task(), Verdict, run_fn=f)
    assert r.ok and r.value.level == 2 and r.asks == 2 and r.retries == 1 and r.rounds and "level" in r.rounds[0][0]
    p2 = f.calls[1][0].prompt
    assert p2.startswith("judge this") and "level" in p2 and "integer" in p2.lower() or "int_parsing" in p2
    assert "high" in p2                                   # the bad value is echoed to the model too (truncated)
    assert f.calls[0][0].prompt == "judge this"           # first ask unchanged, no schema added (the call site's prompt already states the format)


def test_still_invalid_after_retry_is_explicit_failure_without_half_data():
    # Red if: still invalid after re-ask yet returns a partial / default object; re-asks more than once; value / data not None on failure
    f = Fake({"level": "a", "reason": "x"}, {"level": "b", "reason": "x"}, {"level": 5, "reason": "x"})
    r = S.run_structured(task(), Verdict, run_fn=f)
    assert not r.ok and r.value is None and r.data is None and r.kind == "invalid" and r.asks == 2 and len(f.calls) == 2
    assert r.errors and "level" in r.errors[0] and "failed: invalid" in r.summary()


def test_retries_zero_never_reasks_and_negative_is_error():
    # Red if: retries=0 still re-asks; a negative is silently treated as 0
    f = Fake({"level": "a", "reason": "x"}, {"level": 1, "reason": "x"})
    r = S.run_structured(task(), Verdict, retries=0, run_fn=f)
    assert not r.ok and r.asks == 1 and len(f.calls) == 1
    with pytest.raises(ValueError):
        S.run_structured(task(), Verdict, retries=-1, run_fn=f)


def test_infrastructure_failure_is_not_reasked():
    # Red if: re-asks when the whole chain is unavailable / limited / timed out (burns another round of chain and pool)
    f = Fake("unavailable", {"level": 1, "reason": "x"})
    r = S.run_structured(task(), Verdict, run_fn=f)
    assert not r.ok and r.kind == "agent_failed" and r.asks == 1 and len(f.calls) == 1 and r.value is None


def test_no_json_at_all_counts_as_invalid_and_is_reasked():
    # Red if: a reply without JSON holding the required keys (last tier invalid_output) is treated as infrastructure failure, not re-asked
    f = Fake("invalid_output", {"level": 1, "reason": "x"})
    r = S.run_structured(task(), Verdict, run_fn=f)
    assert r.ok and r.asks == 2 and "JSON" in f.calls[1][0].prompt


def test_check_semantic_reason_goes_through_the_same_reask():
    # Red if: failing the caller's semantic check doesn't re-ask / the reason isn't in the prompt; check receives the validated object
    seen = []

    def check(v):
        seen.append(v)
        return "level must be above 1" if v.level <= 1 else None
    f = Fake({"level": 1, "reason": "x"}, {"level": 2, "reason": "x"})
    r = S.run_structured(task(), Verdict, check=check, run_fn=f)
    assert r.ok and r.asks == 2 and "level must be above 1" in f.calls[1][0].prompt and all(isinstance(v, Verdict) for v in seen)


def test_custom_reask_formatter_gets_original_prompt_and_reasons():
    # Red if: the custom re-ask layout isn't used / gets something other than the original prompt (would keep growing)
    got = []

    def reask(p, why):
        got.append((p, why))
        return p + "|edited"
    f = Fake({"level": "a", "reason": "x"}, {"level": "b", "reason": "x"})
    S.run_structured(task(), Verdict, reask=reask, retries=1, run_fn=f)
    assert got and got[0][0] == "judge this" and "level" in got[0][1] and f.calls[1][0].prompt == "judge this|edited"


def test_task_gets_json_expect_required_keys_and_schema_and_chain_forwarded():
    # Red if: required_keys lacks the model's required keys (runner would pass JSON missing keys); schema not given to Qwen; chain / backends not forwarded to run_agent
    f = Fake({"level": 1, "reason": "x"})
    bk = {"qwen": object()}
    S.run_structured(task(required_keys=("extra",)), Verdict, chain=("codex",), backends=bk, run_fn=f)
    t, kw = f.calls[0]
    assert t.expect == "json" and t.required_keys == ("extra", "level", "reason")
    assert t.json_schema["properties"]["level"] and kw == {"chain": ("codex",), "backends": bk}


def test_aliased_field_uses_alias_as_required_key():
    # Red if: an aliased field (from in JSON) is required by its Python name from_ → always missing
    from course_change.conflict import ClashReply
    assert S.required_keys(ClashReply) == ("choice", "from", "resume")


def test_validation_error_text_is_capped_and_marks_missing():
    # Red if: the whole bad value is echoed (long text into the prompt and on to the cloud); a missing field isn't made clear
    class M(BaseModel):
        model_config = ConfigDict(extra="forbid")
        a: int
        b: str
    try:
        M.model_validate({"a": "x" * 500, "c": 1})
    except Exception as e:
        errs = S.format_errors(e)
    assert any(x.startswith("a:") and "…" in x and len(x) < 160 for x in errs) and any(x.startswith("b:") for x in errs)


def test_default_run_fn_is_looked_up_at_call_time(monkeypatch):
    # Red if: run_structured binds run_agent at import, so test / call-site monkeypatches of runner.run_agent have no effect
    f = Fake({"level": 1, "reason": "x"})
    monkeypatch.setattr(AR, "run_agent", f)
    assert AR.run_structured(task(), Verdict).ok and len(f.calls) == 1


# ---------------------------------------------------------------- on the real runner chain (fake backends)

class FakeBackend:
    def __init__(self, name, *texts):
        self.name, self.texts, self.calls = name, list(texts), []

    def run(self, t, **kw):
        self.calls.append(t)
        return (AR.Attempt(self.name, "ok"), self.texts.pop(0))


def test_through_real_run_agent_missing_key_escalates_then_type_error_reasks(monkeypatch):
    # Red if: on the real run_agent chain a missing required key (not JSON) doesn't fall through / a wrong type isn't re-asked; after re-ask the first tier is still asked first
    monkeypatch.setattr(AR, "active_chain", lambda chain=AR.CHAIN, now=None: tuple(chain))
    q = FakeBackend("qwen", "no json", '{"level": 4, "reason": "r"}')
    c = FakeBackend("codex", '{"level": "y", "reason": "r"}')
    r = AR.run_structured(task(), Verdict, backends={"qwen": q, "codex": c}, chain=("qwen", "codex"))
    assert r.ok and r.value.level == 4 and r.asks == 2
    assert len(q.calls) == 2 and len(c.calls) == 1        # round 1: qwen no JSON → codex gives a type error; round 2 qwen passes
    assert "level" in q.calls[-1].prompt


# ---------------------------------------------------------------- Qwen constrained by schema

class FakeLLM:
    def __init__(self, fail_with_schema=False):
        self.kw, self.fail = [], fail_with_schema

    def chat(self, messages, tools, effort=None, **kw):
        self.kw.append(kw)
        if self.fail and "response_format" in kw:
            raise RuntimeError("engine rejects response_format")
        return {"role": "assistant", "content": '{"level": 1, "reason": "r"}'}


def _qwen_task(**kw):
    return AgentTask(name="q", prompt="p", consults=0, **kw)


def test_qwen_passes_schema_as_response_format_only_when_given():
    # Red if: a task with json_schema doesn't pass response_format to local_llm; or one without gets it too (breaks old callers / fake llm signatures)
    llm = FakeLLM()
    AR.QwenBackend(llm).run(_qwen_task(json_schema={"type": "object"}))
    AR.QwenBackend(llm).run(_qwen_task())
    assert llm.kw[0]["response_format"]["json_schema"]["schema"] == {"type": "object"} and llm.kw[0]["response_format"]["type"] == "json_schema"
    assert "response_format" not in llm.kw[1]


def test_qwen_engine_rejecting_schema_retries_without_it():
    # Red if: an engine rejecting response_format fails the whole tier (it can answer unconstrained, pydantic backs it up)
    llm = FakeLLM(fail_with_schema=True)
    out = AR.QwenBackend(llm).run(_qwen_task(json_schema={"type": "object"}))
    assert out[0].status == "ok" and "response_format" not in llm.kw[-1] and len(llm.kw) == 2


def test_local_llm_chat_forwards_response_format_to_client(monkeypatch):
    # Red if: LocalLLM.chat swallows response_format (Qwen not actually constrained)
    from gideon.gateway.llm import LocalLLM
    seen = {}

    class Client:
        def chat(self, messages, **kw):
            seen.update(kw)
            return SimpleNamespace(ok=True, text="{}", tool_calls=None, truncated=False)

        def capabilities(self):
            raise RuntimeError("x")
    llm = LocalLLM.__new__(LocalLLM)
    llm.client, llm.max_tokens, llm.budget_s, llm.priority, llm.purpose = Client(), 100, 10, "interactive", "p"
    monkeypatch.setattr(LocalLLM, "thinking_for", lambda self, e: None)
    monkeypatch.setattr(LocalLLM, "max_tokens_for", lambda self, *a, **k: 100)
    llm._chat_once([{"role": "user", "content": "x"}], [], "medium", priority=None, purpose=None, budget_s=None,
                   response_format={"type": "json_schema"})
    assert seen["response_format"] == {"type": "json_schema"}
    seen.clear()
    llm._chat_once([{"role": "user", "content": "x"}], [], "medium", priority=None, purpose=None, budget_s=None)
    assert "response_format" not in seen


# ---------------------------------------------------------------- the two switched call sites

def test_clash_reply_model_accepts_good_and_rejects_bad_choice_and_date():
    # Red if: choice outside the three keys / a date written 「12/18」 passes (check_reply would report something vague); a null date fails (old behaviour: empty)
    from course_change.conflict import ClashReply
    ok = ClashReply.model_validate({"choice": "stop", "from": "2026-12-19", "resume": None})
    assert ok.model_dump(by_alias=True) == {"choice": "stop", "from": "2026-12-19", "resume": ""}
    assert ClashReply.model_validate({"choice": "", "from": "2026-12-19T00:00", "resume": ""})
    for bad in ({"choice": "STOP", "from": "", "resume": ""}, {"choice": "stop", "from": "12/18", "resume": ""},
                {"choice": "stop", "from": "", "resume": "下周"}):
        with pytest.raises(Exception):
            ClashReply.model_validate(bad)


def test_parse_reply_real_reasks_once_on_bad_shape_and_returns_none_when_still_bad(monkeypatch):
    # Red if: conflict-reply parsing doesn't re-ask / returns partial data instead of None on failure (would cancel classes by default values)
    from course_change import conflict as X
    f = Fake({"choice": "停掉", "from": "", "resume": ""}, {"choice": "stop", "from": "2026-12-19", "resume": ""})
    monkeypatch.setattr(AR, "run_agent", f)
    got = X.parse_reply_real("旧的停到 12-18", {"new": {}, "clashes": []}, date(2026, 12, 20))
    assert got == {"choice": "stop", "from": "2026-12-19", "resume": ""} and len(f.calls) == 2 and "choice" in f.calls[1][0].prompt
    f2 = Fake({"choice": "x", "from": "", "resume": ""}, {"choice": "y", "from": "", "resume": ""})
    monkeypatch.setattr(AR, "run_agent", f2)
    assert X.parse_reply_real("嗯", {"new": {}, "clashes": []}, date(2026, 12, 20)) is None and len(f2.calls) == 2


def test_deals_agent_models_require_top_level_keys_and_pass_extra_keys_through():
    # Red if: the model doesn't require queries / wrong-typed offers (string) pass; extra keys (conflicts / doubts) are swallowed
    from gideon.deals import extract as X
    assert S.required_keys(X.ExtractOut) == X.KEYS and S.required_keys(X.FillOut) == X.FILL_KEYS
    v = X.ExtractOut.model_validate({"offers": [], "lookups": [], "queries": [], "doubts": ["a"]})
    assert v.model_dump(exclude_unset=True) == {"offers": [], "lookups": [], "queries": [], "doubts": ["a"]}
    with pytest.raises(Exception):
        X.ExtractOut.model_validate({"offers": "没有", "lookups": [], "queries": []})


def test_agent_use_scanner_sees_run_structured_call_sites():
    # Red if: the call-site scanner misses sites switched to run_structured only → stale registry / new sites need no registration
    from gideon.dev import agentuse as AU
    assert AU.call_sites_in_text("from x import run_structured\nrun_structured(t, M)\n")
    assert AU.call_sites_in_text("AR.run_structured(t, M)")
    assert not AU.call_sites_in_text("def f(): return 1")


# ---------------------------------------------------------------- locks added by dev-review round 1

def test_write_or_device_tasks_are_never_reasked():
    # Red if: write / device tiers re-ask after failed validation (round one may have changed things, re-asking replays side effects)
    for tools in ("write", "device"):
        f = Fake({"level": "a", "reason": "x"}, {"level": 1, "reason": "x"})
        r = S.run_structured(task(tools=tools), Verdict, run_fn=f)
        assert not r.ok and r.asks == 1 and len(f.calls) == 1 and r.kind == "invalid"


def test_any_invalid_output_attempt_counts_as_format_miss_even_if_chain_tail_timed_out():
    # Red if: an earlier tier replied without JSON and the last timed out → treated as whole-chain infrastructure failure, not re-asked
    class F2(Fake):
        def __call__(self, t, **kw):
            self.calls.append((t, kw))
            if len(self.calls) == 1:
                return AgentResult(ok=False, attempts=[Attempt("qwen", "invalid_output", "no JSON"), Attempt("codex", "timeout", "x")])
            return AgentResult(ok=True, backend="qwen", data={"level": 1, "reason": "x"}, attempts=[Attempt("qwen", "ok")])
    r = S.run_structured(task(), Verdict, run_fn=F2())
    assert r.ok and r.asks == 2


def test_validated_once_and_check_gets_the_returned_object():
    # Red if: validated twice (models with dynamic defaults / stateful validators: check sees another object than returned)
    n = {"c": 0}

    class M(BaseModel):
        a: int

        def model_post_init(self, _ctx):
            n["c"] += 1
    seen = []
    r = S.run_structured(task(), M, check=lambda v: seen.append(v) or None, run_fn=Fake({"a": 1}))
    assert r.ok and n["c"] == 1 and seen[0] is r.value


def test_validation_alias_is_the_required_key():
    # Red if: a model with validation_alias has keys asked by Python field name by the runner → always missing
    from pydantic import Field

    class M(BaseModel):
        a_b: int = Field(validation_alias="a-b")
    assert S.required_keys(M) == ("a-b",)


def test_reask_returning_empty_stops_with_invalid():
    # Red if: the call site says it can't ask again (e.g. prompt over a tier's limit) yet another round runs
    f = Fake({"level": "a", "reason": "x"}, {"level": 1, "reason": "x"})
    r = S.run_structured(task(), Verdict, reask=lambda p, why: "", run_fn=f)
    assert not r.ok and r.kind == "invalid" and len(f.calls) == 1


def test_qwen_schema_fallback_skipped_when_half_the_budget_is_gone(monkeypatch):
    # Red if: a timeout / connection failure is also retried as "engine doesn't take schema" (nearly doubles one tier's time)
    import time as T
    clock = iter([0.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(AR.time, "monotonic", lambda: next(clock))
    llm = FakeLLM(fail_with_schema=True)
    out = AR.QwenBackend(llm).run(_qwen_task(json_schema={"type": "object"}, timeout_sec=120, priority="background"))
    assert out.status == "failed" and len(llm.kw) == 1 and T


def test_clash_keep_or_skip_ignores_junk_dates():
    # Red if: the choice is clear (keep / skip) and colloquial text in an unrelated date field gets it rejected
    from course_change.conflict import ClashReply
    for ch in ("keep", "skip"):
        v = ClashReply.model_validate({"choice": ch, "from": "下周一", "resume": "寒假后"})
        assert v.model_dump(by_alias=True) == {"choice": ch, "from": "", "resume": ""}
    with pytest.raises(Exception):
        ClashReply.model_validate({"choice": "stop", "from": "下周一", "resume": ""})


def test_deals_claude_reask_over_byte_cap_is_not_sent(monkeypatch):
    # Red if: the Claude tier re-ask exceeds PROMPT_MAX_BYTES with the reason added and is still sent (E2BIG)
    from gideon.deals import extract as X
    monkeypatch.setattr(X, "PROMPT_MAX_BYTES", 200)
    assert X._reask_for("claude", "x" * 190 + X.RETRY_AT, "something invalid " * 10) == ""
    assert "被代码核对打回" in X._reask_for("codex", "x" * 190 + X.RETRY_AT, "something invalid")


def test_reask_scrubs_credential_labels_and_drops_surrogates():
    # Red if: bad values echoed in validation errors (labelled passwords / codes) go to the cloud as is; lone surrogates make byte counting / logging raise UnicodeEncodeError
    class M(BaseModel):
        n: int
    try:
        M.model_validate({"n": "密码: hunter2hunter2 \ud800x"})
    except ValidationError as e:
        errs = S.format_errors(e)
    p = S.reask_prompt("ask", errs, M)
    assert "hunter2hunter2" not in p and p.encode("utf-8")      # encodable, no plaintext password


def test_alias_choices_and_path_required_keys():
    # Red if: AliasChoices / AliasPath fall back to the field name → the runner judges a legal aliased answer as missing keys before pydantic
    from pydantic import AliasChoices, AliasPath, Field

    class M(BaseModel):
        a: int = Field(validation_alias=AliasChoices("x-a", "a"))
        b: int = Field(validation_alias=AliasPath("outer", "b"))
    assert S.required_keys(M) == ()                       # multi-spelling fields aren't forced as required, pydantic decides


def test_clash_unclear_choice_ignores_junk_dates_too():
    # Red if: with an empty choice (unclear) an unrelated date field still triggers a re-ask
    from course_change.conflict import ClashReply
    assert ClashReply.model_validate({"choice": "", "from": "下周一", "resume": "x"}).model_dump(by_alias=True)["from"] == ""


def test_deals_next_tier_inherits_the_rejection_reason(monkeypatch):
    # Red if: moving to the next tier drops the previous rejection reason (next tier repeats the same citation error)
    from gideon.deals import extract as X
    monkeypatch.setattr(AR, "active_chain", lambda chain=AR.CHAIN, now=None: tuple(chain))
    prompts = []

    def run(task, chain):
        prompts.append((chain, task.prompt))
        return AgentResult(ok=True, backend=chain[0], data={"offers": [], "lookups": [], "queries": []}, attempts=[Attempt(chain[0], "ok")])
    verdicts = iter(["citation not found", "citation not found", None])
    ag = X.make_agent(run_agent_fn=run, log=lambda m: None)
    data, _ = ag("prompt " + X.RETRY_AT, lambda d: next(verdicts), X.KEYS)
    assert data is not None and "citation not found" in prompts[-1][1] and prompts[-1][0] != prompts[0][0]


def test_commit_gate_does_not_treat_definition_files_as_new_agent_call_sites(monkeypatch, tmp_path):
    # Red if: the new agents/structured.py (definition file, contains run_agent) is taken by the commit gate as a "new call site" requiring Agent-Use
    from gideon.dev import commitgate as CG
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: "def f():\n    return run_agent(t)\n" if ref.startswith(":") else None)
    assert CG.new_agent_use_files(tmp_path, [("A", "src/gideon/agents/structured.py")]) == []
    assert CG.new_agent_use_files(tmp_path, [("A", "src/gideon/agents/other_new.py")]) == ["src/gideon/agents/other_new.py"]


def test_all_default_or_multi_alias_model_without_single_required_key_is_refused():
    # Red if: an all-default model passes → the runner picks an inner object, pydantic "succeeds" with defaults, silently dropping the real extraction
    class AllDefault(BaseModel):
        items: list[dict] = []
    with pytest.raises(ValueError):
        S.run_structured(task(), AllDefault, run_fn=Fake({"items": [{"name": "A"}]}))
    assert S.run_structured(task(required_keys=("items",)), AllDefault, run_fn=Fake({"items": [{"name": "A"}]})).ok


def test_runner_run_structured_is_a_thin_wrapper_over_structured_module(monkeypatch):
    # Red if: runner.run_structured swallows arguments (retries / check not forwarded) or no longer equals structured.run_structured
    seen = {}
    monkeypatch.setattr(S, "run_structured", lambda t, m, **kw: seen.update(kw) or "ok")
    assert AR.run_structured(task(), Verdict, retries=0, check=None, chain=("codex",)) == "ok"
    assert seen == {"retries": 0, "check": None, "chain": ("codex",)}
