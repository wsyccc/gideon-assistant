#!/usr/bin/env python3
"""Isolated evidence directory for alert triage: on an alert the agent reads the full relevant logs and decides for
itself whether it is a security problem.

For each alert batch, triage.py first has the **program** (not the agent) copy the relevant logs, chosen by alert
kind and time window, into `state/triage-evidence/<batch>/` (0700, files 0600); the agent then investigates with
`tools="read"`, `cwd=<that dir>` using Grep / Read.

Security boundaries (must not be relaxed):
- **Allowlist collection**: only what COLLECTORS lists is generated / copied; the runtime dir is never globbed. It
  holds the router read-only private key `router-conntrack-key`, the Bark env file, etc., which are never touched.
- **Final sweep**: every written file is scanned: a `PRIVATE KEY` block -> whole file deleted; secret-looking lines
  (BARK_*, token=, Bearer, api_key, sk-...) -> replaced with a placeholder; key / env-like file names -> deleted.
  Every redaction is recorded in the manifest (without the content).
- Per-file and total size caps (logs keep the newest part); truncation is noted in the manifest.
- A failed / permission-denied command is recorded truthfully in the manifest; never sudo, never fail the batch.
- Only the latest KEEP_DIRS batches are kept for post-mortems.

Manifest statuses / descriptions, placeholders and file annotations are Chinese by design: they are read by the
triage model through the (Chinese) prompt, and triage.py / tests match some of them (e.g. "失败", "已剔除").
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

#: Per-file / total caps (bytes). Oversized logs keep the newest part.
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 6 * 1024 * 1024
#: Time window: WINDOW_BEFORE_SEC before the earliest queued alert -> now; at most MAX_WINDOW_SEC
WINDOW_BEFORE_SEC = 3600
MAX_WINDOW_SEC = 6 * 3600
#: Keep only the latest few evidence dirs (for post-mortems); older ones are deleted
KEEP_DIRS = 5
#: Most recent monitor runs (last lines of the reports/ daily files)
RECENT_REPORT_LINES = 24
CRON_LOG_LINES = 400
PM2_LOG_LINES = 300
TRIAGE_HISTORY_LINES = 20

# ---------------------------------------------------------------- secret safety net

#: Key / env-like file names are excluded regardless of content (authorized_keys holds only public keys, so it is exempt).
#: `[_-]key$` also covers host private keys like /etc/ssh/ssh_host_*_key.
SECRET_NAME_RE = re.compile(r"(^|[/_.-])(id_(rsa|dsa|ecdsa|ed25519)(\.pub)?$|[^/]*[_-]key$|[^/]*\.key$|[^/]*\.pem$"
                            r"|\.env|[^/]*env$|[^/]*env\.sh$|secret|token|credential|password|lock_pin)", re.I)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|PRIVATE KEY-----|PuTTY-User-Key-File")
#: No boundary before the keyword: with \b, `HA_TOKEN=`, `OPENAI_API_KEY=`, `"access_token":`, `PGPASSWORD=` (keyword
#: preceded by `_` / a letter) slipped through. Suffixes after the keyword are allowed (`TOKEN_V2=`). Better to
#: redact one log line too many.
SECRET_LINE_RE = re.compile(
    r"BARK_[A-Z_]*\s*=|api\.day\.app/[A-Za-z0-9]{8,}"
    r"|(api[_-]?key|secret|token|passw(or)?d|device[_-]?key|auth[_-]?key|access[_-]?key)"
    r"[A-Za-z0-9_-]*[\"']?\s*[=:]\s*\S+"
    r"|\bbearer\s+[A-Za-z0-9._~+/-]{12,}|\bsk-[A-Za-z0-9_-]{16,}|\bsk-ant-[A-Za-z0-9_-]+|\bghp_[A-Za-z0-9]{20,}",
    re.I)
REDACTED = "[已剔除:疑似含密钥的行]"
#: Long base64 runs in agent output (e.g. key fragments); SHA256: fingerprints are kept
LONG_BLOB_RE = re.compile(r"(?<!SHA256:)(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{40,}={0,2}")


def is_secret_name(name: str) -> bool:
    if Path(name).name == "authorized_keys":
        return False
    return bool(SECRET_NAME_RE.search(name))


def scrub_text(text: str) -> tuple[str, int]:
    """Redact secret-looking lines -> (new text, number of redacted lines)."""
    out, n = [], 0
    for line in text.splitlines(keepends=True):
        if SECRET_LINE_RE.search(line):
            out.append(REDACTED + ("\n" if line.endswith("\n") else ""))
            n += 1
        else:
            out.append(line)
    return "".join(out), n


def scrub_output(text: str) -> str:
    """Scrub the agent's conclusion / advice again before push / logging (guards against injection that lures it into
    quoting a secret it read). Replacement markers are Chinese because they may reach the owner's push."""
    if PRIVATE_KEY_RE.search(text):
        return "[结论里出现疑似私钥内容,已整体剔除]"
    text = "\n".join(REDACTED if SECRET_LINE_RE.search(ln) else ln for ln in text.split("\n"))
    return LONG_BLOB_RE.sub("[已剔除长串]", text)


