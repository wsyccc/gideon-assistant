# -*- coding: utf-8 -*-
"""Cleanup of old versions / package caches of shared software on four machines (design: docs/design/swclean.md, graph block `<!-- flowgraph:swclean -->`).

friday runs a round daily: per machine, over SSH, run `node/swclean.py` (criteria and deletion are in that script, judged on the target) -> plan first,
apply only if really deleting and there are candidates (the script re-judges, deletes, reads back) -> record -> report a failure once (no more until fixed).
The `plan` subcommand only lists: no delete, no push, no change to dedup state.
Chinese by design: problem descriptions and push texts go to the owner.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict

from .. import config as C
from ..adapters import flowgraph as FG
from ..connectors._remote import run_node_script
from ..node import swclean as NODE

SCRIPT = "swclean.py"
PLAN_TIMEOUT = 900
APPLY_TIMEOUT = 3600
CATEGORY = "cleanup"                       # same category as diskclean: ops topic, passive notification
SENT = ("succeeded", "unknown")            # unknown = may have been delivered, ⛔ no resend
DAY = 86400

Push = Callable[[str, str, str, str], str]          # push(title, body, category, request_id) -> status
Remote = Callable[["Host", dict, str], dict]        # remote(host, payload, op) -> node script reply; raises on failure


# ---------------------------------------------------------------- config

@dataclass(frozen=True)
class Host:
    id: str
    ssh: str
    groups: tuple[str, ...]
    optional: bool = False           # laptop: being unreachable is normal, report only after too long


@dataclass(frozen=True)
class Conf:
    armed: bool
    min_age_days: int
    cache_days: int
    npm_cache_min_gb: float
    offline_alert_days: int
    report_min_freed_mb: int
    hosts: tuple[Host, ...]


def load_conf(root: Path | None = None, registry: Any = None) -> Conf:
    root = root or C.REPO_ROOT
    d = tomllib.loads((root / "config" / "swclean.toml").read_text(encoding="utf-8"))
    reg = registry or C.load(root / "config", check_handlers=False)
    hosts = []
    for h in d.get("host", []):
        m = reg.machine(h["id"])
        if m is None:
            raise ValueError(f"machine {h['id']} in swclean.toml is not in machines.toml")
        ssh = h.get("ssh") or m.ssh
        if not ssh:
            raise ValueError(f"machine {h['id']} in swclean.toml has no ssh path")
        hosts.append(Host(h["id"], ssh, tuple(h["groups"]), bool(h.get("optional", False))))
    conf = Conf(bool(d.get("armed", False)), int(d["min_age_days"]), int(d["cache_days"]),
                float(d["npm_cache_min_gb"]), int(d["offline_alert_days"]), int(d["report_min_freed_mb"]),
                tuple(hosts))
    if not conf.hosts or len({h.id for h in conf.hosts}) != len(conf.hosts):
        raise ValueError("swclean.toml must list machines, without duplicates")
    for h in conf.hosts:
        NODE.check_payload(payload(conf, h, "plan"))          # group names / minimum days validated the same way as the remote script
    return conf


def payload(conf: Conf, host: Host, op: str) -> dict:
    return {"op": op, "groups": list(host.groups), "min_age_days": conf.min_age_days, "cache_days": conf.cache_days,
            "npm_min_bytes": int(conf.npm_cache_min_gb * 1e9)}


def ssh_remote(ctx: Any) -> Remote:
    def run(host: Host, body: dict, op: str) -> dict:
        apply = op == "apply"
        return run_node_script(ctx, host.ssh, SCRIPT, body, side_effect=apply,
                               timeout=APPLY_TIMEOUT if apply else PLAN_TIMEOUT)
    return run


# ---------------------------------------------------------------- state and records

def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "swclean"


class Store:
    """state.json (reported problems, last connection per machine), history.jsonl (each round's result), last-plan.json."""

    def __init__(self, root: Path | None = None):
        self.root = root or state_dir()

    def load(self) -> dict:
        try:
            d = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError):
            d = {}                                   # broken = empty: at worst the same problem is reported once more
        return {"reported": d.get("reported", {}), "seen": d.get("seen", {}), "pending": d.get("pending", {})}

    def save(self, st: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "state.json.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / "state.json")

    def record(self, rows: list[dict], at: float) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "last-plan.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        with (self.root / "history.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(at), "hosts": rows}, ensure_ascii=False) + "\n")

    @contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "run.lock").open("w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("another cleanup round is still running")
            yield


# ---------------------------------------------------------------- graph

def default_push(title: str, body: str, category: str, request_id: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, category, request_id)


@dataclass
class Env:
    conf: Conf
    store: Store
    remote: Remote
    execute: bool = False            # run subcommand and armed
    report: bool = False             # run subcommand: record + push (plan does neither)
    push: Push = default_push
    now: Callable[[], float] = time.time
    rows: list = field(default_factory=list)


class S(TypedDict, total=False):
    queue: list          # machine ids not yet done
    host: str
    row: dict            # this machine's result: {host, mode, plan?, result?, problem?:{kind, text}, note?}
    rows: list
    failed: list         # new problems to report this round
    status: str          # push result


def candidates(res: dict) -> int:
    return sum(g["count"] for g in (res or {}).get("groups", {}).values())


class Cleaner:
    def __init__(self, env: Env):
        self.env = env

    def _host(self, hid: str) -> Host:
        return next(h for h in self.env.conf.hosts if h.id == hid)

    def pick(self, s: S) -> dict:
        queue = list(s.get("queue", []))
        hid = queue.pop(0) if queue else ""
        return {"host": hid, "queue": queue, "row": {"host": hid, "mode": "list"}}

    def after_pick(self, s: S) -> str:
        return "go" if s.get("host") else "done"

    def plan(self, s: S) -> dict:
        h = self._host(s["host"])
        row = dict(s["row"])
        try:
            row["plan"] = self.env.remote(h, payload(self.env.conf, h, "plan"), "plan")
        except Exception as e:                        # read only: unreachable / script error has no side effects
            # only rc=255 is an ssh failure; script error / unreadable reply = connected but broken, report immediately even for the laptop
            kind = "connect" if "(rc=255)" in str(e) else "script"
            row["problem"] = {"kind": kind, "text": str(e)[:300]}
            return {"row": row}
        if row["plan"].get("blind"):
            row["problem"] = {"kind": "blind", "text": row["plan"]["blind"]}
        return {"row": row}

    def after_plan(self, s: S) -> str:
        row = s["row"]
        go = self.env.execute and not row.get("problem") and candidates(row.get("plan")) > 0
        return "apply" if go else "record"

    def apply(self, s: S) -> dict:
        h = self._host(s["host"])
        row = dict(s["row"], mode="apply")
        try:
            res = self.env.remote(h, payload(self.env.conf, h, "apply"), "apply")
        except Exception as e:                        # unknown whether it acted: record unknown, ⛔ no rerun this round (next round takes stock again)
            row["problem"] = {"kind": "unknown", "text": "删的结果不明:" + str(e)[:300]}
            return {"row": row}
        row["result"] = res
        if res.get("blind"):
            row["problem"] = {"kind": "blind", "text": res["blind"]}
        elif res.get("errors"):
            row["problem"] = {"kind": "errors", "text": ";".join(res["errors"])[:600]}
        return {"row": row}

    def record(self, s: S) -> dict:
        row = dict(s["row"])
        groups = (row.get("result") or row.get("plan") or {}).get("groups", {})
        bad = [f"{g}:{why}" for g, v in groups.items() for why in v.get("failed", [])]
        if bad and not row.get("problem"):          # some groups can't be judged: others are still cleaned, but report (don't treat this machine as fine)
            row["problem"] = {"kind": "groups", "text": ";".join(bad)[:600]}
        return {"rows": [*s.get("rows", []), row]}

    def settle(self, s: S) -> dict:
        """Bookkeeping; compare problems with reported ones, pick only unreported; fixed ones are removed from the reported list."""
        rows = s.get("rows", [])
        self.env.rows[:] = rows
        if not self.env.report:
            return {"failed": []}
        now = self.env.now()
        self.env.store.record(rows, now)
        st = self.env.store.load()
        failed = []
        for row in rows:
            h = self._host(row["host"])
            prob = row.get("problem")
            if not prob or prob["kind"] != "connect":       # connected (good or bad)
                st["seen"][h.id] = now
            elif h.optional:                          # laptop away: a problem only after too long without connecting
                last = st["seen"].setdefault(h.id, now)
                if now - last < self.env.conf.offline_alert_days * DAY:
                    row["note"] = "没连上(不在家 / 睡着),下次再清"
                    prob = None
                else:
                    prob = {"kind": "offline", "text": f"{self.env.conf.offline_alert_days} 天没连上:{prob['text']}"}
            if row.get("note") and prob is None:
                continue                              # not connected = can't tell whether fine; keep the reported list as is
            sig = _signature(prob) if prob else ""
            if not prob:
                st["reported"].pop(h.id, None)
            elif sig not in st["reported"].get(h.id, []):
                failed.append({"host": h.id, "sig": sig, **prob})
        self.env.store.save(st)
        return {"failed": failed}

    def after_settle(self, s: S) -> str:
        worth = freed(s.get("rows", [])) >= self.env.conf.report_min_freed_mb * 1e6
        return "notify" if self.env.report and (s.get("failed") or worth) else "quiet"

    def notify(self, s: S) -> dict:
        failed, rows = s.get("failed", []), s.get("rows", [])
        lines = [f"{p['host']}:{p['text'][:200]}" for p in failed]
        lines += [f"{r['host']} 腾出 {r['result']['freed'] / 1e9:.2f}GB" for r in rows if r.get("result", {}).get("freed")]
        title = "共用软件清理没做成" if failed else "共用软件清理"
        key = hashlib.sha256("|".join(sorted(f"{p['host']}={p['sig']}" for p in failed) or lines).encode()).hexdigest()[:12]
        st = self.env.store.load()
        # persist before sending: if the process dies mid-send / result unknown, next round reuses the same request_id and text, deduped by the executor
        msg = st["pending"] if failed and st["pending"].get("key") == key else {
            "key": key, "title": title, "body": "\n".join(lines), "rid": f"swclean-{key}-{int(self.env.now())}"}
        if failed:
            st["pending"] = msg
            self.env.store.save(st)
        status = self.env.push(msg["title"], msg["body"], CATEGORY, msg["rid"])
        if failed:
            st["pending"] = {}                      # definite result: delivered -> record; definitely not delivered -> new id next round
            if status in SENT:
                for p in failed:                    # one machine can have several at once; forgotten together only after a fully clean round
                    st["reported"].setdefault(p["host"], []).append(p["sig"])
            self.env.store.save(st)
        return {"status": status}


def _signature(prob: dict) -> str:
    """Report the same thing only once: connection / broken script / unknown result are matched by kind; delete errors and unjudgeable groups by content."""
    if prob["kind"] not in ("errors", "groups"):
        return prob["kind"]
    return prob["kind"] + ":" + hashlib.sha256(prob["text"].encode()).hexdigest()[:12]


def freed(rows: list[dict]) -> int:
    return sum(r.get("result", {}).get("freed", 0) for r in rows)


def build_app(env: Env):
    c = Cleaner(env)
    return FG.build(
        S, {"pick": c.pick, "plan": c.plan, "apply": c.apply, "record": c.record, "settle": c.settle,
            "notify": c.notify},
        entry="pick",
        edges=[("apply", "record"), ("record", "pick"), ("notify", FG.END)],
        branches={"pick": (c.after_pick, {"go": "plan", "done": "settle"}),
                  "plan": (c.after_plan, {"apply": "apply", "record": "record"}),
                  "settle": (c.after_settle, {"notify": "notify", "quiet": FG.END})},
        name="swclean")


def run_round(env: Env, only: str = "") -> dict:
    queue = [h.id for h in env.conf.hosts if not only or h.id == only]
    if not queue:
        raise ValueError(f"no such machine: {only}")
    return build_app(env).invoke({"queue": queue, "rows": []}, {"recursion_limit": 8 * len(queue) + 10})


# ---------------------------------------------------------------- output and entry point

def summarize(rows: list[dict]) -> str:
    out = []
    for r in rows:
        res = r.get("result") or r.get("plan") or {}
        done = "result" in r
        head = f"[{r['host']}] " + ("cleaned" if done else "listing only")
        if done:
            head += f", freed {res.get('freed', 0) / 1e9:.2f}GB (free space {res.get('disk_free_before', 0) / 1e9:.1f}" \
                    f" → {res.get('disk_free_after', 0) / 1e9:.1f}GB)"
        out.append(head)
        if r.get("problem"):
            out.append(f"  problem: {r['problem']['text']}")
        if r.get("note"):
            out.append(f"  {r['note']}")
        for g, v in res.get("groups", {}).items():
            n = v.get("deleted", 0) if done else v["count"]
            size = v.get("freed", 0) if done else v["bytes"]
            out.append(f"  {g}: {'deleted' if done else 'deletable'} {n} items {size / 1e6:.0f}MB"
                       + (f"({', '.join(v['names'][:6])}{'…' if v['count'] > 6 else ''})" if v["count"] else ""))
            out += [f"    keep {k['name']}: {k['why']}" for k in v["kept"]]
            out += [f"    skipped: {why}" for why in v["skipped"]]
            out += [f"    cannot check: {why}" for why in v.get("failed", [])]
        if done and res.get("readback"):
            out.append("  readback: " + "; ".join(f"{k}={v}" for k, v in res["readback"].items()))
        if done and "browsers" in res:
            out.append("  browser readback: " + (" ".join(res["browsers"]) or "none"))
    return "\n".join(out)


def default_env(*, execute: bool, report: bool) -> Env:
    from ..core.executor import run_cmd
    registry = C.load(check_handlers=False)
    conf = load_conf(registry=registry)
    ctx = SimpleNamespace(run=run_cmd, registry=registry)
    return Env(conf=conf, store=Store(), remote=ssh_remote(ctx), execute=execute and conf.armed, report=report)


def main(argv: list[str], make_env: Callable[..., Env] = default_env) -> int:
    ap = argparse.ArgumentParser(prog="sw_clean", description="cleanup of old versions / package caches of shared software")
    ap.add_argument("cmd", choices=("plan", "run"), help="plan = list only; run = really clean per config (list only when armed=false)")
    ap.add_argument("--host", default="", help="only this machine")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    env = make_env(execute=a.cmd == "run", report=a.cmd == "run")
    try:
        with env.store.lock():
            out = run_round(env, a.host)
    except (RuntimeError, ValueError) as e:
        print(f"⛔ {e}")
        return 1
    print(json.dumps(env.rows, ensure_ascii=False, indent=1) if a.json else summarize(env.rows))
    # problem already pushed / reported before -> 0 (service-health doesn't report again); push failed -> 1
    return 1 if out.get("failed") and out.get("status") not in SENT else 0
