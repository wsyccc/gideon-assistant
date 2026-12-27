# -*- coding: utf-8 -*-
"""Install / check / report the global Claude generic checks on four machines (design: docs/design/claude-checks.md, graph block `<!-- flowgraph:claudechecks -->`).

friday runs a round hourly: per machine, over SSH, run `node/claude_checks_install.py` (check scripts travel with the request) -> only look at version, whether hooked,
whether violation samples are blocked; missing / broken / old -> reinstall (install and readback are in that script) -> if there was a gap or install failed, push to the owner,
the same problem only once until fixed. `plan` only looks; `apply` installs by hand (also clears dev-harness's old entries).
Chinese by design: problem descriptions and push texts go to the owner.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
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
from ..connectors._remote import NODE_DIR, run_node_script

SCRIPT = "claude_checks_install.py"
BUNDLE_DIR = NODE_DIR / "claude_checks"
STATUS_TIMEOUT = 600
APPLY_TIMEOUT = 1200
CATEGORY = "gates.broken"
SENT = ("succeeded", "unknown")            # unknown = may have been delivered, ⛔ no resend
DAY = 86400

Push = Callable[[str, str, str, str], str]          # push(title, body, category, request_id) -> status
Remote = Callable[["Host", dict], dict]             # remote(host, payload) -> node script reply; raises on failure


# ---------------------------------------------------------------- config and files to send

@dataclass(frozen=True)
class Host:
    id: str
    ssh: str
    optional: bool = False


@dataclass(frozen=True)
class Conf:
    armed: bool
    offline_alert_days: int
    hosts: tuple[Host, ...]


def load_conf(root: Path | None = None, registry: Any = None) -> Conf:
    root = root or C.REPO_ROOT
    d = tomllib.loads((root / "config" / "claude_checks.toml").read_text(encoding="utf-8"))
    reg = registry or C.load(root / "config", check_handlers=False)
    hosts = []
    for h in d.get("host", []):
        m = reg.machine(h["id"])
        if m is None:
            raise ValueError(f"machine {h['id']} in claude_checks.toml is not in machines.toml")
        ssh = h.get("ssh") or m.ssh
        if not ssh:
            raise ValueError(f"machine {h['id']} in claude_checks.toml has no ssh path")
        hosts.append(Host(h["id"], ssh, bool(h.get("optional", False))))
    if not hosts or len({h.id for h in hosts}) != len(hosts):
        raise ValueError("claude_checks.toml must list machines, without duplicates")
    return Conf(bool(d.get("armed", False)), int(d["offline_alert_days"]), tuple(hosts))


def bundle(root: Path = BUNDLE_DIR) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): base64.b64encode(p.read_bytes()).decode()
            for p in sorted(root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def ssh_remote(ctx: Any) -> Remote:
    files = bundle()

    def run(host: Host, body: dict) -> dict:
        apply = body["op"] == "apply"
        return run_node_script(ctx, host.ssh, SCRIPT, body, side_effect=apply, bundle=files,
                               timeout=APPLY_TIMEOUT if apply else STATUS_TIMEOUT)
    return run


# ---------------------------------------------------------------- state

def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "claude-checks-patrol"


class Store:
    """state.json: per machine last connection, how far broken.log was read, whether ever installed, problems present this round, already reported, pending and in-flight messages."""

    def __init__(self, root: Path | None = None):
        self.root = root or state_dir()

    def load(self) -> dict:
        try:
            d = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}                                   # unreadable = empty: at worst the same problem is reported once more
        return ({k: d.get(k, {}) for k in ("seen", "mark", "installed", "active", "reported")}
                | {"queue": d.get("queue", []), "outbox": d.get("outbox")})

    def save(self, st: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "state.json.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.root / "state.json")

    @contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "run.lock").open("w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("another install / check round is still running")
            yield


# ---------------------------------------------------------------- judgement

def wrong(st: dict) -> list[str]:
    """What is wrong on this machine now (empty = fine). Old dev-harness entries still hooked don't count: with both there's no gap."""
    out = []
    if not st.get("version"):
        out.append("没装")
    elif not st.get("intact"):
        out.append("装的文件被改过 / 缺了")
    elif st["version"] != st["want"]:
        out.append(f"版本旧({st['version']} → {st['want']})")
    if st.get("version") and not st.get("dirs"):
        out.append("没有 .claude / .claude_all 目录,没地方挂")
    for d, info in sorted(st.get("dirs", {}).items()):
        if info["missing"]:
            out.append(f"{d} 没挂:{'、'.join(info['missing'])}")
    out += st.get("failed", [])
    return out


def gaps(st: dict, installed: bool) -> list[tuple[str, str]]:
    """Gaps on a machine that had it installed -> [(dedup signature, description)]; first install and merely old versions don't count."""
    if not installed:
        return []
    bad = [w for w in wrong(st) if not w.startswith("版本旧")]
    out = [("gap:" + _digest(";".join(bad)), ";".join(bad)[:500])] if bad else []
    if st.get("broken"):
        names = sorted({" ".join(line.split()[1:]) for line in st["broken"]})
        out.append(("broken:" + _digest("|".join(names)), "有检查跑坏过(那几次没拦):" + "、".join(names)[:300]))
    return out


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- graph