def sweep(ev_dir: Path) -> list[dict]:
    """Final sweep of the evidence dir: private key block -> delete file; secret-looking line -> replace; key-like name -> delete."""
    removed = []
    for p in sorted(ev_dir.rglob("*")):
        if p.is_symlink():
            p.unlink()
            removed.append({"file": p.name, "action": "删除", "reason": "符号链接"})
            continue
        if not p.is_file():
            continue
        if is_secret_name(p.name):
            p.unlink()
            removed.append({"file": p.name, "action": "删除", "reason": "文件名像密钥 / env"})
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if PRIVATE_KEY_RE.search(text):
            p.unlink()
            removed.append({"file": p.name, "action": "删除", "reason": "内容含私钥块"})
            continue
        new, n = scrub_text(text)
        if n:
            p.write_text(new, encoding="utf-8")
            removed.append({"file": p.name, "action": f"剔除 {n} 行", "reason": "疑似含密钥"})
    return removed


# ---------------------------------------------------------------- collection

def _tail_bytes(text: str, cap: int) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= cap:
        return text, False
    cut = raw[-cap:].decode("utf-8", errors="replace")
    return "[…前面已截断,只保留最新部分…]\n" + cut.split("\n", 1)[-1], True


def _tail_lines(path: Path, n: int) -> str:
    return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]) + "\n"


def _journal(args: list[str], begin: float, end: float) -> list[str]:
    return ["journalctl", *args, "--since", "@%d" % int(begin), "--until", "@%d" % int(end),
            "--no-pager", "-o", "short-iso"]   # never add -q: it swallows the permission-denied hint


NO_PERMISSION_RE = re.compile(r"insufficient permissions|not seeing messages from other users|permission denied", re.I)


class Ctx:
    def __init__(self, home: Path, batch: dict, cfg: dict, run, now: float):
        self.home, self.batch, self.cfg, self.run, self.now = home, batch, cfg, run, now
        created = min((batch.get("created_epoch") or now), now)
        self.begin = max(created - WINDOW_BEFORE_SEC, now - MAX_WINDOW_SEC)
        self.end = now

    def command(self, args, timeout=15) -> tuple[str, str]:
        """-> (content, status). Status: ok / 失败(...) (failed) / 无权限读取 (permission denied)."""
        rc, out, err = self.run(args, timeout=timeout)
        if NO_PERMISSION_RE.search(err or ""):
            return out, "无权限读取(只拿到部分或没有)"
        if rc:
            return out, f"失败(rc={rc}{':' + err.strip()[:120] if err else ''})"
        return out, "ok"

    def copy(self, rel: str, tail_lines: int | None = None) -> tuple[str, str]:
        p = self.home / rel
        if is_secret_name(rel):
            return "", "拒绝(文件名像密钥)"
        try:
            text = _tail_lines(p, tail_lines) if tail_lines else p.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return "", "不存在"
        except PermissionError:
            return "", "无权限读取"
        except OSError as e:
            return "", f"失败({type(e).__name__})"
        return text, "ok"


def c_alerts(c: Ctx):
    return json.dumps(c.batch.get("incidents") or [], ensure_ascii=False, indent=1, default=str), "ok"


def c_latest(c: Ctx):
    return c.copy("latest.json")


def c_reports(c: Ctx):
    rdir = c.home / "reports"
    files = sorted(rdir.glob("????-??-??.jsonl"))[-2:] if rdir.is_dir() else []
    lines: list[str] = []
    for f in files:
        try:
            lines += f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
    if not files:
        return "", "不存在"
    return "\n".join(lines[-RECENT_REPORT_LINES:]) + "\n", "ok"


