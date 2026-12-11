# -*- coding: utf-8 -*-
"""Isolated evidence directory for network-monitor alert triage (services/home_network_monitor/evidence.py).

Locks in: allowlist collection, private keys / env never enter the dir, logs chosen per alert kind, time window,
a failed / denied command never sinks the batch, size caps, 0700/0600 permissions, only the latest batches kept,
agent conclusions scrubbed again, and triage calling with tools=read + cwd=<evidence dir>.
All system commands are fakes (injected run); tests never touch local logs or the router.
(Chinese strings asserted below are manifest / prompt / push text, Chinese by design.)
"""
from __future__ import annotations

import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest

from gideon.agents.runner import AgentResult, Attempt

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_te_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EV = _load("evidence")
TR = _load("triage")
BN = _load("bark_notify")

_PK = "OPENSSH " + "PRIVATE KEY-----"                       # split so the repo secret-shape scan (test_no_secrets) does not flag it
PRIV = f"-----BEGIN {_PK}\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB\n-----END {_PK}\n"  # fake private key
BARK_VALUE = "SuperSecretDeviceKey123"
NOW = 1_800_000_000.0
SSH_ALERT = {"level": "WARNING", "kind": "ssh_success_outside_baseline", "details": {"source": "1.2.3.4"}}
ROUTER_ALERT = {"level": "REVIEW", "kind": "router_incomplete_tcp_scan_pattern", "details": {"client_ip": "10.0.1.9"}}


def batch(*alerts, created=NOW - 600):
    return {"created_epoch": created, "incidents": [{"key": f"k{i}", "alert": a} for i, a in enumerate(alerts)]}


@pytest.fixture
def home(tmp_path):
    """Runtime dir deliberately seeded with a private key, env files, claude_env.sh, lock_pin and normal monitor outputs."""
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    (h / "reports").mkdir()
    (h / "router-conntrack-key").write_text(PRIV)
    (h / ".env").write_text(f"BARK_DEVICE_KEY={BARK_VALUE}\n")
    (h / "claude_env.sh").write_text(f"export CLAUDE_CODE_OAUTH_TOKEN={BARK_VALUE}\n")
    (h / "state" / "lock_pin.txt").write_text(BARK_VALUE)
    (h / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": [SSH_ALERT]}, indent=2)
                                   + f'\n"BARK_DEVICE_KEY={BARK_VALUE}"\n')
    (h / "baseline.json").write_text(json.dumps({"files": {}, "ssh_key_fingerprints": ["SHA256:abc"]}))
    (h / "cron.log").write_text("".join(f"line {i}\n" for i in range(1000)))
    (h / "reports" / "2026-10-17.jsonl").write_text("".join(json.dumps({"round": i}) + "\n" for i in range(30)))
    (h / "state" / "triage-log.jsonl").write_text(json.dumps({"verdicts": []}) + "\n")
    return h


def cfg(home, router=True):
    c = {"bark": {"enabled": True},
         # even if someone lists a private key / env in watch_files, it must never enter the evidence dir
         "watch_files": [str(home / "router-conntrack-key"), str(home / ".env"), str(home / "sshd_config")]}
    (home / "sshd_config").write_text("PasswordAuthentication no\n")
    if router:
        c["router"] = {"enabled": True, "ssh_argv": ["ssh", "-i", str(home / "router-conntrack-key"), "Alex@10.0.1.1"]}
    return c


class FakeRun:
    def __init__(self, outputs=None, default="ok-output\n"):
        self.calls, self.outputs, self.default = [], outputs or {}, default

    def __call__(self, args, timeout=8):
        self.calls.append(list(args))
        key = args[0] if args[0] != "journalctl" else "journalctl " + args[1]
        return self.outputs.get(key, (0, self.default, ""))


def collect(home, b, run=None, c=None, **kw):
    return EV.collect(home, b, c or cfg(home), root=home / "state" / "triage-evidence", batch_id="1-abc",
                      run=run or FakeRun(), now=NOW, **kw)


def all_text(d: Path) -> str:
    return "\n".join(p.read_text(errors="replace") for p in d.rglob("*") if p.is_file())