def default_push(title: str, body: str, category: str, request_id: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, category, request_id)


@dataclass
class Env:
    conf: Conf
    store: Store
    remote: Remote
    execute: bool = False            # reinstall when missing / broken
    force: bool = False              # apply subcommand: reinstall good ones too (clears old entries)
    report: bool = False             # patrol: record + push
    push: Push = default_push
    now: Callable[[], float] = time.time
    rows: list = field(default_factory=list)


class S(TypedDict, total=False):
    queue: list          # machine ids not yet done
    host: str
    row: dict            # {host, status?, result?, problems:[(signature, description)], note?}
    rows: list
    failed: list         # to push this round [{host, sig, text}]
    status: str          # push result


class Patrol:
    def __init__(self, env: Env):
        self.env = env

    def _host(self, hid: str) -> Host:
        return next(h for h in self.env.conf.hosts if h.id == hid)

    def pick(self, s: S) -> dict:
        q = list(s.get("queue", []))
        return {"host": q.pop(0), "queue": q} if q else {"host": ""}

    def after_pick(self, s: S) -> str:
        return "go" if s.get("host") else "done"

    def check(self, s: S) -> dict:
        h = self._host(s["host"])
        since = self.env.store.load()["mark"].get(h.id, 0)
        row: dict = {"host": h.id, "problems": []}
        try:
            row["status"] = self.env.remote(h, {"op": "status", "host": h.id, "since": since})
            off = [d for d, info in sorted(row["status"].get("dirs", {}).items()) if info.get("disabled")]
            if off:                                     # nothing runs however well installed; the guard doesn't change this switch, only reports
                text = f"{'、'.join(off)} 的 settings.json 开了 disableAllHooks:检查全都不跑"
                row["problems"] = [("disabled:" + _digest(text), text)]
        except Exception as e:
            # only rc=255 is an ssh failure; script error / unreadable reply = connected but broken, report immediately even for the laptop
            kind = "connect" if "(rc=255)" in str(e) else "script"
            row["problems"] = [(kind, str(e)[:300])]
        return {"row": row}

    def after_check(self, s: S) -> str:
        row = s["row"]
        go = self.env.execute and "status" in row and (self.env.force or wrong(row["status"]))
        return "repair" if go else "record"

    def repair(self, s: S) -> dict:
        h = self._host(s["host"])
        row = dict(s["row"])
        try:
            res = self.env.remote(h, {"op": "apply", "host": h.id, "now": self.env.now()})
        except Exception as e:                  # result of a half-done install is unknown: record unknown, ⛔ no rerun this round
            row["problems"] = [*row["problems"], ("unknown", "重装结果不明:" + str(e)[:300])]
            return {"row": row}
        row["result"] = res
        if res.get("result") != "ok":
            text = f"{res.get('result')}:{';'.join(res.get('error_detail', []))}"[:500]
            row["problems"] = [*row["problems"], ("apply:" + _digest(text), text)]
        return {"row": row}

    def record(self, s: S) -> dict:
        return {"rows": [*s.get("rows", []), s["row"]]}

    def _problems(self, row: dict, st: dict, now: float) -> list | None:
        """This machine's problems this round [(signature, description)]; None = can't tell whether fine (laptop away). Also records last connection and whether installed."""
        h = self._host(row["host"])
        status = row.get("status")
        problems = [tuple(p) for p in row["problems"]]
        repaired = row.get("result", {}).get("result") == "ok"
        if problems and problems[0][0] == "connect" and h.optional:
            last = st["seen"].setdefault(h.id, int(now))     # laptop away: a problem only after too long without connecting
            if now - last < self.env.conf.offline_alert_days * DAY:
                row["note"] = "没连上(不在家 / 睡着),下次再看"
                return None
            return [("offline", f"{self.env.conf.offline_alert_days} 天没连上,不知道检查还在不在")]
        if status is None:
            return problems
        problems += [(sig, text + (";已重装" if repaired else ""))
                     for sig, text in gaps(status, st["installed"].get(h.id, False))]
        if repaired or not wrong(status):
            st["installed"][h.id] = True
        elif not self.env.execute:
            problems.append(("off:" + _digest(";".join(wrong(status))), ";".join(wrong(status))[:500]))
        st["seen"][h.id] = int(now)
        if self.env.report:                             # only rounds that push count broken.log as "seen"
            st["mark"][h.id] = status.get("at") or st["mark"].get(h.id, 0)
        return problems

    def settle(self, s: S) -> dict:
        """Bookkeeping; unreported problems are queued; fixed ones removed from the reported list. `plan` writes nothing."""
        rows = s.get("rows", [])
        self.env.rows[:] = rows
        if not (self.env.report or self.env.execute):
            return {"failed": []}
        now = self.env.now()
        st = self.env.store.load()
        sending = (st["outbox"] or {}).get("items", [])
        for row in rows:
            problems = self._problems(row, st, now)
            if problems is None or not self.env.report:
                continue
            hid = row["host"]
            st["active"][hid] = [sig for sig, _ in problems]
            st["reported"][hid] = [s for s in st["reported"].get(hid, []) if s in st["active"][hid]]  # forget fixed ones
            for sig, text in problems:
                waiting = any((p["host"], p["sig"]) == (hid, sig) for p in [*st["queue"], *sending])
                if sig not in st["reported"][hid] and not waiting:
                    st["queue"].append({"host": hid, "sig": sig, "text": text})
        self.env.store.save(st)
        return {"failed": [*sending, *st["queue"]] if self.env.report else []}

    def after_settle(self, s: S) -> str:
        return "notify" if s.get("failed") else "quiet"

    def notify(self, s: S) -> dict:
        """First send the one left unfinished last round (same request_id, deduped by the executor), then the newly queued."""
        status = ""
        for _ in range(2):
            st = self.env.store.load()
            box = st["outbox"]
            if not box:
                if not st["queue"]:
                    break
                # with time: the same fault recurring within 24h has a different body, so the notifier doesn't swallow it as a duplicate
                box, st["queue"] = {"items": st["queue"], "rid": "",
                                    "at": time.strftime("%m-%d %H:%M", time.localtime(self.env.now()))}, []
            if not box["rid"]:
                key = _digest("|".join(sorted(f"{p['host']}={p['sig']}" for p in box["items"])))
                box["rid"] = f"claudechecks-{key}-{int(self.env.now())}"
            st["outbox"] = box
            self.env.store.save(st)                     # persist before sending: if the process dies mid-send, next round uses the same id
            body = "\n".join([*(f"{p['host']}:{p['text'][:300]}" for p in box["items"]), f"(发现于 {box.get('at', '')})"])
            status = self.env.push("全局 Claude 检查出过问题", body, CATEGORY, box["rid"])
            if status not in SENT:
                if status != "running":                 # running = last one not settled yet, keep the id to check the receipt next round
                    box["rid"] = ""                     # definitely not delivered: resend with a new id next round
                self.env.store.save(st)
                break
            for p in box["items"]:                      # ones fixed meanwhile aren't recorded: a recurrence is new
                if p["sig"] in st["active"].get(p["host"], []):
                    st["reported"].setdefault(p["host"], []).append(p["sig"])
            st["outbox"] = None
            self.env.store.save(st)
        return {"status": status}


