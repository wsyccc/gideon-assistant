# -*- coding: utf-8 -*-
"""LangGraph commit gate flowcheck (rule code.langgraph-for-flows) + the graph receipt at done + the start-of-work graph index."""
from __future__ import annotations

import ast
import inspect
import json
import re
import subprocess
from pathlib import Path

import pytest

from gideon.dev import commitgate as CGT
from gideon.dev import flowcheck as FC

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = next(p for p in FC.MUST if p.endswith("doctor/run.py"))
DISPATCH = next(p for p in FC.MUST if p.endswith("dev/dispatch.py"))


def OPEN(item_id: str) -> bool:
    """Check of a 「待迁移」 backlog item: tests do not touch the backlog DB, treat it as open."""
    return True


def _flow_src(name: str = "handle", pad: int = 40) -> str:
    """A flow-like function: 6 steps, 4 branches on step results, padded to enough lines."""
    body = ["    a = fetch_one(x)", "    if not a:", "        return fallback_one(x)",
            "    b = judge_two(a)", "    if b.ok:", "        c = answer_three(b)", "    else:",
            "        c = search_four(a)", "    if c is None:", "        c = retry_five(a)",
            "    d = push_six(c)", "    if d:", "        record_seven(d)"]
    body += [f"    n{i} = {i}" for i in range(pad)]
    return f"def {name}(x):\n" + "\n".join(body) + "\n    return c\n"


def _linear_src(pad: int = 60) -> str:
    """Long and calls many functions but never branches on results (linear thin shell) → not flow-like."""
    body = [f"    step_{i}(x)" for i in range(10)] + [f"    n{i} = {i}" for i in range(pad)]
    return "def thin(x):\n" + "\n".join(body) + "\n"


def _fn(src):
    return next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef))


def test_shape_tells_flow_from_linear():
    # Red if: the shape criteria miss a multi-step branching flow, or take a linear thin shell for a flow
    assert FC.flowlike(FC.shape(_fn(_flow_src())))
    assert not FC.flowlike(FC.shape(_fn(_linear_src())))
    assert not FC.flowlike(FC.shape(_fn(_flow_src(pad=5))))      # too short


def test_shape_retry_loop():
    # Red if: tier-switch / retry loops (iterate chain and break) are not recognised
    src = ("def go(x):\n    r = first(x)\n    for tier in chain_of(x):\n        r = call_tier(tier, x)\n"
           "        if r:\n            break\n" + "".join(f"    s{i} = helper_{i}(r)\n" for i in range(50)))
    s = FC.shape(_fn(src))
    assert s["retry"] and FC.flowlike(s)


def test_new_flowlike_function_hints_unless_flowgraph_skip_or_entry():
    # Red if: a new flow-shaped function gets no hint; or one still does despite flowgraph / the not-needed list / main entry
    p = "src/gideon/idle/newflow.py"
    hs = FC.file_hints(p, _flow_src(), None, set())
    assert [(h.func, h.kind) for h in hs] == [("handle", "shape")]
    uses = "from gideon.adapters import flowgraph as FG\n" + _flow_src().replace("    return c\n", "    return FG.trace(c)\n")
    assert FC.file_hints(p, uses, None, set()) == []
    only_import = "from gideon.adapters import flowgraph as FG\n" + _flow_src()      # imported but this function uses no graph
    assert [h.func for h in FC.file_hints(p, only_import, None, set())] == ["handle"]
    assert FC.file_hints("src/gideon/connectors/x.py", _flow_src(), None, set()) == []
    assert FC.file_hints("src/gideon/dev/x.py", _flow_src(), None, set()) == []
    assert FC.file_hints(p, _flow_src("main"), None, set()) == []


def test_modified_function_needs_big_change():
    # Red if: a small change to an old function hints too (noise), or a big change does not
    p = "services/x/watch.py"
    src = _flow_src()
    n = src.count("\n")
    assert FC.file_hints(p, src, src, {3, 4}) == []
    assert [h.kind for h in FC.file_hints(p, src, src, set(range(1, n + 1)))] == ["shape"]


def test_must_list_hints_on_change_even_if_not_flowlike():
    # Red if: a big change to a must-use function gets no hint (whatever its shape)
    p = "src/gideon/doctor/run.py"
    src = "def process(case, deps):\n" + "".join(f"    x{i} = {i}\n" for i in range(40)) + "    return ''\n"
    hs = FC.file_hints(p, src, src, set(range(1, 42)))
    assert [(h.func, h.kind) for h in hs] == [("process", "must")]
    assert FC.file_hints(p, src, src, {2, 3}) == []
    graph = "from ..adapters import flowgraph as FG\nAPP = FG.build\n"
    assert FC.file_hints(p, graph + src.replace("return ''", "return APP"), src, set(range(1, 44))) == []
    # only another function in the file was migrated: this must-use one does not touch the graph, still hinted
    other = graph + "def helper():\n    return APP\n\n" + src
    assert [h.func for h in FC.file_hints(p, other, src, set(range(1, 50)))] == ["process"]


