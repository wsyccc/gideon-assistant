# -*- coding: utf-8 -*-
"""Rules and texts of friday / rusty GUI session self-heal (pure, touches no remote). Graph in `guisession_flow.py`,
target-machine script `node/gui_session.py`, doc `docs/design/gui-session.md`.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import config as C

PRESENT, LOST, UNKNOWN = "present", "lost", "unknown"
#: Floors: config may not go below these however small (the root entry requires 300 s halted; the takeover window at least three ticks).
FLOORS = {"lost_min_s": 300, "in_use_idle_s": 300, "busy_wait_max_s": 0, "boot_wait_s": 600, "no_reboot_s": 300,
          "takeover_after_s": 900, "transient_alert_after": 3}
LOST_GAP_S = 900                      # two "lost" sightings this far apart = not continuous, the wait window restarts
BURNED = ("cooldown", "cap")          # root refused (anti-storm): no more requests in this episode
ALERTING = ("disabled", "no-autologin", "no-entry", "cannot-judge")     # these blockers are told to Alex; in use / dev-harness handling are not


@dataclass(frozen=True)
class Machine:
    id: str
    ssh: str
    dev_harness_state: str = ""
    browser_port: int = 0
    browser_label: str = ""


@dataclass(frozen=True)
class Conf:
    controller: str
    armed: bool
    lost_min_s: int
    in_use_idle_s: int
    busy_wait_max_s: int
    boot_wait_s: int
    no_reboot_s: int
    takeover_after_s: int
    transient_alert_after: int
    machines: tuple[Machine, ...]

    def machine(self, mid: str) -> Machine:
        m = next((m for m in self.machines if m.id == mid), None)
        if m is None:
            raise ValueError(f"gui_session.toml has no machine {mid}")
        return m


def load_conf(root: Path | None = None, registry: Any = None) -> Conf:
    root = root or C.REPO_ROOT
    d = tomllib.loads((root / "config" / "gui_session.toml").read_text(encoding="utf-8"))
    reg = registry or C.load(root / "config", check_handlers=False)
    for k, low in FLOORS.items():
        if not isinstance(d.get(k), int) or isinstance(d.get(k), bool) or d[k] < low:
            raise ValueError(f"gui_session.toml: {k} must be an integer ≥{low}: {d.get(k)!r}")
    machines = []
    for row in d.get("machine") or []:
        m = reg.machine(row["id"])
        if m is None or not m.ssh:
            raise ValueError(f"gui_session.toml: machine {row.get('id')} must be in machines.toml and have ssh")
        port, label = int(row.get("browser_port", 0)), str(row.get("browser_label", ""))
        if bool(port) != bool(label):
            raise ValueError(f"gui_session.toml: machine {m.id}: browser_port and browser_label must be set together")
        machines.append(Machine(m.id, m.ssh, str(row.get("dev_harness_state", "")), port, label))
    controller = str(d.get("controller", ""))
    if not machines or len({m.id for m in machines}) != len(machines):
        raise ValueError("gui_session.toml needs machines, without duplicates")
    if reg.machine(controller) is None or controller in {m.id for m in machines}:
        raise ValueError("gui_session.toml: controller must be in machines.toml and not among the watched machines")
    if not isinstance(d.get("armed"), bool):
        raise ValueError("gui_session.toml: armed must be true / false")
    return Conf(controller, d["armed"], machines=tuple(machines), **{k: d[k] for k in FLOORS})


def payload(conf: Conf, m: Machine, op: str, **extra: Any) -> dict:
    out: dict = {"op": op, "dev_harness_state": m.dev_harness_state, "in_use_idle_s": conf.in_use_idle_s,
                 "browser": {"port": m.browser_port, "label": m.browser_label} if m.browser_port else None}
    out.update(extra)
    return out


# ---------------------------------------------------------------- may we act

def dev_harness_active(obs: dict, conf: Conf) -> bool:
    """The dev-harness copy still runs on this machine (rewrites its state file every tick) → here only watch (⛔ no two actors at once).
    Trust only this on-site fact, ⛔ not the "pretend dev-harness is gone" drill switch: the actions here are real."""
    age = obs.get("dev_harness_age_s")
    return age is not None and age < conf.takeover_after_s


def blocker(obs: dict, conf: Conf) -> tuple[str, str] | None:
    """Why a reboot is not allowed right now with the session lost; None = allowed."""
    age = obs.get("dev_harness_age_s")
    if age is not None and age < 0:
        return "cannot-judge", "读不出 dev-harness 那份自愈在不在跑(状态文件没权限之类),不敢重启"
    if dev_harness_active(obs, conf):
        return "observe", "dev-harness 那份自愈还在跑,归它处理"
    if not conf.armed:
        return "disabled", "自动重启关着(config/gui_session.toml 的 armed = false)"
    if obs.get("off_file"):
        return "disabled", "关闭开关文件在(~/.config/devharness/gui-selfheal.off),root 入口也会拒"
    hid, share, tty = obs.get("hid_idle_s"), obs.get("screen_share"), obs.get("tty_idle_s")
    if obs.get("boot_time") is None:
        return "cannot-judge", "读不出开机时刻,重启了也核验不了,不敢重启"
    if share is True:
        return "screen-share", "有人正连着屏幕共享"
    if hid is None or share is None or tty is None:
        return "cannot-judge", "读不出有没有人在用(键鼠 / 屏幕共享 / 终端),不敢重启"
    if hid < conf.in_use_idle_s or 0 <= tty < conf.in_use_idle_s:
        return "in-use", "刚有人在用(键鼠或终端)"
    if "busy" in obs and obs["busy"] is None:
        return "cannot-judge", "读不出有没有推送 / 测试 / 升级在跑,不敢重启"
    if obs.get("autologin_ok") is not True:
        return "no-autologin", "没开自动登录(或 FileVault 开着),重启也回不到图形会话"
    if obs.get("entry") != "ok":
        return "no-entry", f"root 入口用不了:{obs.get('entry')}"
    return None


def classify_reboot(res: dict) -> str:
    """Target's reply to the reboot op → requested / burned / disabled / no-autologin / transient / entry.
    rc: 0 = rebooting (None / signal = unknown, treat as requested, read back by boot time only); 3 conditions not met, 4 anti-storm, 5 switched off."""
    if not res.get("called"):
        return "transient"                               # the target's on-site check failed: re-judge next tick
    rc, out = res.get("rc"), str(res.get("out") or "")
    if rc is None or rc == 0 or rc < 0 or rc > 128 or "REBOOTING ok" in out:
        return "requested"
    m = re.search(r"\bREFUSE (\S+)", out)
    word = m.group(1) if m else ""
    if rc == 4 and word in BURNED:
        return "burned"
    if rc == 5:
        return "disabled"
    if rc == 3 and word in ("no-autologin", "filevault"):
        return "no-autologin"
    return "transient" if rc in (3, 4) else "entry"


def missing(obs: dict, m: Machine, snapshot: list) -> list[str]:
    """What has not come back after the reboot: dedicated browser (checked only if configured), pm2 processes online before. Unreadable = not back."""
    out = []
    if m.browser_port and obs.get("browser") is not True:
        out.append("browser")
    live = obs.get("pm2")
    out += [f"pm2:{n}" for n in snapshot or [] if live is None or n not in live]
    return out


# ---------------------------------------------------------------- texts (Chinese by design: blocker reasons above and alerts below are read by Alex)

def alert_text(mid: str, code: str, why: str) -> tuple[str, str]:
    todo = {
        "disabled": "要恢复就屏幕共享登录一次;要让它以后自己修,把开关打开。",
        "no-autologin": "屏幕共享登录一次;以后要能自己修:系统设置里开自动登录(FileVault 必须关)。",
        "no-entry": "屏幕共享登录一次;root 入口的情况见 docs/design/gui-session-root.md。",
        "cannot-judge": "屏幕共享登录一次,之后让 Gideon 查为什么读不出。",
        "burned": "防重启风暴的冷却 / 次数上限到了,这一段不再重启:屏幕共享登录一次。",
        "entry": "root 入口没跑通,屏幕共享登录一次。",
        "stuck": "还在重试,但半小时没过去,多半过不去了:屏幕共享登录一次。",
        "no-reboot": "请求过重启但机器没有重启,不会再试:屏幕共享登录一次。",
        "unreachable": "重启后连不上这台机器,去看一眼它开机没有。",
        "boot-no-gui": "重启了还是停在登录界面,不会再试:屏幕共享登录一次。",
        "missing": "图形会话回来了,但上面这几样没回来,让 Gideon 查一下。",
        "spotlight": "Spotlight 没关掉,让 Gideon 查一下。",
        "blind": "去看一眼它开没开机、网络通不通;通了会自己接着看护。",
        "spotlight-other": "这个卷不在能自动关的三个系统卷里:要关就在那台机上 sudo mdutil -i off <卷>。",
    }.get(code, "让 Gideon 查一下。")
    head = {"spotlight": "Spotlight 索引又开着", "spotlight-other": "别的卷开着 Spotlight 索引",
            "no-entry-idle": "图形会话自愈的 root 入口用不了",
            "blind": "连不上,看护中断"}.get(code, "图形会话没恢复")
    return f"{mid}:{head}", f"{why}\n{todo}"


def report_text(mid: str, lost_min: int, heals: list, pm2_unknown: bool = False) -> tuple[str, str]:
    body = f"停在登录界面约 {lost_min} 分钟,已自动重启,图形会话回来了,"
    body += "掉线前的 pm2 名单没读到,pm2 没核。" if pm2_unknown else "该在的都在。"
    if heals:
        body += f"\n重启后补拉过:{'、'.join(heals)}。"
    return f"{mid}:图形会话已自动恢复", body