def c_baseline(c: Ctx):
    return c.copy("baseline.json")


def c_cron(c: Ctx):
    return c.copy("cron.log", tail_lines=CRON_LOG_LINES)


def c_history(c: Ctx):
    return c.copy("state/triage-log.jsonl", tail_lines=TRIAGE_HISTORY_LINES)


def c_pm2(c: Ctx):
    """pm2 restart / upgrade windows (Stopping / online): repeated port refusals are often a service down during an upgrade."""
    return c.copy(str(Path.home() / ".pm2" / "pm2.log"), tail_lines=PM2_LOG_LINES)


def c_ssh(c: Ctx):
    return c.command(_journal(["-u", "ssh"], c.begin, c.end))


def c_auth(c: Ctx):
    # auth / authpriv facilities (sshd, sudo, su, PAM); repeated field values are ORed
    return c.command(_journal(["SYSLOG_FACILITY=4", "SYSLOG_FACILITY=10"], c.begin, c.end))


def c_kernel(c: Ctx):
    return c.command(_journal(["-k"], c.begin, c.end))


def c_fail2ban(c: Ctx):
    return c.command(_journal(["-u", "fail2ban"], c.begin, c.end))


def c_listeners(c: Ctx):
    return c.command(["ss", "-H", "-lntup"])


def c_connections(c: Ctx):
    return c.command(["ss", "-H", "-antup"])


def c_neighbors(c: Ctx):
    return c.command(["ip", "-j", "neigh"])


def c_services(c: Ctx):
    out, st = c.command(["systemctl", "is-active", "ufw", "fail2ban", "unattended-upgrades", "cron"])
    if st.startswith("失败"):                          # is-active returns rc=3 when a service is inactive; output is still useful
        st = "ok(有服务不是 active,见内容)" if out.strip() else st
    return "ufw fail2ban unattended-upgrades cron\n" + out, st


def c_watched(c: Ctx):
    """Watched SSH / firewall config: hash, whether it matches the baseline, and content when readable (public keys /
    config only; still goes through the final sweep)."""
    try:
        base = json.loads((c.home / "baseline.json").read_text()).get("files", {})
    except (OSError, ValueError):
        base = {}
    import hashlib
    parts = []
    for name in c.cfg.get("watch_files") or []:
        p = Path(name).expanduser()
        if is_secret_name(name):
            parts.append(f"=== {name}\n[拒绝:文件名像密钥]\n")
            continue
        try:
            data = p.read_bytes()
        except PermissionError:
            parts.append(f"=== {name}\n[无权限读取]\n")
            continue
        except OSError:
            parts.append(f"=== {name}\n[不存在或读不了]\n")
            continue
        sha = hashlib.sha256(data).hexdigest()
        same = base.get(name, {}).get("sha256") == sha
        body = data.decode("utf-8", errors="replace") if len(data) <= 64 * 1024 else "[太大,未附内容]"
        parts.append(f"=== {name}\nsha256={sha} 与基线{'一致' if same else '不一致或基线没有'}\n{body}\n")
    fp, st = c.command(["ssh-keygen", "-lf", str(Path.home() / ".ssh/authorized_keys")])
    parts.append(f"=== authorized_keys 指纹(ssh-keygen -lf,{st})\n{fp}")
    return "".join(parts), "ok"


def c_router(c: Ctx):
    router = c.cfg.get("router") or {}
    if not router.get("enabled") or not router.get("ssh_argv"):
        return "", "未启用"
    # Same as router_monitor.collect: restricted read-only key on the server, fixed read command; the key file itself never enters the dir
    return c.command(list(router["ssh_argv"]) + ["read-conntrack"], timeout=15)


