# -*- coding: utf-8 -*-
"""voice-upgrade graph (docs docs/design/voice-upgrade.md): check daily for a new mlx-audio or OmniVoice weights,
install a new set alongside → smoke test (load + speak one sentence + text check + peak memory) → switch only if it passes, else keep the old one and tell Alex; major version jumps send a decision card first.

Runs on the engine machine only. Install / switch go through `install`, the smoke test through `engine.synth(tag=new)`, the decision through the existing `notify.owner_decide` ("do it" queues the backlog item).
Push / card / backlog texts and the `why` reasons quoted in them are Chinese by design.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

from ..adapters import flowgraph as FG
from .. import timeutil
from . import VoiceFail, clips, engine, install, upstream

STATE = "upgrade.json"
CATEGORY = "shared.upgrade"
HARD = frozenset({"verify_failed", "engine_error"})     # faults of the new version itself; others (memory, busy, NAS down, timeout) retry another day
CHECK_ERRORS_ALERT = 3
ROLLED_BACK = "rolled back manually"      # only --retry unblocks it, --allow does not


class State(TypedDict, total=False):
    current: dict
    candidate: dict | None
    majors: list
    result: str             # uptodate | switched | retry | rejected | check_failed
    why: str
    hard: bool
    seen: dict               # smoke readings (field name ⛔ must not clash with node smoke)


def load_state(home: Path) -> dict:
    try:
        data = json.loads((home / STATE).read_text("utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as e:      # don't treat an unreadable file as empty: rejected versions would be reinstalled, asked ones asked again
        raise VoiceFail("engine_error", f"{home / STATE} unreadable ({type(e).__name__})", "upgrade") from None
    return {"rejected": {}, "tries": {}, "asked": {}, "ask_failed": {}, "allowed": [], "notices": [], **data}


def save_state(home: Path, data: dict) -> None:
    part = home / f"{STATE}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(part, home / STATE)


def due(state: dict, cfg: dict, now: datetime) -> bool:
    """Whether the scheduled tick should run: once a day, within the window; if the previous day was missed entirely, don't wait for the window."""
    last, today = state.get("last_day", ""), now.date()
    if last == today.isoformat():
        return False
    lo, hi = cfg["upgrade"]["window"]
    return lo <= now.hour < hi or last < (today - timedelta(days=1)).isoformat()


def heal_mark(cfg: dict, tag: str, run) -> None:
    """If the mark on the NAS disagrees with the set in use here (installed before marks existed, NAS restored, compensation write failed on switch), fix it; unreadable NAS: next tick."""
    try:
        if clips.engine_tag(cfg, run) not in (tag, None):
            clips.set_engine_tag(cfg, tag, run)
    except VoiceFail as e:
        print(f"voice-upgrade: {e.message}", file=sys.stderr)


# ---------- outward actions (tests replace them) ----------

def notify(title: str, body: str, rid: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, CATEGORY, request_id=rid)


def file_backlog(key: str, title: str, acceptance: str, notes: str, exclude: tuple = ()) -> str:
    from ..coord import filing
    from ..dev.backlog import Backlog
    return filing.file(Backlog(), title, kind="chore", priority="P3", expert="gideon-dev", acceptance=[acceptance],
                       notes=notes, source=f"voice-upgrade {key}", exclude=exclude).id


def ask_owner(backlog_id: str, title: str, body: str, rid: str, *, run=subprocess.run) -> str:
    """Send the "do / don't" card. The card's button callback lives on server, so forward over ssh if this machine isn't it. -> executor status."""
    from .. import notifyclient as N
    from ..core.executor import DISPATCH_SESSION_ENV
    cap = "notify.owner_decide"
    params = {"backlog": backlog_id, "title": title, "body": body, "source": "voice-upgrade"}
    if alias := N.forward_alias(cap_id=cap):
        return N.push_via_server(alias, params, rid, run=run, cap_id=cap,
                                 env={DISPATCH_SESSION_ENV: os.environ.get(DISPATCH_SESSION_ENV, "")})
    import getpass

    from .. import config as C
    from ..core.executor import Executor
    from ..core.store import Store
    return Executor(C.load(), Store()).execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(),
                                               request_id=rid).status


