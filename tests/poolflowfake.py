# -*- coding: utf-8 -*-
"""Stateful stand-in for the pool's "ticket lifecycle" (`flow_start` / `flow_report`): tests never reach the pool (outbound seal).

Reply **shapes** come from `tests/fixtures/pool_flow_shapes.json` (flow_start / flow_report replies really recorded from the friday pool 0.19.0, credentials scrubbed);
the stand-in only does semantics: pick the first account not cooling and not in avoid; report limited / auth_failed = cool that account + avoid + pick again (new ticket or wait); ok / failed = close;
abandon = give up. `tests/test_pool_flow.py::test_fake_envelopes_keep_the_recorded_shapes` locks "the stand-in does not drift from real reply keys".

Usage: fixtures are available through `tests/conftest.py`; name `fakepool` in the test arguments (`poolclient.call` is then the stand-in);
`fakepool.now = clock.now` makes cooldowns follow the test clock; `fakepool.down = True` simulates an unreachable pool.
"""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path

import pytest

from gideon.agents import poolclient as PC

SHAPES = json.loads((Path(__file__).parent / "fixtures" / "pool_flow_shapes.json").read_text(encoding="utf-8"))
DEFAULT_TOKENS = {"claude_all": "sk-ant-oat01-AAAAAAAAAAAA", "claude": "sk-ant-oat01-BBBBBBBBBBBB"}


