# -*- coding: utf-8 -*-
"""Doc vs command parity: every `bin/gideon …` / `bin/gideon-dev …` subcommand and --flag mentioned in docs must exist.

Red when: the CLI changed without the docs (or vice versa), so an agent following the docs hits "unrecognized arguments".
"""
from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest

from gideon import cli as GCLI
from gideon.dev import cli as DCLI

ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / "AGENTS.md", ROOT / "REVIEW_GUIDE.md", ROOT / "README.md", *ROOT.glob("docs/**/*.md"),
        *ROOT.glob("rules/**/*.md"), *ROOT.glob("services/*/README.md")]
PARSERS = {"bin/gideon": GCLI.build_parser(), "bin/gideon-dev": DCLI.build_parser()}


def _subs(p: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for a in p._actions:
        if isinstance(a, argparse._SubParsersAction):
            return dict(a.choices)
    return {}


def _flags(p: argparse.ArgumentParser) -> set[str]:
    return {o for a in p._actions for o in a.option_strings}


def check_command(cmd: str) -> list[str]:
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    errs = []
    for i, t in enumerate(toks):
        if t not in PARSERS:
            continue
        p, path = PARSERS[t], t
        known = _flags(p)
        for tok in toks[i + 1:]:
            if tok in ("|", "&&", ";", ">", "2>&1") or tok.startswith(("$", "<", "'", "…")) \
                    or not re.fullmatch(r"[A-Za-z0-9_.:/=,|@~*-]+", tok):        # stop at prose / placeholders
                break
            if tok.startswith("--"):
                name = tok.split("=", 1)[0]
                if name not in known:
                    errs.append(f"`{path}` has no flag {name}")
                continue
            subs = _subs(p)
            if subs and not tok.startswith("-"):
                if "|" in tok:                                        # doc notation plan|apply|check
                    errs += [f"`{path}` has no subcommand {x}" for x in tok.split("|") if x and x not in subs]
                    break
                if tok not in subs:
                    errs.append(f"`{path}` has no subcommand {tok}")
                    break
                p, path = subs[tok], f"{path} {tok}"
                known |= _flags(p)
    return errs


def doc_commands():
    for d in DOCS:
        text = d.read_text(encoding="utf-8")
        spans = re.findall(r"`([^`\n]*bin/gideon[^`\n]*)`", text)
        spans += [ln for ln in re.findall(r"^\s*(bin/gideon[^\n]*)$", text, re.M)]
        for s in spans:
            yield d.relative_to(ROOT), s


@pytest.mark.parametrize("doc,cmd", list(doc_commands()), ids=lambda x: str(x)[:60])
def test_documented_commands_exist(doc, cmd):
    assert not check_command(cmd), f"{doc}:{cmd} → {check_command(cmd)}"


def test_checker_catches_typos():
    assert check_command("bin/gideon-dev relay start --nudge-idel-min 20")
    assert check_command("bin/gideon-dev relya status")
    assert not check_command("bin/gideon-dev deploy plan|apply|check")