def test_must_does_not_unskip_rest_of_file():
    # Red if: dispatch being on the must-use list pulls the rest of its file into the shape scan (dev/ is on the not-needed list)
    assert FC.file_hints(DISPATCH, _flow_src("_other_flow"), None, set()) == []


def test_changed_lines_parses_unified_zero():
    # Red if: new-side line numbers from a -U0 diff are wrong (big changes missed)
    diff = "@@ -1,2 +1,3 @@\n+a\n@@ -10 +11 @@\n+b\n@@ -20,3 +22,0 @@\n@@ -40,5 +41,2 @@\n"
    assert FC.changed_lines(diff) == {1: 1, 2: 1, 3: 1 + 2, 11: 1 + 1, 22: 3, 41: 1, 42: 1 + 5}


def test_replacing_15_lines_counts_as_30():
    # Red if: a replacement (delete 15, add 15) counts as 15 lines only and a big change to a must-use function is missed
    src = "def process(case, deps):\n" + "".join(f"    x{i} = {i}\n" for i in range(20)) + "    return ''\n"
    assert FC.file_hints(DOCTOR, src, src, FC.changed_lines("@@ -2,15 +2,15 @@\n")) != []


def test_unaliased_dotted_import_does_not_mark_every_gideon_use():
    # Red if: `import gideon.adapters.flowgraph` makes the whole gideon name count as graph, skipping functions that call other gideon modules
    p = "src/gideon/idle/newflow.py"
    head = "import gideon.adapters.flowgraph\nimport gideon.notifyclient\n"
    other = _flow_src().replace("    return c\n", "    return gideon.notifyclient.push(c)\n")
    assert [h.func for h in FC.file_hints(p, head + other, None, set())] == ["handle"]
    uses = _flow_src().replace("    return c\n", "    return gideon.adapters.flowgraph.trace(c)\n")
    assert FC.file_hints(p, head + uses, None, set()) == []


def test_pure_deletion_inside_must_function_counts():
    # Red if: deleting ≥30 lines from a must-use function (pure deletion) counts as 0 changed lines, no hint
    src = "def process(case, deps):\n    a = 1\n    return ''\n"
    assert FC.file_hints(DOCTOR, src, src, FC.changed_lines("@@ -3,35 +2,0 @@\n")) != []


def test_must_list_matches_rule_and_code():
    # Red if: the rule's "Required for" list differs from flowcheck.MUST, or a listed function was renamed / removed (the hint goes silent)
    rule = (ROOT / "rules/code/code.langgraph-for-flows.md").read_text("utf-8")
    must_line = next(ln for ln in rule.splitlines() if ln.startswith("**Required for**"))
    for path, funcs in FC.MUST.items():
        stem = Path(path).stem
        assert re.search(rf"{stem}\.", must_line), (path, must_line)
        names = set(FC._defs(ast.parse((ROOT / path).read_text("utf-8"))))     # qualified names (Class.method)
        for f in funcs:
            assert f.rsplit(".", 1)[-1] in must_line, f
            assert f in names, f"{f} not found in {path}"
    # reverse direction: every item in the rule matches one MUST entry (path tail + same function set); extra in rule / removed from MUST is red too
    toks = re.search(r"`([^`]+)`", must_line).group(1).split()
    assert len(toks) == len(FC.MUST), toks
    for tok in toks:
        hint, funcs = tok.split(".", 1)
        hit = [p for p in FC.MUST if p.endswith(f"/{hint}.py")]
        assert len(hit) == 1, (tok, hit)
        assert set(funcs.split("/")) == {f.rsplit(".", 1)[-1] for f in FC.MUST[hit[0]]}, tok


def test_must_matches_qualified_name_not_bare_name():
    # Red if: MUST matches by bare name — a same-named method of another class in a SKIP dir (core/executor.py), or a nested
    # same-named function, is also treated as must-use and hinted
    ex = "src/gideon/core/executor.py"
    body = "".join(f"        x{i} = {i}\n" for i in range(40))
    src = f"class Other:\n    def execute(self):\n{body}"
    assert FC.file_hints(ex, src, None, set()) == []
    src = f"class Executor:\n    def execute(self):\n{body}"
    assert [(h.func, h.kind) for h in FC.file_hints(ex, src, None, set())] == [("Executor.execute", "must")]
    nested = "def helper():\n    def process():\n        return 1\n    return process\n"
    assert FC.file_hints(DOCTOR, nested, None, set()) == []


