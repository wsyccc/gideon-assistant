# -*- coding: utf-8 -*-
"""Off-the-shelf evaluation gate: new design docs / services / connectors must carry the "Off-the-shelf evaluation" and other sections. Temp repos only."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gideon.dev import commitgate as G
from gideon.dev import designeval as DE

GOOD = """# Design
## Source of truth and periodic checks
x
## How changing facts are derived
x
## Off-the-shelf evaluation
- Candidates: A, B
- Maintenance: active
- License: MIT
- Security: listens on localhost only
- Conclusion: use as-is (A), because it is free and meets the need
## Agent fallback
x
## What will change / what to do on errors
x
"""
#: The same document with the original Chinese section titles: the parser accepts both (compatibility test data).
GOOD_ZH = """# 设计
## 真源与定期看
x
## 会变的事实怎么推算
x
## 现成方案评估
- 候选:A、B
- 维护:活跃
- 许可证:MIT
- 安全:只监听本机
- 结论:直接用 A,因为免费且满足需求
## agent 兜底
x
## 以后会变什么 / 出错怎么办
x
"""


def git(r: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin",
                               "HOME": str(r.parent)}).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    (r / "docs/design").mkdir(parents=True)
    (r / "config").mkdir()
    (r / "src/gideon/connectors").mkdir(parents=True)
    git(tmp_path, "init", "-q", str(r))
    (r / "config/services.toml").write_text('[[service]]\nid = "a"\n')
    (r / "docs/design/old.md").write_text("# old doc without any sections\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "base")
    return r


def probs(r: Path, msg: str = "x") -> tuple[list[str], str]:
    git(r, "add", "-A")
    return G.design_eval_problems(r, G.staged(r), msg)


@pytest.mark.rule_fixture("workflow.reuse-before-build")
def test_new_design_doc_without_eval_is_blocked_then_passes(repo):
    (repo / "docs/design/new.md").write_text("# new design\n## approach\nbuild it\n")
    p, w = probs(repo)
    assert p and "Off-the-shelf evaluation" in "\n".join(p) and not w
    (repo / "docs/design/new.md").write_text(GOOD)
    assert probs(repo) == ([], "")
    (repo / "docs/design/new.md").write_text(GOOD_ZH)
    assert probs(repo) == ([], "")


def test_old_doc_edit_not_retroactive(repo):
    (repo / "docs/design/old.md").write_text("# old doc\nchanged a bit\n")
    assert probs(repo) == ([], "")


def test_verdict_must_be_one_of_three_with_reason(repo):
    for bad in ("Conclusion: use as-is", "Conclusion: maybe later, decide when we see more",
                "Conclusion: use as-is or fork, whichever, depends on the mood"):
        (repo / "docs/design/new.md").write_text(GOOD.replace("Conclusion: use as-is (A), because it is free and meets the need", bad))
        p, _ = probs(repo)
        assert any("conclusion" in x for x in p), bad


def test_missing_principle_sections_listed(repo):
    (repo / "docs/design/new.md").write_text(GOOD.replace("## Agent fallback\nx\n", ""))
    p, _ = probs(repo)
    assert any("fallback" in x for x in p)


def test_new_service_needs_design_touched(repo):
    (repo / "config/services.toml").write_text('[[service]]\nid = "a"\n[[service]]\nid = "b"\n')
    p, _ = probs(repo)
    assert p and "newly registered services b" in "\n".join(p)
    (repo / "docs/design/old.md").write_text(GOOD)       # fixing the old doc so it passes = the matching design
    assert probs(repo) == ([], "")


def test_service_edit_without_new_id_ok(repo):
    (repo / "config/services.toml").write_text('[[service]]\nid = "a"\nnote = "x"\n')
    assert probs(repo) == ([], "")


def test_new_connector_needs_design(repo):
    (repo / "src/gideon/connectors/foo.py").write_text("x = 1\n")
    p, _ = probs(repo)
    assert p and "new connectors" in "\n".join(p)
    (repo / "src/gideon/connectors/__init__.py").write_text("")
    (repo / "src/gideon/connectors/foo.py").unlink()
    assert probs(repo) == ([], "")                        # __init__ isn't a connector


def test_waiver_trailer(repo):
    (repo / "docs/design/new.md").write_text("# tool internals\n")
    p, w = probs(repo, "msg\n\nDesign-Eval: n/a — internal gate design, no choice of solution")
    assert p == [] and w.startswith("Design-Eval:")
    p, w = probs(repo, "msg\n\nDesign-Eval: n/a — nope")
    assert p and not w


def test_real_repo_design_docs_unaffected_shape():
    # The current state of old docs: at least one doesn't pass (proves the gate isn't retroactive, not that every design was made to pass)
    root = Path(__file__).resolve().parents[1]
    assert any(DE.eval_problems(p.read_text(encoding="utf-8")) for p in (root / "docs/design").glob("*.md"))
