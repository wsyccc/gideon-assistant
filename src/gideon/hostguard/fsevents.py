# -*- coding: utf-8 -*-
"""Parts of the fseventsd watch (bl-eb9f348c): config, reading processes, the local state ledger, sudoers grant check, plain-language copy.

The flow is in `fsevents_flow.py` (graph); this file is all small functions with no outside connections (command execution / clock / push are injected by the caller).
⛔ There is no "restart with arguments": the only command to execute is `SUDO_ARGV`, and sudoers allows only that (see docs/design/fsevents-guard.md).
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import timeutil

REPO_ROOT = Path(__file__).resolve().parents[3]
CONF_PATH = REPO_ROOT / "config" / "fsevents_guard.toml"
STATE_DIR = Path("~/services/fseventsd-guard").expanduser()      # like netsec / check-in: the service's own run directory

PROC_NAME = "fseventsd"
PS_ARGV = ("/bin/ps", "-axo", "user=,pid=,rss=,pcpu=,etime=,comm=")
#: The only root action. ⛔ Do not turn it into a function argument / config item: sudoers allows exactly this one, verbatim.
KILL_ARGV = ("/usr/bin/killall", PROC_NAME)
SUDO_ARGV = ("sudo", "-n", *KILL_ARGV)
GRANT_LINE = "(root) NOPASSWD: /usr/bin/killall fseventsd"
SUDOERS_FILE = "/etc/sudoers.d/gideon-fsevents"
SUDOERS_TEXT = ("# Gideon fseventsd guard (bl-eb9f348c): passwordless ONLY for this exact command; "
                "any extra argument makes sudo ask for a password; any change needs Alex's approval\n"
                "alex ALL=(root) NOPASSWD: /usr/bin/killall fseventsd\n")
SUDO_LIST_ARGV = ("sudo", "-n", "-l")
#: Validate + install (the owner runs it once on friday after reading it; the manual has a verbatim copy, reconciled by a test) / read back / uninstall
INSTALL_CMDS = ('T=$(mktemp) && cat > "$T" <<\'EOF\'\n' + SUDOERS_TEXT + "EOF\n"
                'sudo visudo -cf "$T" && sudo install -m 0440 -o root -g wheel "$T" ' + SUDOERS_FILE
                + '; rc=$?; rm -f "$T"; test $rc -eq 0')
VERIFY_CMD = "sudo -n -l | grep -F '" + GRANT_LINE + "'"
UNINSTALL_CMD = "sudo rm " + SUDOERS_FILE

CATEGORY_ALERT = "hosts.fsevents"                 # DM Alex (system category)
CATEGORY_DIGEST = "hosts.fsevents.digest"         # daily report in the ops topic

Run = Callable[..., tuple[int, str, str]]         # run(argv, timeout=…) -> (rc, stdout, stderr)


class GuardError(RuntimeError):
    """Cannot read the process table / non-conforming config."""


# ------------------------------------------------------------------ config

@dataclass(frozen=True)
class Conf:
    armed: bool = True
    threshold_mb: int = 1024
    rounds: int = 3
    healthy_mb: int = 64
    max_restarts_per_day: int = 3
    cooldown_min: int = 30
    wait_s: int = 30
    poll_s: int = 2
    digest_hour: int = 8


def check_conf(c: Conf, *, drill: bool = False) -> None:
    """Config self-check (a drill only relaxes the threshold and round count, everything else unchanged)."""
    bad = []
    if c.healthy_mb < 8:
        bad.append("healthy_mb below 8")
    if not drill and c.threshold_mb < 4 * c.healthy_mb:
        bad.append(f"threshold.rss_mb({c.threshold_mb}) must be ≥ 4 × healthy_mb({c.healthy_mb}): too low a threshold would restart every day")
    if drill and c.threshold_mb < 1:
        bad.append("drill threshold at least 1MB")
    if not drill and not 2 <= c.rounds <= 10:
        bad.append("threshold.rounds must be 2–10 (1 round is too easily fooled by a spike)")
    if not 1 <= c.max_restarts_per_day <= 10:
        bad.append("limits.max_restarts_per_day must be 1–10")
    if c.cooldown_min < 5:
        bad.append("limits.cooldown_min at least 5")
    if not 0 <= c.wait_s <= 300 or not 1 <= c.poll_s <= 30:
        bad.append("readback.wait_s 0–300、poll_s 1–30")
    if not 0 <= c.digest_hour <= 23:
        bad.append("digest.hour 0–23")
    if bad:
        raise GuardError("fsevents_guard.toml does not conform: " + "; ".join(bad))


def load_conf(path: Path | None = None, *, threshold_mb: int | None = None, rounds: int | None = None) -> Conf:
    """Read config/fsevents_guard.toml; `threshold_mb` / `rounds` are overrides for drills only (the rest still passes the self-check)."""
    try:
        d = tomllib.loads((path or CONF_PATH).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise GuardError(f"cannot read config {path or CONF_PATH}: {e}") from e
    t, lim, rb, dg = d.get("threshold", {}), d.get("limits", {}), d.get("readback", {}), d.get("digest", {})
    if not isinstance(d.get("armed", True), bool):
        raise GuardError("fsevents_guard.toml: armed must be true / false (not a quoted string)")
    c = Conf(armed=d.get("armed", True), threshold_mb=int(t.get("rss_mb", 1024)), rounds=int(t.get("rounds", 3)),
             healthy_mb=int(t.get("healthy_mb", 64)), max_restarts_per_day=int(lim.get("max_restarts_per_day", 3)),
             cooldown_min=int(lim.get("cooldown_min", 30)), wait_s=int(rb.get("wait_s", 30)),
             poll_s=int(rb.get("poll_s", 2)), digest_hour=int(dg.get("hour", 8)))
    drill = threshold_mb is not None
    if drill:
        c = Conf(**{**c.__dict__, "threshold_mb": int(threshold_mb), "rounds": int(rounds or 1)})
    check_conf(c, drill=drill)
    return c


# ------------------------------------------------------------------ reading processes

@dataclass(frozen=True)
class Proc:
    pid: int
    rss_mb: float
    cpu: float
    etime_s: int | None = None

    def as_dict(self) -> dict:
        return {"pid": self.pid, "mb": self.rss_mb, "cpu": self.cpu, "etime_s": self.etime_s}      # mb not rounded: thresholds compare the raw value


_ETIME_RE = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$")


def etime_s(s: str) -> int | None:
    m = _ETIME_RE.match((s or "").strip())
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def parse_ps(text: str) -> Proc | None:
    """`ps -axo user=,pid=,rss=,pcpu=,etime=,comm=` → root's process named exactly fseventsd (largest if several); none → None.
    ⛔ root only: a normal user starting a same-named process must not make the watch restart the system one. Unparseable lines are skipped."""
    best = None
    for ln in (text or "").splitlines():
        p = ln.strip().split(None, 5)
        if len(p) < 6 or p[0] != "root" or not (p[1].isdigit() and p[2].isdigit()):
            continue
        if p[5].rsplit("/", 1)[-1] != PROC_NAME:
            continue
        try:
            cpu = float(p[3])
        except ValueError:
            continue
        cand = Proc(int(p[1]), int(p[2]) / 1024.0, cpu, etime_s(p[4]))
        if best is None or cand.rss_mb > best.rss_mb:
            best = cand
    return best


def read_proc(run: Run) -> Proc | None:
    """Read the process table once. ps itself failing → GuardError (⛔ not treated as "process absent"); no fseventsd → None."""
    rc, out, err = run(PS_ARGV, timeout=15)
    if rc != 0:
        raise GuardError(f"cannot read ps (rc={rc}): {(err or out or '').strip()[:120]}")
    return parse_ps(out)


# ------------------------------------------------------------------ time

def day_of(ts: float) -> str:
    """Local calendar day (the "max per day" limit counts by it)."""
    return datetime.fromtimestamp(ts, timeutil.home_tz()).strftime("%Y-%m-%d")


def hour_of(ts: float) -> int:
    return datetime.fromtimestamp(ts, timeutil.home_tz()).hour


def clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, timeutil.home_tz()).strftime("%m-%d %H:%M")


def fmt_mb(mb: float) -> str:
    return f"{mb / 1024:.1f}GB" if mb >= 1024 else f"{mb:.0f}MB"


# ------------------------------------------------------------------ local state ledger

class Store:
    """`state.json` (small, rewritten atomically as a whole) + `history.jsonl` (append only, logship ships it to the NAS); one flock stops two rounds running at once."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else STATE_DIR
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.history_path = self.root / "history.jsonl"
        self.lock_path = self.root / "guard.lock"

    @contextmanager
    def lock(self) -> Iterator[bool]:
        """Lock not obtained (another round is running, e.g. a drill colliding with the schedule) → yield False and the caller exits this round."""
        with open(self.lock_path, "a+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def load(self) -> dict:
        """File missing = empty ledger (first run); unreadable / broken → GuardError (⛔ not treated as empty: it would erase unsettled restarts and today's count, bypassing the limit / cooldown)."""
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as e:
            raise GuardError(f"cannot read state file {self.state_path}: {e}") from e
        try:
            d = json.loads(raw)
        except ValueError as e:
            raise GuardError(f"state file is broken {self.state_path}: {e} (look at it by hand, then delete it and rerun; deleting loses today's restart count)") from e
        if not isinstance(d, dict):
            raise GuardError(f"state file is not an object {self.state_path}")
        return d

    def save(self, st: dict) -> None:
        """Atomic full rewrite with fsync of file and directory: the claim / count recorded before a restart must not roll back after power loss (or an executed restart vanishes from the day's quota)."""
        tmp = self.state_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(st, ensure_ascii=False, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def append(self, event: dict) -> None:
        with open(self.history_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")

    def events(self, since_ts: float = 0) -> list[dict]:
        out = []
        try:
            lines = self.history_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if isinstance(e, dict) and float(e.get("ts") or 0) > since_ts:
                out.append(e)
        return out


# ------------------------------------------------------------------ sudoers grant check

_ENTRY_RE = re.compile(r"^\s*\(([^)]*)\)\s*(.*)$")
_TAG_RE = re.compile(r"^((?:[A-Z_]+:\s*)*)(.*)$")


def _may_hit_killall(cmd: str) -> bool:
    """Could this command entry allow killall: ALL, killall itself (with any args / wildcard), a directory / wildcard. Errs toward counting."""
    c = cmd.strip().lstrip("!").strip()                    # `!command` is a negation: placed later it overrides the allow, still counts as "may match"
    head = c.split(" ", 1)[0]
    if c == "ALL" or c.startswith("^"):                    # regex: printed verbatim, cannot read it reliably, err toward counting
        return True
    if any(ch in head for ch in "*?["):                    # wildcard in the path: use fnmatch to see whether it can match killall's path
        return fnmatch.fnmatchcase(KILL_ARGV[0], head)
    return head in (KILL_ARGV[0], "/usr/bin/")             # killall itself (any args, incl. wildcard args) or the whole directory


def grant_problem(listing: str) -> str:
    """Output of `sudo -n -l` → "" = the grant is exactly the agreed one and in effect; otherwise a plain-language reason (Chinese by design: it goes into the push text).

    Later sudoers entries override earlier ones: the **last** listed entry that may allow killall must be exactly `(root) NOPASSWD: /usr/bin/killall fseventsd`;
    also, any other NOPASSWD entry that may allow killall (wildcard / ALL) counts as "grant wider than agreed".
    ⛔ Do not judge with `sudo -l <command>`: the user has `(ALL) ALL`, so every command prints with rc 0 (measured, host-upgrade-apt.md)."""
    entries: list[tuple[str, str, str]] = []              # (runas, tags, command)
    for ln in (listing or "").splitlines():
        m = _ENTRY_RE.match(ln)
        if not m:
            continue
        tm = _TAG_RE.match(m.group(2))
        tags, rest = tm.group(1).strip(), tm.group(2)
        if "\\" in rest and "killall" in rest:
            return f"sudo 列表里有看不懂的 killall 条目:{ln.strip()[:100]}"
        for cmd in rest.split(", "):
            entries.append((m.group(1).strip(), tags, cmd.strip()))
    hits = [e for e in entries if _may_hit_killall(e[2])]
    want = ("root", "NOPASSWD:", KILL_ARGV[0] + " " + KILL_ARGV[1])
    if not any(e == want for e in entries):
        return f"sudo 列表里没有 `{GRANT_LINE}`(授权没装,或被改过)"
    if hits[-1] != want:
        return f"后面还有一条可能盖过它的条目:({hits[-1][0]}) {hits[-1][1]} {hits[-1][2]}".replace("  ", " ")
    wide = [e for e in hits if e != want and "NOPASSWD" in e[1]]
    if wide:
        return f"授权面比约定宽:({wide[0][0]}) {wide[0][1]} {wide[0][2]}"
    return ""


# ------------------------------------------------------------------ plain-language copy (Chinese by design: push texts to the owner)

def alert_text(reason: str, *, proc: dict | None, conf: Conf, detail: str = "", today_n: int = 0) -> tuple[str, str]:
    """(title, body). Each: symptom / what I did / what Alex needs to do."""
    now = ""
    if proc:
        now = f"fseventsd 现在占 {fmt_mb(proc['mb'])} 内存、CPU {proc['cpu']:.0f}%"
        now += f"(门槛 {fmt_mb(conf.threshold_mb)},已连续 {conf.rounds} 次检查都超)。"
    manual = "你在 friday 的终端跑 `sudo killall fseventsd` 就能当场回落,系统会立刻拉起新的。"
    if reason == "restart_failed":
        return ("friday 的 fseventsd 自动重启没成功",
                f"{now}我自动重启了一次,但读回确认没成功:{detail}。\n"
                f"我已停手,冷却 {conf.cooldown_min} 分钟后如果还超会再试(今天最多 {conf.max_restarts_per_day} 次)。\n"
                f"要你做的:看一眼 friday;着急的话{manual}")
    if reason == "capped":
        return ("friday 的 fseventsd 今天反复涨,自动重启已到上限",
                f"{now}今天已自动重启 {today_n} 次(上限 {conf.max_restarts_per_day}),它又涨上来了,我不再自动重启。\n"
                f"反复涨说明根因没解决(之前查到的是测试大量写文件)。\n要你做的:查今天谁在大量写文件;着急的话{manual}")
    if reason == "noauth":
        return ("friday 的 fseventsd 涨了,但重启授权没生效,只能提醒",
                f"{now}要自动重启得有 sudo 授权,现在核对没通过:{detail}。\n"
                f"要你做的:在 friday 照 docs/design/fsevents-guard.md 的「校验 + 安装」跑一遍授权命令;着急的话{manual}")
    if reason == "disarmed":
        return ("friday 的 fseventsd 涨了(自动重启已关闭,只提醒)",
                f"{now}配置里 armed = false,所以只提醒不重启。\n要你做的:想让它自动处理就把 config/fsevents_guard.toml 的 armed 改回 true;着急的话{manual}")
    if reason == "read_failed":
        return ("读不到 friday 的进程表,fseventsd 看护暂时是瞎的",
                f"连续多次读 friday 的进程表失败:{detail}。这期间 fseventsd 涨了我也看不见。\n要你做的:看一眼 friday 是否还活着、`ps` 是否正常。")
    raise GuardError(f"未知提醒类型 {reason}")


def digest_text(events: list[dict]) -> tuple[str, str]:
    lines = []
    for e in events:
        old, new = e.get("old") or {}, e.get("new") or {}
        lines.append(f"{clock(float(e['ts']))} 自动重启:旧进程 {fmt_mb(float(old.get('mb') or 0))}(CPU {float(old.get('cpu') or 0):.0f}%)"
                     f" → 新进程 {fmt_mb(float(new.get('mb') or 0))},读回确认已回落。")
    return (f"friday 的 fseventsd 自动重启 {len(events)} 次(日报)", "\n".join(lines))
