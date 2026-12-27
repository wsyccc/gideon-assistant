# -*- coding: utf-8 -*-
"""Automatic voice engine upgrade. Upstream / pip / download / synthesis / notify all injected; NAS scripts run in local sh (no network)."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.dev import deploy
from gideon.voice import VoiceFail, clips, engine, install, speakflow, upgrade, upstream
from gideon.voice import __main__ as cli
from tests.voicefake import local_nas

ROOT = Path(__file__).resolve().parents[1]
CFG = engine.load()
NOW = datetime(2027, 1, 10, 3, 0, tzinfo=timezone.utc)
REV0, REV1 = "a" * 40, "b" * 40
WEIGHTS, SMALL = b"weights", b'{"model_type": "omnivoice"}'


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def git_sha(b: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()


class Tool:
    """Fake venv / pip / curl: record commands; served = {url suffix: bytes}."""

    def __init__(self, served=None, version="1.0.0", fail=""):
        self.calls, self.served, self.version, self.fail = [], served or {}, version, fail

    def __call__(self, argv, **kw):
        if argv[0] == "ssh":
            return local_nas(argv, **kw)
        self.calls.append(argv)
        line, out = " ".join(argv), ""
        if self.fail and self.fail in line:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        if "venv" in argv:
            p = Path(argv[-1]) / "bin/python"
            p.parent.mkdir(parents=True)
            p.touch()
        elif argv[-1].startswith("mlx-audio=="):
            self.version = argv[-1].split("==")[1]
        elif argv[-1] == "freeze":
            out = f"mlx==0.33.0\nmlx-audio=={self.version}\n"
        elif argv[0].endswith("curl"):
            body = next((b for k, b in self.served.items() if argv[-1].endswith(k)), WEIGHTS)
            Path(argv[argv.index("-o") + 1]).write_bytes(body)
        return subprocess.CompletedProcess(argv, 0, out, "")


class Upstream:
    def __init__(self, versions=("1.0.0",), rev=REV0, files=None, model_type="omnivoice", age_days=30, down=False):
        self.versions, self.rev, self.model_type, self.age, self.down = list(versions), rev, model_type, age_days, down
        self.files = files or {"sub/m.bin": WEIGHTS, "config.json": SMALL}

    def __call__(self, url):
        if self.down:
            raise VoiceFail("unreachable", "cannot read upstream", "upgrade")
        stamp = (NOW - timedelta(days=self.age)).isoformat()
        if url == upstream.PYPI:
            return {"releases": {v: [{"upload_time_iso_8601": stamp}] for v in self.versions}}
        if "/tree/" in url:
            out = [{"type": "file", "path": ".gitattributes", "oid": "x"}, {"type": "file", "path": "README.md", "oid": "x"}]
            for p, b in self.files.items():
                e = {"type": "file", "path": p, "oid": git_sha(b)}
                out.append({**e, "lfs": {"oid": sha(b)}} if p.endswith(".bin") else e)
            return out
        return {"sha": self.rev, "lastModified": stamp, "config": {"model_type": self.model_type}}


class Smoke:
    """Fake selftest + fake synth: bad = {tag or None (the set in use): code}; peak / wrong / checks apply to the new one only (the set in use is always fine)."""

    def __init__(self, bad=None, peak=3.8, wrong="verify_failed", checks=True):
        self.bad, self.peak, self.wrong, self.checks, self.seen = bad or {}, peak, wrong, checks, []

    def selftest(self, cfg, probe=None, tag=None):
        ok = self.checks or tag is None
        return {"ok": ok, "checks": {"offline": ok}}

    def synth(self, req, *, cfg, probe, run, inline, tag, expect=None):
        self.seen.append((tag, expect))
        metrics = {"peak_gb": self.peak if tag else 3.8, "wall_s": 5.0, "leftover": False}
        if tag in self.bad:
            return {"ok": False, "code": self.bad[tag], "message": "not ok", "metrics": metrics}
        if expect is not None:
            return {"ok": False, "code": self.wrong if tag else "verify_failed", "message": "x", "metrics": metrics}
        return {"ok": True, "metrics": metrics, "check": {"heard": "x"}}


class Box:
    """An installed fake engine + recorded notices / filed items / cards."""

    def __init__(self, tmp_path):
        cfg = copy.deepcopy(CFG)
        cfg["engine"] |= {"home": str(tmp_path / "scratch/voice"), "tag": "omni-1.0.0-aaaaaaaa"}
        cfg["profiles"]["dir"] = str(tmp_path / "nas/profiles")
        cfg["models"] = {
            "omnivoice": {"repo": "o/omni", "revision": REV0, "files": {"sub/m.bin": sha(WEIGHTS), "config.json": sha(SMALL)}},
            "whisper": {"repo": "o/whisper", "revision": REV0, "files": {"w.bin": sha(WEIGHTS)}}}
        (tmp_path / "scratch").mkdir(exist_ok=True)
        self.cfg, self.home = cfg, Path(cfg["engine"]["home"])
        self.reqs = tmp_path / "reqs.txt"
        self.reqs.write_text("mlx-audio==1.0.0\n")
        install.build(cfg, run=Tool(served={"config.json": SMALL}), reqs=self.reqs)
        install.switch(cfg, "omni-1.0.0-aaaaaaaa", run=local_nas)
        self.sent, self.filed, self.asked, self.tool = [], [], [], Tool()
        self.send_status, self.ask_status = "succeeded", "succeeded"

    def run(self, up=None, smoke=None, now=NOW, tool=None, **kw):
        smoke = smoke or Smoke()
        self.smoke, self.tool = smoke, tool or Tool(served={"config.json": SMALL})

        def send(title, body, rid):
            self.sent.append((title, body, rid))
            return self.send_status

        def backlog(key, title, acceptance, notes, exclude=()):
            self.filed.append((key, title, acceptance, tuple(exclude)))
            return "bl-12345678"

        def ask(bid, title, body, rid):
            self.asked.append((bid, title, body, rid))
            return self.ask_status
        return upgrade.run(self.cfg, run=self.tool, get=up or Upstream(), synth=smoke.synth, selftest=smoke.selftest,
                           send=send, backlog=backlog, ask=ask, now=now, **kw)

    def current(self) -> str:
        return (self.home / "current").resolve().name

    def mark(self) -> str:
        return clips.engine_tag(self.cfg, local_nas)

    def state(self) -> dict:
        return upgrade.load_state(self.home)

    def engines(self) -> list[str]:
        return sorted(p.name for p in (self.home / "engines").iterdir())


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


OLD, NEW = "omni-1.0.0-aaaaaaaa", "omni-1.0.1-aaaaaaaa"
PATCH = ("1.0.0", "1.0.1")


# ---------- upstream ----------

def test_versions_skip_prereleases_yanked_and_fresh():
    # Red if: installs a pre-release / yanked / hours-old version
    old, new = (NOW - timedelta(days=9)).isoformat(), (NOW - timedelta(days=1)).isoformat()
    data = {"releases": {"0.6.9": [{"upload_time_iso_8601": old}], "0.6.10": [{"upload_time_iso_8601": old}],
                         "0.6.11": [{"upload_time_iso_8601": old, "yanked": True}], "0.6.12": [{"upload_time_iso_8601": new}],
                         "0.7.0rc1": [{"upload_time_iso_8601": old}], "0.6.13": []}}
    assert upstream.mlx_audio_versions(min_age_days=3, now=NOW, get=lambda u: data) == ["0.6.9", "0.6.10"]
    with pytest.raises(VoiceFail):
        upstream.mlx_audio_versions(min_age_days=3, now=NOW, get=lambda u: [])


@pytest.mark.parametrize("current,allowed,want", [
    ("0.6.13", set(), ("0.6.20", "1.1.0")),             # a minor bump of 0.x counts as major too
    ("0.6.13", {"mlx-audio-0.7"}, ("0.7.1", "1.1.0")),  # 0.7 approved: install 0.7, still ask for higher
    ("0.6.13", {"mlx-audio-1"}, ("1.1.0", "")),
    ("1.0.0", set(), ("1.1.0", "")),
])
def test_pick_majors(current, allowed, want):
    # Red if: a major jump installs without asking; an approved major still can't be installed
    assert upstream.pick(current, ["0.6.20", "0.7.1", "1.0.0", "1.1.0"], allowed) == want


def test_model_head_reads_hashes_and_refuses_traversal():
    # Red if: ../ filenames in the weight repo make the download write outside the engine dir; a just-published version is installed
    head = upstream.model_head("o/omni", min_age_days=3, now=NOW, get=Upstream(rev=REV1))
    assert head["revision"] == REV1 and head["tree"] == {"sub/m.bin": {"sha256": sha(WEIGHTS)},
                                                         "config.json": {"git_sha1": git_sha(SMALL)}}
    assert upstream.model_head("o/omni", min_age_days=3, now=NOW, get=Upstream(age_days=1)) is None
    with pytest.raises(VoiceFail):
        upstream.model_head("o/omni", min_age_days=3, now=NOW, get=Upstream(files={"../x.bin": b"1"}))


# ---------- main upgrade path ----------

def test_up_to_date_changes_nothing(box):
    # Red if: reinstalls / notifies with no new version
    res = box.run()
    assert (res["result"], res["candidate"], box.current(), box.engines()) == ("uptodate", None, OLD, [OLD])
    assert not box.sent and not box.asked and not box.tool.calls


def test_new_version_installed_beside_smoked_then_switched(box):
    # Red if: modifies the set in use in place; switches without smoke test; switches without writing the NAS marker (other machines keep playing the old engine's recordings)
    res = box.run(Upstream(PATCH))
    assert (res["result"], box.current(), box.mark()) == ("switched", NEW, NEW)
    assert box.smoke.seen == [(NEW, None), (NEW, CFG["upgrade"]["wrong_text"])]
    assert box.engines() == [OLD, NEW]                  # the old one is still there to roll back
    pip = [c[-1] for c in box.tool.calls if "install" in c]
    assert pip == [str(install.REQS), "mlx-audio==1.0.1"]      # a pinned install has no frozen list: install per the repo's one, only upgrading mlx-audio
    assert any("freeze" in c for c in box.tool.calls) and not any(c[0].endswith("curl") for c in box.tool.calls)
    d = box.home / "engines" / NEW
    assert (d / "models/omnivoice/sub/m.bin").samefile(box.home / "engines" / OLD / "models/omnivoice/sub/m.bin")
    info = engine.engine_info(box.cfg)
    assert (info["mlx_audio"], info["auto"], info["base_tag"], info["from"]) == ("1.0.1", True, OLD, OLD)
    assert [t for t, _, _ in box.sent] == ["语音引擎升级好了"] and "1.0.0 → 1.0.1" in box.sent[0][1]
    assert box.state()["previous"] == OLD
    box.run(Upstream(("1.0.0", "1.0.2")), now=NOW + timedelta(days=1))          # upgrade again: install per the frozen list of the set in use
    assert [c[-1] for c in box.tool.calls if "install" in c] == [str(d / "requirements.txt"), "mlx-audio==1.0.2"]


def test_new_weights_are_downloaded_and_checked(box):
    # Red if: old files used after the weights version changed; installed despite a broken download
    new = b"new-weights"
    up = Upstream(rev=REV1, files={"sub/m.bin": new, "config.json": SMALL})
    res = box.run(up, tool=Tool(served={"sub/m.bin": b"tampered"}))
    assert (res["result"], box.current(), box.engines()) == ("retry", OLD, [OLD])
    res = box.run(up, tool=Tool(served={"sub/m.bin": new}), now=NOW + timedelta(days=1))
    assert res["result"] == "switched" and box.current() == "omni-1.0.0-bbbbbbbb"
    assert (box.home / "current/models/omnivoice/sub/m.bin").read_bytes() == new
    assert (box.home / "engines" / OLD / "models/omnivoice/sub/m.bin").read_bytes() == WEIGHTS


def test_readme_only_revision_is_not_an_upgrade(box):
    # Red if: reinstalls a set when upstream only changed the readme
    assert box.run(Upstream(rev=REV1))["candidate"] is None and box.engines() == [OLD]


@pytest.mark.parametrize("smoke", [
    Smoke(bad={NEW: "verify_failed"}), Smoke(bad={NEW: "engine_error"}), Smoke(peak=5.6),
    Smoke(wrong="bad_request"),          # other text was verified too: the text check of the new version would be useless
])
def test_failed_smoke_keeps_old_and_tells_once(box, smoke):
    # Red if: switches although the smoke test failed; keeps the failed set; doesn't tell Alex; installs and notifies again next day
    up = Upstream(PATCH)
    res = box.run(up, smoke)
    assert (res["result"], box.current(), box.mark(), box.engines()) == ("rejected", OLD, OLD, [OLD])
    assert [t for t, _, _ in box.sent] == ["语音引擎升级没成,还用旧版"]
    assert box.run(up, now=NOW + timedelta(days=1))["result"] == "uptodate" and len(box.sent) == 1
    assert box.run(up, now=NOW + timedelta(days=2), retry=True)["result"] == "switched"


def test_selftest_failure_rejects(box):
    # Red if: synthesizes and switches although the selftest (marker allowlist / offline) failed
    res = box.run(Upstream(PATCH), Smoke(checks=False))
    assert res["result"] == "rejected" and box.current() == OLD
    assert [tag for tag, _ in box.smoke.seen] == [None, None]        # only the set in use was re-checked; nothing synthesized with the new one


@pytest.mark.parametrize("smoke", [Smoke(bad={NEW: "low_memory"}), Smoke(bad={NEW: "verify_failed", None: "verify_failed"}),
                                   Smoke(wrong="low_memory")])
def test_temporary_trouble_retries_then_gives_up(box, smoke):
    # Red if: blacklists the new version forever when memory is tight / NAS down / the old one also fails right now; or retries silently forever
    up = Upstream(PATCH)
    assert [box.run(up, smoke, now=NOW + timedelta(days=i))["result"] for i in range(3)] == ["retry", "retry", "rejected"]
    assert len(box.sent) == 1 and box.current() == OLD


def test_pip_failure_keeps_old(box):
    # Red if: a half engine is left when dependencies fail to install, or the one in use gets broken
    res = box.run(Upstream(PATCH), tool=Tool(fail="mlx-audio==1.0.1"))
    assert (res["result"], box.current(), box.engines()) == ("retry", OLD, [OLD]) and "没装成" in res["why"]


def test_nas_down_at_switch_does_not_switch(box, monkeypatch):
    # Red if: switches although the NAS marker was not written (other machines look up clips by the old tag and play old recordings)
    def down(cfg, tag, run=None):
        raise VoiceFail("nas_unavailable", "marker not written", "clips")
    monkeypatch.setattr(clips, "set_engine_tag", down)
    res = box.run(Upstream(PATCH))
    assert res["result"] == "retry" and box.current() == OLD


def test_combined_failure_tries_each_alone_next_day(box):
    # Red if: two that fail together, so the one that could upgrade alone never does
    new = b"new-weights"
    up = Upstream(PATCH, rev=REV1, files={"sub/m.bin": new, "config.json": SMALL})
    both = "omni-1.0.1-bbbbbbbb"

    def tool():
        return Tool(served={"sub/m.bin": new})
    assert box.run(up, Smoke(bad={both: "verify_failed"}), tool=tool())["candidate"] == both
    res = box.run(up, tool=tool(), now=NOW + timedelta(days=1))
    assert (res["candidate"], res["result"], box.current()) == (NEW, "switched", NEW)


# ---------- major versions ----------

def test_major_asks_once_and_installs_only_after_allow(box):
    # Red if: a major jump installs directly; a card is sent daily; asked again for a patch of the same major; can't install after "做"
    res = box.run(Upstream(("1.0.0", "2.0.0")))
    assert (res["majors"], res["candidate"], box.current()) == (["mlx-audio-2"], None, OLD)
    assert box.filed[0][0] == "mlx-audio-2" and "upgrade --allow mlx-audio-2" in box.filed[0][2]
    assert box.asked[0][0] == "bl-12345678" and "做" in box.asked[0][2]
    box.run(Upstream(("1.0.0", "2.0.0", "2.0.1")), now=NOW + timedelta(days=1))
    assert len(box.asked) == 1
    res = box.run(Upstream(("1.0.0", "2.0.1")), now=NOW + timedelta(days=2), allow="mlx-audio-2")
    assert res["result"] == "switched" and box.current() == "omni-2.0.1-aaaaaaaa"


def test_major_and_patch_same_day(box):
    # Red if: while a major awaits a decision, patches of the same major aren't installed
    res = box.run(Upstream(("1.0.0", "1.0.1", "2.0.0")))
    assert (res["majors"], res["result"], box.current()) == (["mlx-audio-2"], "switched", NEW)


def test_card_not_sent_is_asked_again(box):
    # Red if: recorded as asked although the card was not sent, so Alex never sees it
    box.ask_status = "failed"
    up = Upstream(("1.0.0", "2.0.0"))
    box.run(up)
    box.ask_status = "unknown"
    box.run(up, now=NOW + timedelta(days=1))
    box.run(up, now=NOW + timedelta(days=2))
    assert len(box.asked) == 2                          # unknown = maybe sent, don't resend


@pytest.mark.parametrize("kw", [{"files": {"sub/m.bin": WEIGHTS, "config.json": SMALL, "extra.bin": b"1"}},
                                {"model_type": "omnivoice2", "files": {"sub/m.bin": b"n", "config.json": SMALL}}])
def test_model_structure_change_is_major(box, kw):
    # Red if: a model structure change (more files / type changed) installs as a patch
    res = box.run(Upstream(rev=REV1, **kw))
    assert res["majors"] == ["omnivoice-bbbbbbbb"] and res["candidate"] is None and box.engines() == [OLD]


# ---------- notices / upstream / timer ----------

def test_unsent_notice_is_resent_with_new_request_id(box):
    # Red if: a notice that failed to send is lost; resent with the same request id (the executor only replays the failure)
    box.send_status = "failed"
    box.run(Upstream(PATCH))
    box.send_status = "succeeded"
    assert box.run(Upstream(PATCH), now=NOW + timedelta(hours=1), scheduled=True)["result"] == "not_due"
    assert [r for _, _, r in box.sent] == [f"voice-upgrade-ok-{NEW}", f"voice-upgrade-ok-{NEW}-r1"]
    assert box.state()["notices"] == []


def test_upstream_down_three_days_tells_once(box):
    # Red if: silent forever when upstream is unreachable; or a message every day
    up = Upstream(down=True)
    results = [box.run(up, now=NOW + timedelta(days=i)) for i in range(5)]
    assert all(not r["ok"] and r["result"] == "check_failed" for r in results)
    assert [t for t, _, _ in box.sent] == ["语音引擎查升级连着失败"]


@pytest.mark.parametrize("last,hour,want", [
    ("", 14, True), ("2027-01-10", 3, False), ("2027-01-09", 3, True), ("2027-01-09", 14, False), ("2027-01-08", 14, True),
])
def test_due_once_a_day_in_window(last, hour, want):
    # Red if: runs every hour; occupies the engine in daytime; a missed night waits for the window forever
    assert upgrade.due({"last_day": last}, CFG, NOW.replace(hour=hour)) is want


def test_check_only_and_disabled_touch_nothing(box):
    # Red if: --check also installs / sends cards / writes state; installs a new version while voice is disabled
    res = box.run(Upstream(("1.0.0", "1.0.1", "2.0.0")), check_only=True)
    assert res["candidate"]["tag"] == NEW and res["majors"] and not box.asked and box.engines() == [OLD]
    assert not (box.home / upgrade.STATE).exists()
    (box.home / engine.OFF).touch()
    assert box.run(Upstream(PATCH))["result"] == "disabled" and box.engines() == [OLD]


def test_broken_state_file_stops(box):
    # Red if: a broken state read as empty: abandoned versions reinstalled, asked cards resent
    (box.home / upgrade.STATE).write_text("{")
    with pytest.raises(VoiceFail):
        box.run(Upstream(PATCH))
    assert box.engines() == [OLD]


def test_one_check_at_a_time(box):
    # Red if: the timer tick and a manual run install the same set at once
    with engine.lock(box.home, 1, name=".upgrade.lock"):
        with pytest.raises(VoiceFail) as e:
            box.run()
    assert e.value.code == "busy"


# ---------- switch / rollback / reinstall ----------

def test_missing_nas_mark_is_healed(box):
    # Red if: installed before the marker existed (or NAS restored): other machines keep looking up by the tag pinned in the repo
    clips.set_engine_tag(box.cfg, "", local_nas)
    box.run()
    assert box.mark() == OLD


def test_rollback_and_scheduled_check_does_not_reinstall(box):
    # Red if: reinstalled that night after rolling back
    up = Upstream(PATCH)
    box.run(up)
    assert upgrade.rollback(box.cfg, run=local_nas)["was"] == NEW
    assert (box.current(), box.mark()) == (OLD, OLD)
    assert box.run(up, now=NOW + timedelta(days=1))["candidate"] is None and box.current() == OLD
    with pytest.raises(VoiceFail):
        upgrade.rollback(box.cfg, run=local_nas)


def test_old_auto_engines_pruned_but_pinned_and_previous_kept(box):
    # Red if: each upgrade piles up 3.7GB; or the set to roll back to is deleted
    for i, v in enumerate(("1.0.1", "1.0.2", "1.0.3")):
        box.run(Upstream(("1.0.0", v)), now=NOW + timedelta(days=i))
    assert box.engines() == [OLD, "omni-1.0.2-aaaaaaaa", "omni-1.0.3-aaaaaaaa"]


def test_install_keeps_and_repairs_auto_engine(box, monkeypatch, capsys):
    # Red if: rerunning install swaps the upgraded version back to the old one pinned in the repo
    box.run(Upstream(PATCH))
    weights = box.home / "current/models/whisper/w.bin"
    weights.unlink()
    install.repair(box.cfg, run=Tool())
    assert weights.read_bytes() == WEIGHTS
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(cli.engine, "load", lambda p=None: box.cfg)
    monkeypatch.setattr(cli.hostid, "host_id", lambda: "friday")
    monkeypatch.setattr(cli.install, "repair", lambda cfg: engine.engine_info(cfg))
    monkeypatch.setattr(cli.install, "switch", lambda *a, **k: pytest.fail("swapped back to the old version"))
    assert cli.main(["install"]) == 0 and json.loads(capsys.readouterr().out)["engine"]["tag"] == NEW
    bumped = copy.deepcopy(box.cfg)
    bumped["engine"]["tag"] = "omni-9.0.0-cccccccc"      # the pin in the repo moved: the repo wins
    assert install.kept_auto(bumped) is None


def test_candidate_never_touches_engine_in_use(box):
    # Red if: a candidate tag equal to the one in use deletes and reinstalls in place; pip arguments smuggled in a version number
    cand = {"tag": OLD, "mlx_audio": "1.0.1", "revision": REV0, "tree": None}
    with pytest.raises(VoiceFail):
        install.build_candidate(box.cfg, cand, run=Tool())
    with pytest.raises(VoiceFail):
        install.build_candidate(box.cfg, {**cand, "tag": NEW, "mlx_audio": "1.0.1 --index-url=x"}, run=Tool())
    assert box.current() == OLD and (box.home / "current/engine.json").is_file()


def test_pip_hang_is_reported(box):
    # Red if: pip / download hangs and the upgrade process holds the install lock forever
    def hang(argv, **kw):
        assert kw["timeout"] == install.CALL_TIMEOUT
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    with pytest.raises(VoiceFail) as e:
        install.build_candidate(box.cfg, {"tag": NEW, "mlx_audio": "1.0.1", "revision": REV0, "tree": None}, run=hang)
    assert e.value.code == "timeout" and box.engines() == [OLD]


# ---------- other machines ----------

def test_library_lookup_uses_tag_the_engine_machine_runs(tmp_path):
    # Red if: the engine machine upgraded, the caller repo still pins the old tag -> keeps playing the old engine's recordings
    cfg = copy.deepcopy(CFG)
    cfg["profiles"]["dir"] = str(tmp_path / "voice/profiles")
    d = tmp_path / "voice/profiles/elsa"
    (d / "ref").mkdir(parents=True)
    (d / "ref/1.wav").write_bytes(b"r")
    (d / "profile.json").write_text(json.dumps({"version": "v1"}))
    lib = clips.Library(cfg, None, run=local_nas)
    assert "engine_tag" not in lib.identify("elsa")
    clips.set_engine_tag(cfg, "omni-2.0.0-bbbbbbbb", local_nas)
    assert lib.identify("elsa")["engine_tag"] == "omni-2.0.0-bbbbbbbb"
    keys = []

    class Lib:
        def __init__(self, ident):
            self.ident = ident

        def identify(self, voice):
            return self.ident

        def exact(self, key, spoken):
            keys.append(key["engine_tag"])
    for ident in (lib.identify("elsa"), {"version": "v1", "sha": "a", "disabled": False}):
        flow = speakflow.Flow(cfg, rewriter=None, library=Lib(ident), synth=None)
        flow.exact({"voice_id": "elsa", "segments": [], "spoken": "好", "notes": []})
    assert keys == ["omni-2.0.0-bbbbbbbb", cfg["engine"]["tag"]]
    with pytest.raises(VoiceFail):
        clips.set_engine_tag(cfg, "a; rm -rf /", local_nas)


def test_owner_card_forwarded_from_engine_host(monkeypatch):
    # Red if: notify.owner_decide run directly on friday is rejected by the executor (it is on server only)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{\n"status": "succeeded"\n}', "")
    from gideon import notifyclient
    monkeypatch.setattr(notifyclient, "forward_alias", lambda **kw: "server" if kw["cap_id"] == "notify.owner_decide" else "")
    assert upgrade.ask_owner("bl-12345678", "title", "two\nlines", "rid-1", run=run) == "succeeded"
    assert seen[0][-2] == "server" and "bin/gideon run notify.owner_decide backlog=bl-12345678" in seen[0][-1]


def test_owner_card_wording_can_be_queued(box):
    # Red if: the card title / acceptance has risky words (queue.add refuses, pressing "做" does nothing)
    from gideon.coord import ops
    box.run(Upstream(("1.0.0", "2.0.0")))
    assert not ops.risky_text(box.asked[0][1] + box.filed[0][2])


# ---------- graph / registry ----------

def test_graph_every_edge_and_doc(box):
    # Red if: the graph has unreachable edges; the diagram in the doc differs from the code
    smoke = Smoke()
    paths = []

    def go(up, **over):
        data = upgrade.load_state(box.home)
        data["rejected"], data["asked"] = {}, {}
        flow = upgrade.Upgrade(box.cfg, data, get=up, now=NOW, run=local_nas, synth=smoke.synth, selftest=smoke.selftest,
                               send=lambda *a: "succeeded", backlog=lambda *a: "bl-1", ask=lambda *a: "succeeded",
                               build=over.get("build", lambda *a, **k: None),
                               switch=over.get("switch", lambda cfg, tag, run=None: {"tag": tag}))
        app = flow.build_graph()
        paths.append(FG.trace(app, {"why": ""})[1])
        return app

    def boom(*a, **k):
        raise VoiceFail("engine_error", "x", "install")
    patch, major = Upstream(PATCH), Upstream(("1.0.0", "2.0.0"))
    app = go(Upstream())
    go(patch)
    go(major)
    go(Upstream(("1.0.0", "1.0.1", "2.0.0")))
    go(patch, build=boom)
    go(patch, switch=boom)
    smoke.bad = {NEW: "verify_failed"}
    go(patch)
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, ROOT / "docs/design/voice-upgrade.md", "voice-upgrade") is None


def test_scheduled_on_friday():
    # Red if: the timer is not registered / on the wrong machine / the entry file is missing
    sv = next(s for s in deploy.load_services(ROOT) if s.id == "voice-upgrade")
    assert (sv.host, sv.owner, sv.kind) == ("friday", "gideon-dev", "launchd")
    assert (ROOT / sv.command.split()[-1]).is_file()


# ---------- review round 1 ----------

def test_new_packages_only_run_without_network(box, monkeypatch):
    # Red if: pip check / freeze starts the new env's Python outside the sandbox (a .pth in a new wheel runs at startup); same when repair auto-installs the engine
    monkeypatch.setattr(install.sys, "platform", "darwin")
    box.run(Upstream(PATCH))
    pythons = [c for c in box.tool.calls if any(str(x).endswith(f"{NEW}/venv/bin/python") for x in c)]
    bare = [c for c in pythons if c[0] != engine.SANDBOX and "install" not in c]
    assert pythons and not bare, bare
    assert {c[-1] for c in pythons if c[0] == engine.SANDBOX} >= {"check", "freeze", install.IMPORTS}
    tool = Tool()
    install.repair(box.cfg, run=tool)
    assert tool.calls and all(c[0] == engine.SANDBOX for c in tool.calls)


def test_candidate_reads_current_under_the_install_lock(box, monkeypatch):
    # Red if: current is read before the lock; another install just switched to the same-named set, and the one in use is deleted from the stale snapshot
    real = engine.lock

    def switched_meanwhile(home, wait, **kw):
        if kw.get("name") == install.LOCK["name"]:
            (box.home / "engines" / NEW).mkdir()
            for f in ("engine.json", "venv"):
                (box.home / "engines" / NEW / f).symlink_to(box.home / "engines" / OLD / f)
            (box.home / "current").unlink()
            (box.home / "current").symlink_to(f"engines/{NEW}")
        return real(home, wait, **kw)
    monkeypatch.setattr(engine, "lock", switched_meanwhile)
    with pytest.raises(VoiceFail) as e:
        install.build_candidate(box.cfg, {"tag": NEW, "mlx_audio": "1.0.1", "revision": REV0, "tree": None}, run=Tool())
    assert e.value.code == "bad_request" and box.current() == NEW and (box.home / "current/engine.json").is_file()


def test_nas_mark_written_but_readback_lost_is_restored(box):
    # Red if: the NAS marker is already the new version and the readback disconnects -> this machine still on old, others look up by new
    box.run(Upstream(PATCH))
    lost = []

    def flaky(argv, **kw):
        r = local_nas(argv, **kw)
        if "mv -f" in argv[-1] and not lost:
            lost.append(1)
            return subprocess.CompletedProcess(argv, 255, b"", b"")
        return r
    with pytest.raises(VoiceFail):
        install.switch(box.cfg, OLD, run=flaky)
    assert (box.current(), box.mark()) == (NEW, NEW)


def test_auto_engine_with_broken_venv_is_repaired_not_replaced(box):
    # Red if: python in the venv is lost and kept_auto doesn't recognize it -> rerunning install restores the repo-pinned old one; repair never rebuilds either
    box.run(Upstream(PATCH))
    (box.home / "current/venv/bin/python").unlink()
    assert install.kept_auto(box.cfg)["tag"] == NEW
    install.repair(box.cfg, run=Tool())
    assert (box.current(), (box.home / "current/venv/bin/python").exists()) == (NEW, True)


def test_unreadable_nas_mark_stops_reuse(tmp_path):
    # Red if: the marker exists but is unreadable, falling back to the repo-pinned tag and playing old recordings
    cfg = copy.deepcopy(CFG)
    cfg["profiles"]["dir"] = str(tmp_path / "voice/profiles")
    d = tmp_path / "voice/profiles/elsa"
    (d / "ref").mkdir(parents=True)
    (d / "ref/1.wav").write_bytes(b"r")
    (d / "profile.json").write_text(json.dumps({"version": "v1"}))
    (tmp_path / "voice/engine.tag").mkdir()            # cat on a directory = read failure
    assert clips.Library(cfg, None, run=local_nas).identify("elsa") is None


def test_previous_is_on_disk_before_old_engines_are_pruned(box, monkeypatch):
    # Red if: saved only after old engines are cleaned; killed midway, the rollback pointer points at a deleted set
    seen = []
    monkeypatch.setattr(install, "prune", lambda cfg, keep: seen.append(box.state().get("previous")) or [])
    box.run(Upstream(PATCH))
    assert seen == [OLD]


def test_failed_card_gets_new_request_id(box):
    # Red if: with a fixed request id, after one failed card the executor only replays the failure and the card never goes out
    box.ask_status = "failed"
    up = Upstream(("1.0.0", "2.0.0"))
    box.run(up)
    box.run(up, now=NOW + timedelta(days=1))
    box.run(up, now=NOW + timedelta(days=2))
    # ask again with the old id first (a mere disconnect reads back as sent), switch ids only if it fails again
    assert [a[3].removeprefix("voice-upgrade-ask-mlx-audio-2") for a in box.asked] == ["", "", "-r1"]


def test_each_structure_change_gets_its_own_ticket(box):
    # Red if: structure changes of two different versions merge into one item, and pressing one card dispatches the unapproved one
    box.run(Upstream(rev=REV1, files={"sub/m.bin": WEIGHTS, "config.json": SMALL, "extra.bin": b"1"}))
    box.run(Upstream(rev="c" * 40, files={"sub/m.bin": WEIGHTS, "config.json": SMALL, "more.bin": b"1"}),
            now=NOW + timedelta(days=1))
    (first, second) = box.filed
    assert first[1] != second[1] and "cccccccc" in second[1]
    assert first[3] == () and second[3] == ("bl-12345678",)         # an already asked item must not be merged into


def test_missing_model_type_asks_first(box):
    # Red if: upstream gives no model type and config.json changed, switched as a patch
    res = box.run(Upstream(rev=REV1, model_type="", files={"sub/m.bin": WEIGHTS, "config.json": b'{"model_type": "x"}'}))
    assert res["majors"] == ["omnivoice-bbbbbbbb"] and res["candidate"] is None


def test_allow_keeps_rollback_record(box):
    # Red if: approving a major also unblocks the manually rolled back version
    up = Upstream(PATCH)
    box.run(up)
    upgrade.rollback(box.cfg, run=local_nas)
    res = box.run(up, now=NOW + timedelta(days=1), allow="mlx-audio-9")
    assert res["candidate"] is None and box.current() == OLD
    assert box.run(up, now=NOW + timedelta(days=2), retry=True)["result"] == "switched"


def test_rollback_also_blocks_each_half(box):
    # Red if: after rolling back a two-part upgrade, one of them is installed again that night
    new = b"new-weights"
    up = Upstream(PATCH, rev=REV1, files={"sub/m.bin": new, "config.json": SMALL})
    assert box.run(up, tool=Tool(served={"sub/m.bin": new}))["result"] == "switched"
    upgrade.rollback(box.cfg, run=local_nas)
    assert box.run(up, now=NOW + timedelta(days=1))["candidate"] is None and box.current() == OLD


def test_versions_need_every_file_old_and_kept(box):
    # Red if: the sdist being old enough counts, while pip actually installs a just-uploaded (or yanked) wheel
    old, new = (NOW - timedelta(days=9)).isoformat(), (NOW - timedelta(days=1)).isoformat()
    data = {"releases": {"1.0.0": [{"upload_time_iso_8601": old}],
                         "1.0.1": [{"upload_time_iso_8601": old}, {"upload_time_iso_8601": new}],
                         "1.0.2": [{"upload_time_iso_8601": old}, {"upload_time_iso_8601": old, "yanked": True}]}}
    assert upstream.mlx_audio_versions(min_age_days=3, now=NOW, get=lambda u: data) == ["1.0.0"]


def test_owner_card_capability_is_quoted(monkeypatch):
    # Red if: the capability name is spliced raw into the remote shell
    from gideon import notifyclient
    seen = []
    notifyclient.push_via_server("server", {}, "r", cap_id="x; id",
                                 run=lambda argv, **kw: seen.append(argv[-1]) or subprocess.CompletedProcess(argv, 0, "{}", ""))
    assert "bin/gideon run 'x; id' " in seen[0]


# ---------- review round 2 ----------

def test_networked_pip_never_loads_installed_startup_code(box):
    # Red if: the networked pip step starts the venv's Python as usual and .pth startup code in installed packages can go online
    box.run(Upstream(PATCH))
    pips = [c for c in box.tool.calls if "install" in c]
    assert pips and all(c[1:4] == ["-S", "-c", install.PIP_NO_SITE] for c in pips)


def test_model_changed_between_plan_and_lock_is_refused(box):
    # Red if: a component-only candidate reuses just-swapped model files while engine.json records the planned version
    with pytest.raises(VoiceFail) as e:
        install.build_candidate(box.cfg, {"tag": NEW, "mlx_audio": "1.0.1", "revision": REV1, "tree": None}, run=Tool())
    assert e.value.code == "busy" and box.engines() == [OLD]


def test_previous_is_saved_before_switching(box, monkeypatch):
    # Red if: saved only after switching, killed in between leaves no rollback pointer; a failed switch also loses the old pointer
    real, seen = install.switch, []

    def switch(cfg, tag, run=None):
        seen.append(box.state().get("previous"))
        return real(cfg, tag, run=run)
    data = upgrade.load_state(box.home)
    data["previous"] = "older"

    def boom(*a, **k):
        raise VoiceFail("nas_unavailable", "x", "clips")
    flow = upgrade.Upgrade(box.cfg, data, run=local_nas, switch=boom)
    state = {"candidate": {"tag": NEW, "mlx_audio": "1.0.1", "revision": REV0}, "current": {"tag": OLD}}
    assert flow.swap(state)["why"] and box.state()["previous"] == "older"
    monkeypatch.setattr(upgrade.install, "prune", lambda *a: [])
    box.run(Upstream(PATCH))
    box.run(Upstream(("1.0.0", "1.0.2")), now=NOW + timedelta(days=1))
    assert box.state()["previous"] == NEW
    data = upgrade.load_state(box.home)
    flow = upgrade.Upgrade(box.cfg, data, run=local_nas, switch=switch)
    flow.swap({"candidate": {"tag": OLD, "mlx_audio": "1.0.0", "revision": REV0},
               "current": {"tag": "omni-1.0.2-aaaaaaaa", "mlx_audio": "1.0.2", "model_revision": REV0}})
    assert seen == ["omni-1.0.2-aaaaaaaa"]


def test_hourly_beat_heals_nas_mark(box):
    # Red if: marker and set in use differ (the compensating write failed too) and it is only fixed tomorrow night
    box.run(Upstream(PATCH), scheduled=True, now=NOW)
    clips.set_engine_tag(box.cfg, OLD, local_nas)
    assert box.run(scheduled=True, now=NOW + timedelta(hours=1))["result"] == "not_due"
    assert box.mark() == box.current() == NEW


@pytest.mark.parametrize("content", ["", " \n"])
def test_empty_nas_mark_stops_reuse(tmp_path, content):
    # Red if: an empty marker falls back to the repo-pinned tag
    cfg = copy.deepcopy(CFG)
    cfg["profiles"]["dir"] = str(tmp_path / "voice/profiles")
    d = tmp_path / "voice/profiles/elsa"
    (d / "ref").mkdir(parents=True)
    (d / "ref/1.wav").write_bytes(b"r")
    (d / "profile.json").write_text(json.dumps({"version": "v1"}))
    (tmp_path / "voice/engine.tag").write_text(content)
    assert clips.Library(cfg, None, run=local_nas).identify("elsa") is None


def test_broken_local_model_config_asks_first(box):
    # Red if: local config.json unreadable and upstream gives no type, upgraded as unchanged
    (box.home / "current/models/omnivoice/config.json").write_bytes(b"{")
    res = box.run(Upstream(rev=REV1, model_type="", files={"sub/m.bin": b"n", "config.json": SMALL}))
    assert res["majors"] == ["omnivoice-bbbbbbbb"] and res["candidate"] is None