def _inventory_paths() -> dict[str, set[str]]:
    """`short/path.py::func / func` named in column 1 of each row of the inventory's first table (use a graph) → {repo file: {last name part}}."""
    text = (ROOT / "docs/design/langgraph-inventory.md").read_text("utf-8")
    files = [str(p.relative_to(ROOT)) for d in ("src", "services") for p in (ROOT / d).rglob("*.py")]
    out: dict[str, set[str]] = {}
    for row in text.splitlines():
        if not row.startswith("| ") or row.startswith(("| Flow", "| ---")):
            continue
        for seg in re.findall(r"`([^`]+)`", row.split(" | ")[0]):
            path, _, funcs = seg.partition("::")
            assert path.endswith(".py"), f"write inventory column 1 as `path.py::func`, cannot parse: {seg}"   # module.func cannot be reconciled
            hit = [f for f in files if f == path or f.endswith("/" + path)]
            assert len(hit) == 1, (seg, hit)    # ambiguous short path / file removed or renamed → update the inventory
            out.setdefault(hit[0], set()).update(
                x.strip().rsplit(".", 1)[-1] for x in funcs.split("/") if x.strip())
    return out


def test_inventory_graph_rows_are_scanned():
    # Red if: a flow the inventory marks "use a graph" sits in a SKIP dir but is in neither MUST nor UNSKIP (no hint even on big changes);
    # for a MUST-only file, the entry function the inventory names is not in MUST (e.g. Dispatcher._dispatch);
    # or a MUST / UNSKIP file is not in the inventory (list and inventory drifted apart)
    inv = _inventory_paths()
    for f, funcs in inv.items():
        assert not FC.skipped(f) or f in FC.MUST or f in FC.UNSKIP, f
        if FC.skipped(f) and f not in FC.UNSKIP:
            assert funcs <= {m.rsplit(".", 1)[-1] for m in FC.MUST[f]}, (f, funcs)
    for f in list(FC.MUST) + list(FC.UNSKIP):
        assert f in inv, f"{f} is not in docs/design/langgraph-inventory.md"
    for f in FC.UNSKIP:
        assert FC.skipped(f), f"{f} is not skipped anyway, UNSKIP is redundant"


def test_skip_names_match_file_name_not_directory():
    # Red if: gate / render / CLI file-name globs match the whole path, and fnmatch's * crosses / → all of gateway/ skipped as gates
    # (new flows in gateway/say.py and gateway/agent.py were never hinted)
    assert not FC.skipped("src/gideon/gateway/say.py")
    assert [h.kind for h in FC.file_hints("src/gideon/gateway/say.py", _flow_src(), None, set())] == ["shape"]
    for p in ("src/gideon/deals/gate.py", "src/gideon/lark_render.py", "src/gideon/idle/cli.py",
              "services/deals_kb/test_x.py", "src/gideon/dev/x.py", "src/gideon/dev/pushgate.py"):
        assert FC.skipped(p), p
    # gate names are exact: a `*gate*` substring would silently skip non-gate files such as aggregate / delegate / investigate
    for p in ("services/x/aggregate.py", "src/gideon/deals/delegate.py", "services/feishu_bot/investigate.py"):
        assert not FC.skipped(p), p


def test_unskip_file_gets_shape_hint_but_rest_of_dir_stays_skipped():
    # Red if: UNSKIP has no effect (new flows in connectors / dev / agents files the inventory marks for graphs get no hint),
    # or it also opens other files in the same dir; ownerdecide / gaps still skipped after being re-judged
    assert [h.kind for h in FC.file_hints("src/gideon/connectors/school_day.py", _flow_src(), None, set())] == ["shape"]
    assert [h.kind for h in FC.file_hints("src/gideon/dev/swscan_global.py", _flow_src(), None, set())] == ["shape"]
    assert FC.file_hints("src/gideon/connectors/calendar_write.py", _flow_src(), None, set()) == []
    assert [h.kind for h in FC.file_hints("services/feishu_bot/gaps.py", _flow_src(), None, set())] == ["shape"]
    assert [h.func for h in FC.file_hints("src/gideon/ownerdecide.py", _flow_src("_newflow"), None, set())] == ["_newflow"]
    assert FC.file_hints("src/gideon/mcpgw/cli.py", _flow_src("main"), None, set()) == []   # entry is still a thin shell


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          capture_output=True, text=True, check=True).stdout


def _staged_flow_repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "README").write_text("x")
    _git(tmp_path, "add", "README")
    _git(tmp_path, "commit", "-qm", "init")
    f = tmp_path / "src/gideon/idle/newflow.py"
    f.parent.mkdir(parents=True)
    f.write_text(_flow_src())
    _git(tmp_path, "add", ".")
    return CGT.staged(tmp_path)