def build_app(env: Env):
    p = Patrol(env)
    return FG.build(
        S, {"pick": p.pick, "check": p.check, "repair": p.repair, "record": p.record, "settle": p.settle,
            "notify": p.notify},
        entry="pick",
        edges=[("repair", "record"), ("record", "pick"), ("notify", FG.END)],
        branches={"pick": (p.after_pick, {"go": "check", "done": "settle"}),
                  "check": (p.after_check, {"repair": "repair", "record": "record"}),
                  "settle": (p.after_settle, {"notify": "notify", "quiet": FG.END})},
        name="claudechecks")


def run_round(env: Env, only: str = "") -> dict:
    queue = [h.id for h in env.conf.hosts if not only or h.id == only]
    if not queue:
        raise ValueError(f"no such machine: {only}")
    return build_app(env).invoke({"queue": queue, "rows": []}, {"recursion_limit": 8 * len(queue) + 10})


# ---------------------------------------------------------------- output and entry point

def summarize(rows: list[dict]) -> str:
    out = []
    for row in rows:
        res, st = row.get("result"), row.get("status")
        if res:
            out.append(f"[{row['host']}] reinstall: {res.get('result')}{'' if res.get('changed') else ' (no changes)'}")
            out += [f"  backup {b}" for b in res.get("backups", [])]
        elif st:
            out.append(f"[{row['host']}] " + (";".join(wrong(st)) or f"ok (version {st['version']})"))
            out += [f"  {d} still hooks dev-harness's: {', '.join(i['legacy'])}"
                    for d, i in sorted(st.get("dirs", {}).items()) if i["legacy"]]
        else:
            out.append(f"[{row['host']}] not visible")
        out += [f"  problem: {text}" for _sig, text in row["problems"]]
        if row.get("note"):
            out.append(f"  {row['note']}")
    return "\n".join(out)