class Upgrade:
    """Nodes = methods; external actions come in through constructor args. `data` is the persisted state, edited by nodes and written back at the end of `run`."""

    def __init__(self, cfg: dict, data: dict, *, run=subprocess.run, probe=None, get=upstream.get_json, synth=engine.synth,
                 selftest=engine.selftest, build=install.build_candidate, switch=install.switch, send=notify,
                 backlog=file_backlog, ask=ask_owner, now: datetime | None = None):
        self.cfg, self.data, self.run_cmd, self.probe, self.get = cfg, data, run, probe, get
        self.synth, self.selftest, self.build_one, self.switch_to = synth, selftest, build, switch
        self.send, self.backlog, self.ask_owner = send, backlog, ask
        self.now = now or datetime.now(timeutil.local_tz())

    # ---------- check ----------

    def plan(self) -> dict:
        """Read-only: the current version, what can be installed directly, what needs asking first."""
        cur = engine.engine_info(self.cfg)
        ver, rev = cur["mlx_audio"], cur["model_revision"]
        age, allowed = self.cfg["upgrade"]["min_age_days"], set(self.data["allowed"])
        versions = upstream.mlx_audio_versions(min_age_days=age, now=self.now, get=self.get)
        mlx, higher = upstream.pick(ver, versions, allowed)
        majors = []
        if higher:
            majors.append({"key": upstream.series(higher), "what": f"语音组件 mlx-audio {ver} → {higher}"})
        head = upstream.model_head(self.cfg["models"]["omnivoice"]["repo"], min_age_days=age, now=self.now, get=self.get)
        new_rev = ""
        if head and head["revision"] != rev:
            local = engine.engine_dir(self.cfg) / "models/omnivoice"
            have = install.current_files(self.cfg, cur)["omnivoice"]
            same_files = set(head["tree"]) == set(have)
            if not (same_files and all(install.matches(local / f, w) for f, w in head["tree"].items())):
                try:
                    kind = json.loads((local / "config.json").read_text("utf-8")).get("model_type", "")
                except (OSError, ValueError):
                    kind = ""
                key = f"omnivoice-{head['revision'][:8]}"
                changed = not same_files or not kind or kind != head["model_type"]     # a type unreadable on either side counts as changed
                if changed and key not in allowed:
                    majors.append({"key": key, "what": f"OmniVoice 声音模型换了结构(新版 {head['revision'][:8]})"})
                else:
                    new_rev = head["revision"]
        cand = None
        # when both have new versions and the combined set fails, try each alone
        for m, r in ((mlx or ver, new_rev or rev), (mlx or ver, rev), (ver, new_rev or rev)):
            tag = f"omni-{m}-{r[:8]}"
            if (m, r) != (ver, rev) and tag not in self.data["rejected"]:
                cand = {"tag": tag, "mlx_audio": m, "revision": r, "tree": head["tree"] if r != rev else None}
                break
        return {"current": {"tag": cur["tag"], "mlx_audio": ver, "model_revision": rev}, "candidate": cand, "majors": majors}

    def check(self, state: State) -> dict:
        try:
            found = self.plan()
        except Exception as e:
            why = e.message if isinstance(e, VoiceFail) else f"{type(e).__name__}: {str(e)[:200]}"
            self.data["check_errors"] = n = self.data.get("check_errors", 0) + 1
            if n == CHECK_ERRORS_ALERT:
                self.note("语音引擎查升级连着失败", f"连续 {n} 天没查成:{why}。播报不受影响,还用现在这版。",
                          f"voice-upgrade-check-{self.now.date().isoformat()}")
            return {"result": "check_failed", "why": why, "candidate": None, "majors": []}
        self.data["check_errors"] = 0
        heal_mark(self.cfg, found["current"]["tag"], self.run_cmd)
        majors = [m for m in found["majors"] if m["key"] not in self.data["asked"]]
        return {**found, "majors": majors, "result": "uptodate"}

    def after_check(self, state: State) -> str:
        return "ask" if state["majors"] else "build" if state["candidate"] else "done"

    # ---------- major version: ask ----------

    def ask(self, state: State) -> dict:
        for m in state["majors"]:
            title = f"语音引擎要不要跨大版本升级:{m['what']}"
            try:
                bid = self.backlog(m["key"], title,
                                   f"在 friday 跑 bin/gideon-voice upgrade --allow {m['key']};结果是 switched 才算升上,"
                                   "没升上如实记原因(旧版一直在用)", "来自每天的语音引擎升级检查(bl-2becd81b)",
                                   tuple(self.data["asked"].values()))      # don't merge items asked about other versions: each card runs its own version
                status = self.ask_owner(bid, title, (
                    f"{m['what']}。\n\n这是大版本变化,声音听感或接口可能不一样,所以先问你。\n"
                    "按「做」:另装一套新版,试念、核字、查内存都过了才换上,不过就还用旧版。\n按「不做」:一直用现在这版。"),
                    # after a failure ask once more with the same id (a mere disconnect reads back "delivered"); only then switch ids
                    f"voice-upgrade-ask-{m['key']}" + (f"-r{n}" if (n := self.data["ask_failed"].get(m["key"], 0) // 2) else ""))
            except Exception as e:          # ask again tomorrow
                print(f"voice-upgrade: decision card not sent {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
                continue
            if status in ("succeeded", "unknown"):      # unknown = may already be delivered, ⛔ no resend
                self.data["asked"][m["key"]] = bid
            else:       # the executor only replays a failure for the same id, so switch ids after two failures
                self.data["ask_failed"][m["key"]] = self.data["ask_failed"].get(m["key"], 0) + 1
                print(f"voice-upgrade: decision card not sent ({status}), will resend", file=sys.stderr)
        return {}

    def after_ask(self, state: State) -> str:
        return "build" if state["candidate"] else "done"

    # ---------- install / test / switch ----------

    def build(self, state: State) -> dict:
        try:
            self.build_one(self.cfg, state["candidate"], run=self.run_cmd)
        except VoiceFail as e:              # usually download / dependency problems, can't tell if transient: count attempts
            return {"why": f"没装成:{e.message}", "hard": False}
        except Exception as e:
            return {"why": f"没装成:{type(e).__name__}: {str(e)[:200]}", "hard": False}
        return {"why": ""}

    def smoke(self, tag: str | None) -> tuple[str, bool, dict]:
        """Smoke-test one engine set (None = the one in use) -> (failure reason, whether it is the set's own fault, readings)."""
        up = self.cfg["upgrade"]
        try:
            check = self.selftest(self.cfg, probe=self.probe, tag=tag)
        except VoiceFail as e:
            return f"自检没跑成:{e.message}", e.code in HARD, {}
        if not check.get("ok"):
            bad = "、".join(k for k, ok in check.get("checks", {}).items() if not ok)
            return f"自检没过:{bad}", True, {}
        req = {"text": up["smoke_text"], "timeout_s": 60}
        got = self.synth(req, cfg=self.cfg, probe=self.probe, run=self.run_cmd, inline=True, tag=tag)
        peak = got.get("metrics", {}).get("peak_gb", 0.0)
        seen = {"peak_gb": peak, "wall_s": got.get("metrics", {}).get("wall_s"), "heard": got.get("check", {}).get("heard")}
        if not got.get("ok"):
            return f"试念没过:{got.get('message', got.get('code'))}", got.get("code") in HARD, seen
        if got.get("metrics", {}).get("leftover") or not peak or peak > up["max_peak_gb"]:
            return f"内存不合格:峰值 {peak}GB(上限 {up['max_peak_gb']})", True, seen
        wrong = self.synth(req, cfg=self.cfg, probe=self.probe, run=self.run_cmd, inline=True, tag=tag,
                           expect=up["wrong_text"])
        if wrong.get("code") != "verify_failed":
            # other text passed the check too (an engine only answers bad_request to a request with expect) = the check is useless; anything else was not verified
            hard = wrong.get("code") in ("bad_request", *HARD)
            return f"核字拦不住念错的:{wrong.get('message', wrong.get('code'))}", hard, seen
        return "", False, seen

    def test(self, state: State) -> dict:
        tag = state["candidate"]["tag"]
        why, hard, seen = self.smoke(tag)
        if why and hard and self.smoke(None)[0]:        # the set in use fails right now too = not the new version's fault
            why, hard = f"{why}(在用的旧版这会儿也没过,改天再试)", False
        return {"why": why, "hard": hard, "seen": seen}

    def swap(self, state: State) -> dict:
        cand, old = state["candidate"], state["current"]
        home, before = engine.home_of(self.cfg), self.data.get("previous", "")
        self.data["previous"] = old["tag"]
        save_state(home, self.data)          # persist the rollback pointer before switching: recoverable even if killed right after
        try:
            info = self.switch_to(self.cfg, cand["tag"], run=self.run_cmd)
            why = "" if info.get("tag") == cand["tag"] else f"切完读回是 {info.get('tag')}"
        except VoiceFail as e:
            why = e.message
        except OSError as e:
            why = type(e).__name__
        if why:
            self.data["previous"] = before
            save_state(home, self.data)
            return {"why": f"没切过去:{why}", "hard": False}
        self.data["tries"].pop(cand["tag"], None)
        try:
            install.prune(self.cfg, {old["tag"], cand["tag"]})
        except (VoiceFail, OSError) as e:
            print(f"voice-upgrade: old engines not removed {type(e).__name__}", file=sys.stderr)
        what = []
        if cand["mlx_audio"] != old["mlx_audio"]:
            what.append(f"语音组件 mlx-audio {old['mlx_audio']} → {cand['mlx_audio']}")
        if cand["revision"] != old["model_revision"]:
            what.append("声音模型换了新版")
        self.note("语音引擎升级好了", f"{';'.join(what)}。试念、核字、内存都过了,旧版还留着;播报听着不对跟我说,换回去。",
                  f"voice-upgrade-ok-{cand['tag']}")
        return {"why": "", "result": "switched"}

    def fail(self, state: State) -> dict:
        cand, old, why = state["candidate"], state["current"], state["why"]
        tag = cand["tag"]
        try:
            install.discard(self.cfg, tag)
        except (VoiceFail, OSError) as e:
            print(f"voice-upgrade: the failed set was not deleted {type(e).__name__}", file=sys.stderr)
        self.data["tries"][tag] = n = self.data["tries"].get(tag, 0) + 1
        if not state.get("hard") and n < self.cfg["upgrade"]["max_attempts"]:
            return {"result": "retry"}
        self.data["rejected"][tag] = why
        self.data["tries"].pop(tag)
        self.note("语音引擎升级没成,还用旧版",
                  f"想换到 mlx-audio {cand['mlx_audio']},卡在:{why[:300]}。现在照旧用 {old['mlx_audio']},播报不受影响;"
                  "这一版不会再自动试。", f"voice-upgrade-fail-{tag}")
        return {"result": "rejected"}

    # ---------- notifications ----------

    def note(self, title: str, body: str, rid: str) -> None:
        self.data["notices"].append({"title": title, "body": body, "rid": rid, "n": 0})

    def flush(self) -> None:
        """Send pending notices; unsent ones wait for the next tick (new request id: the executor only replays the failure for the same one)."""
        left = []
        for x in self.data["notices"]:
            try:
                status = self.send(x["title"], x["body"], x["rid"] if not x["n"] else f"{x['rid']}-r{x['n']}")
            except Exception as e:
                print(f"voice-upgrade: notice not sent {type(e).__name__}", file=sys.stderr)
                status = "failed"
            if status not in ("succeeded", "unknown"):
                left.append({**x, "n": x["n"] + 1})
        self.data["notices"] = left[-20:]

    def finish(self, state: State) -> dict:
        self.flush()
        return {}

    def after_step(self, state: State) -> str:
        return "fail" if state.get("why") else "ok"

    def build_graph(self):
        return FG.build(
            State,
            {"check": self.check, "ask": self.ask, "build": self.build, "smoke": self.test, "switch": self.swap,
             "fail": self.fail, "finish": self.finish},
            entry="check",
            edges=[("fail", "finish"), ("finish", FG.END)],
            branches={"check": (self.after_check, {"ask": "ask", "build": "build", "done": "finish"}),
                      "ask": (self.after_ask, {"build": "build", "done": "finish"}),
                      "build": (self.after_step, {"ok": "smoke", "fail": "fail"}),
                      "smoke": (self.after_step, {"ok": "switch", "fail": "fail"}),
                      "switch": (self.after_step, {"ok": "finish", "fail": "fail"})},
            name="voice-upgrade")


def run(cfg: dict, *, scheduled: bool = False, check_only: bool = False, allow: str = "", retry: bool = False,
        **deps) -> dict:
    """One upgrade check. scheduled = the timer tick (before it is due, only resend notices); check_only = look only; allow = an approved major version."""
    home = engine.home_of(cfg)
    engine.engine_dir(cfg)                      # no engine installed: nothing to upgrade
    with engine.lock(home, 1, name=".upgrade.lock", busy="another upgrade check is still running"):
        data = load_state(home)
        flow = Upgrade(cfg, data, **deps)
        if allow:
            data["allowed"] = sorted({*data["allowed"], allow})
        if allow or retry:                      # explicitly requested: retry what was given up before
            data["rejected"] = {} if retry else {t: w for t, w in data["rejected"].items() if w == ROLLED_BACK}
            data["tries"] = {}
        if check_only:
            return {"ok": True, **flow.plan(), "rejected": data["rejected"], "asked": data["asked"]}
        if (home / engine.OFF).exists():
            return {"ok": True, "result": "disabled"}
        if scheduled and not due(data, cfg, flow.now):
            heal_mark(cfg, engine.engine_info(cfg)["tag"], flow.run_cmd)
            flow.flush()
            save_state(home, data)
            return {"ok": True, "result": "not_due"}
        try:
            out = FG.invoke_detached(flow.build_graph(), {"why": ""})      # the graph won't start on empty input
        finally:
            data["last_day"] = flow.now.date().isoformat()
            save_state(home, data)              # even on a midway error, record what was already asked / rejected
    return {"ok": out.get("result") != "check_failed", "result": out.get("result"), "why": out.get("why", ""),
            "current": out.get("current"), "candidate": (out.get("candidate") or {}).get("tag"),
            "smoke": out.get("seen"), "majors": [m["key"] for m in out.get("majors", [])]}


def rollback(cfg: dict, *, run=subprocess.run) -> dict:
    """Switch back to the previous set and remember the version just dropped (the scheduled check must not reinstall it)."""
    home = engine.home_of(cfg)
    engine.engine_dir(cfg)
    with engine.lock(home, 1, name=".upgrade.lock", busy="upgrade check still running"):
        data = load_state(home)
        prev, cur = data.get("previous"), engine.engine_info(cfg)["tag"]
        if not prev or prev == cur:
            raise VoiceFail("not_installed", "no previous set recorded to roll back to", "upgrade")
        bad = engine.engine_info(cfg)
        info = install.switch(cfg, prev, run=run)
        data["rejected"][cur] = ROLLED_BACK
        for m in (bad["mlx_audio"], info["mlx_audio"]):      # both upgraded together: don't auto-install the half-and-half combinations either
            for r in (bad["model_revision"], info["model_revision"]):
                if (m, r) != (info["mlx_audio"], info["model_revision"]):
                    data["rejected"][f"omni-{m}-{r[:8]}"] = ROLLED_BACK
        data["previous"] = ""
        save_state(home, data)
    return {"ok": True, "engine": info, "was": cur}