class FakePool:
    def __init__(self, tmp: Path, tokens: dict | None = None, now=time.time):
        self.tmp = tmp
        self.tokens = dict(DEFAULT_TOKENS if tokens is None else tokens)
        self.now = now
        self.cool: dict[str, float] = {}        # account -> cooling until
        self.tickets: dict[str, dict] = {}      # open tickets: ticket id -> {flow, account}
        self.flows: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.closed: list[dict] = []            # close records: {ticket, outcome, usage, cost_usd}
        self.limits: list[dict] = []            # limit / auth failure reports received: {account, outcome, until}
        self.down = False
        self.judge_down = False                  # True with down: the judging calls (classify_*) fail too -> session state judged UNKNOWN
        self.replay = lambda tool, args, **kw: (_ for _ in ()).throw(AssertionError("no failure-judging replay installed"))
        self.retired: set[str] = set()           # accounts with a scheduled / due retirement in the pool (usable false in `account_list`)
        #: the pool handled the request but the response got lost (timeout): raise PoolUnreachable after handling; value = how many more to drop
        self.drop_responses = 0
        self.outcome_reports: list[dict] = []    # raw args of ticketless report_outcome calls (account is always the full account id)
        self.foreign: list[dict] = []            # those not in this stand-in's account table (paid slots claude-api:* / agy:* ...)
        self.n = 0
        self.machine_mode = "pool_host"          # pool_host (reads env_file) / remote (env_from_files)
        #: scripted pick results (consumed one by one): None = pick as usual; {"until":..., "reasons":{...}} = force "no account in the chain"
        self.script: list = []

    # ---- entry point: replaces poolclient.call ----
    def call(self, tool, args=None, **kw):
        args = {k: v for k, v in (args or {}).items() if v is not None}
        self.calls.append((tool, dict(args)))
        judge = tool in ("classify_text", "classify_output")
        if self.down and (not judge or self.judge_down):         # down cuts only the flow / pick channel by default; judge_down cuts judging too (whole pool unreachable)
            raise PC.PoolUnreachable("test: pool unreachable")
        if tool in ("flow_start", "flow_report") and self.drop_responses > 0:
            self.drop_responses -= 1
            (self._start if tool == "flow_start" else self._report)(args)       # the pool handled it
            raise PC.PoolUnreachable("test: response lost (timeout)")
        if tool == "flow_start":
            return self._start(args)
        if tool == "flow_report":
            return self._report(args)
        if tool == "flow_show":
            return self._show(args)
        if tool in ("classify_text", "classify_output"):    # failure judging replays real replies (tests/poolreplay.py, an autouse fixture on `PC.call`)
            return self.replay(tool, args, **kw)
        if tool == "order_show":
            return self._order_show(args)
        if tool == "account_list":
            return self._account_list(args)
        if tool == "pool_status":
            return self._pool_status(args)
        if tool == "report_outcome":                    # ticketless limit / auth failure report: cool that account so the next pick avoids it
            return self._report_outcome(args)
        raise AssertionError(f"stand-in does not know tool {tool}")

    # ---- semantics ----
    def _report_outcome(self, args: dict) -> dict:
        """Ticketless report (pool v0.23.2): `account` must be the full account id (`family:name`, e.g. claude:claude / claude-api:claude);
        a bare name = bad argument (newer pools reject it, ⛔ the fixture blocks short names in tests first). The reply's `account_resolved` = the full id recorded.
        This stand-in has only subscription accounts (`claude:<name>`); full ids not in the table (paid slots / agy) go into `foreign` and cool nothing."""
        acct_id = args["account"]
        if ":" not in str(acct_id):
            raise PC.PoolToolError("report_outcome", f"account must be a full account id (family:name), got bare name {acct_id!r}")
        self.outcome_reports.append(dict(args))
        name = acct_id.split(":", 1)[1]
        if acct_id.startswith("claude:") and name in self.tokens:
            self.limits.append({"account": name, "outcome": args["outcome"], "until": args.get("until"), "cost_usd": None})
            self.cool[name] = float(args["until"]) if args.get("until") else self.now() + (3600 if args["outcome"] == "limited" else 6 * 3600)
        else:
            self.foreign.append(dict(args))
        return {"rc": 0, "result": {"ok": True, "account_resolved": acct_id}}

    def _account_list(self, a: dict) -> dict:
        """Account list (shape as recorded `account_list_claude`): accounts in `self.retired` have `usable` false and a `retire` schedule."""
        env = copy.deepcopy(SHAPES["account_list_claude"])
        tpl = env["result"]["accounts"][0]
        env["result"]["accounts"] = []
        for name in self.tokens:
            row = copy.deepcopy(tpl)
            row.update(name=name, dir=f"/home/u/.{name}")
            if name in self.retired:
                row.update(usable=False, retire={"at": "2026-01-01T00:00:00-07:00", "reason": "test retirement"})
            env["result"]["accounts"].append(row)
        return env

    def _pool_status(self, a: dict) -> dict:
        env = copy.deepcopy(SHAPES["pool_status_claude"])
        env["claude"]["cooldowns"]["accounts"] = {f"claude:{n}": {"all": {"until": u}} for n, u in self.cool.items() if u > self.now()}
        return env

    _SHORT = re.compile(r"^(opus|sonnet|haiku)\s+(\d+(?:\.\d+)?)\s+(\w+)$")

    def _order_show(self, a: dict) -> dict:
        """Pool `order_show` (inline orders): `site#category` then `site`; undefined rc 78; unknown form PoolToolError.
        Normalizes `opus 5.5 high` -> `claude-opus-5-5 high`; otherwise only claude- / gpt- / gemini- / local: prefixes (same as the pool)."""
        sites = (a.get("orders") or {}).get("sites") or {}
        site, cat = a["site"], a.get("category") or ""
        row = next((sites[k] for k in ((f"{site}#{cat}" if cat else None), site) if k and k in sites), None)
        if row is None:
            env = copy.deepcopy(SHAPES["order_show_undefined"])
            env["result"].update(site=site, category=cat)
            return env
        raw = row.get("chain") if isinstance(row, dict) else row
        parts = raw if isinstance(raw, list) else [x for x in re.split(r"\s*(?:->|→|;|，)\s*", str(raw)) if x.strip()]
        chain = []
        for part in parts:
            t = str(part).strip()
            m = self._SHORT.match(t)
            if m:
                t = f"claude-{m.group(1)}-{m.group(2).replace('.', '-')} {m.group(3)}"
            if not t.startswith(("claude-", "gpt-", "gemini-", "local:")):
                raise PC.PoolToolError("order_show", {"rc": 1, "result": "", "stderr": f"[order show] unknown model {t!r}"})
            chain.append(t)
        env = copy.deepcopy(SHAPES["order_show_ok"])
        env["result"].update(site=site, category=cat, chain=chain)
        return env

    @staticmethod
    def _avoided(flow: dict, acct: str) -> bool:
        """The pool accepts account names (`claude`) and account ids (`claude:claude`) (verified against the real pool)."""
        return acct in flow["avoid"] or f"claude:{acct}" in flow["avoid"]

    def _cooling(self, acct: str) -> bool:
        return self.cool.get(acct, 0) > self.now()

    def _pick(self, flow: dict) -> dict:
        forced = self.script.pop(0) if self.script else None
        if forced is not None:
            return self._wait(flow, forced["until"], forced["reasons"])
        for acct in self.tokens:
            if self._avoided(flow, acct) or self._cooling(acct) or acct in self.retired:
                continue
            return self._ticket(flow, acct)
        live = [a for a in self.tokens if a not in self.retired]
        ups = [self.cool[a] for a in live if self._cooling(a)]
        until = min(ups) if ups and all(self._cooling(a) or self._avoided(flow, a) for a in live) else None
        reasons = {f"1.claude-opus-5-5 high/subscription claude:{a}":
                   ("停用" if a in self.retired else "冷却中" if self._cooling(a) else "avoid") for a in self.tokens}   # Chinese by design: as the pool replies
        return self._wait(flow, until, reasons)

    def _wait(self, flow: dict, until, reasons: dict) -> dict:
        flow["status"], flow["waiting_for"] = "wait", "hold"
        env = copy.deepcopy(SHAPES["start_wait_all_avoided"])
        r = env["result"]
        r.update(flow=flow["id"], avoid=sorted(flow["avoid"]))
        r["result"]["until"] = until
        r["result"]["reasons"] = dict(reasons)
        return env

    def _ticket(self, flow: dict, acct: str) -> dict:
        self.n += 1
        tid = f"tk{self.n:04d}"
        self.tickets[tid] = {"flow": flow["id"], "account": acct}
        flow.update(status="running", waiting_for="wait_report", ticket=tid)
        return self._ticket_env(flow, acct, tid)

    @staticmethod
    def _first_of_order(flow: dict) -> tuple[str, str]:
        """Ticket model / effort = first entry of the caller's inline order (the pool picks in order); no order = claude-opus-5-5 high."""
        a = flow["args"]
        sites = (a.get("orders") or {}).get("sites") or {}
        key = f"{a.get('site')}#{a.get('category')}"
        row = sites.get(key) or sites.get(a.get("site")) or {}
        chain = row.get("chain") or []
        if chain:
            words = str(chain[0]).split()
            return " ".join(words[:-1]), words[-1]
        return "claude-opus-5-5", "high"

    def _ticket_env(self, flow: dict, acct: str, tid: str) -> dict:
        env_file = self.tmp / f"pick-{tid}.env"
        env_file.write_text(f"ANTHROPIC_API_KEY=\nANTHROPIC_AUTH_TOKEN=\nCLAUDE_CODE_OAUTH_TOKEN={self.tokens[acct]}\n"
                            f"CLAUDE_CONFIG_DIR=/pool/{acct}\n", encoding="utf-8")
        key = "start_ticket_pool_host" if self.machine_mode == "pool_host" else "start_ticket_remote_server"
        env = copy.deepcopy(SHAPES[key])
        r = env["result"]
        model, effort = self._first_of_order(flow)
        r.update(flow=flow["id"], id=tid, avoid=sorted(flow["avoid"]), model=model, effort=effort, tier="subscription")
        r["choice"].update(account=f"claude:{acct}", name=acct)
        if self.machine_mode == "pool_host":
            env["env_file"] = r["env_file"] = str(env_file)
            env["remote"]["env_file"] = str(env_file)
        else:
            tokfile = self.tmp / f"{acct}.oauth-token"
            tokfile.write_text(self.tokens[acct] + "\n", encoding="utf-8")
            env["env_file"] = ""
            env["remote"]["env_from_files"] = {"CLAUDE_CODE_OAUTH_TOKEN": str(tokfile)}
        return env

    def _show(self, a: dict) -> dict:
        flow = self.flows.get(a.get("flow", ""))
        if flow is None:
            raise PC.PoolToolError("flow_show", "no such flow")
        tid = flow.get("ticket")
        if flow["status"] == "running" and tid in self.tickets:
            acct = self.tickets[tid]["account"]
            return self._ticket_env(flow, acct, tid)
        if flow["status"] == "wait":
            return self._wait(flow, None, {})
        env = copy.deepcopy(SHAPES["report_failed_closed"])
        env["result"].update(flow=flow["id"], status=flow["status"] or "failed")
        return env

    def _start(self, a: dict) -> dict:
        self.n += 1
        fid = a.get("flow") or f"fl-{self.n:04d}"
        flow = self.flows[fid] = {"id": fid, "avoid": set(a.get("avoid") or ()), "status": "", "args": a}
        return self._pick(flow)

    def _report(self, a: dict) -> dict:
        flow = self.flows.get(a.get("flow", ""))
        assert flow is not None, f"unknown flow {a.get('flow')}"
        outcome = a["outcome"]
        tid = a.get("ticket")
        if outcome in ("ok", "failed", "limited", "auth_failed", "transient") and tid not in self.tickets:
            env = copy.deepcopy(SHAPES["report_failed_closed"])
            env["result"].update(flow=flow["id"], status="duplicate" if tid else "failed", note="duplicate")
            return env
        if outcome in ("limited", "auth_failed"):
            acct = self.tickets.pop(tid)["account"]
            self.limits.append({"account": acct, "outcome": outcome, "until": a.get("until"), "cost_usd": a.get("cost_usd")})
            self.cool[acct] = float(a["until"]) if a.get("until") else self.now() + (3600 if outcome == "limited" else 6 * 3600)
            flow["avoid"].add(acct)
            return self._pick(flow)
        if outcome == "transient":
            self.tickets.pop(tid)
            return self._pick(flow)
        if outcome in ("ok", "failed"):
            self.tickets.pop(tid)
            self.closed.append({"ticket": tid, "outcome": outcome, "usage": a.get("usage"), "cost_usd": a.get("cost_usd")})
            env = copy.deepcopy(SHAPES["report_failed_closed"])
            env["result"].update(flow=flow["id"], status="done" if outcome == "ok" else "failed")
            return env
        if outcome == "abandon":
            env = copy.deepcopy(SHAPES["report_abandoned"])
            env["result"].update(flow=flow["id"])
            return env
        raise AssertionError(f"stand-in does not know outcome {outcome}")


@pytest.fixture
def fakepool(tmp_path, monkeypatch):
    fp = FakePool(tmp_path / "pool")
    fp.tmp.mkdir()
    fp.replay = PC.call                                  # catches the judging tools via the autouse replay (`_pool_classify_replay`) before call is replaced
    monkeypatch.setattr(PC, "call", fp.call)
    return fp


@pytest.fixture
def fp(fakepool):
    """Pool stand-in with the clock pinned at 1_800_000_000 (the ask / knowledge receipt tests' NOW): picking / switching / cooldown all on the pool side; ask keeps no local account table or cooldown file."""
    fakepool.now = lambda: 1_800_000_000.0
    return fakepool