#: File name -> (collector, description shown to the model). Only what is listed here enters the evidence dir.
COLLECTORS = {
    "alerts.json": (c_alerts, "本批要调查的告警(key / 级别 / 类型 / 细节)"),
    "latest.json": (c_latest, "最近一轮巡检的完整结果"),
    "recent-reports.jsonl": (c_reports, f"最近 {RECENT_REPORT_LINES} 轮巡检结果(每行一轮,reports/ 日报)"),
    "baseline.json": (c_baseline, "检测基线(已知监听端口、SSH 公钥指纹、配置文件哈希、基础设施 MAC)"),
    "cron.log": (c_cron, f"巡检每轮一行的简报(最后 {CRON_LOG_LINES} 行)"),
    "triage-history.jsonl": (c_history, f"最近 {TRIAGE_HISTORY_LINES} 次调查的结论(供参考,别照抄)"),
    "pm2.log": (c_pm2, f"pm2 守护进程日志(最后 {PM2_LOG_LINES} 行;Stopping / online = 升级或重启窗口,服务停几分钟属正常)"),
    "journal-ssh.txt": (c_ssh, "sshd 日志(journalctl -u ssh,时间窗口内)"),
    "journal-auth.txt": (c_auth, "auth / authpriv 日志(sshd、sudo、su、PAM,时间窗口内)"),
    "journal-kernel.txt": (c_kernel, "内核日志,含 [UFW BLOCK] 防火墙拦截记录(时间窗口内;UFW 日志本身限速)"),
    "journal-fail2ban.txt": (c_fail2ban, "fail2ban 日志(时间窗口内)"),
    "listeners.txt": (c_listeners, "当前监听端口(ss -lntup;普通用户只看得到自己进程的名字)"),
    "connections.txt": (c_connections, "当前 TCP 连接(ss -antup)"),
    "neighbors.json": (c_neighbors, "ARP / 邻居缓存(ip -j neigh)"),
    "services.txt": (c_services, "ufw / fail2ban / unattended-upgrades / cron 的 systemctl is-active"),
    "watched-files.txt": (c_watched, "被监视的 SSH / 防火墙配置:哈希、与基线是否一致、内容;authorized_keys 指纹"),
    "router-conntrack.txt": (c_router, "路由器 IPv4 连接表原始快照(nf_conntrack,只有连接元数据)"),
}

BASE = ("alerts.json", "latest.json", "recent-reports.jsonl", "baseline.json", "cron.log", "triage-history.jsonl")
_SSH = ("journal-ssh.txt", "journal-auth.txt", "journal-fail2ban.txt", "watched-files.txt")
_FW = ("journal-kernel.txt", "journal-fail2ban.txt", "services.txt", "listeners.txt")
_NET = ("listeners.txt", "connections.txt")
_ROUTER = ("router-conntrack.txt", "connections.txt", "neighbors.json")
#: Alert kind -> extra files to collect (unlisted kinds: collect everything)
BY_KIND = {
    "ssh_success_outside_baseline": _SSH,
    "known_key_login_from_new_public_ip": _SSH,
    "repeated_ssh_failure_logs": _SSH,
    "suspicious_ssh_protocol_errors": _SSH,
    "watched_file_changed_or_unreadable": _SSH + ("services.txt",),
    "possible_probe_of_this_host": _FW,
    "security_service_not_active": _FW + ("journal-auth.txt",),
    "new_non_loopback_listener": _NET + ("journal-auth.txt",),
    "many_lan_destination_ports_from_server": _NET,
    "high_host_interface_average_bandwidth": _NET,
    "outbound_contact_with_spamhaus_drop_network": _ROUTER,
    "router_client_connection_pattern_to_review": _ROUTER,
    "router_incomplete_tcp_scan_pattern": _ROUTER,
    "router_connection_collection_incomplete": _ROUTER,
    "infrastructure_neighbor_mac_changed": ("neighbors.json",),
    "critical_service_probe_failed_twice": _NET + ("services.txt", "pm2.log"),
    "journal_coverage_incomplete": ("journal-ssh.txt", "journal-kernel.txt", "journal-fail2ban.txt"),
    "collection_incomplete": ("services.txt",),
    "monitoring_gap_over_one_hour": ("services.txt", "journal-auth.txt"),
    "threat_feed_unavailable_or_stale": (),
    "threat_feed_upstream_late": (),
}


def wanted(batch: dict) -> list[str]:
    names = list(BASE)
    for inc in batch.get("incidents") or []:
        kind = (inc.get("alert") or {}).get("kind")
        extra = BY_KIND.get(kind, tuple(COLLECTORS))           # unknown kind: collect everything
        names += [n for n in extra if n not in names]
    return [n for n in COLLECTORS if n in names]               # in COLLECTORS priority order


