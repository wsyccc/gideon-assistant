# -*- coding: utf-8 -*-
"""level=high tier: Qwen (xhigh) drafts -> Codex/Claude review -> revise -> re-review; only a review pass counts. All backends are fakes.
Chinese prompts / plans / credential labels below are product inputs (the Chinese credential scrubber is under test)."""
from __future__ import annotations

import json

import pytest

from gideon.agents import high as H
from gideon.agents import runner as AR


class Seq:
    """Fake backend returning results in call order; records each prompt / think it receives."""
    def __init__(self, name, outs):
        self.name, self.outs, self.prompts, self.thinks = name, list(outs), [], []

    def run(self, task, **kw):
        self.prompts.append(task.prompt)
        self.thinks.append(task.think)
        o = self.outs.pop(0) if len(self.outs) > 1 else self.outs[0]
        return o if not isinstance(o, str) else (AR.Attempt(self.name, "ok"), o)


def verdict(v, c=""):
    return json.dumps({"verdict": v, "comments": c}, ensure_ascii=False)


def task(**kw):
    return AR.AgentTask(name="t", prompt="怎么处理这个告警", level="high", expect="text", **kw)


def bs(qwen, codex, claude):
    return {"qwen": qwen, "codex": codex, "claude": claude}


def logrows(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_review_pass_means_approved_and_draft_uses_xhigh(tmp_path):
    # Fails if: drafting does not use xhigh / a passing review is not judged approved
    q, cx, cl = Seq("qwen", ["方案A"]), Seq("codex", [verdict("pass", "没问题")]), Seq("claude", ["x"])
    r = H.run_high(task(), bs(q, cx, cl), log=tmp_path / "h.jsonl")
    assert r.approved and r.plan == "方案A" and r.reviewer == "codex" and q.thinks == ["xhigh"] and cl.prompts == []
    assert [x["stage"] for x in logrows(tmp_path / "h.jsonl")] == ["draft", "review", "final"]


def test_concerns_go_back_verbatim_to_qwen_then_rereview(tmp_path):
    # Fails if: review comments are not passed verbatim to Qwen / the revision is not re-reviewed
    q = Seq("qwen", ["方案A", "方案B"])
    cx = Seq("codex", [verdict("concerns", "漏了回滚步骤 XYZ"), verdict("pass", "ok")])
    r = H.run_high(task(), bs(q, cx, Seq("claude", ["x"])), log=tmp_path / "h.jsonl")
    assert r.approved and r.plan == "方案B" and len(cx.prompts) == 2
    assert "漏了回滚步骤 XYZ" in q.prompts[1] and "方案A" in q.prompts[1] and "方案B" in cx.prompts[1]
    stages = [x["stage"] for x in logrows(tmp_path / "h.jsonl")]
    assert stages == ["draft", "review", "revise", "review", "final"]


def test_unconverged_after_max_rounds_is_not_approved(tmp_path):
    # Fails if: reaching the limit is treated as a pass (never pretend); the disagreement must be in the result verbatim
    q, cx = Seq("qwen", ["v1", "v2", "v3"]), Seq("codex", [verdict("concerns", "还是不行")])
    r = H.run_high(task(), bs(q, cx, Seq("claude", ["x"])), max_rounds=2, log=tmp_path / "h.jsonl")
    assert not r.approved and r.verdict == "unconverged" and "还是不行" in r.review and len(cx.prompts) == 2


def test_non_pass_verdict_text_never_counts_as_pass(tmp_path):
    # Only verdict exactly "pass" counts: anything like "pass with concerns" is treated as comments
    q, cx = Seq("qwen", ["v1", "v2"]), Seq("codex", [verdict("pass with concerns", "x")])
    r = H.run_high(task(), bs(q, cx, Seq("claude", ["x"])), max_rounds=1, log=tmp_path / "h.jsonl")
    assert not r.approved


def test_codex_unavailable_falls_to_claude(tmp_path):
    # Fails if: Codex unavailable does not fall back to Claude
    cx = Seq("codex", [AR.Attempt("codex", "unavailable", "号都冷却")])
    cl = Seq("claude", [verdict("pass", "claude 审过")])
    r = H.run_high(task(), bs(Seq("qwen", ["方案"]), cx, cl), log=tmp_path / "h.jsonl")
    assert r.approved and r.reviewer == "claude"


def test_all_reviewers_down_is_not_approved(tmp_path):
    # Fails if: all reviewers down is treated as a pass
    def dead(n):
        return Seq(n, [AR.Attempt(n, "unavailable", "down")])
    r = H.run_high(task(), bs(Seq("qwen", ["方案"]), dead("codex"), dead("claude")), log=tmp_path / "h.jsonl")
    assert r.verdict == "reviewer_unavailable" and not r.approved


def test_qwen_down_codex_drafts_and_all_down_means_no_plan(tmp_path):
    # Drafting uses the standard chain: Qwen unavailable -> Codex drafts (removing cloud tiers from DRAFT_CHAIN fails); all three down = no plan
    def down(n):
        return Seq(n, [AR.Attempt(n, "unavailable", "down")])
    cx = Seq("codex", ["Codex 出的方案", verdict("pass")])
    r = H.run_high(task(), bs(down("qwen"), cx, Seq("claude", ["x"])), log=tmp_path / "h.jsonl")
    assert r.plan == "Codex 出的方案" and r.verdict == "approved"
    r2 = H.run_high(task(), bs(down("qwen"), down("codex"), down("claude")), log=tmp_path / "h2.jsonl")
    assert r2.verdict == "drafter_unavailable"


def test_secrets_scrubbed_before_cloud_but_log_and_local_ok(tmp_path):
    # Fails if: not scrubbed before review
    q, cx = Seq("qwen", ["用 password=hunter2 和 Bearer abcdefgh12345678 登录,sk-ant-oat01-ZZZZZZZZ"]), Seq("codex", [verdict("pass")])
    H.run_high(task(), bs(q, cx, Seq("claude", ["x"])), log=tmp_path / "h.jsonl")
    sent = cx.prompts[0]
    assert "hunter2" not in sent and "abcdefgh12345678" not in sent and "ZZZZZZZZ" not in sent and "<打码>" in sent
    assert "hunter2" not in (tmp_path / "h.jsonl").read_text()


def test_cloud_fallback_hides_chinese_credentials_in_normal_tasks(tmp_path):
    # Normal tasks have no high-tier review. Removing the pre-cloud masking would let both fallback tiers see the value.
    secret = "fake,fixture;credential"
    q = Seq("qwen", [AR.Attempt("qwen", "unavailable", "down")])
    cx = Seq("codex", [AR.Attempt("codex", "unavailable", "down")])
    cl = Seq("claude", ['{"verdict":"x"}'])
    request = AR.AgentTask(name="credential-fixture", prompt=f"密码是：\n{secret}\n请检查服务状态。",
                           cwd=tmp_path, required_keys=("verdict",))
    assert AR.run_agent(request, bs(q, cx, cl)).backend == "claude"
    assert secret in q.prompts[0]
    for prompt in (*cx.prompts, *cl.prompts):
        assert secret not in prompt and "请检查服务状态" in prompt and "<打码>" in prompt


@pytest.mark.parametrize("label", [
    "密码：\n```\n{s}\n```",
    "口令为\n\n~~~sh\n{s}\nfake-second-line\n~~~",
    "**密钥**：```\n{s}\n```",
    "凭据是：\n  ```text\n{s}\n  ```",
])
def test_cloud_tiers_mask_whole_code_block_after_chinese_label(tmp_path, label):
    # Fails if: a code block on the line after a label only masks the opening fence line (back to per-line masking) -> credentials in the block go to Codex / Claude;
    # or text after the closing fence is swallowed (close not recognized) -> the trailing sentence is lost
    secret = "fake-fenced-credential"
    q = Seq("qwen", [AR.Attempt("qwen", "unavailable", "down")])
    cx = Seq("codex", [AR.Attempt("codex", "unavailable", "down")])
    cl = Seq("claude", ['{"verdict":"x"}'])
    request = AR.AgentTask(name="credential-fixture", prompt=label.format(s=secret) + "\n请检查服务状态。",
                           cwd=tmp_path, required_keys=("verdict",))
    assert AR.run_agent(request, bs(q, cx, cl)).backend == "claude"
    assert secret in q.prompts[0]
    for prompt in (*cx.prompts, *cl.prompts):
        assert secret not in prompt and "fake-second-line" not in prompt
        assert "请检查服务状态" in prompt and "<打码>" in prompt


@pytest.mark.parametrize("label", [
    "**password**: {s}",
    "Passphrase: {s}",
    "password:\n```\n{s}\n```",
    "Cookie: sid={s}",
])
def test_cloud_tiers_mask_english_credential_labels(tmp_path, label):
    # Fails if: English label rules only go into scrub_for_cloud while runner cloud tiers mask only Chinese ->
    # English passwords leak verbatim when normal tasks fall back to Codex / Claude
    secret = "fake-english-credential"
    q = Seq("qwen", [AR.Attempt("qwen", "unavailable", "down")])
    cx = Seq("codex", [AR.Attempt("codex", "unavailable", "down")])
    cl = Seq("claude", ['{"verdict":"x"}'])
    request = AR.AgentTask(name="credential-fixture", prompt=label.format(s=secret) + "\n请检查服务状态。",
                           cwd=tmp_path, required_keys=("verdict",))
    assert AR.run_agent(request, bs(q, cx, cl)).backend == "claude"
    assert secret in q.prompts[0]
    for prompt in (*cx.prompts, *cl.prompts):
        assert secret not in prompt and "请检查服务状态" in prompt


def test_code_block_without_credential_label_is_left_alone():
    # Fence masking only follows a credential label: masking arbitrary code blocks hides code from review / investigation (fails); inline triple backticks must not swallow following text (fails)
    code = "看下这段:\n```python\nprint(1)\n```\n结束"
    assert H.scrub_cn_credentials(code) == code and H.scrub_for_cloud(code) == code
    inline = H.scrub_cn_credentials("密码：```fake-inline```\n下一行照常")
    assert "fake-inline" not in inline and "下一行照常" in inline


@pytest.mark.parametrize("text", [
    "**password**: fake md secret",               # Markdown bold label
    "- __Password__ : fake md secret",
    "`password`: fake md secret",
    "**Password:** fake md secret",
    "Passphrase: fake md secret",                 # English passphrase field
    "pass phrase = fake md secret",
    "WIFI_PASSCODE: fake md secret",
    "password:\n```\nfake md secret\n```",        # code block after English label
    "**Passphrase**:\n\n~~~\nfake md secret\nfake-second-line\n~~~",
    # Cookie header followed by a code block, colon inside bold, fake close indented 4 spaces, tilde fence info string with backticks
    "Cookie:\n```\nsessionid=fake md secret\n```",
    "**Password:**\n```\nfake md secret\n```",
    "**密码：**\n```\nfake md secret\n```",
    "password:\n```\n    ```\nfake md secret\n```",
    "password:\n~~~ `sh`\nfake md secret\n~~~",
    # Mixed closing-fence characters, bold Cookie, fences behind quote / diff prefixes, English one-time codes
    "password:\n```\nfake-first\n```~~~\nfake md secret\n```",
    "密码:\n~~~\nfake-first\n~~~```\nfake md secret\n~~~",
    "**Cookie**: a=1; sessionid=fake md secret",
    "**Cookie:**\n```\nsessionid=x\nfake md secret\n```",
    "> 密码:\n> ```\n> fake-first\n> fake md secret\n> ```",
    "+password:\n+```\n+fake-first\n+fake md secret\n+```",
    # The closing fence must share the opening prefix; "> ```" / "+```" inside an unprefixed block is not a close
    "password:\n```\nfake-first\n> ```\nfake md secret\n```",
    "密码:\n```\nfake-first\n+```\nfake md secret\n```",
])
def test_cloud_scrub_masks_markdown_labels_passphrases_and_fenced_values(text):
    # scrub_for_cloud for Feishu routing / cloud tiers: Markdown-wrapped English labels, passphrase / passcode, code block after label;
    # any leak -> value sent verbatim (fails); over-masking text after the closing fence (fails)
    out = H.scrub_for_cloud(text + "\n请检查服务状态")
    assert "fake md secret" not in out and "fake-second-line" not in out
    assert "请检查服务状态" in out and "<打码>" in out


@pytest.mark.parametrize("text", [
    "Your one-time sign-in code is 734910",
    "Verification code: 734910",
    "Your OTP is 734910",
    "2FA code = 734 910",
    "Verification code: **734910**",          # value in bold / inline code
    "Your OTP is `734910`",
])
def test_cloud_scrub_masks_english_one_time_codes(text):
    # Once routing is model-selected, thread roots / history may go to the cloud with routed requests; English one-time codes must not leak
    out = H.scrub_for_cloud(text + "\n请检查服务状态")
    assert "734" not in out and "910" not in out and "<打码>" in out and "请检查服务状态" in out


@pytest.mark.parametrize("text", ["exit code is 1", "status code is 404", "security code review is done",
                                  "Your verification code expired"])
def test_cloud_scrub_keeps_plain_codes(text):
    # One-time codes need a qualifier + digits: masking a bare exit / status code or text without digits hides it from investigation / review (fails)
    assert H.scrub_for_cloud(text) == text


def test_family_content_is_reviewed_like_any_other(tmp_path):
    # Family content is no longer local_only: still sent to Codex for review, approved when passed; restoring a sensitive exception fails
    cx, cl = Seq("codex", [verdict("pass")]), Seq("claude", [verdict("pass")])
    r = H.run_high(task(), bs(Seq("qwen", ["Mia 的方案"]), cx, cl), log=tmp_path / "h.jsonl")
    assert r.verdict == "approved" and len(cx.prompts) == 1 and "Mia" in cx.prompts[0]
    assert not hasattr(H, "is_sensitive") and not hasattr(task(), "sensitive")


def test_run_agent_level_normal_is_unchanged_and_high_routes_here(tmp_path, monkeypatch):
    # normal does not enter the high flow; level=high goes through run_high
    q = Seq("qwen", ['{"verdict":"x"}'])
    r = AR.run_agent(AR.AgentTask(name="n", prompt="p", required_keys=("verdict",)), bs(q, Seq("codex", ["x"]), Seq("claude", ["x"])))
    assert r.ok and r.backend == "qwen" and q.thinks == [""]
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    r = AR.run_agent(task(), bs(Seq("qwen", ["方案"]), Seq("codex", [verdict("pass")]), Seq("claude", ["x"])))
    assert r.ok and r.text == "方案" and r.data["verdict"] == "approved"


def test_minor_comments_counted_and_do_not_block(tmp_path):
    # Non-blocking minor comments are only counted and do not affect passing; dropping minor parsing fails
    cx = Seq("codex", [json.dumps({"verdict": "pass", "comments": "ok", "minor": ["a", "b", " "]})])
    r = H.run_high(task(), bs(Seq("qwen", ["v1"]), cx, Seq("claude", ["x"])), draft="初稿", log=tmp_path / "h.jsonl")
    assert r.approved and r.minor == 2


def test_high_review_task_uses_strong_models():
    """The high-tier review task carries Opus / GPT-6.1 sol (high reasoning). Fails if review_task drops the three model fields."""
    import inspect
    from gideon.agents import high as H
    src = inspect.getsource(H.run_high)
    assert 'tier="review"' in src


def test_high_review_task_drops_caller_claude_effort(tmp_path):
    """Review tasks use the review tier's thinking level and must not inherit the caller's claude_effort / codex_effort.
    Fails if review_task does not clear claude_effort -> when Codex is unavailable, Claude reviews at the caller's low level."""
    seen = []

    class Rec(Seq):
        def run(self, t, **kw):
            seen.append((t.name, t.tier, t.claude_effort, t.codex_effort))
            return super().run(t, **kw)
    down = Seq("codex", [AR.Attempt("codex", "unavailable")])
    H.run_high(task(claude_effort="low", codex_effort="low"),
               bs(Seq("qwen", ["方案"]), down, Rec("claude", [verdict("pass")])), log=tmp_path / "h.jsonl")
    rev = [s for s in seen if s[0].endswith("-review")]
    assert rev and all(s[1:] == ("review", "", "") for s in rev)
