# -*- coding: utf-8 -*-
"""`bin/gideon-dev pool order-show | pick | retire` (bl-e00f1bf3): picking / retiring go through the pool MCP; the command is a thin shell.
All against the fake pool (tests/poolflowfake.py), never the real one."""
from __future__ import annotations

import json

from gideon.agents import poolclient as PC
from gideon.dev import cli


def _run(capsys, *argv):
    rc = cli.main(["pool", *argv])
    return rc, capsys.readouterr().out


def test_order_show_site_asks_the_pool_to_parse_the_table(fakepool, capsys):
    # Red if: order-show parses the order locally (didn't ask the pool) / an undefined call site does not report None
    rc, out = _run(capsys, "order-show", "--site", "gideon/dispatch", "--category", "code")
    assert rc == 0 and json.loads(out)["chain"][0].startswith("claude-sonnet-5-6")
    assert any(t == "order_show" for t, _ in fakepool.calls)
    rc, out = _run(capsys, "order-show", "--site", "gideon/no-such-site")
    assert rc == 0 and json.loads(out)["chain"] is None


def test_pick_opens_a_pool_flow_then_gives_the_ticket_back_without_printing_secrets(fakepool, capsys):
    # Red if: pick keeps the ticket (the in-flight reservation blocks other items) / prints the token or env / skips flow_start
    rc, out = _run(capsys, "pick", "--site", "gideon/dispatch", "--category", "code", "--task-id", "t-pick")
    got = json.loads(out)
    assert rc == 0 and got["kind"] == "ticket" and got["account"] in fakepool.tokens
    assert "sk-ant-" not in out and "token" not in out.lower()
    assert [c["outcome"] for c in fakepool.closed] == ["failed"] and not fakepool.tickets      # returned at once as unused
    assert any(t == "flow_start" for t, _ in fakepool.calls)


def test_retire_without_args_lists_the_pools_accounts_and_never_writes(fakepool, capsys):
    # Red if: a retirement is scheduled with no arguments (retiring needs the owner's confirmation)
    rc, out = _run(capsys, "retire")
    assert rc == 0 and {r["name"] for r in json.loads(out)} == set(fakepool.tokens)
    assert not any(t == "registry_set_retire" for t, _ in fakepool.calls)


def test_retire_with_args_forwards_to_the_pool_with_confirm(monkeypatch, capsys):
    # Red if: the retirement is written locally (back to a local table) / confirm is lost / by is not gideon-dev
    seen = []
    monkeypatch.setattr(PC, "call", lambda tool, args=None, **kw: seen.append((tool, args)) or {"rc": 0, "result": {"ok": True}})
    rc, out = _run(capsys, "retire", "--tool", "claude", "--name", "*", "--at", "2027-01-01T00:00:00-07:00",
                   "--reason", "retire at month end", "--confirm", "owner-ok")
    assert rc == 0 and json.loads(out)["result"]["ok"] is True
    [(tool, args)] = seen
    assert tool == "registry_set_retire" and args["tool"] == "claude" and args["name"] == "*"
    assert args["at"] == "2027-01-01T00:00:00-07:00" and args["confirm"] == "owner-ok" and args["by"] == "gideon-dev"


def test_retire_needs_an_action_and_turns_pool_failure_into_a_nonzero_exit(monkeypatch, capsys):
    # Red if (dev-review round 2 medium): only --tool/--name without --at/--clear still calls the write tool; pool rc!=0 / unreachable still rc 0
    seen = []
    monkeypatch.setattr(PC, "call", lambda tool, args=None, **kw: seen.append(tool) or {"rc": 1, "result": "refused"})
    assert cli.main(["pool", "retire", "--tool", "claude", "--name", "*"]) == 2 and seen == []
    capsys.readouterr()
    assert cli.main(["pool", "retire", "--tool", "claude", "--name", "*", "--at", "2027-01-01T00:00:00-07:00"]) == 1 and seen == ["registry_set_retire"]

    def down(tool, args=None, **kw):
        raise PC.PoolUnreachable("test: unreachable")
    monkeypatch.setattr(PC, "call", down)
    assert cli.main(["pool", "retire", "--tool", "claude", "--name", "*", "--clear"]) == 1
