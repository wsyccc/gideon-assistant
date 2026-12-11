# -*- coding: utf-8 -*-
"""Knowledge receipt: tasks must capture knowledge — `knowledgereceipt.receipt_problem`, ask result parsing,
auto-appended template text. Receipt markers (知识: / 无新知识) are a parsed protocol and stay Chinese."""
from __future__ import annotations

import subprocess

from gideon.dev import ask as A
from gideon.dev import knowledgereceipt as KR
from tests.test_ask import NOW, _claude_exe, _cool, _creds


def _card(root, expert="gideon-ubuntu", slug="npm-domains"):
    d = root / "knowledge" / expert
    d.mkdir(parents=True)
    (d / f"{slug}.md").write_text("+++\n+++\n")


def test_receipt_missing_or_empty_is_a_problem(tmp_path):
    # Fails if a missing `知识:` segment passes, or `无新知识` without a reason passes
    assert "missing knowledge receipt" in KR.receipt_problem("实测:ran it", "gideon-ubuntu", tmp_path)
    assert "reason" in KR.receipt_problem("知识: 无新知识", "gideon-ubuntu", tmp_path)
    assert "reason" in KR.receipt_problem("知识: 无新知识 — none", "gideon-ubuntu", tmp_path)


def test_receipt_none_with_reason_ok(tmp_path):
    assert KR.receipt_problem("实测:x;知识: 无新知识 — only restates an existing card", "gideon-ubuntu", tmp_path) == ""


def test_receipt_card_must_really_exist_under_expert_dir(tmp_path):
    # Fails if a nonexistent card, or a card under another expert's dir, counts
    assert "does not point" in KR.receipt_problem("知识:knowledge/gideon-ubuntu/npm-domains.md", "gideon-ubuntu", tmp_path)
    _card(tmp_path, expert="gideon-nas")
    assert KR.receipt_problem("知识:knowledge/gideon-ubuntu/npm-domains.md", "gideon-ubuntu", tmp_path)
    _card(tmp_path)
    assert KR.receipt_problem("知识:knowledge/gideon-ubuntu/npm-domains.md", "gideon-ubuntu", tmp_path) == ""
    assert KR.receipt_problem("知识:npm-domains", "gideon-ubuntu", tmp_path) == ""


def _ok_run(text):
    return lambda argv, **kw: subprocess.CompletedProcess(argv, 0, text, "")


def test_ask_flags_missing_receipt_and_appends_discipline(tmp_path, monkeypatch):
    # Fails if tasks don't auto-carry "recall first, write a card at the end" / ask still reports complete
    # when the expert gave no receipt
    _claude_exe(tmp_path, monkeypatch)
    seen = []
    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "the domain is x.example.com", "")
    creds, _ = _creds(tmp_path)
    r = A.ask("gideon-ubuntu", "look up the domain", run=run, creds=creds, cooldowns=_cool(tmp_path), now=lambda: NOW,
              cwd=tmp_path, new_id=lambda: "k1")
    assert r.ok and not r.complete and "missing knowledge receipt" in r.knowledge_problem
    assert any("knowledge recall" in a and "gideon-ubuntu" in a for a in seen[0])


def test_ask_complete_when_receipt_given_and_readonly_skips_check(tmp_path, monkeypatch):
    _claude_exe(tmp_path, monkeypatch)
    creds, _ = _creds(tmp_path)
    r = A.ask("gideon-ubuntu", "look up the domain", run=_ok_run("answer\n知识: 无新知识 — only read existing config"), creds=creds,
              cooldowns=_cool(tmp_path), now=lambda: NOW, cwd=tmp_path, new_id=lambda: "k2")
    assert r.complete
    creds, _ = _creds(tmp_path)
    r = A.ask("gideon-ubuntu", "look up the domain", run=_ok_run("read-only answer"), creds=creds, cooldowns=_cool(tmp_path),
              now=lambda: NOW, cwd=tmp_path, new_id=lambda: "k3", tools="Read,Grep,Glob")
    assert r.complete                      # read-only sessions cannot write cards; receipt not checked