@pytest.mark.rule_fixture("code.langgraph-for-flows")
def test_problems_blocks_records_and_waivers(tmp_path):
    # Red if: a staged new multi-step flow without a graph is not blocked / not logged; still blocked with n/a or 「待迁移 bl-…」;
    # the waiver text is not logged (false-positive / migration stats need it); 「待迁移」 without an item id or a too-short n/a reason passes
    changes = _staged_flow_repo(tmp_path)
    bad = FC.problems(tmp_path, changes, "feat: x", "sess1")
    assert len(bad) == 1 and "newflow.py::handle" in bad[0] and "Flowgraph: n/a" in bad[0] and "待迁移 bl-" in bad[0]
    log = tmp_path / ".git" / FC.LOG_REL
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert rows[-1]["func"] == "handle" and rows[-1]["waived"] == "" and rows[-1]["session"] == "sess1"
    assert FC.problems(tmp_path, changes, "feat: x\n\nFlowgraph: n/a — one-off data migration script", "s") == []
    assert json.loads(log.read_text().splitlines()[-1])["waived"].startswith("one-off")
    # 「待迁移」 only covers small fixes to functions already in MUST: new shape hits are still blocked and logged as not waived
    assert FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 bl-1234abcd", "s", item_open=OPEN) != []
    assert json.loads(log.read_text().splitlines()[-1])["waived"] == ""
    assert FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: n/a — no", "s") != []


def test_defer_waiver_only_for_existing_must_functions(tmp_path):
    # Red if: 「待迁移 bl-…」 also lets new functions / shape hits through (looser than n/a); or a small fix to a MUST function is still blocked; no item id counts
    _git(tmp_path, "init", "-q")
    body = "".join(f"    x{i} = {i}\n" for i in range(40))
    f = tmp_path / DOCTOR
    f.parent.mkdir(parents=True)
    f.write_text("def process(case, deps):\n    return ''\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    f.write_text("def process(case, deps):\n" + body + "    return ''\n")
    _git(tmp_path, "add", ".")
    changes = CGT.staged(tmp_path)
    assert FC.problems(tmp_path, changes, "fix: x", "s") != []
    assert FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 later", "s") != []
    assert FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 bl-1234abcd", "s", item_open=OPEN) == []
    log = tmp_path / ".git" / FC.LOG_REL
    assert json.loads(log.read_text().splitlines()[-1])["waived"] == "待迁移 bl-1234abcd"
    # item not found / closed → rejected; backlog DB unreachable → rejected too (⛔ counted as pass), message says why
    asked: list[str] = []
    gone = FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 bl-1234abcd", "s",
                       item_open=lambda i: asked.append(i) or False)
    assert asked == ["bl-1234abcd"] and gone and "not found or closed" in gone[0]
    unknown = FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 bl-1234abcd", "s", item_open=lambda i: None)
    assert unknown and "cannot check" in unknown[0]
    assert json.loads(log.read_text().splitlines()[-1])["waived"] == ""
    # more than DEFER_MAX changed lines = a rewrite, not a small fix: 「待迁移」 rejected
    f.write_text("def process(case, deps):\n" + "".join(f"    y{i} = {i}\n" for i in range(FC.DEFER_MAX + 1))
                 + "    return ''\n")
    _git(tmp_path, "add", ".")
    changes = CGT.staged(tmp_path)
    assert FC.problems(tmp_path, changes, "fix: x\n\nFlowgraph: 待迁移 bl-1234abcd", "s", item_open=OPEN) != []


def test_backlog_open_reads_item_status(monkeypatch):
    # Red if: the 「待迁移」 check takes a closed or missing item as open, or raises / says open when the backlog DB fails
    from gideon.dev import backlog as B

    class Item:
        def __init__(self, status):
            self.status = status

    class Fake:
        def __init__(self, status=None, err=None):
            self.status, self.err = status, err

        def __call__(self):
            return self

        def get(self, item_id):
            if self.err:
                raise self.err
            return Item(self.status)
    for status, want in (("open", True), ("blocked", True), ("done", False), ("dropped", False)):
        monkeypatch.setattr(B, "Backlog", Fake(status))
        assert FC.backlog_open("bl-1234abcd") is want
    monkeypatch.setattr(B, "Backlog", Fake(err=B.BacklogError("not found")))
    assert FC.backlog_open("bl-1234abcd") is False
    monkeypatch.setattr(B, "Backlog", Fake(err=RuntimeError("cannot connect")))
    assert FC.backlog_open("bl-1234abcd") is None


def test_pure_rename_is_not_new(tmp_path):
    # Red if: after git mv the old source is looked up in HEAD under the new path, so all existing flow functions count as new
    _git(tmp_path, "init", "-q")
    old = tmp_path / "src/gideon/idle/oldflow.py"
    old.parent.mkdir(parents=True)
    old.write_text(_flow_src())
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    _git(tmp_path, "mv", "src/gideon/idle/oldflow.py", "src/gideon/idle/newname.py")
    changes = CGT.staged(tmp_path)
    assert changes == [("R", "src/gideon/idle/newname.py")]
    assert FC.hints(tmp_path, changes) == []