def default_env(mode: str) -> Env:
    from ..core.executor import run_cmd
    registry = C.load(check_handlers=False)
    conf = load_conf(registry=registry)
    ctx = SimpleNamespace(run=run_cmd, registry=registry)
    return Env(conf=conf, store=Store(), remote=ssh_remote(ctx), report=mode == "patrol",
               execute=mode == "apply" or (mode == "patrol" and conf.armed), force=mode == "apply")


def main(argv: list[str], make_env: Callable[[str], Env] = default_env) -> int:
    ap = argparse.ArgumentParser(prog="claude_checks", description="install and check the global Claude generic checks on four machines")
    ap.add_argument("cmd", choices=("plan", "apply", "patrol"),
                    help="plan = look only; apply = install / reinstall; patrol = scheduled job (install only when missing / broken, push if there were problems)")
    ap.add_argument("--host", default="", help="only this machine")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    env = make_env(a.cmd)
    try:
        with env.store.lock():
            out = run_round(env, a.host)
    except (RuntimeError, ValueError) as e:
        print(f"⛔ {e}")
        return 1
    print(json.dumps(env.rows, ensure_ascii=False, indent=1) if a.json else summarize(env.rows))
    if a.cmd == "apply":
        return 1 if any(r["problems"] for r in env.rows) else 0
    # problem already pushed / reported before -> 0 (service-health doesn't report again); push failed -> 1
    return 1 if out.get("failed") and out.get("status") not in SENT else 0