def collect(home: Path, batch: dict, cfg: dict, *, root: Path, batch_id: str, run, now: float | None = None,
            max_file: int = MAX_FILE_BYTES, max_total: int = MAX_TOTAL_BYTES) -> tuple[Path, list[dict]]:
    """Build the isolated evidence dir and collect -> (dir, manifest). A single failure is only recorded; never raises."""
    now = now or time.time()
    old_umask = os.umask(0o077)
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        ev_dir = root / re.sub(r"[^A-Za-z0-9_.-]", "_", batch_id)
        if ev_dir.exists():
            shutil.rmtree(ev_dir)
        ev_dir.mkdir(mode=0o700)
        ctx = Ctx(home, batch, cfg, run, now)
        manifest, total = [], 0
        for name in wanted(batch):
            fn, desc = COLLECTORS[name]
            try:
                text, status = fn(ctx)
            except Exception as e:  # noqa: BLE001 -- a buggy collector must not sink the whole batch
                text, status = "", f"失败({type(e).__name__})"
            entry = {"file": name, "desc": desc, "status": status}
            if not text:
                entry["bytes"] = 0
                manifest.append(entry)
                continue
            room = min(max_file, max_total - total)
            if room <= 0:
                entry.update(status=status + ";总量已到上限,未收", bytes=0)
                manifest.append(entry)
                continue
            text, cut = _tail_bytes(text, room)
            (ev_dir / name).write_text(text, encoding="utf-8")
            os.chmod(ev_dir / name, 0o600)
            size = (ev_dir / name).stat().st_size
            total += size
            entry.update(bytes=size, truncated=cut)
            manifest.append(entry)
        removed = sweep(ev_dir)
        gone = {r["file"] for r in removed if r["action"] == "删除"}
        for e in manifest:
            if e["file"] in gone:
                e.update(status="已剔除(兜底扫描发现疑似密钥)", bytes=0)
            hit = next((r for r in removed if r["file"] == e["file"] and r["action"] != "删除"), None)
            if hit:
                e["redacted"] = hit["action"]
                e["bytes"] = (ev_dir / e["file"]).stat().st_size
        window = {"begin_epoch": int(ctx.begin), "end_epoch": int(ctx.end)}
        (ev_dir / "MANIFEST.json").write_text(json.dumps({"window": window, "files": manifest, "swept": removed},
                                                         ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(ev_dir / "MANIFEST.json", 0o600)
        return ev_dir, manifest
    finally:
        os.umask(old_umask)


#: Files computed by triage and added to the evidence dir (not collected from the runtime dir); only these names are accepted
ADDED_FILES = ("devices.json", "destinations.json", "websearch.json")


def add_file(ev_dir: Path, manifest: list[dict], name: str, text: str, desc: str) -> None:
    """Add a derived file computed by triage (device names, destination ownership) to the evidence dir: same 0600,
    same secret sweep, same manifest entry. Names are restricted to ADDED_FILES (so this cannot become a way to drop
    arbitrary files into the evidence dir)."""
    if name not in ADDED_FILES:
        raise ValueError(f"not in ADDED_FILES: {name}")
    old_umask = os.umask(0o077)
    try:
        text, _ = _tail_bytes(text, MAX_FILE_BYTES)
        clean, n = scrub_text(text)
        if PRIVATE_KEY_RE.search(clean):
            clean, n = "", 0
        entry = {"file": name, "desc": desc, "status": "ok" if clean else "已剔除(兜底扫描发现疑似密钥)"}
        if clean:
            (ev_dir / name).write_text(clean, encoding="utf-8")
            os.chmod(ev_dir / name, 0o600)
            entry["bytes"] = (ev_dir / name).stat().st_size
            if n:
                entry["redacted"] = f"剔除 {n} 行"
        else:
            entry["bytes"] = 0
        manifest[:] = [e for e in manifest if e.get("file") != name] + [entry]
        mf = ev_dir / "MANIFEST.json"
        try:
            doc = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        doc["files"] = manifest
        mf.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(mf, 0o600)
    finally:
        os.umask(old_umask)


def prune(root: Path, keep: int = KEEP_DIRS) -> list[str]:
    """Keep only the latest `keep` batches (sorted by dir name = batch name, which starts with the enqueue timestamp)."""
    if not root.is_dir():
        return []
    dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    gone = []
    for p in dirs[:-keep] if keep > 0 else dirs:
        shutil.rmtree(p, ignore_errors=True)
        gone.append(p.name)
    return gone
