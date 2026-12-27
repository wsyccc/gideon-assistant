# -*- coding: utf-8 -*-
"""swscan stage 7: remote read-only inventory. Inputs are output samples captured from real hosts; ssh is fully faked, no network.
Each comment says which change would make it fail. `steps` / `who` / unattended `why` texts are owner-facing Chinese by design."""
from __future__ import annotations

import json

import pytest

from gideon.dev import swscan_fleet as F
from gideon.dev import swscan_remote as R

CFG = {"advisory": [
    {"id": "ADV-DSM", "component": "dsm", "package": "DSM", "kind": "min_version", "fixed": "7.4.2", "severity": "high", "source": "Synology-SA"},
    {"id": "ADV-FW", "component": "router-fw", "package": "RT-AX88U", "kind": "min_version", "fixed": "388.9.1", "severity": "high", "source": "ASUS"},
]}
DSM = 'productversion="7.4.1"\n==PKG\nHyperBackup 4.1.0\nSynologyDrive 4.0.2\n'
HA = json.dumps({"core": {"version": "2026.11.0", "latest": "2026.11.0", "update": False}, "os": {"version": "18.4", "latest": "18.5", "update": True},
                 "supervisor": {"version": "2026.10.5", "latest": "2026.10.5", "update": False},
                 "addons": [{"slug": "core_configurator", "name": "File editor", "version": "6.3.0", "latest": "6.3.0", "update": False}],
                 "custom": [{"name": "alexa_media", "version": "5.19.0"}], "errors": []})


def runner(out, rc=0, seen=None):
    def run(argv, stdin=None):
        if seen is not None:
            seen.append((argv, stdin))
        return rc, out
    return run


def scan(kind, out, cfg=CFG, rc=0, seen=None):
    return R.scan_remote({"id": "x", "inventory": kind, "ssh": ["ssh", "h"]}, runner(out, rc, seen), cfg, fetch=lambda q: [{} for _ in q])


def test_dsm_version_below_advisory_is_high_with_steps():
    # Fails if: static advisory matching removed / no steps given
    rep = scan("dsm", DSM)
    d = next(c for c in rep["software"] if c["kind"] == "dsm")
    assert d["version"] == "7.4.1" and d["findings"][0]["severity"] == "high" and "控制面板" in d["findings"][0]["steps"]
    assert {c["name"] for c in rep["software"] if c["kind"] == "dsm-pkg"} == {"HyperBackup", "SynologyDrive"}


def test_ha_inventory_vendor_update_is_low_and_osv_checked():
    # Fails if: vendor "update available" counted as high (flooding) / HA core not checked against OSV
    seen = []
    rep = R.scan_remote({"id": "ha", "inventory": "ha", "ssh": ["ssh", "h"]}, runner(HA, 0), CFG, fetch=lambda q: seen.append(q) or [{} for _ in q])
    os_ = next(c for c in rep["software"] if c["kind"] == "ha-os")
    assert [f["severity"] for f in os_["findings"]] == ["low"] and "18.5" in os_["findings"][0]["action"]
    assert seen == [[{"package": {"name": "homeassistant", "ecosystem": "PyPI"}, "version": "2026.11.0"}]]
    assert {c["kind"] for c in rep["software"]} == {"ha-core", "ha-os", "ha-supervisor", "ha-addon", "hacs"}


def test_ha_sends_node_script_via_stdin_not_args():
    # Fails if: model / code assembles the remote command (script passed in argv)
    seen = []
    scan("ha", HA, seen=seen)
    argv, stdin = seen[0]
    assert argv[-1] == "python3 -" and "SUPERVISOR_TOKEN" in stdin


def test_unraid_plugins_and_containers():
    out = 'version="7.3.4"\n==PLG\nnut-dw 2026.10.06\nsnapshots 2026.05.12\n==DOCKER\nnpm\tjc21/nginx-proxy-manager:2.12\n'
    rep = scan("unraid", out)
    assert [c["kind"] for c in rep["software"]] == ["unraid", "unraid-plugin", "unraid-plugin", "docker"]


def test_router_fw_parsed_and_matched():
    out = "388.8\n==E\n4_0\n==P\nRT-AX88U\n"
    rep = scan("router", out)
    c = rep["software"][0]
    assert c["name"] == "RT-AX88U" and c["version"] == "388.8.4_0" and c["findings"][0]["id"] == "ADV-FW"


