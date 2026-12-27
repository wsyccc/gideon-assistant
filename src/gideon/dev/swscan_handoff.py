# -*- coding: utf-8 -*-
"""swscan stage 5: after successful upgrades, notify dev-harness via its handoff entry point `bin/upgrade-handoff`,
plus one heartbeat per sweep. Once dev-harness is dormant / retired (`devharnesscut.dormant_reason`) the whole step is
skipped: no entry call (nobody takes it / it only answers dormant), no "entry broken" push. Gideon only reports: whether
the software matters to dev-harness is its call ("unrelated" also counts as done). Never import dev-harness code; only call its CLI.
Retry contract (per the dev-harness handoff spec): rc0 = done; rc1 = not done, keep in pending and resend unchanged
next run; rc2 = bad arguments, drop and record; rc4 / anything else (255, 127...) = entry point broken, keep pending
and push one alert (once per batch). Commands are injected; tests spawn no processes."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from .. import devharnesscut
from .logship import state_root

SEVERE = ("critical", "high")
TIMEOUT = 1800   # one call can take minutes, do not shorten; timeout = not done, resend next run (idempotent)


def state_file() -> Path:
    return state_root() / "swscan" / "handoff.json"


def sh_run(argv: list[str], timeout: int = TIMEOUT) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, ""   # treat as not done
    return p.returncode, p.stdout or ""


def entries_from_fixes(hosts: dict[str, dict]) -> list[dict]:
    """Merge successful upgrades from each host's fix results (status=fixed with from/to) into handoff entries keyed
    by host+env+package+version pair; auto-upgraded global software / brew packages in global.results (including
    deps brew upgraded along the way) are reported too. `removed` (uninstall) has no "after" version and the entry
    point requires --to, so it is not reported (it only shows in the fleet summary)."""
    out: dict[str, dict] = {}
    for hid, h in hosts.items():
        for r in h.get("fix", []):
            if r.get("status") != "fixed" or not r.get("to") or r.get("from") == r.get("to"):
                continue
            k = "|".join([hid, r["env"], r["package"], r["from"], r["to"]])
            e = out.setdefault(k, {"id": hashlib.sha256(k.encode()).hexdigest()[:12], "machine": hid, "env": r["env"],
                                   "software": r["package"], "ecosystem": "pypi", "from": r["from"], "to": r["to"],
                                   "security": False, "advisory": []})
            e["security"] |= r.get("severity") in SEVERE
            if r.get("advisory") and r["advisory"] not in e["advisory"]:
                e["advisory"].append(r["advisory"])
        for r in (h.get("global") or {}).get("results", []):   # global software / brew auto-upgrades are reported too
            eco = r.get("eco", "")
            mine = [(r["name"], r.get("from", ""), r.get("to", ""))] if r.get("status") == "fixed" else []
            # deps brew upgraded along the way: report whenever readback shows a change, even if the target itself
            # failed / is unknown (it may still have pulled them up)
            for name, frm, to in mine + [(a["name"], a["from"], a["to"]) for a in r.get("also", []) if a.get("from")]:
                if not to or frm == to:
                    continue
                k = "|".join([hid, eco or "global", name, frm, to])
                out.setdefault(k, {"id": hashlib.sha256(k.encode()).hexdigest()[:12], "machine": hid, "env": "",
                                   "software": name, "ecosystem": eco, "from": frm, "to": to, "security": False, "advisory": []})
    return list(out.values())


def owned_by_dev_harness(hosts: dict[str, dict]) -> list[str]:
    """New versions found for software dev-harness upgrades itself (pm2 / node; global / brew action = handoff)
    -> "software old→new@host". The entry point only has a post-upgrade `notify`, no "new version available" call:
    never call notify for these (nothing was upgraded; --from/--to would read as done). They are only listed in this
    run's result and the fleet summary; prompting the owner and upgrading belong to dev-harness."""
    out = []
    for hid, h in sorted(hosts.items()):
        for it in (h.get("global") or {}).get("plan", []) if h.get("ok") else []:
            if it.get("action") == "handoff":
                out.append(f"{'brew ' if it.get('eco') == 'brew' else ''}{it['name']} {it['cur']}→{it['to']}@{hid}")
    return out