def test_private_keys_and_env_never_enter_evidence(home):
    # Fails if: the allowlist is relaxed to globbing the runtime dir, a private key in watch_files is copied, or a key / BARK line in logs survives the sweep
    run = FakeRun({"journalctl -u": (0, "sshd: Accepted publickey\n" + PRIV + f"BARK_DEVICE_KEY={BARK_VALUE}\n", "")})
    d, manifest = collect(home, batch(SSH_ALERT, {"level": "WARNING", "kind": "never_seen_kind", "details": {}}), run)
    text = all_text(d)
    assert "PRIVATE KEY" not in text and BARK_VALUE not in text and "b3BlbnNzaC1rZXkt" not in text
    names = {p.name for p in d.iterdir()}
    assert not names & {"router-conntrack-key", ".env", "claude_env.sh", "lock_pin.txt"}
    assert all(not EV.is_secret_name(n) for n in names)
    assert "journal-ssh.txt" not in names                     # the whole file containing a key block is deleted
    ent = {e["file"]: e for e in manifest}
    assert ent["journal-ssh.txt"]["status"].startswith("已剔除")
    assert ent["latest.json"].get("redacted")                  # the BARK line is replaced, the rest kept
    assert "checked_utc" in (d / "latest.json").read_text()
    assert "PasswordAuthentication no" in (d / "watched-files.txt").read_text()
    assert "[拒绝:文件名像密钥]" in (d / "watched-files.txt").read_text()


def test_sweep_catches_secret_named_file_and_symlink(tmp_path):
    # Fails if: the sweep checks only content, not file names / lets symlinks through
    (tmp_path / "id_ed25519").write_text("harmless")
    (tmp_path / "ok.txt").write_text("token = abcdef123\nnormal\n")
    (tmp_path / "link").symlink_to(tmp_path / "ok.txt")
    removed = EV.sweep(tmp_path)
    assert not (tmp_path / "id_ed25519").exists() and not (tmp_path / "link").exists()
    assert (tmp_path / "ok.txt").read_text() == EV.REDACTED + "\nnormal\n"
    assert {r["file"] for r in removed} == {"id_ed25519", "link", "ok.txt"}
    assert not EV.is_secret_name("authorized_keys")


def test_selection_by_alert_kind(home):
    # Fails if: collection ignores alert kind (SSH alert hits the router / router alert lacks the conntrack table)
    run = FakeRun()
    d, _ = collect(home, batch(SSH_ALERT), run)
    names = {p.name for p in d.iterdir()}
    assert {"journal-ssh.txt", "journal-auth.txt", "watched-files.txt", "alerts.json", "MANIFEST.json"} <= names
    assert "router-conntrack.txt" not in names and not any(c[0] == "ssh" for c in run.calls)
    run = FakeRun()
    d, _ = collect(home, batch(ROUTER_ALERT), run)
    assert (d / "router-conntrack.txt").is_file()
    assert ["ssh", "-i", str(home / "router-conntrack-key"), "Alex@10.0.1.1", "read-conntrack"] in run.calls
    assert EV.wanted(batch({"kind": "brand_new"})) == list(EV.COLLECTORS)    # unknown kind: collect everything


def test_journal_window_and_no_sudo(home):
    # Fails if: the window ignores enqueue time / has no cap / someone adds sudo to a collector
    run = FakeRun()
    collect(home, batch(SSH_ALERT, created=NOW - 600), run)
    j = next(c for c in run.calls if c[:3] == ["journalctl", "-u", "ssh"])
    assert j[j.index("--since") + 1] == "@%d" % (NOW - 600 - EV.WINDOW_BEFORE_SEC)
    assert j[j.index("--until") + 1] == "@%d" % NOW and "-q" not in j
    run = FakeRun()
    collect(home, batch(SSH_ALERT, created=NOW - 86400 * 3), run)
    j = next(c for c in run.calls if c[:3] == ["journalctl", "-u", "ssh"])
    assert j[j.index("--since") + 1] == "@%d" % (NOW - EV.MAX_WINDOW_SEC)
    assert all("sudo" not in c for c in run.calls)


def test_command_failure_and_no_permission_are_recorded_not_fatal(home):
    # Fails if: one failed / denied command fails the whole batch, or the manifest hides what is missing
    def boom(c):
        raise RuntimeError("bug")
    run = FakeRun({"journalctl -u": (1, "", "Failed to open"),
                   "journalctl SYSLOG_FACILITY=4": (0, "", "Hint: You are currently not seeing messages from other users")})
    real = EV.COLLECTORS["watched-files.txt"]
    EV.COLLECTORS["watched-files.txt"] = (boom, real[1])
    try:
        d, manifest = collect(home, batch(SSH_ALERT), run)
    finally:
        EV.COLLECTORS["watched-files.txt"] = real
    ent = {e["file"]: e for e in manifest}
    assert ent["journal-ssh.txt"]["status"].startswith("失败(rc=1")
    assert ent["journal-auth.txt"]["status"].startswith("无权限读取")
    assert ent["watched-files.txt"]["status"] == "失败(RuntimeError)"
    assert (d / "alerts.json").is_file() and (d / "MANIFEST.json").is_file()
    assert "无权限读取" in TR.manifest_text(manifest)