def test_router_gate_denied_is_failure_not_clean():
    # Fails if: a gate denial (only "denied") is read as no vulnerabilities; must raise so scan_host records ok=False
    with pytest.raises(RuntimeError, match="router gate denied"):
        scan("router", "denied-command\n", rc=1)


def test_truncated_output_raises_not_empty_ok():
    # Fails if: output missing sections still counts as success (under-reported software)
    with pytest.raises(ValueError):
        scan("dsm", 'productversion="7.4.1"\n')
    with pytest.raises(ValueError):
        scan("linux", "bash 5.2\n")


def test_unreachable_raises():
    with pytest.raises(RuntimeError):
        scan("dsm", "", rc=255)


def test_macos_and_linux_inventory():
    rep = scan("macos", "27.0.1\n==BREW\ngh 2.80.0\nopenssl@3 3.6.0_1\n==NODE\nv24.1.0\n")
    assert [(c["name"], c["version"]) for c in rep["software"]] == [("macOS", "27.0.1"), ("gh", "2.80.0"), ("openssl@3", "3.6.0"), ("node", "24.1.0")]
    rep = scan("linux", "bash 5.1-6\n==DOCKER\nnpm\tjc21/x:2\n==UPG\nListing...\nopenssl/jammy-security 3.0.2 amd64 [upgradable from: 3.0.1]\n")
    assert any(c["name"] == "(pending security updates)" for c in rep["software"]) and any(c["kind"] == "docker" for c in rep["software"])


def test_fleet_failure_reported_and_success_has_row_per_host(tmp_path):
    # Fails if: an inventory host failure is swallowed as success / a line is missing; pushes carry pasteable steps, not ssh commands
    cfg = {"fleet": [{"id": "nas", "inventory": "dsm", "ssh": ["ssh", "nas"]}, {"id": "ha", "inventory": "ha", "ssh": ["ssh", "ha"]}], **CFG}
    pushes = []

    def rr(argv, stdin=None):
        return (0, DSM) if "nas" in argv else (255, "ssh: connect refused")
    rep = F.run_fleet(cfg, remote_run=rr, push=lambda t, b, c, r: pushes.append((t, b)) or "succeeded", path=tmp_path / "f.json", now=1.0)
    assert rep["hosts"]["nas"]["ok"] and len(rep["hosts"]["nas"]["findings"]) == 1
    assert not rep["hosts"]["ha"]["ok"] and "ssh rc=255" in rep["hosts"]["ha"]["error"]
    assert not F.ok_overall(rep) and "在 nas 上升级 DSM:DSM 网页" in pushes[0][1] and "ssh nas" not in pushes[0][1]


def test_router_ssh_json_argv(tmp_path):
    # router ssh args stay out of the repo: argv read from ssh_json + host
    j = tmp_path / "ssh.json"
    j.write_text(json.dumps({"argv": ["ssh", "-i", "k"]}))
    assert F._inventory_ssh({"ssh_json": str(j), "host": "Alex@1.2.3.4"})["ssh"] == ["ssh", "-i", "k", "Alex@1.2.3.4"]


def test_router_cmd_uses_bin_sh():
    # bare sh on the router is a memory tool
    assert R.ROUTER_CMD.startswith("/bin/sh -c ")


def test_router_output_missing_sections_raises():
    # Fails if: a truncated router reply (no ==E/==P sections) counts as success
    with pytest.raises(ValueError):
        scan("router", "388.8\n")


