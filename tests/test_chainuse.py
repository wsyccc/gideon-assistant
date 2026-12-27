# -*- coding: utf-8 -*-
"""Model call-order hard gate. Logic in gideon.dev.chainuse; queue cap in LocalLLM.chat(queue_max_s).
Chinese `approved` records below are the registry's data format (parsed by chainuse.approved_problem)."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon.dev import chainuse as CU
from gideon.dev import commitgate as CG
from gideon.gateway.llm import LLMConfig, LLMRateLimited, LocalLLM

ROOT = Path(__file__).resolve().parents[1]

ENTRY = '''
[[exception]]
id = "{id}"
file = "{file}"
kind = "{kind}"
reason = "runs Gideon's own tool loop, so it calls Qwen directly"
system_fallback = "{fb}"
'''
BYPASS = "from gideon.gateway.llm import LocalLLM\n\ndef go(cfg):\n    return LocalLLM(cfg).chat([], [])\n"


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


FB = "services/foo/fb.py"
FB_OK = "from gideon.agents.runner import run_agent\n\ndef f(t):\n    return run_agent(t)\n"


def _entry(root, file, kind="qwen_first", id="x1", fb=FB):
    _w(root, CU.EXC_FILE, ENTRY.format(id=id, file=file, kind=kind, fb=fb))
    if fb:
        _w(root, fb, FB_OK)


def test_real_repo_clean():
    # Fails if: someone adds a direct call site bypassing the runner without registering it (or a registration is stale / a system kind is registered)
    assert CU.problems(ROOT) == []


def test_unregistered_bypass_is_red(tmp_path):
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    out = CU.problems(tmp_path)
    assert any("services/foo/bar.py" in p and "not registered" in p for p in out)


def test_llm_chat_receiver_detected():
    assert CU.direct_in_text("def f(llm):\n    return llm.chat([], [])\n")
    assert not CU.direct_in_text("def f(x):\n    return x.chat([], [])\n")


def test_qwen_first_with_fallback_is_green(tmp_path):
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    _entry(tmp_path, "services/foo/bar.py")
    assert CU.problems(tmp_path) == []


def test_family_privacy_kind_is_gone(tmp_path):
    # The "family content stays on local Qwen" exception is gone; registering family_privacy again fails (restoring the old exception fails)
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    _entry(tmp_path, "services/foo/bar.py", kind="family_privacy")
    assert any("not allowed" in p for p in CU.problems(tmp_path))
    assert CU.KINDS == ("qwen_first", "cloud_first")


def test_missing_or_fake_fallback_is_red(tmp_path):
    # Direct call without a Codex->Claude fallback (Qwen-only) fails
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    _entry(tmp_path, "services/foo/bar.py", fb="")
    assert any("system_fallback" in p for p in CU.problems(tmp_path))
    _entry(tmp_path, "services/foo/bar.py")
    _w(tmp_path, FB, "x = 1\n")
    assert any("system_fallback" in p for p in CU.problems(tmp_path))


def test_stale_registration(tmp_path):
    _entry(tmp_path, "services/foo/bar.py")
    _w(tmp_path, "services/foo/bar.py", "x = 1\n")
    assert any("no longer call Qwen directly" in p for p in CU.problems(tmp_path))


def test_real_exceptions_all_have_fallback():
    assert CU.load(ROOT) and all(e.system_fallback for e in CU.load(ROOT) if e.kind == "qwen_first")


def test_commitgate_blocks_new_bypass(tmp_path, monkeypatch):
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: BYPASS if ref.startswith(":") else None)
    out = CG.chain_problems(tmp_path, [("A", "services/foo/bar.py")])
    assert out and "chain_exceptions" in out[0]
    _entry(tmp_path, "services/foo/bar.py")
    assert CG.chain_problems(tmp_path, [("A", "services/foo/bar.py")]) == []


# ---------------------------------------------------------------- cloud_first order exception

CLOUD = """
[[exception]]
id = "{id}"
file = "{file}"
kind = "cloud_first"
reason = "the system bot reads logs, screenshots and code; only the cloud investigation tier has those tools"
chain = "{chain}"
approved = "{approved}"
"""
# Chinese by design: `approved` records quote the owner in Chinese (「原话」 = own words, 「只用在」 = used only for), and the checker parses them.
DEMOTED = 'ORDER = ("codex", "claude", "qwen")\n'
OK = dict(id="c1", file="services/foo/bar.py", chain="codex,claude,qwen",
          approved="Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在 bar.py 的复查")


def test_demoted_order_detected():
    # Recognized: backend-only tuples containing qwen not in first place; not recognized: qwen first, only the two cloud tiers, mixed with other literals
    assert CU.demoted_orders(DEMOTED) == [("codex", "claude", "qwen")]
    assert CU.demoted_orders('X = ["claude", "qwen"]\n') == [("claude", "qwen")]
    assert not CU.demoted_in_text('A = ("qwen", "codex", "claude")\nB = ("codex", "claude")\nC = ("codex", "qwen", "x")\n')
    # chains containing agy are recognized too (removing agy from BACKENDS fails this); a four-tier main chain led by qwen is not a demotion
    assert CU.demoted_orders('L = ("codex", "agy", "claude", "qwen")\n') == [("codex", "agy", "claude", "qwen")]
    assert not CU.demoted_in_text('M = ("qwen", "codex", "agy", "claude")\nR = ("codex", "agy", "claude")\n')


def test_unregistered_demoted_order_is_red(tmp_path):
    # Someone moves Qwen back without registering cloud_first -> fails (removing the demoted_sites check makes this fail)
    _w(tmp_path, "services/foo/bar.py", DEMOTED)
    assert any("cloud_first" in p and "services/foo/bar.py" in p for p in CU.problems(tmp_path))


def test_cloud_first_registered_is_green_and_checked(tmp_path):
    _w(tmp_path, "services/foo/bar.py", DEMOTED)
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**OK))
    assert CU.problems(tmp_path) == []
    # Registered order differs from code / qwen removed / approver missing / approval lacks Alex's own words -> fails
    for bad in (dict(OK, chain="claude,codex,qwen"), dict(OK, chain="codex,claude"), dict(OK, approved=""),
                dict(OK, approved="Alex 2026-11-12 拍板只系统机器人复查用")):
        _w(tmp_path, CU.EXC_FILE, CLOUD.format(**bad))
        assert CU.problems(tmp_path), bad
    # Order in code reverted to Qwen-first -> registration stale -> fails
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**OK))
    _w(tmp_path, "services/foo/bar.py", 'ORDER = ("qwen", "codex", "claude")\n')
    assert any("no longer contain a demoted order" in p for p in CU.problems(tmp_path))


@pytest.mark.parametrize("approved,missing", [
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在复查", ()),
    ("2026-11-12 原话「这种事情可以再找 codex 复查」,只用在复查", ("Alex",)),
    ("Alex 11 月 12 日原话「这种事情可以再找 codex 复查」,只用在复查", ("date",)),
    ("Alex 2026-11-12 拍板:这种事情可以再找 codex 复查,只用在复查", ("quote",)),
    ("Alex 2026-11-12 原话「复查」,只用在 triage 的复查那一步", ("quote",)),          # too short inside the quotes to count
    ("Alex 20261-11-12 原话「这种事情可以再找 codex 复查」", ("date",)),             # no digits glued around the date
    ("短", ("too short",)),
    # Invalid date, future date, whitespace-only quote, no scope
    ("Alex 2026-13-45 原话「这种事情可以再找 codex 复查」,只用在复查", ("date",)),
    ("Alex 2099-01-01 原话「这种事情可以再找 codex 复查」,只用在复查", ("date",)),
    ("Alex 2026-11-12 原话「      」,只用在 triage 的复查那一步", ("quote",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」", ("scope",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用于复查", ()),
    # Nothing after 「只用在」 (only used in)
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在", ("scope",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在 。", ("scope",)),
    # An old date quoted in the text masks a future date under Alex; ellipsis as scope
    ("Alex 2099-01-01 原话「2026-11-12 那次告警可以再找 codex 复查」,只用在复查", ("date",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」;Alex 2099-01-01 再确认,只用在复查", ("date",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用于……", ("scope",)),
    # An "Alex date" mentioned inside the quote is not the approval date (neither substitutes nor blocks); a full-width comma also bounds the scope
    ("原话「Alex 2026-11-12 说过可以再找 codex 复查」,只用在复查", ("date",)),
    ("Alex 2026-11-12 原话「下周 Alex 2099-01-01 再看,现在先找 codex 复查」,只用在复查", ()),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在\uff0c具体范围待确认", ("scope",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在\uff08待定\uff09", ("scope",)),
    # Nested quotes count as the quote whole; an ASCII period (followed by whitespace) bounds the scope, dots in file names do not
    ("Alex 2026-11-12 原话「外层「内层」 Alex 2099-01-01 只用在复查」", ("scope",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在. 范围待定", ("scope",)),
    ("Alex 2026-11-12 原话「这种事情可以再找 codex 复查」,只用在 triage.py 第一遍", ()),
])
def test_cloud_first_approved_needs_alex_quote(approved, missing):
    # Fails if: approved only checks length, letting a record without "Alex + real date +
    #          quoted words + scope" pass (a bare "approved" could demote Qwen); or a complete record is wrongly blocked
    import datetime as dt
    why = CU.approved_problem(approved, today=dt.date(2026, 11, 24))
    assert bool(why) == bool(missing), why
    assert all(m in why for m in missing), why


def test_duplicate_exception_id_is_red(tmp_path):
    # Fails if: two entries with the same id pass (domain sessions edit per entry, ids only compared with others)
    _w(tmp_path, "services/foo/bar.py", BYPASS)
    _w(tmp_path, "services/foo/baz.py", BYPASS)
    _w(tmp_path, CU.EXC_FILE, ENTRY.format(id="x1", file="services/foo/bar.py", kind="qwen_first", fb=FB)
       + ENTRY.format(id="x1", file="services/foo/baz.py", kind="qwen_first", fb=FB))
    _w(tmp_path, FB, FB_OK)
    assert any("duplicate id" in p and "x1" in p for p in CU.problems(tmp_path))


def test_commitgate_cloud_first_entry_does_not_cover_new_bypass(tmp_path, monkeypatch):
    # Fails if: a file registered as cloud_first adds a direct Qwen call and the commit gate treats cloud_first as
    #          "direct call registered" (no qwen_first / fallback record; only the push tests would catch it)
    both = DEMOTED + BYPASS
    _w(tmp_path, "services/foo/bar.py", both)
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**OK))
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: both if ref.startswith(":") else DEMOTED)
    out = CG.chain_problems(tmp_path, [("M", "services/foo/bar.py")])
    assert out and "local Qwen directly" in out[0]


def test_cloud_first_file_with_extra_demoted_order_is_red(tmp_path, monkeypatch):
    # Fails if: a file keeps its registered demoted order and adds another one for a different call; registry check only needs
    #          to match one and the commit gate only checks the file is registered -> the unapproved order passes both; or a single registered order is wrongly blocked
    two = DEMOTED + 'OTHER = ("claude", "qwen", "codex")\n'
    _w(tmp_path, "services/foo/bar.py", two)
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**OK))
    assert any("unregistered demoted order" in p and "claude,qwen,codex" in p for p in CU.problems(tmp_path))
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: two if ref.startswith(":") else DEMOTED)
    out = CG.chain_problems(tmp_path, [("M", "services/foo/bar.py")])
    assert out and "claude,qwen,codex" in out[0]
    _w(tmp_path, "services/foo/bar.py", DEMOTED)
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: DEMOTED)
    assert CU.problems(tmp_path) == [] and CG.chain_problems(tmp_path, [("M", "services/foo/bar.py")]) == []


def test_commitgate_blocks_removing_registration_still_in_use(tmp_path, monkeypatch):
    # Fails if: a commit only removes the registration while call sites / direct calls / demoted orders remain and the commit gate finds nothing
    #          "new" and lets it pass (only push tests fail) -- incl. qwen_first replaced by cloud_first (direct registration removed), id cleared, direct calls in
    #          path-recognized legacy files, code file renamed, registry moved entirely; or code deleted too / registry unchanged wrongly blocked
    from gideon.dev import agentuse as AU
    use = '\n[[use]]\nid = "u1"\nfile = "services/foo/bar.py"\ncode_part = "x"\n'
    q = ENTRY.format(id="q1", file="services/foo/bar.py", kind="qwen_first", fb=FB)
    m = {}
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: m.get(ref))
    monkeypatch.setattr(CG, "_staged_renames", lambda root: {})

    def red(want, **kw):
        out = CG.removed_registration_problems(tmp_path, [])
        assert len(out) == 1 and want in out[0], out

    m.update({f"HEAD:{AU.USES_FILE}": use, f":{AU.USES_FILE}": "# all removed\n", ":services/foo/bar.py": FB_OK})
    red("calls an agent")
    m[f":{AU.USES_FILE}"] = use.replace('id = "u1"', 'id = ""')                    # cleared id = not registered
    red("calls an agent")
    m[f":{AU.USES_FILE}"] = None                                                  # registry moved / renamed
    red("calls an agent")
    m[f":{AU.USES_FILE}"] = use                                                   # registry unchanged: not checked
    assert CG.removed_registration_problems(tmp_path, []) == []
    m.update({f"HEAD:{CU.EXC_FILE}": q, f":{CU.EXC_FILE}": CLOUD.format(**OK), ":services/foo/bar.py": BYPASS + DEMOTED})
    red("local Qwen directly")                                                          # qwen_first → cloud_first
    m.update({f"HEAD:{CU.EXC_FILE}": CLOUD.format(**OK), f":{CU.EXC_FILE}": "", ":services/foo/bar.py": DEMOTED})
    red("puts Qwen later")
    alex = next(iter(AU.DIRECT_BYPASS_FILES))
    m.update({f"HEAD:{CU.EXC_FILE}": ENTRY.format(id="k", file=alex, kind="qwen_first", fb=FB), f":{alex}": BYPASS})
    out = CG.removed_registration_problems(tmp_path, [])
    assert any(alex in p and "local Qwen directly" in p for p in out), out             # direct calls in path-recognized legacy files are checked too
    m.update({f"HEAD:{CU.EXC_FILE}": CLOUD.format(**OK), f":{CU.EXC_FILE}": "", ":services/foo/bar.py": None,
              ":services/foo/new.py": DEMOTED})
    monkeypatch.setattr(CG, "_staged_renames", lambda root: {"services/foo/bar.py": "services/foo/new.py"})
    red("puts Qwen later")                                                               # renamed: check the new path
    m[":services/foo/new.py"] = None                                              # code file deleted too
    assert CG.removed_registration_problems(tmp_path, []) == []
    m.update({":services/foo/new.py": "x = 1\n"})                                # demoted order removed, registration removed with it
    assert CG.removed_registration_problems(tmp_path, []) == []


def test_commitgate_swapped_order_after_dropping_registration(tmp_path, monkeypatch):
    # Fails if: the same commit drops the cloud_first registration and swaps the existing demoted order for another -- skipping the whole file
    #          because HEAD already had a demoted order lets an unapproved new order be committed
    swapped = 'ORDER = ("claude", "codex", "qwen")\n'
    _w(tmp_path, "services/foo/bar.py", swapped)
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: swapped if ref.startswith(":") else DEMOTED)
    out = CG.chain_problems(tmp_path, [("M", "services/foo/bar.py")])
    assert out and "cloud_first" in out[0]


def test_commit_registry_filter_keeps_errors_of_ids_containing_unregistered_word(tmp_path):
    # Fails if: the commit gate filters the two "in code, not registered" lines by substring, so when an entry id contains
    #          that word, its approval / duplicate-id errors are filtered too
    _w(tmp_path, "services/foo/bar.py", DEMOTED)
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**dict(OK, id="not registered-exception", approved="")))
    out = CG.chain_registry_problems(tmp_path, [("M", CU.EXC_FILE)])
    assert any("approved" in p for p in out), out
    # Filtering by message prefix can also be fooled by an id with the same prefix -> the commit gate uses problems(unregistered=False)
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**dict(OK, id=CU.UNREG_DEMOTED + "x", approved="")))
    assert any("approved" in p for p in CG.chain_registry_problems(tmp_path, [("M", CU.EXC_FILE)]))
    _w(tmp_path, CU.EXC_FILE, "")
    out = CG.chain_registry_problems(tmp_path, [("M", CU.EXC_FILE)])
    assert not any(p.startswith(CU.UNREG_DEMOTED) for p in out)        # the "not registered" line is still left to chain_problems per commit
    assert any(p.startswith(CU.UNREG_DEMOTED) for p in CU.problems(tmp_path))      # the registry gate (push tests) still reports it


def test_real_cloud_first_entries_carry_alex_quote():
    # Fails if: real-repo cloud_first approval records do not qualify (approved_problem tightened without re-checking real entries)
    assert all(CU.approved_problem(e.approved) == "" for e in CU.load(ROOT) if e.kind == "cloud_first")


def test_system_bot_order_is_qwen_first_again():
    # Design decision: the system bot investigation chain is back to Qwen -> Codex -> Claude (overriding an earlier "Codex first").
    # A demoted order tuple reappearing in sysagent, or a leftover cloud_first registration -> fails
    assert CU.demoted_orders((ROOT / "services/feishu_bot/sysagent.py").read_text(encoding="utf-8")) == []
    assert not any(e.file == "services/feishu_bot/sysagent.py" for e in CU.load(ROOT))


def test_commitgate_blocks_new_demoted_order(tmp_path, monkeypatch):
    _w(tmp_path, "services/foo/bar.py", DEMOTED)
    monkeypatch.setattr(CG, "_git_show", lambda root, ref: DEMOTED if ref.startswith(":") else None)
    out = CG.chain_problems(tmp_path, [("A", "services/foo/bar.py")])
    assert out and "cloud_first" in out[0]
    _w(tmp_path, CU.EXC_FILE, CLOUD.format(**OK))
    assert CG.chain_problems(tmp_path, [("A", "services/foo/bar.py")]) == []


# ---------------------------------------------------------------- queue cap passed per request

class _R:
    def __init__(self, ok, advice="", retry="3"):
        self.ok, self.advice, self.retry_after_s = ok, advice, retry
        self.failure, self.stop_reason, self.detail = "busy", "x", ""
        self.truncated, self.tool_calls, self.text = False, None, "done"


class _Client:
    def __init__(self, busy_times):
        self.busy, self.calls = busy_times, []

    def capabilities(self):
        raise RuntimeError("no")

    def chat(self, messages, **kw):
        self.calls.append(kw)
        if len(self.calls) <= self.busy:
            return _R(False, "defer_or_fallback")
        return _R(True)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _llm(c, clk, **kw):
    return LocalLLM(LLMConfig(base_url="http://x"), client=c, sleep=clk.sleep, clock=clk, **kw)


def test_queue_waits_then_succeeds():
    clk, c = _Clock(), _Client(3)
    assert _llm(c, clk, queue_max_s=100).chat([], [])["content"] == "done"
    assert len(c.calls) == 4 and clk.t == 9.0


def test_queue_per_request_override_and_timeout():
    clk, c = _Clock(), _Client(999)
    with pytest.raises(LLMRateLimited):
        _llm(c, clk, queue_max_s=100).chat([], [], queue_max_s=10)       # per-request cap overrides the constructor value
    assert clk.t <= 10
    clk2, c2 = _Clock(), _Client(999)
    with pytest.raises(LLMRateLimited):
        _llm(c2, clk2).chat([], [])                                      # default 0 = no queueing, raise immediately
    assert len(c2.calls) == 1 and clk2.t == 0


def test_listener_sets_chat_queue_cap():
    src = (ROOT / "services/feishu_bot/listener.py").read_text(encoding="utf-8")
    assert "CHAT_QUEUE_MAX_S = 100.0" in src and "queue_max_s=CHAT_QUEUE_MAX_S" in src


def test_registry_check_only_when_registry_touched(tmp_path):
    # Fails if: a commit that does not touch the registry still runs the full-table check and wrongly blocks in a config-only temp repo (registered files missing)
    _entry(tmp_path, "src/gone.py")
    assert CG.chain_registry_problems(tmp_path, [("M", "docs/x.md")]) == []
    assert CG.chain_registry_problems(tmp_path, [("M", CU.EXC_FILE)])
