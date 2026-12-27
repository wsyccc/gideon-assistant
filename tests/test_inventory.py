# -*- coding: utf-8 -*-
"""Service inventory: every service needs an owner; new unregistered services are orphans, services whose code isn't in a repo are reported."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import inventory as I

ROOT = Path(__file__).resolve().parents[1]


def test_registry_valid():
    assert I.load_owned(ROOT)


def test_audit_classifies_gideon_owned_and_orphans():
    # Red when: a new unregistered service (e.g. a hand-started pm2 process) isn't reported
    found = ["cron:*/5 * * * * cd /home/alex/Personal/Gideon && bin/gideon-python x  # gideon:netsec-monitor",
             "cron:*/5 * * * * cd /home/alex/acme_auto && ./bin/brain-sync >> x",
             "pm2:card-api", "pm2:my-new-thing", "systemd:pm2-alex.service"]
    au = I.audit("server", found, ROOT)
    assert list(au.gideon.values()) == ["netsec-monitor"]
    assert au.owned["pm2:card-api"].repo == "dev-harness"
    assert au.orphans == ["pm2:my-new-thing"] and not au.ok


def test_untracked_service_fails_audit(monkeypatch):
    # Red when: an owned service with repo = "none" (code in no repo) isn't reported as "not in repo" and audit still passes.
    # The last real repo=none entry has moved to dev-harness, so a fixture entry is injected into the real registry.
    real = I.load_owned
    loose = I.Owned(id="loose-script", host="mac", repo="none", title="fixture: script whose code is not in a repo",
                    matches=("launchd:com.alex.loose-script",), note="fixture")
    monkeypatch.setattr(I, "load_owned", lambda root=None: real(root) + [loose])
    au = I.audit("mac", ["launchd:com.alex.loose-script", "launchd:com.apple.x"], ROOT)
    assert not au.orphans and au.untracked and not au.ok
    assert I.audit("mac", ["launchd:io.acme.git-autoreset"], ROOT).ok   # now owned by dev-harness-mac


def test_retired_labels_report_residue_not_orphan():
    # Red when: a retired label's plist is still in LaunchAgents (reloaded at login) yet audit passes / reports it as an orphan
    au = I.audit("rusty", ["launchd:com.rusty.checkin.gate", "launchd:com.rusty.adb.server", "launchd:pm2.rusty"], ROOT)
    assert not au.orphans and not au.ok
    assert sorted(r.label for r in au.residue) == ["com.rusty.adb.server", "com.rusty.checkin.gate"]
    assert all(r.batch == "gideon-migrated-20261017" for r in au.residue)
    hint = au.residue[0].fix_hint()
    assert "launchctl bootout" in hint and "~/.local/state/launchd-retired/gideon-migrated-20261017/" in hint and "mv " in hint
    assert I.audit("rusty", ["launchd:pm2.rusty"], ROOT).ok             # no leftovers after the move
    assert I.audit("mac", ["launchd:com.rusty.checkin.gate"], ROOT).orphans  # other machines' retirement entries don't apply


def _fake_home(tmp_path, *labels):
    la = tmp_path / I.LA_DIR
    la.mkdir(parents=True)
    for lb in labels:
        (la / f"{lb}.plist").write_text(f"<plist>{lb}</plist>")
    return tmp_path


def test_find_residue_sees_plist_and_loaded(tmp_path):
    # Red when: only plists are checked, missing "plist moved but still loaded in launchd"; or labels without leftovers are reported
    home = _fake_home(tmp_path, "com.rusty.checkin.gate")
    got = I.find_residue("rusty", ROOT, home=home, is_loaded=lambda lb: lb == "com.rusty.scripts-manager")
    assert {(r.label, bool(r.plist), r.loaded) for r in got} == {("com.rusty.checkin.gate", True, False),
                                                                  ("com.rusty.scripts-manager", False, True)}
    assert I.find_residue("server", ROOT, home=home, is_loaded=lambda lb: True) == []


def test_retire_boots_out_and_moves_plist_never_deletes(tmp_path):
    # Red when: retiring deletes the plist (nothing to roll back), overwrites a same-named backup in the batch, skips bootout, or reports success on a readback mismatch
    home = _fake_home(tmp_path, "com.rusty.checkin.gate")
    batch = home / I.RETIRED_DIR / "gideon-migrated-20261017"
    batch.mkdir(parents=True)
    (batch / "com.rusty.checkin.gate.plist").write_text("old")
    loaded = {"com.rusty.checkin.gate"}
    runs = []

    def run(argv, **kw):
        runs.append(argv)
        loaded.discard(argv[-1].rsplit("/", 1)[-1])

    r = I.find_residue("rusty", ROOT, home=home, is_loaded=lambda lb: lb in loaded)[0]
    msg = I.retire(r, home=home, run=run, is_loaded=lambda lb: lb in loaded, stamp="T1")
    assert runs and runs[0][:2] == ["launchctl", "bootout"] and runs[0][-1].endswith("/com.rusty.checkin.gate")
    assert not (home / I.LA_DIR / "com.rusty.checkin.gate.plist").exists()
    assert (batch / "com.rusty.checkin.gate.plist").read_text() == "old"
    assert (batch / "com.rusty.checkin.gate.plist.T1").read_text() == "<plist>com.rusty.checkin.gate</plist>"
    assert "readback: not in LaunchAgents, not loaded" in msg and not msg.startswith("⚠")
    # bootout didn't take effect → readback mismatch, reported honestly with ⚠
    r2 = I.Residue(label="com.rusty.adb.server", batch="gideon-migrated-20261017", plist=None, loaded=True)
    assert I.retire(r2, home=home, run=lambda *a, **k: None, is_loaded=lambda lb: True).startswith("⚠")


def test_retired_registry_rejects_glob_and_live_conflict(tmp_path, monkeypatch):
    # Red when: a retired label uses a wildcard (apply would bootout many) or conflicts with an in-use entry (apply would stop a live service) and validation passes
    import shutil
    root = tmp_path / "repo"
    shutil.copytree(ROOT / "config", root / "config")
    inv = root / "config" / "inventory.toml"
    base = inv.read_text(encoding="utf-8")
    real = I.D.load_services
    monkeypatch.setattr(I.D, "load_services", lambda r=None: real(ROOT))   # pm2 scripts exist only in the real repo
    inv.write_text(base + '\n[[retired]]\nid = "bad"\nhost = "rusty"\ntitle = "x"\nlabels = ["com.rusty.*"]\nretired_on = "2026-10-18"\n',
                   encoding="utf-8")
    with pytest.raises(C.ConfigError, match="exact label"):
        I.load_retired(root)
    inv.write_text(base + '\n[[retired]]\nid = "bad"\nhost = "rusty"\ntitle = "x"\nlabels = ["io.acme.prqa-watch"]\nretired_on = "2026-10-18"\n',
                   encoding="utf-8")
    with pytest.raises(C.ConfigError, match="still registered as in use"):
        I.load_retired(root)


def test_env_lines_are_not_services(monkeypatch):
    monkeypatch.setattr(I, "_run", lambda argv: "PATH=/usr/bin\n# comment\n*/5 * * * * echo hi\n" if argv[0] == "crontab" else "")
    monkeypatch.setattr(I, "_pm2_bin", lambda: "")
    monkeypatch.setattr(I.shutil, "which", lambda x: None)
    monkeypatch.setattr(I.os.path, "expanduser", lambda p: "/nonexistent")
    assert I.discover() == ["cron:*/5 * * * * echo hi"]


def test_rusty_only_runs_session_archive_the_rest_stays_retired():
    # Rusty retired; only session archiving came back, plus the autosync that keeps its code current and log shipping. Red when: rusty registers another job /
    # inventory misses a still-retired label (deploy wouldn't bootout it) / the reinstalled ones are still listed as retired (booted out right after install)
    from gideon.dev import deploy as D
    assert sorted(s.id for s in D.load_services(ROOT) if s.host == "rusty") == ["logship-rusty", "repo-autosync-rusty", "sessions-sync-rusty"]
    au = I.audit("rusty", ["launchd:com.example.gideon.repo-autosync-rusty", "launchd:com.example.gideon.sessions-sync-rusty",
                           "launchd:com.example.gideon.service-health-rusty", "launchd:com.example.gideon.logship-rusty"],
                 ROOT)
    assert sorted(r.label.rsplit(".", 1)[-1] for r in au.residue) == ["service-health-rusty"]