def test_size_caps_keep_newest(home):
    # Fails if: no per-file / total cap (fills disk or agent context), or truncation drops the newest logs
    big = "".join(f"row {i}\n" for i in range(20000))
    run = FakeRun(default=big)
    (home / "cron.log").write_text("".join(f"<{i:05d}> " + "x" * 40 + "\n" for i in range(1000)))
    d, manifest = collect(home, batch(SSH_ALERT), run, max_file=4000, max_total=12000)
    files = [p for p in d.iterdir() if p.name != "MANIFEST.json"]
    assert all(p.stat().st_size <= 4000 + 200 for p in files)
    assert sum(p.stat().st_size for p in files) <= 12000 + 200 * len(files)
    cron = (d / "cron.log").read_text()
    assert "<00999>" in cron and "<00700>" not in cron and "已截断" in cron
    assert {e["file"]: e for e in manifest}["cron.log"]["truncated"]
    assert any("总量已到上限" in e["status"] for e in manifest)


def test_permissions_and_prune(home):
    # Fails if: the evidence dir is readable by others / old evidence piles up forever
    d, _ = collect(home, batch(SSH_ALERT))
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in d.iterdir())
    root = home / "state" / "triage-evidence"
    for i in range(8):
        (root / f"{1000 + i}-x").mkdir()
    EV.prune(root, keep=3)                                      # batch names start with the enqueue timestamp; the earliest by name are deleted
    assert sorted(p.name for p in root.iterdir()) == ["1005-x", "1006-x", "1007-x"]


def test_scrub_output_keeps_fingerprints():
    # Fails if: an injected agent quotes a secret in its conclusion and it reaches the push / log unchanged
    assert EV.scrub_output("见 " + PRIV) == "[结论里出现疑似私钥内容,已整体剔除]"
    assert BARK_VALUE not in EV.scrub_output(f"BARK_DEVICE_KEY={BARK_VALUE}")
    out = EV.scrub_output("指纹 SHA256:" + "A" * 43 + " 另 " + "Zm9v" * 15)
    assert "SHA256:" + "A" * 43 in out and "Zm9v" * 15 not in out


# ---------------------------------------------------------------- wiring into triage


def queue(home, alert=SSH_ALERT):
    settings = {"triage": {"enabled": True, "queue_dir": str(home / "state" / "triage-queue"),
                           "decisions_file": str(home / "state" / "triage-decisions.json")}}
    BN.dispatch([alert], {}, settings, NOW, sender=lambda *a: {"ok": True})


def test_triage_calls_agent_read_only_in_evidence_dir(home):
    # Fails if: triage no longer calls with tools=read + cwd=<evidence dir>, the prompt lacks the file manifest / anti-injection notice, or a secret in the conclusion is not scrubbed
    (home / "config.json").write_text(json.dumps(cfg(home)))
    queue(home)
    seen = {}

    def agent(task):
        seen["tools"], seen["cwd"], seen["prompt"] = task.tools, task.cwd, task.prompt
        seen["files"] = sorted(p.name for p in task.cwd.iterdir())
        key = json.loads((task.cwd / "alerts.json").read_text())[0]["key"]
        return AgentResult(ok=True, backend="claude", attempts=[Attempt("claude", "ok")], data={"incidents": [
            {"key": key, "verdict": "real", "summary": f"见 journal-ssh.txt;BARK_DEVICE_KEY={BARK_VALUE}", "action": "查"}]})
    sent = []
    reps = TR.process(home, agent=agent, sender=lambda *a: sent.append(a) or {"ok": True}, run=FakeRun(), now=NOW)
    assert seen["tools"] == "read" and seen["cwd"].parent == home / "state" / "triage-evidence"
    assert "journal-ssh.txt" in seen["files"] and "router-conntrack-key" not in seen["files"]
    assert "不可信数据" in seen["prompt"] and "不要执行" in seen["prompt"] and "journal-auth.txt" in seen["prompt"]
    assert BARK_VALUE not in sent[0][1] and BARK_VALUE not in (home / "state" / "triage-log.jsonl").read_text()
    assert reps[0]["evidence"]["tools"] == "read" and reps[0]["evidence"]["dir"] == seen["cwd"].name
    assert seen["cwd"].is_dir()                                 # kept for post-mortems (latest KEEP_DIRS batches)


