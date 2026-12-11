# -*- coding: utf-8 -*-
"""Browser call-site registry gate (rule workflow.api-before-browser). Logic in `gideon.dev.browseruse`."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon.dev import browseruse as BU

ROOT = Path(__file__).resolve().parents[1]
CALLER = 'from x import cdp\n\ndef go(port):\n    with cdp.owned_tab(port, "u") as pg:\n        return pg.evaluate("document.body.innerText")\n'
ENTRY = '''
[[use]]
id = "{id}"
file = "{file}"
api_checked = "{api}"
why_no_api = "{why}"
'''


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_real_registry_has_no_problems():
    # Red when: someone adds an owned_tab / pg.evaluate / pg.click call under src/ services/ without registering it, or a field is empty / stale
    assert BU.problems(ROOT) == []


def test_real_sites_are_the_known_ones():
    # Red when: the scanner misses a known call site or over-counts (e.g. counts the cdp.py implementation)
    assert BU.call_sites(ROOT) == {
        "services/klasso_watch/watch.py", "src/gideon/connectors/school_search.py",
        "services/exs_watch/watch.py", "services/exs_portal/session.py", "services/feishu_bot/egotool.py",
        "src/gideon/connectors/klasso_reply.py"}


@pytest.mark.rule_fixture("workflow.api-before-browser")
def test_unregistered_browser_site_is_red(tmp_path):
    # Deliberate violation: a new file scrapes a page without registering -> must be red and name the file
    _w(tmp_path, "services/foo/scrape.py", CALLER)
    out = BU.problems(tmp_path)
    assert any("services/foo/scrape.py" in p and "not registered" in p for p in out)


def test_empty_reason_is_red(tmp_path):
    # Red when: registered but why_no_api is empty
    _w(tmp_path, "services/foo/scrape.py", CALLER)
    _w(tmp_path, BU.USES_FILE, ENTRY.format(id="foo", file="services/foo/scrape.py", api="checked endpoints A B C", why=""))
    assert any("foo.why_no_api" in p for p in BU.problems(tmp_path))


def test_complete_entry_is_green_and_stale_is_red(tmp_path):
    # Red when: a complete entry is not green, or the entry is not flagged stale after the call site disappears
    _w(tmp_path, "services/foo/scrape.py", CALLER)
    _w(tmp_path, BU.USES_FILE, ENTRY.format(id="foo", file="services/foo/scrape.py",
                                           api="checked the official API and the site GraphQL", why="endpoints require a browser login session"))
    assert BU.problems(tmp_path) == []
    _w(tmp_path, "services/foo/scrape.py", "x = 1\n")
    assert any("no longer use a browser" in p for p in BU.problems(tmp_path))


def test_def_and_comment_not_flagged():
    # Red when: function definitions / comments are mistaken for call sites
    assert not BU.sites_in_text("def owned_tab(port):\n    pass\n# pg.click(x)\n")