def test_ha_versions_node_script_reads_supervisor_and_never_prints_token(tmp_path, monkeypatch, capsys):
    # ha_versions.py (runs on HA): Fails if the token is printed / the four fixed supervisor paths are not read
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("ha_versions", Path(R.__file__).parents[1] / "node" / "ha_versions.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    tok = tmp_path / "tok"
    tok.write_text("SECRET-TOKEN\n")
    monkeypatch.setattr(m, "TOKEN_FILE", str(tok))
    paths = []

    def fake_get(path, token):
        paths.append(path)
        assert token == "SECRET-TOKEN"
        return {"/addons": {"addons": [{"slug": "a", "name": "A", "version": "1", "version_latest": "2", "update_available": True}]}}.get(
            path, {"version": "9", "version_latest": "9", "update_available": False})
    monkeypatch.setattr(m, "get", fake_get)
    monkeypatch.setattr(m.glob, "glob", lambda p: [])
    out = m.main()
    assert paths == ["/core/info", "/os/info", "/supervisor/info", "/addons"] and out["addons"][0]["update"] is True
    assert "SECRET-TOKEN" not in json.dumps(out)
    monkeypatch.setattr(m, "TOKEN_FILE", str(tmp_path / "missing"))
    assert "error" in m.main()


# Who upgrades ubuntu4 apt security packages: the inventory also reads unattended-upgrades state read-only (real sample, raw R.UU_CMD output)
UU_ON = ("==UU\nAPT::Periodic \"\";\nAPT::Periodic::Update-Package-Lists \"1\";\nAPT::Periodic::Download-Upgradeable-Packages \"0\";\n"
         "APT::Periodic::AutocleanInterval \"0\";\nAPT::Periodic::Unattended-Upgrade \"1\";\n"
         "Unattended-Upgrade \"\";\nUnattended-Upgrade::Allowed-Origins \"\";\n"
         "Unattended-Upgrade::Allowed-Origins:: \"${distro_id}:${distro_codename}\";\n"
         "Unattended-Upgrade::Allowed-Origins:: \"${distro_id}:${distro_codename}-security\";\n"
         "Unattended-Upgrade::DevRelease \"auto\";\ntimer=enabled/active\nhold=\n"
         "2026-12-08 06:44:18,962 INFO Allowed origins are: o=Ubuntu,a=jammy, o=Ubuntu,a=jammy-security, "
         "o=UbuntuESMApps,a=jammy-apps-security, o=UbuntuESM,a=jammy-infra-security\n"
         "2026-12-08 06:49:31,523 INFO All upgrades installed\nreboot-required\n")
LINUX_UPG = ("bash 5.1-6\n==DOCKER\n==UPG\nListing...\n"
             "libexpat1/jammy-updates,jammy-security 2.4.7-1ubuntu0.13 amd64 [upgradable from: 2.4.7-1ubuntu0.11]\nupg_rc=0\n")


def _uu(old, new):
    assert old in UU_ON
    return UU_ON.replace(old, new)


def _apt_finding(out, hid="ubuntu4"):
    rep = R.scan_remote({"id": hid, "inventory": "linux", "ssh": ["ssh", "h"]}, runner(out), CFG, fetch=lambda q: [{} for _ in q])
    return next(f for c in rep["software"] if c["kind"] == "apt" for f in c["findings"])


def test_parse_unattended_real_sample():
    # Fails if: the real sample is not judged "auto-installs" / interval, origins, last result or reboot flag not parsed
    u = R.parse_unattended(UU_ON.split("\n", 1)[1])
    assert u["enabled"] is True and u["why"] == "" and u["timer"] == "enabled/active" and u["reboot"] is True and u["interval"] == "1"
    assert u["last"] == "2026-12-08 06:49:31 All upgrades installed" and u["hold"] == [] and u["blacklist"] == u["whitelist"] == []
    assert u["allowed"] == ["jammy", "jammy-security", "jammy-apps-security", "jammy-infra-security"]


@pytest.mark.parametrize("old,new,why", [
    ("APT::Periodic::Unattended-Upgrade \"1\"", "APT::Periodic::Unattended-Upgrade \"0\"", "Unattended-Upgrade 没开"),
    ("APT::Periodic \"\";\n", "APT::Periodic \"\";\nAPT::Periodic::Enable \"0\";\n", "Enable 关了"),       # master switch off: nothing installs
    ("timer=enabled/active", "timer=enabled/inactive", "timer 是 enabled/inactive"),                          # enabled but not running
    ("timer=enabled/active", "timer=disabled/inactive", "timer 是 disabled/inactive"),
    ("hold=\n", "hold-failed\n", "读不到 apt-mark hold"),                                                     # read failure != no holds
    ("INFO Allowed origins are", "INFO Something else", "读不到放行的源"),                                  # sample has no codename = config can't expand, only the log is left
    ("INFO All upgrades installed", "ERROR Installing the upgrades failed!", "最近一次自动装失败"),
    ("INFO All upgrades installed", "INFO Packages that will be upgraded: libexpat1", "只有安装计划"),         # planned != installed
    ("2026-12-08 06:49:31,523 INFO All upgrades installed\n", "", "读不到最近一跑的结果"),
])
def test_parse_unattended_not_auto_says_why(old, new, why):
    # Fails if: any unmet condition still yields "auto-installs" / the unmet condition is not named
    u = R.parse_unattended(_uu(old, new))
    assert u["enabled"] is False and why in u["why"]


@pytest.mark.parametrize("val,every", [("2", "每 2 天"), ("always", "每天")])
def test_unattended_interval_values_count_as_on(val, every):
    # Unattended-Upgrade is an interval: "2" / "always" also auto-install. Fails if only "1" counts / the hint hardcodes "daily"
    f = _apt_finding(LINUX_UPG + _uu('Unattended-Upgrade "1"', f'Unattended-Upgrade "{val}"'))
    assert f["who"] == "自动升" and every in f["steps"]


def test_parse_unattended_empty_is_unknown_not_off():
    # Fails if: nothing readable is reported as "disabled" (it is actually unreadable)
    assert R.parse_unattended("")["why"] == "读不到 APT::Periodic 配置"


def test_linux_cmd_reads_unattended_state_read_only():
    # Fails if: the inventory command skips unattended state / includes a mutating command / uses `[ -f ] &&` (rc becomes 1) / does not record apt list's own exit code
    assert "==UU" in R.LINUX_CMD and "apt-config dump APT::Periodic" in R.LINUX_CMD and "is-active apt-daily-upgrade.timer" in R.LINUX_CMD
    assert "apt-config dump Unattended-Upgrade" in R.LINUX_CMD and "apt-mark showhold" in R.LINUX_CMD and "Allowed origins" in R.LINUX_CMD
    assert "apt list --upgradable 2>/dev/null; echo \"upg_rc=$?\"" in R.LINUX_CMD
    assert "then echo hold=$h; else echo hold-failed; fi" in R.LINUX_CMD   # a showhold failure must be distinguishable from "no holds"
    assert not any(w in R.LINUX_CMD for w in ("apt-get install", "apt install", "upgrade -y", "sudo", "apt-mark hold", "unhold"))
    assert "] &&" not in R.LINUX_CMD


def test_apt_list_failure_is_scan_failure_not_clean():
    # Fails if: an apt list failure (masked to rc 0 by later commands) is read as "no pending security updates"
    with pytest.raises(ValueError, match="apt list"):
        scan("linux", "bash 5.1-6\n==DOCKER\n==UPG\nupg_rc=100\n" + UU_ON)


def test_apt_security_auto_when_unattended_on_names_host_and_package():
    # Fails if: unattended is on but the owner is still told to act / steps omit the host or package name (steps must be self-contained)
    f = _apt_finding(LINUX_UPG + UU_ON)
    assert f["who"] == "自动升"
    assert "ubuntu4" in f["steps"] and "unattended-upgrades" in f["steps"] and "libexpat1" in f["steps"] and "待重启" in f["steps"]
    assert "<包>" not in f["steps"]


@pytest.mark.parametrize("out", [
    LINUX_UPG + _uu('Unattended-Upgrade "1"', 'Unattended-Upgrade "0"'), LINUX_UPG, LINUX_UPG + _uu("hold=", "hold=libexpat1"),
    LINUX_UPG + _uu("DevRelease", 'Package-Blacklist:: "libexp.*";\nUnattended-Upgrade::DevRelease'),          # blacklist (regex)
    LINUX_UPG + _uu("DevRelease", 'Package-Whitelist:: "openssl";\nUnattended-Upgrade::DevRelease'),           # not in whitelist
    LINUX_UPG.replace("jammy-updates,jammy-security", "jammy-apps-security") + _uu(", o=UbuntuESMApps,a=jammy-apps-security", ""),
])
def test_apt_security_needs_alex_when_not_auto(out):
    # Fails if: switched off / unreadable / held / blacklisted / not whitelisted / from a disallowed origin still says auto; when the owner must act, give the full command and host
    f = _apt_finding(out)
    assert f["who"] == "要 Alex"
    assert "在 ubuntu4 上跑:sudo apt-get install --only-upgrade libexpat1" in f["steps"]