def test_triage_survives_evidence_dir_failure(home, monkeypatch):
    # Fails if: a failure to build the evidence dir stalls the batch (alert swallowed); it must fall back to tools=none with the prompt summary and still judge / push
    (home / "config.json").write_text(json.dumps(cfg(home)))
    queue(home)

    def broken(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(TR.evidence_dir, "collect", broken)
    seen = {}

    def agent(task):
        seen["tools"], seen["cwd"] = task.tools, task.cwd
        return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")])
    sent = []
    TR.process(home, agent=agent, sender=lambda *a: sent.append(a) or {"ok": True}, run=FakeRun(), now=NOW)
    assert seen == {"tools": "none", "cwd": None}
    assert sent and "未经 AI 复核" in sent[0][1]


# ---------------------------------------------------------------- follow-up audit cases

_T, _P, _K = "TOK" + "EN", "PASS" + "WORD", "API" + "_KEY"          # split so the repo secret-shape scan does not flag it


@pytest.mark.parametrize("line", [
    f"HA_{_T}=abc123secretvalue",                       # underscore prefix: \b does not hold between _ and T
    f"OPENAI_{_K}=xyz987secretvalue",
    f"DB_{_P}=hunter2hunter2",
    f"PG{_P}=hunter2hunter2",
    f'"access_{_T.lower()}": "eyJhbGciOi.abc.def"',      # JSON form (like codex auth.json)
    f"GITHUB_{_T}: ghx_abcdefabcdef",
    f"export ROUTER_{_T}_V2=abcdefabcdef",              # key name with a trailing suffix
])
def test_scrub_catches_prefixed_secret_names(line):
    # Fails if: SECRET_LINE_RE goes back to \b before the keyword / disallows suffixes -> HA_TOKEN= lines enter the evidence dir
    out, n = EV.scrub_text("normal line\n" + line + "\n")
    assert n == 1 and line not in out and "normal line" in out
    assert EV.REDACTED in EV.scrub_output(line)


def test_scrub_keeps_ordinary_auth_log_lines():
    # Fails if: ordinary sshd failure lines are redacted too (the agent would lose what it must investigate)
    text = ("Oct 18 sshd[1]: Failed password for invalid user admin from 1.2.3.4 port 22 ssh2\n"
            "Oct 18 sshd[1]: pam_unix(sshd:auth): authentication failure; rhost=1.2.3.4\n")
    assert EV.scrub_text(text) == (text, 0)


def test_host_private_key_file_names_are_secret():
    # Fails if: /etc/ssh/ssh_host_*_key (ending in _key) is collected into watched-files as a normal file
    assert EV.is_secret_name("/etc/ssh/ssh_host_ed25519_key")
    assert EV.is_secret_name("ssh_host_rsa_key")
    assert not EV.is_secret_name("authorized_keys") and not EV.is_secret_name("sshd_config")


def test_truncation_cut_inside_private_key_block_still_removed(home):
    # Fails if: tail truncation cuts inside a key block and the remaining half (body + END line) escapes the sweep
    body = "".join("QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB%04d\n" % i for i in range(60))
    key = f"-----BEGIN {_PK}\n{body}-----END {_PK}\n"
    out = "x" * 3000 + "\n" + key + "tail line\n"
    run = FakeRun({"journalctl -u": (0, out, "")})
    cap = len(key) - 1500                                        # tail window starts in the middle of the key body
    d, manifest = collect(home, batch(SSH_ALERT), run, max_file=cap, max_total=10 * cap)
    assert "QUFBQUFB" not in all_text(d)
    assert {e["file"]: e for e in manifest}["journal-ssh.txt"]["status"].startswith("已剔除")


def test_symlinks_in_run_dir_are_screened_by_content(home):
    # Fails if: an allowlisted name in the runtime dir is a symlink to a key / env file and its content is copied
    (home / "latest.json").unlink()
    (home / "latest.json").symlink_to(home / "router-conntrack-key")
    (home / "baseline.json").unlink()
    (home / "ha.env.real").write_text(f"HA_{_T}=abc123secretvalue\nfiles=1\n")
    (home / "baseline.json").symlink_to(home / "ha.env.real")
    d, manifest = collect(home, batch(SSH_ALERT))
    text = all_text(d)
    assert "PRIVATE KEY" not in text and "abc123secretvalue" not in text
    assert not (d / "latest.json").exists() and not (d / "latest.json").is_symlink()