def notify_argv(binp: str, e: dict) -> list[str]:
    a = [binp, "notify", "--machine", e["machine"], "--software", e["software"]]
    for flag, k in (("--ecosystem", "ecosystem"), ("--env", "env")):   # global software has no env / ecosystem: omitting is accepted
        if e[k]:
            a += [flag, e[k]]
    a += ["--from", e["from"], "--to", e["to"], "--source", "gideon"]
    if e["security"]:
        a.append("--security")
    for adv in e["advisory"]:
        a += ["--advisory", adv]
    return a


def _verdict(out: str) -> dict:
    """stdout is exactly one JSON object; unparseable = {} (caller treats it as not done)."""
    try:
        return json.loads(out[out.index("{"):])
    except (ValueError, json.JSONDecodeError):
        return {}


def handle(rc: int) -> str:
    """done / retry / invalid / broken。"""
    if rc == 0:
        return "done"
    if rc == 1:
        return "retry"
    if rc == 2:
        return "invalid"
    return "broken"   # 4, 255, 127, 3 ...


def run_handoffs(hosts: dict[str, dict], cfg: dict, *, now: float | None = None, run=sh_run, push=None,
                 path: Path | None = None) -> dict:
    """Notify pending + this run's new upgrades, then send the heartbeat.
    Returns {sent, done, retry, invalid, broken, heartbeat, upgraded, owned}."""
    hc = cfg.get("handoff", {})
    binp = os.path.expanduser(hc["bin"])
    path = path or state_file()
    now = time.time() if now is None else now
    why = devharnesscut.dormant_reason(cfg, now=now)
    if why:   # dev-harness dormant / retired after 12-31: nobody takes the entry (or it only answers dormant), so don't call it or report it broken
        try:   # read only: pending entries stay in the state file and are not resent (entry gone); the count goes in the result for the summary
            dropped = len(json.loads(path.read_text(encoding="utf-8")).get("pending", {})) if path.exists() else 0
        except (OSError, ValueError, AttributeError):
            dropped = 0
        return {"sent": 0, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": "",
                "upgraded": len(entries_from_fixes(hosts)), "pending_left": dropped,
                "owned": owned_by_dev_harness(hosts), "retired": True, "why": why}
    st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    pending: dict[str, dict] = st.get("pending", {})
    invalid: dict[str, str] = st.get("invalid", {})
    fresh = entries_from_fixes(hosts)
    for e in fresh:
        if e["id"] not in invalid:
            pending.setdefault(e["id"], e)
    res = {"sent": 0, "done": [], "retry": [], "invalid": [], "broken": [], "heartbeat": "", "upgraded": len(fresh),
           "owned": owned_by_dev_harness(hosts)}
    for eid, e in sorted(pending.items()):
        rc, out = run(notify_argv(binp, e))
        res["sent"] += 1
        kind = handle(rc)
        v = _verdict(out)
        if kind == "done":
            res["done"].append({"id": eid, "software": e["software"], "verdict": v.get("verdict", "?")})
        elif kind == "invalid":
            invalid[eid] = v.get("why", out.strip()[-200:])
            res["invalid"].append({"id": eid, "why": invalid[eid]})
        else:
            res[kind].append({"id": eid, "rc": rc, "why": v.get("why", out.strip()[-120:])})
    for r in res["done"] + res["invalid"]:
        pending.pop(r["id"], None)
    if res["broken"] and push:   # entry point broken: alert the owner, once per pending batch
        sig = hashlib.sha256("|".join(sorted(b["id"] for b in res["broken"])).encode()).hexdigest()[:12]
        if st.get("broken_sig") != sig:
            body = f"dev-harness handoff entry point failed (rc={res['broken'][0]['rc']}): {res['broken'][0]['why']}\nReproduce: {binp} check --software pip"
            push("⚠️ dev-harness upgrade handoff is broken", body, "swscan.risk", "swscan-handoff-" + sig)
            st["broken_sig"] = sig
    if not res["broken"]:
        st.pop("broken_sig", None)
    ok_hosts = sorted(h for h, v in hosts.items() if v.get("ok"))
    if ok_hosts:   # one per sweep; a repeated sweep-id is recorded once
        sweep = time.strftime("swscan-%Y-%m-%d", time.gmtime(now))
        rc, out = run([binp, "heartbeat", "--source", "gideon", "--sweep-id", sweep, "--machines", ",".join(ok_hosts),
                       "--upgraded", str(res["upgraded"])])
        res["heartbeat"] = _verdict(out).get("verdict", "") if rc == 0 else f"rc={rc}"
    st.update(pending=pending, invalid=invalid, last=res, ts=now)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return res