def test_commitgate_flow_verdict_wired_and_never_crashes(monkeypatch, capsys):
    # Red if: the commit gate no longer calls flowcheck's criteria (blocking dead); or a crash in the gate reaches the commit / counts as a block
    v = FC.Verdict([], [], "", ["LangGraph gate:x"])
    monkeypatch.setattr(FC, "verdict", lambda *a, **k: v)
    assert CGT.flow_verdict(Path("."), [], "") is v
    src = inspect.getsource(CGT.check)
    # trailer / logging happen only after the block decision (⛔ no commit-proxy record for a blocked commit)
    assert src.index("flow_verdict(") < src.index("if proxied and v.ok:") < src.index("if not v.ok:")
    def boom(*a, **k):
        raise RuntimeError("broken")
    monkeypatch.setattr(FC, "verdict", boom)
    assert CGT.flow_verdict(Path("."), [], "") is None
    assert "not blocking this time" in capsys.readouterr().out
    monkeypatch.setattr(FC, "record", boom)
    CGT.flow_record(Path("."), FC.Verdict([FC.Hint("p", "f", 1, "shape", "x")], [], "", []), "s")
    assert "commit unaffected" in capsys.readouterr().out


def test_commit_gate_check_returns_1_on_flow_problem(tmp_path, monkeypatch, capsys):
    # Red if: the commit gate computes a LangGraph gate reason yet passes (rc 0) — blocking exists only in the docs
    _git(tmp_path, "init", "-q")
    (tmp_path / "notes.md").write_text("n\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    (tmp_path / "notes.md").write_text("n2\n")
    _git(tmp_path, "add", ".")
    msg = tmp_path / "msg"
    msg.write_text("docs: notes\n")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    hit = FC.Hint("src/gideon/idle/x.py", "handle", 1, "shape", "x")
    recorded: list = []
    monkeypatch.setattr(FC, "record", lambda root, found, session, waived, kept=None: recorded.append(waived))
    monkeypatch.setattr(FC, "verdict", lambda *a, **k: FC.Verdict([hit], [hit], "", ["LangGraph gate (test):x"]))
    assert CGT.check(tmp_path, msg) == 1
    assert "LangGraph gate (test)" in capsys.readouterr().out
    assert recorded == [""]                         # only this gate blocks: log it (needed for the false-positive rate)
    waivers = tmp_path / ".git" / "gideon-gate-waivers.log"
    monkeypatch.setattr(FC, "verdict", lambda *a, **k: FC.Verdict([hit], [], "one-off data migration", []))
    assert CGT.check(tmp_path, msg) == 0
    # waivers go to the escape-hatch log (same trail as Tests: / Docs-Sync:)
    assert recorded[-1] == "one-off data migration" and "Flowgraph: one-off data migration" in waivers.read_text()
    # another gate rejects → nothing landed, ⛔ no logging
    monkeypatch.setattr(CGT, "agent_use_problems", lambda *a, **k: ["another gate (test)"])
    n = len(recorded)
    assert CGT.check(tmp_path, msg) == 1
    assert len(recorded) == n


# ---------- criteria fixes (false positives from replaying 7 days of real commits) ----------

def _thin(name: str, imp: str, call: str) -> str:
    """Thin shell: the function imports another module and calls it (a big change like this = handing the flow to a graph elsewhere)."""
    return f"def {name}(x):\n    {imp}\n    return {call}(x)\n"


def test_delegating_to_graph_module_counts_as_graph():
    # Red if: a MUST function turned into a thin shell over a graph in another module (notifyfeishu.deliver → notifydeliver.run) is still blocked;
    # or one handing off to a module without a graph passes
    p = "src/gideon/notifyfeishu.py"
    target = "src/gideon/notifydeliver.py"
    graph_mod = "from .adapters import flowgraph as FG\nAPP = FG.build\ndef run(j):\n    return APP\n"
    plain_mod = "def run(j):\n    return j\n"
    big = FC.changed_lines("@@ -2,60 +2,2 @@\n")
    for imp, call in (("from . import notifydeliver as ND", "ND.run"),
                      ("from gideon.notifydeliver import run", "run"),
                      ("import gideon.notifydeliver as ND", "ND.run")):
        src = _thin("deliver", imp, call)
        assert FC.file_hints(p, src, src, big, read=lambda f: graph_mod if f == target else None) == [], imp
        hs = FC.file_hints(p, src, src, big, read=lambda f: plain_mod if f == target else None)
        assert [h.func for h in hs] == ["deliver"], imp
    # no read (old call form) = only direct flowgraph use in this file counts
    src = _thin("deliver", "from . import notifydeliver as ND", "ND.run")
    assert [h.func for h in FC.file_hints(p, src, src, big)] == ["deliver"]
    # only names in that module that point at a graph: a constant / unrelated helper from a graph module ⛔ counts
    mixed = graph_mod + "LIMIT = 3\ndef helper(x):\n    return x\n"
    def read(f):
        return mixed if f == target else None
    for imp, call in (("from gideon.notifydeliver import helper", "helper"), ("from . import notifydeliver as ND", "ND.helper"),
                      ("from . import notifydeliver as ND", "ND.LIMIT + ND.helper")):
        src = _thin("deliver", imp, call)
        assert [h.func for h in FC.file_hints(p, src, src, big, read=read)] == ["deliver"], imp
    # a local variable shadowing the imported graph name ⛔ counts as using the graph
    shadow = "from gideon.notifydeliver import run\n\ndef deliver(x):\n    run = len\n    return run(x)\n"
    assert [h.func for h in FC.file_hints(p, shadow, shadow, big, read=read)] == ["deliver"]
    # an import inside another function ⛔ counts for this one; module-level imports / ones in helpers it calls do
    body = "".join(f"    x{i} = len(j)\n" for i in range(60))
    other = ("def other(j):\n    from gideon.notifydeliver import run\n    return run(j)\n\n"
             "def deliver(j):\n" + body + "    return run(j)\n")
    every = {i: 1 for i in range(1, 80)}
    assert FC.file_hints(p, other, other, every) != []                    # precondition: without graph detection deliver is hit
    assert [h.func for h in FC.file_hints(p, other, other, every, read=read)] == ["deliver"]
    viahelper = ("def _go(j):\n    from gideon.notifydeliver import run\n    return run(j)\n\n"
                 "def deliver(j):\n" + body + "    return _go(j)\n")
    assert FC.file_hints(p, viahelper, viahelper, every) != []
    assert FC.file_hints(p, viahelper, viahelper, every, read=read) == []


def test_module_files_resolution():
    # Red if: relative / absolute imports resolve to the wrong file, breaking cross-module graph detection
    assert FC._module_files("notifydeliver", 1, "src/gideon/notifyfeishu.py") == [
        "src/gideon/notifydeliver.py", "src/gideon/notifydeliver/__init__.py"]
    assert FC._module_files("", 2, "src/gideon/idle/sell.py") == ["src/gideon/__init__.py"]
    assert FC._module_files("gideon.msgentry.flow", 0, "services/x/watch.py")[0] == "src/gideon/msgentry/flow.py"
    assert FC._module_files("services.deals_kb.flow", 0, "x.py")[0] == "services/deals_kb/flow.py"
    assert FC._module_files("json", 0, "src/gideon/x.py") == []


def test_checker_names_not_flow_inbox_and_nested_skipped():
    # Red if: checker functions (_preflight_check), caldiff.diff_calendar judged not-needed or inbox source layer still blocked by shape;
    # a nested function reported again after the outer one hit; or a normal flow merely containing "check" (checkout_flow) is let through
    p = "services/x/watch.py"
    assert FC.file_hints(p, _flow_src("_preflight_check"), None, set()) == []
    assert FC.file_hints(p, _flow_src("validate_rows"), None, set()) == []
    assert [h.func for h in FC.file_hints(p, _flow_src("checkout_flow"), None, set())] == ["checkout_flow"]
    # flows with check / preflight in the middle of the name are still judged
    for name in ("run_checks", "health_check_loop", "preflight_and_deploy", "problem_solver"):
        assert [h.func for h in FC.file_hints(p, _flow_src(name), None, set())] == [name], name
    assert FC.file_hints("services/gmail_watch/caldiff.py", _flow_src("diff_calendar"), None, set()) == []
    assert FC.file_hints("src/gideon/inbox/sources/gmail.py", _flow_src("poll"), None, set()) == []
    inner = "    " + _flow_src("agent").replace("\n", "\n    ").rstrip() + "\n"
    nested = _flow_src("chain").replace("    return c\n", inner + "    return c\n")
    assert [h.func for h in FC.file_hints(p, nested, None, set())] == ["chain"]
    # a new nested flow added inside a MUST function: after merging nesting the outer one counts as new too, 「待迁移」 cannot borrow the outer small fix
    old = _flow_src("process")
    grown = _flow_src("process").replace("    return c\n", inner + "    return c\n")
    every = {i: 1 for i in range(1, grown.count("\n") + 2)}
    hs = FC.file_hints(DOCTOR, grown, old, every)
    assert [(h.func, h.new) for h in hs] == [("process", True)]
    assert [(h.func, h.new) for h in FC.file_hints(DOCTOR, old + "\n", old, every)] == [("process", False)]


def test_ledger_stats_counts_final_state_per_session_function():
    # Red if: a waiver added after a block is counted twice, deferrals count as false positives, or the rate's numerator / denominator is wrong
    rows = [{"session": "a", "path": "p", "func": "f", "waived": ""},
            {"session": "a", "path": "p", "func": "f", "waived": "just a data migration script"},
            {"session": "a", "path": "p", "func": "g", "waived": "待迁移 bl-1234abcd"},
            {"session": "b", "path": "p", "func": "f", "waived": ""}]
    assert FC.ledger_stats(rows) == {"hints": 3, "waived_na": 1, "deferred": 1, "fixed": 1}
    # commits without a session id (human at a terminal) each count once, ⛔ merged into one session keeping only the last
    term = [{"session": "", "at": "2026-12-15T01:00:00", "path": "p", "func": "f", "waived": ""},
            {"session": "", "at": "2026-12-16T01:00:00", "path": "p", "func": "f", "waived": "just a data migration script"}]
    assert FC.ledger_stats(term) == {"hints": 2, "waived_na": 1, "deferred": 0, "fixed": 1}


def _commit_file(repo: Path, rel: str, text: str, msg: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", msg)


def test_replay_reports_hits_of_past_commits(tmp_path):
    # Red if: replay cannot read new flows in historical commits (rate estimate skewed), or counts ones using a graph
    _git(tmp_path, "init", "-q")
    _commit_file(tmp_path, "README", "x", "init")
    _commit_file(tmp_path, "src/gideon/idle/newflow.py", _flow_src(), "feat: flow")
    uses = "from gideon.adapters import flowgraph as FG\n" + _flow_src().replace("    return c\n", "    return FG.trace(c)\n")
    _commit_file(tmp_path, "src/gideon/idle/other.py", uses, "feat: graph")
    rows = FC.replay(tmp_path, since="1 year ago", rev="HEAD")
    assert [(subj, h.path, h.func) for _, subj, h in rows] == [("feat: flow", "src/gideon/idle/newflow.py", "handle")]


# ---------- the graph receipt at backlog done ----------

def test_receipt_problem_cases():
    # Red if: a feature / bug touching src/ services/ passes without a receipt; too-short reason / unknown graph name passes;
    # chore / docs-only / tests-only items blocked; unknown changes (None) treated as none; 「不用图:」 parsed as 「用图:」 and looked up
    def yes(n):
        return n in ("PushFlow", "notifyflow.PushFlow")
    code = ["src/gideon/notifyflow.py", "docs/x.md"]
    assert FC.receipt_problem("实测:x", "feature", code, yes).startswith("src/ services/ code changed")
    assert FC.receipt_problem("实测:x;用图:notifyflow.PushFlow", "feature", code, yes) == ""
    assert FC.receipt_problem("实测:x;用图:PushFlow", "feature", code, yes) == ""
    # the receipt must start a clause: 「调用图:」「没用图:」 ⛔ count
    assert FC.receipt_problem("实测:x;调用图:PushFlow", "feature", code, yes) != ""
    assert FC.receipt_problem("实测:x;没用图:PushFlow", "feature", code, yes) != ""
    assert FC.receipt_problem("实测:x;用图:NoSuchFlow", "bug", code, yes) != ""
    assert FC.receipt_problem("不用图:single read/write plus readback", "bug", code, yes) == ""
    assert "reason" in FC.receipt_problem("不用图:easy", "bug", code, yes)
    assert FC.receipt_problem("", "bug", None, yes) != ""
    assert FC.receipt_problem("", "chore", code, yes) == ""
    assert FC.receipt_problem("", "feature", ["docs/x.md", "services/x/test_watch.py", "tests/test_a.py"], yes) == ""
    assert FC.receipt_problem("不用图:pure function without cross-turn state", "feature", code, lambda n: False) == ""
    assert FC.receipt_problem("不用图:ab", "feature", code, lambda n: True) != ""   # a word in a short reason ⛔ passes as a graph name


def test_graph_index_only_knows_graph_names():
    # Red if: 「用图:」 accepts any word (run / none / a word in a comment); or real graph / module.func / module names are not recognised;
    # the flowgraph import alias FG counts as a graph name
    graph = ("from gideon.adapters import flowgraph as FG\n\nclass PushFlow:\n    app = FG.build\n\n"
             "APP = FG.build\n\ndef run(j):\n    return APP\n\ndef helper(x):\n    return x  # none\n")
    known = FC.graph_index({"src/gideon/notifyflow.py": graph, "src/gideon/plain.py": "def run():\n    return 1\n",
                            "src/gideon/doctor/run.py": graph,
                            # a module that only imports flowgraph and builds no graph: its name ⛔ counts (round 2)
                            "src/gideon/importeronly.py": "from gideon.adapters import flowgraph as FG\nX = 1\n"},
                           {"notify-push"})
    for ok in ("notify-push", "PushFlow", "notifyflow", "notifyflow.run", "notifyflow.APP", "gideon.notifyflow.PushFlow",
               "doctor.run", "src.gideon.doctor.run"):
        assert known(ok), ok
    # bare function / variable names and short module names are too common (「用图:run」 passed because of doctor/run.py): module / package required
    for bad in ("run", "APP", "none", "helper", "notifyflow.helper", "FG", "plain", "plain.run", "notify-pushx",
                "importeronly", "gideon.importeronly"):
        assert not known(bad), bad
    assert FC.DOC_MARK_RE.findall("x <!-- flowgraph:notify-push --> y <!--flowgraph:ladder-->") == ["notify-push", "ladder"]


def test_item_files_and_done_problem(tmp_path):
    # Red if: files of commits whose message carries the item id are missed (evidence with one id still covers the whole item); Chinese / spaced paths broken by escaping;
    # graph-building modules not found in real git; or chore items checked too
    _git(tmp_path, "init", "-q")
    _commit_file(tmp_path, "README", "x", "init")
    graph = "from gideon.adapters import flowgraph as FG\nAPP = FG.build\n"
    _commit_file(tmp_path, "src/gideon/x flow.py", graph, "feat: x(bl-1234abcd)")
    _commit_file(tmp_path, "docs/说明.md", "d\n", "docs: bl-1234abcd")
    assert FC.item_files(tmp_path, "bl-1234abcd", [], rev="HEAD") == ["docs/说明.md", "src/gideon/x flow.py"]
    assert FC.item_files(tmp_path, "bl-99999999", [], rev="HEAD") == []
    _commit_file(tmp_path, "docs/design/x.md", "<!-- flowgraph:x-flow -->\n<!-- flowgraph:paper-only -->\n", "docs: x")
    # a guide marker counts as a graph name only with the same quoted string in code (doc_problem reconciles); guide-only ones ⛔ count
    assert FC.graph_doc_names(tmp_path, "HEAD") == set()
    _commit_file(tmp_path, "tests/test_x.py", "NAME = 'x-flow'\nOTHER = 'paper-only-not'\n", "test: x")
    assert FC.graph_doc_names(tmp_path, "HEAD") == {"x-flow"}
    assert FC.graph_index(FC.graph_sources(tmp_path, "HEAD"))("x flow.APP")
    assert FC.done_problem(tmp_path, "bl-1234abcd", "chore", "", [], rev="HEAD") == ""
    assert FC.done_problem(tmp_path, "bl-1234abcd", "feature", "实测:x", [], rev="HEAD") != ""
    assert FC.done_problem(tmp_path, "bl-1234abcd", "feature", "实测:x;用图:x-flow", [], rev="HEAD") == ""
    assert FC.done_problem(tmp_path, "bl-99999999", "feature", "实测:x", [], rev="HEAD") == ""   # no flow code touched


def test_name_status_z_parsing():
    # Red if: -z output parsed out of step (3 fields for renames, 2 otherwise), replay picks the wrong file
    z = "M\0src/a b.py\0R100\0src/old.py\0src/新.py\0A\0x.py\0"
    assert FC._name_status(z) == [("M", "src/a b.py", "src/a b.py"), ("R", "src/old.py", "src/新.py"), ("A", "x.py", "x.py")]


# ---------- start-of-work graph check: entry docs, dispatch prompt and common-part index come from one table ----------

def test_kit_pointers_exist_and_docs_list_them():
    # Red if: the index points at a missing module / guide; the langgraph-start.md table drifts from KIT; entry docs (AGENTS / REVIEW_GUIDE /
    # discipline / expert dev section) no longer point at the start-of-work page
    page = (ROOT / FC.START_DOC).read_text("utf-8")
    for name, mod, doc in FC.KIT:
        assert f"| {name} | `{mod}` |" in page, name
        if mod.startswith("bl-"):
            continue
        assert (ROOT / "src/gideon" / f"{mod}.py").is_file(), mod
        assert (ROOT / doc).is_file() and f"`{doc}`" in page, doc
    for f in ("AGENTS.md", "REVIEW_GUIDE.md", "docs/dev/dev-discipline.md"):
        assert FC.START_DOC in (ROOT / f).read_text("utf-8"), f
    from gideon.dev import gen
    assert FC.START_DOC in gen.DEV_SECTION


def test_dispatch_prompt_carries_start_step():
    # Red if: step 1 of the dispatch prompt lacks the start-of-work graph check + common-part index
    from types import SimpleNamespace
    from gideon.dev import backlog as B
    from gideon.dev import dispatch as D
    it = B.Item(id="bl-1234abcd", title="t", kind="feature", expert="gideon-dev")
    rl = SimpleNamespace(gideon_dev_cmd=lambda what: f"relay {what}")
    text = D.Dispatcher.prompt(SimpleNamespace(root=Path("/r")), it, rl, wt=Path("/w"))
    assert FC.start_step() in text
    for name, mod, _ in FC.KIT:
        assert name in text and mod in text
