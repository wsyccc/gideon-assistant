# -*- coding: utf-8 -*-
"""Local speech synthesis engine. No model is loaded: the engine process is a fake worker, ssh / memory readings are injected; real-model evidence is in the docs under "实测"."""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from gideon.voice import VoiceFail, client, director, engine, guard, install, profiles, textcheck, wavpost
from tests.voicefake import local_nas
from gideon.voice import __main__ as cli

# Chinese by design: speech text, mood text and recognition samples are Chinese input.
ROOT = Path(__file__).resolve().parents[1]
CFG = engine.load()
PROFILE = {
    "voice_id": "elsa", "version": "v1", "ref_texts": {"1": "一号录音。", "2": "二号录音。", "6": "六号录音。"},
    "defaults": {"num_steps": 48, "duration_scale_speaker": 1.22},
    "eq": {"highpass_hz": 70, "low_boost_lp_hz": 260, "low_boost_gain": 0.22, "high_tame_hp_hz": 6500, "high_tame_gain": 0.26},
    "loudness": {"target_rms": 0.22, "peak_max": 0.95, "tanh_drive": 1.1},
    "presets": {"warm": {"ref_ids": [6, 1], "duration_scale": 1.07, "guidance_scale": 1.35, "class_temperature": 0.5},
                "reminder": {"ref_ids": [2, 1], "duration_scale": 1.24, "seed": 7}},
    "bedtime_preset": {"ref_ids": [6, 1], "duration_scale": 1.28, "guidance_scale": 1.18, "peak_target": 0.52},
}


def one(**sheet) -> dict:
    p = director.plan(PROFILE, {"text": "外面下雨啦。", **sheet})
    return {**p["segments"][0], "notes": p["notes"]}


# ---------- director sheet ----------

def test_text_cleaning_keeps_native_tags_drops_invented_ones():
    # Red if: an invented [whisper] / control token reaches the model (read aloud as English, or truncates the prompt); native tags get deleted by mistake
    n: list[str] = []
    s = director.clean_text("[sigh] 好累,[whisper]睡吧<|text_end|>.[giggle", n)
    assert s == "[sigh] 好累，睡吧。"
    assert "removed an unknown tag" in n
    assert len(director.TAGS) == 13


def test_punctuation_full_width_but_times_and_decimals_kept():
    # Red if: ASCII commas are not made full-width, or the symbols in 16:20 / 3.5 get replaced too
    assert director.clean_text("16:20出门,带3.5升水!好吗?嗯...", []) == "16:20出门，带3.5升水！好吗？嗯……"


def test_sheet_values_clamped_and_non_numbers_ignored():
    # Red if: an out-of-range value from the model reaches the engine as is (class_temperature=0 is a greedy-decoding trap), or NaN / string / bool crashes synthesis
    s = one(duration_scale=9, guidance_scale=0.1, class_temperature=0.0, t_shift=float("nan"))
    assert (s["duration_scale"], s["guidance_scale"], s["class_temperature"], s["t_shift"]) == (1.28, 1.18, 0.42, 0.15)
    assert one(guidance_scale="高", class_temperature=True)["guidance_scale"] == 1.35
    assert any("out of range" in x for x in s["notes"])


def test_instruct_and_unknown_fields_never_reach_the_plan():
    # Red if: the upstream can describe the voice in free text (ignored with reference audio, and it degrades the voice)
    p = director.plan(PROFILE, {"text": "你好。", "instruct": "whisper softly", "noise": 1})
    assert "whisper" not in json.dumps(p) and "noise" not in p["segments"][0]
    assert p["notes"] == ["unknown field in the director sheet, ignored"]


def test_speaker_tempo_replaces_headphone_tempo_only():
    # Red if: elsa falls back to 1.07 (too fast on the speaker), or the 1.24 already tuned for the speaker changes too
    assert one()["duration_scale"] == 1.22
    assert one(mood="reminder")["duration_scale"] == 1.24
    assert one(duration_scale=1.1)["duration_scale"] == 1.1


def test_laughter_dropped_at_slow_tempo():
    # Red if: slow speed keeps [laughter] (it drags into two silly laughs)
    assert one(text="[laughter]开饭啦！")["text"] == "开饭啦！"
    assert "[laughter]" in one(text="[laughter]开饭啦！", duration_scale=1.05)["text"]


def test_mood_fallback_and_bedtime():
    # Red if: a mood the profile lacks raises; the bedtime mood misses the timbre from the trial script or is as loud as daytime
    s = one(mood="notice")
    assert s["mood"] == "reminder" and s["seed"] == 7
    assert one(mood="乱写")["mood"] == "warm"
    b = one(mood="bedtime")
    assert b["eq"]["target_rms"] == 0.14 and b["eq"]["peak_target"] == 0.52 and b["eq"]["high_tame_hp_hz"] == 5000
    p = copy.deepcopy(PROFILE)
    p["bedtime_preset"]["eq"] = {"high_tame_hp_hz": 7000}
    assert director.plan(p, {"text": "晚安。", "mood": "bedtime"})["segments"][0]["eq"]["high_tame_hp_hz"] == 7000


def test_ref_ids_only_from_profile():
    # Red if: the upstream can name recordings not in the profile (the two announcer-style clips 5 / 7 are not in the elsa profile)
    assert one(ref_ids=[1, 2])["ref_ids"] == ["1", "2"]
    assert one(ref_ids=[5, 7])["ref_ids"] == ["6", "1"]
    assert one(ref_ids=["../../x"])["ref_ids"] == ["6", "1"]
    bad = copy.deepcopy(PROFILE)
    bad["presets"]["warm"]["ref_ids"] = [9]
    with pytest.raises(VoiceFail) as e:
        director.plan(bad, {"text": "你好。"})
    assert e.value.code == "profile_bad"


def test_estimate_text_and_lead_trim_flag():
    # Red if: duration estimate counts English tags by letters; speech starting with "诶，" gets trimmed as noise
    s = one(text="[surprise-wa]下雪啦！")
    assert s["estimate_text"] == "啊下雪啦！" and s["trim_lead"] is True
    assert one(text="诶，想吃什么呀？")["trim_lead"] is False


def test_segments_split_moods_and_limits():
    # Red if: segments across moods are lost; empty / too long is not rejected
    p = director.plan(PROFILE, {"pause_s": 5, "segments": [{"text": "[sigh]开饭啦！"}, {"text": "想喝汤吗？", "mood": "reminder"}]})
    assert [s["mood"] for s in p["segments"]] == ["warm", "reminder"] and p["pause_s"] == 0.35
    assert p["text"] == "开饭啦！ 想喝汤吗？"
    assert textcheck.norm(director.plan(PROFILE, {"segments": [{"text": "还剩3"}, {"text": "5点走"}]})["text"]) == "还剩三 五点走"
    for bad in ({"text": ""}, {"text": "[sigh]……"}, {"text": 3}, {"text": "字" * 121}, {"segments": []}, {"segments": "x"},
                {"segments": [{"text": "好。"}] * 7}, {"segments": [{"text": "字" * 100}] * 3},
                {"segments": [{"text": "好" + "[sigh]" * 100}] * 3}):
        with pytest.raises(VoiceFail) as e:
            director.plan(PROFILE, bad)
        assert e.value.code == "bad_request"


# ---------- text check ----------

@pytest.mark.parametrize("a,b", [
    ("四点二十要去上课啦", "4点20分要去上课了"), ("下午两点半", "下午2:30"), ("晚上八点整", "晚上8:00"), ("九点零五", "9:05"),
    ("二零二六年十二月二十六号", "2026年12月26号"), ("还有十五分钟", "还有15分钟"), ("百分之二十", "20%"), ("一百零五块", "105块"),
    ("三点五升", "3.5升"), ("一万两千步", "12,000步"), ("慢点儿", "慢点"), ("[sigh]好累。", "好累"),
    ("起床咯！", "起床了"), ("出门喽", "出门啰"), ("好嘞", "好哇"),
])
def test_norm_equates_same_reading(a, b):
    # Red if: two spellings of one number count as a misread
    assert textcheck.norm(a) == textcheck.norm(b)


def j(want: str, heard: str, wp: str, hp: str) -> dict:
    return textcheck.judge(textcheck.norm(want), textcheck.norm(heard), wp.split(), hp.split())


def test_judge_accepts_homophones_rejects_changes():
    # Red if: homophones count as errors; a changed number / negation / missing or extra character passes
    assert j("洛洛出门", "落落出门", "luo luo chu men", "luo luo chu men")["ok"]
    assert not j("三点出门", "四点出门", "san dian chu men", "si dian chu men")["ok"]
    assert "negations: 别→none" in j("别带伞", "得带伞", "bie dai san", "dei dai san")["diffs"]
    assert not j("带伞出门", "带伞", "dai san chu men", "dai san")["ok"]
    assert not j("带伞", "嘿嘿带伞", "dai san", "hei hei dai san")["ok"]
    assert not j("带伞", "", "dai san", "")["ok"]
    # 十 / 是 share pinyin: only the number comparison catches it
    assert not j("是二", "十二", "shi er", "shi er")["ok"]


def test_judge_keeps_minus_sign_and_real_words():
    # Red if: -5 degrees read as 5 passes; characters inside 儿科 / 了解 / 女儿 are dropped as particles
    assert textcheck.norm("今天-5度") == textcheck.norm("今天负五度") != textcheck.norm("今天5度")
    assert "负" not in textcheck.norm("3-5天")
    assert not j("负五度", "五度", "fu wu du", "wu du")["ok"]
    assert not j("去儿科。", "去科", "qu er ke", "qu ke")["ok"]
    assert not j("先了解一下", "先解一下", "xian liao jie yi xia", "xian jie yi xia")["ok"]
    assert not j("接女儿。", "接女", "jie nv er", "jie nv")["ok"]
    # an extra or swapped particle mid-clause in recognition: still correct
    assert j("下雨啦，带伞", "下雨了带伞", "xia yu dai san", "xia yu le dai san")["ok"]
    assert j("好了我们走", "好啦我们走", "hao le wo men zou", "hao la wo men zou")["ok"]


def test_judge_latin_name_must_sound_alike():
    # Red if: anything said where the English name goes (赶紧) passes
    assert not j("Mia起床", "赶紧起床", "mia qi chuang", "gan jin qi chuang")["ok"]
    assert j("Elsa来啦", "艾尔莎来了", "elsa lai", "ai er sha lai")["ok"]


def test_judge_latin_names_are_unsure_not_wrong():
    # Red if: an English name recognized as a Chinese transliteration counts as misread, or that excuse also passes a wrong neighbour
    r = j("Mia起床", "米娅起床", "mia qi chuang", "mi ya qi chuang")
    assert r["ok"] and r["unsure"] == ["mia→mi ya"]
    assert not j("Mia起床", "起床", "mia qi chuang", "qi chuang")["ok"]
    assert not j("Mia起床", "米娅下床", "mia qi chuang", "mi ya xia chuang")["ok"]


def test_judge_tones_latin_words_and_decimals():
    # Red if: dropping tones makes 买车 equal 卖车; Turn on read as Turn off passes; 03.5 equals 035
    seen = {}

    def lazy(s, **kw):
        seen.update(kw)
        return [s]
    textcheck.pinyin("买", lazy, "TONE3")
    assert seen["style"] == "TONE3" and seen["neutral_tone_with_five"] is True
    assert not j("去买车", "去卖车", "qu4 mai3 che1", "qu4 mai4 che1")["ok"]
    assert not j("Turn on", "Turn off", "turn on", "turn off")["ok"]
    assert j("Elsa来啦", "艾尔莎来了", "elsa lai2", "ai4 er3 sha1 lai2")["ok"]
    assert textcheck.norm("03.5") != textcheck.norm("035")


def test_profile_peak_is_a_ceiling_and_huge_numbers_are_ignored():
    # Red if: upstream raises the bedtime peak from 0.52 to 0.95; a huge integer makes isfinite raise
    s = one(mood="bedtime", eq={"peak_target": 0.95})
    assert s["eq"]["peak_target"] == 0.52
    assert one(mood="bedtime", eq={"peak_target": 0.45})["eq"]["peak_target"] == 0.45
    assert director.number(10**400) is None
    assert client.speak({"text": "x", "timeout_s": 10**400}, cfg=CFG, host="server",
                        run=lambda a, **k: subprocess.CompletedProcess(a, 255, "", ""))["code"] == "unreachable"


# ---------- post-processing criteria ----------

def test_lead_pulse_cut_only_when_isolated():
    # Red if: an isolated leading "啊" is not cut, or a normal opening / longer first character is cut
    q, v = -90.0, -20.0
    assert wavpost.lead_cut_frames([q] * 2 + [v] * 8 + [q] * 12 + [v] * 100) == 19
    assert wavpost.lead_cut_frames([q] * 5 + [v] * 100) == 0
    assert wavpost.lead_cut_frames([v] * 25 + [q] * 12 + [v] * 100) == 0          # 0.25 s = a real word
    assert wavpost.lead_cut_frames([v] * 8 + [q] * 3 + [v] * 100) == 0            # silence too short = spoken continuously
    assert wavpost.lead_cut_frames([q] * 100) == 0 and wavpost.lead_cut_frames([]) == 0


def test_tail_pad_fills_missing_silence():
    # Red if: a reference recording without trailing silence is not padded (every sentence starts with "啊")
    assert wavpost.tail_pad_s([-20.0] * 50, 0.25) == 0.25
    assert wavpost.tail_pad_s([-20.0] * 50 + [-70.0] * 30, 0.25) == 0.0
    assert abs(wavpost.tail_pad_s([-20.0] * 50 + [-70.0] * 10, 0.25) - 0.15) < 1e-9


# ---------- watchdog ----------

class Probe:
    def __init__(self, free=(40,), swap=(0,), foot=0.1):
        self.free, self.swap, self.foot, self.asked = list(free), list(swap), foot, 0

    def free_pct(self):
        self.asked += 1
        return self.free.pop(0) if len(self.free) > 1 else self.free[0]

    def swapouts(self):
        return self.swap.pop(0) if len(self.swap) > 1 else self.swap[0]

    def footprint_gb(self, pid):
        return self.foot, self.foot


LIM = {**CFG["limits"]}


class Slow(Probe):
    """One look takes 1 s: the process exits during it and the deadline passes too."""

    def footprint_gb(self, pid):
        time.sleep(1.0)
        return 0.1, 0.1


def job(tmp_path, code: str, probe=None, secs=10.0, metrics=None):
    return guard.run_job([sys.executable, "-I", "-c", code], tmp_path, "synth", probe=probe or Probe(), limits=LIM,
                         deadline=time.monotonic() + secs, env={}, metrics=metrics if metrics is not None else {})


def test_run_job_returns_last_json_line(tmp_path):
    # Red if: what the model library prints to stdout leaks into the result
    m: dict = {}
    assert job(tmp_path, "print('Loading...'); print('{\"a\": 1}')", metrics=m) == {"a": 1}
    assert m["synth"]["leftover"] is False and m["synth"]["rc"] == 0


def test_low_memory_never_starts(tmp_path):
    # Red if: the model is started without enough free memory
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, f"open({str(tmp_path / 'ran')!r}, 'w')", Probe(free=[19]))
    assert e.value.code == "low_memory" and not (tmp_path / "ran").exists()


@pytest.mark.parametrize("probe,secs,code", [
    (Probe(), 0.4, "timeout"), (Probe(free=[40, 11]), 10, "mem_guard"), (Probe(foot=7.0), 10, "mem_guard"),
    (Probe(swap=[0, 5000]), 10, "mem_guard")])
def test_over_limit_kills_whole_group(tmp_path, probe, secs, code):
    # Red if: not stopped on timeout / memory limit, or only the parent is stopped and grandchildren remain
    kid = tmp_path / "kid"
    src = (f"import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
           f"open({str(kid)!r}, 'w').write(str(p.pid)); time.sleep(60)")
    m: dict = {}
    t = time.monotonic()
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, src, probe, secs, m)
    assert e.value.code == code and time.monotonic() - t < 8
    assert m["synth"]["leftover"] is False
    if kid.exists():
        assert subprocess.run(["ps", "-p", kid.read_text()], capture_output=True).returncode != 0


def test_finishing_past_deadline_is_timeout(tmp_path):
    # Red if: it exits past the deadline between two looks and is still delivered as success
    with pytest.raises(VoiceFail) as e:
        guard.run_job([sys.executable, "-I", "-c", "print('{}')"], tmp_path, "asr", probe=Slow(), limits=LIM,
                      deadline=time.monotonic() + 0.5, env={}, metrics={})
    assert e.value.code == "timeout"


def test_crash_and_garbage_are_engine_error(tmp_path):
    # Red if: a crash / no JSON counts as success
    for src in ("raise RuntimeError('boom')", "print('hi')", "pass"):
        with pytest.raises(VoiceFail) as e:
            job(tmp_path, src)
        assert e.value.code == "engine_error"


def test_swapouts_between_samples_still_fail(tmp_path):
    # Red if: it exits between two looks and a swap-out overrun is only recorded in metrics while reporting success
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, "print('{}')", Probe(swap=[0, 0, 5000]))      # no growth at start or midway; only seen after exit
    assert e.value.code == "mem_guard"


# ---------- voice profiles ----------

def voice_files(prof=PROFILE) -> dict[str, bytes]:
    return {"profile.json": json.dumps(prof).encode(), **{f"ref/{i}.wav": f"wav{i}".encode() for i in prof["ref_texts"]}}


class Nas:
    """Fake NAS: files = {voice: {file: bytes}}; down=True means unreachable."""

    def __init__(self, files, down=False, corrupt=False):
        self.files, self.down, self.corrupt, self.calls = files, down, corrupt, []

    def __call__(self, argv, **kw):
        assert argv[0] == "ssh" and argv[-2] == "nas"
        script = argv[-1]
        self.calls.append(script)
        if self.down:
            return subprocess.CompletedProcess(argv, 255, b"", b"")
        if script.startswith("tar"):
            voice = script.split("-C ")[1].split()[0].rsplit("/", 1)[1]
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as t:
                for n, b in self.files[voice].items():
                    b = b + b"x" if self.corrupt else b
                    ti = tarfile.TarInfo(n)
                    ti.size = len(b)
                    t.addfile(ti, io.BytesIO(b))
            return subprocess.CompletedProcess(argv, 0, buf.getvalue(), b"")
        voice = re.search(r"; cd (\S+) \|\|", script).group(1)
        if voice not in self.files:
            return subprocess.CompletedProcess(argv, profiles.GONE, b"", b"")
        out = "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in self.files[voice].items())
        return subprocess.CompletedProcess(argv, 0, out.encode(), b"")


def test_profile_sync_pulls_once_follows_changes_and_deletes(tmp_path):
    # Red if: it re-pulls every time; keeps the old copy after the NAS changes; keeps the voice after the NAS deletes it
    nas = Nas({"elsa": voice_files()})
    a = profiles.sync(CFG, tmp_path, "elsa", nas)
    assert a["source"] == "nas" and (tmp_path / "profiles/elsa/ref/6.wav").read_bytes() == b"wav6"
    assert (tmp_path / "profiles/elsa/ref/6.wav").stat().st_mode & 0o077 == 0
    n = len(nas.calls)
    assert profiles.sync(CFG, tmp_path, "elsa", nas)["sha"] == a["sha"] and len(nas.calls) == n + 1
    nas.files["elsa"]["ref/6.wav"] = b"new"
    assert profiles.sync(CFG, tmp_path, "elsa", nas)["sha"] != a["sha"]
    del nas.files["elsa"]
    with pytest.raises(VoiceFail) as e:
        profiles.sync(CFG, tmp_path, "elsa", nas)
    assert e.value.code == "profile_missing" and not (tmp_path / "profiles/elsa").exists()


def test_profile_offline_uses_cache_or_fails(tmp_path):
    # Red if: synthesis fails once the NAS is down, or no clear failure without a cache
    with pytest.raises(VoiceFail) as e:
        profiles.sync(CFG, tmp_path, "elsa", Nas({}, down=True))
    assert e.value.code == "nas_unavailable"
    profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": voice_files()}))
    assert profiles.sync(CFG, tmp_path, "elsa", Nas({}, down=True))["source"] == "cache"


def test_profile_corrupt_pull_keeps_old_and_bad_names_rejected(tmp_path):
    # Red if: a half-pulled / modified recording replaces a good cache; a voice name can form another path
    profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": voice_files()}))
    newer = {**voice_files(), "ref/1.wav": b"changed"}
    with pytest.raises(VoiceFail):
        profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": newer}, corrupt=True))
    good = Nas({"elsa": newer})

    def dropped(argv, **kw):                     # checksum lookup worked, the pull broke: use the old cache
        return subprocess.CompletedProcess(argv, 255, b"", b"") if argv[-1].startswith("tar") else good(argv, **kw)
    assert profiles.sync(CFG, tmp_path, "elsa", dropped)["source"] == "cache"
    with pytest.raises(VoiceFail):
        profiles.sync(CFG, tmp_path / "empty", "elsa", dropped) if (tmp_path / "empty").mkdir() is None else None
    assert (tmp_path / "profiles/elsa/ref/1.wav").read_bytes() == b"wav1"
    for bad in ("../x", "a b", "", "Elsa", None, "x;rm"):
        with pytest.raises(VoiceFail) as e:
            profiles.sync(CFG, tmp_path, bad, Nas({}))
        assert e.value.code == "bad_request"


def test_profile_keys_cannot_leave_cache_and_scripts_are_safe(tmp_path):
    # Red if: ref_texts keys with paths read WAVs outside the cache; profile pull is unbounded; an inaccessible directory (permissions) is taken as deleted and the cache wiped
    nas = Nas({"elsa": voice_files()})
    profiles.sync(CFG, tmp_path, "elsa", nas)
    assert f"| head -c {profiles.MAX_BYTES + 1}" in nas.calls[1]
    assert f"[ -e elsa ] || exit {profiles.GONE}; cd elsa || exit {profiles.NO_ENTER}" in nas.calls[0]

    def denied(argv, **kw):
        return subprocess.CompletedProcess(argv, profiles.NO_ENTER, b"", b"")
    assert profiles.sync(CFG, tmp_path, "elsa", denied)["source"] == "cache"
    (tmp_path / "x.wav").write_bytes(b"x")
    for texts in ({"../../../x": "甲。"}, {"1": 5}):
        bad = {**PROFILE, "ref_texts": texts}
        with pytest.raises(VoiceFail) as e:
            profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": {**voice_files(bad), "ref/1.wav": b"w"}}))
        assert e.value.code == "profile_bad"


def test_profile_bad_or_interrupted_update_keeps_last_good_cache(tmp_path):
    # Red if: a corrupt profile on the NAS / a kill while swapping the cache loses even the last copy for offline synthesis
    profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": voice_files()}))
    broken = {**voice_files(), "profile.json": b'{"voice_id": "elsa"}'}
    with pytest.raises(VoiceFail):
        profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": broken}))
    assert profiles.sync(CFG, tmp_path, "elsa", Nas({}, down=True))["source"] == "cache"
    (tmp_path / "profiles/elsa").rename(tmp_path / "profiles/.old-elsa-1")
    assert profiles.sync(CFG, tmp_path, "elsa", Nas({}, down=True))["profile"]["voice_id"] == "elsa"


def test_profile_missing_recording_is_bad(tmp_path):
    # Red if: a recording listed in the profile is missing and it only crashes inside the model process
    files = voice_files()
    del files["ref/2.wav"]
    with pytest.raises(VoiceFail) as e:
        profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": files}))
    assert e.value.code == "profile_bad"


# ---------- end to end ----------

FAKE_WORKER = '''
import json, sys
j = json.load(open(sys.argv[1]))
if j["mode"] == "synth":
    open(j["out"], "wb").write(b"RIFFfake")
    print(json.dumps({"sample_rate": 24000, "segments": [], "audio_s": 1.0, "model": j["model"]}))
else:
    print(json.dumps({"heard": "外面下雨啦", "want_n": j["text"].strip("。"), "heard_n": "外面下雨啦",
                      "want_py": list(j["text"].strip("。")), "heard_py": list("外面下雨啦")}))
'''


@pytest.fixture
def ready(tmp_path, monkeypatch):
    """An installed fake engine: home in tmp/scratch/voice, the worker is fake."""
    cfg = copy.deepcopy(CFG)
    home = tmp_path / "scratch/voice"
    d = home / "engines/t-1.0"
    (d / "venv/bin").mkdir(parents=True)
    (d / "venv/bin/python").symlink_to(sys.executable)
    (d / "engine.json").write_text(json.dumps({"tag": "t-1.0", "mlx_audio": "1", "model_revision": "r"}))
    (home / engine.MARK).touch()
    (home / "current").symlink_to("engines/t-1.0")
    cfg["engine"]["home"] = str(home)
    w = tmp_path / "worker.py"
    w.write_text(FAKE_WORKER)
    monkeypatch.setattr(engine, "WORKER", w)
    return cfg


def synth(cfg, req=None, probe=None, **kw):
    kw.setdefault("inline", True)
    return engine.synth(req or {"text": "外面下雨啦。"}, cfg=cfg, probe=probe or Probe(), run=Nas({"elsa": voice_files()}), **kw)


def test_delivery_does_not_follow_planted_links(ready, tmp_path):
    # Red if: predictable temp file names let a planted symlink redirect the audio
    out, victim = tmp_path / "scratch/a.wav", tmp_path / "victim"
    victim.write_bytes(b"keep")
    (tmp_path / f"scratch/.a.wav.{os.getpid()}.part").symlink_to(victim)
    assert synth(ready, out=str(out))["ok"] and victim.read_bytes() == b"keep"
    assert synth(ready, out="", inline=False)["code"] == "bad_request"
    assert synth(ready, out="")["code"] == "bad_request"


def test_engine_runs_without_network_and_gets_parent_and_ttl(ready, monkeypatch):
    # Red if: the engine process is cut off the network only by Python patches; the parent pid is read in the child (a dead parent goes unnoticed); deadline uses the wall clock
    seen = []

    def fake(argv, d, stage, **kw):
        seen.append((argv, json.loads((d / f"{stage}.json").read_text("utf-8"))))
        raise VoiceFail("engine_error", "x", stage)
    monkeypatch.setattr(guard, "run_job", fake)
    monkeypatch.setattr(engine.sys, "platform", "darwin")
    synth(ready)
    argv, job = seen[0]
    assert argv[:3] == [engine.SANDBOX, "-p", engine.NO_NETWORK] and "deny network" in argv[2]
    assert job["parent"] == os.getpid() and 0 < job["ttl_s"] <= 62 and "deadline" not in job


def test_late_or_redirected_delivery_is_refused(ready, tmp_path, monkeypatch):
    # Red if: delivered although the deadline passed during the check; output dir swapped for a symlink elsewhere during synthesis is still written
    out = tmp_path / "scratch/sub/a.wav"
    out.parent.mkdir()
    real = textcheck.judge

    def swap(*a):
        out.parent.rmdir()
        out.parent.symlink_to(tmp_path)
        return real(*a)
    monkeypatch.setattr(textcheck, "judge", swap)
    assert synth(ready, out=str(out))["code"] == "bad_request" and not (tmp_path / "a.wav").exists()

    def slow(*a):
        time.sleep(1.1)
        return real(*a)
    monkeypatch.setattr(textcheck, "judge", slow)
    r = synth(ready, {"text": "外面下雨啦。", "timeout_s": 1})
    assert (r["code"], r["stage"]) == ("timeout", "deliver") and "wav_b64" not in json.dumps(r)


def test_new_tag_can_be_tried_before_switching(ready, tmp_path):
    # Red if: the smoke test can only run current (new-version problems show only after switching); with a broken directory config selftest deletes others' tmp first
    home = engine.home_of(ready)
    shutil.copytree(home / "engines/t-1.0", home / "engines/t-2.0", symlinks=True)
    (home / "engines/t-2.0/engine.json").write_text(json.dumps({"tag": "t-2.0"}))
    r = synth(ready, tag="t-2.0")
    assert r["ok"] and r["engine"]["tag"] == "t-2.0" and "/engines/t-2.0/" in r["audio"]["model"]
    assert synth(ready, tag="../x")["code"] == "bad_request"
    other = copy.deepcopy(ready)
    other["engine"]["home"] = str(tmp_path / "other")
    keep = tmp_path / "other/tmp/job-1-x"
    keep.mkdir(parents=True)
    with pytest.raises(VoiceFail):
        engine.selftest(other, probe=Probe())
    assert keep.exists()


def test_lock_on_deleted_home_is_not_reused(tmp_path):
    # Red if: the directory is deleted and recreated while queued, and the holder of the old lock file enters along with the new one
    home = tmp_path / "h"
    home.mkdir()
    with engine.lock(home, 1):
        shutil.rmtree(home)
    with pytest.raises(VoiceFail) as e:
        with engine.lock(home, 0.1):
            pass
    assert e.value.code == "not_installed"
    home.mkdir()
    fd_path = home / ".lock"
    real_open = os.open

    def stale(path, *a):
        fd = real_open(path, *a)
        if not stale.done:
            stale.done = True
            fd_path.unlink()
            fd_path.touch()
        return fd
    stale.done = False
    engine.os.open = stale
    try:
        with engine.lock(home, 1):
            with pytest.raises(VoiceFail):
                with engine.lock(home, 0.1):
                    pass
    finally:
        engine.os.open = real_open


def test_round_two_locks_text_and_profile():
    # Red if: full-width ％ misses the check; 了 in 受不了 is treated as a particle; on read as 安 passes; nested tags expose an unknown tag; profile peak 0 yields silence; a profile without warm replaces the cache
    assert textcheck.norm("湿度20％") == textcheck.norm("湿度百分之二十") != textcheck.norm("湿度二十")
    assert not j("我受不了。", "我受不", "wo3 shou4 bu4 liao3", "wo3 shou4 bu4")["ok"]
    assert textcheck.norm("我受不了。") == "我受不了" and textcheck.norm("你吃得了！").endswith("了")
    assert textcheck.norm("好了。") == "好"
    assert not j("开 on", "开安", "kai1 on", "kai1 an1")["ok"]
    assert director.clean_text("好[giggle[foo]]啊", []) == "好啊"
    p = copy.deepcopy(PROFILE)
    p["loudness"] = {"peak_max": 0, "tanh_drive": 9}
    eq = director.plan(p, {"text": "好。"})["segments"][0]["eq"]
    assert eq["peak_target"] == 0.4 and eq["tanh_drive"] == 1.25
    for presets in ({"cheerful": {"ref_ids": [1]}}, {"warm": {"ref_ids": [9]}}):
        with pytest.raises(VoiceFail):
            director.check_profile({**PROFILE, "presets": presets})


def test_half_pulled_copies_are_swept(tmp_path):
    # Red if: recording copies left by a killed profile pull keep taking disk
    left = tmp_path / "profiles/.new-elsa-1/ref"
    left.mkdir(parents=True)
    profiles.sync(CFG, tmp_path, "elsa", Nas({"elsa": voice_files()}))
    assert not left.parent.exists()


def test_guard_peak_leftover_and_unreadable_swap(tmp_path, monkeypatch):
    # Red if: a spike that falls back passes; success with the process group not cleaned; failing to read Swapouts at the end masks the timeout
    class Spike(Slow):
        def footprint_gb(self, pid):
            time.sleep(0.1)
            return 0.1, 7.0
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, "import time; time.sleep(5)", Spike())
    assert e.value.code == "mem_guard"

    class Gone(Probe):
        n = 0

        def swapouts(self):
            self.n += 1
            if self.n > 2:
                raise VoiceFail("engine_error", "cannot read", "memory")
            return 0
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, "import time; time.sleep(5)", Gone(), secs=0.2)
    assert e.value.code == "timeout"
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, "print('{}')", Gone())
    assert e.value.code == "engine_error"
    real = guard.stop_group
    monkeypatch.setattr(guard, "stop_group", lambda p: real(p) or True)
    with pytest.raises(VoiceFail) as e:
        job(tmp_path, "print('{}')")
    assert e.value.code == "engine_error"


def test_worker_keeps_the_lock_while_alive(ready, tmp_path):
    # Red if: the lock is released when the parent dies while the old process stuck in native code still holds memory and the next request loads another copy
    (tmp_path / "worker.py").write_text(
        "import json, os, stat, sys\nj = json.load(open(sys.argv[1]))\n"
        f"ino = os.stat({str(engine.home_of(ready) / '.lock')!r}).st_ino\n"
        "held = []\nfor fd in range(3, 64):\n    try:\n        held.append(os.fstat(fd).st_ino)\n    except OSError:\n        pass\n"
        "assert ino in held, 'lock not inherited'\nprint(json.dumps({'heard': '', 'want_n': '', 'heard_n': '', "
        "'want_py': [], 'heard_py': []}))\nif j['mode'] == 'synth':\n    open(j['out'], 'wb').write(b'x')\n")
    assert synth(ready)["code"] == "verify_failed"


def test_expect_never_delivers(ready, tmp_path):
    # Red if: audio checked against other text is delivered as the original
    r = synth(ready, expect="外面下雨啦。", out=str(tmp_path / "scratch/a.wav"))
    assert (r["ok"], r["code"]) == (False, "bad_request") and "wav_b64" not in json.dumps(r)
    assert not (tmp_path / "scratch/a.wav").exists()


def test_client_setup_errors_and_line_separators(monkeypatch):
    # Red if: broken config / unregistered host raises; U+2028 in recognized text splits the receipt in two
    def boom():
        raise OSError("no config")
    monkeypatch.setattr(engine, "load", boom)
    assert client.speak({"text": "x"})["code"] == "engine_error"
    out = json.dumps({"ok": False, "code": "verify_failed", "message": "a\u2028b"}, ensure_ascii=False)
    r = client.speak({"text": "x"}, cfg=CFG, host="server", run=lambda a, **k: subprocess.CompletedProcess(a, 1, out + "\n", ""))
    assert r["code"] == "verify_failed"


def test_install_checks_imports_locks_switch_and_purge(tmp_path, monkeypatch):
    # Red if: pip succeeds but the native lib fails to load and it counts as installed; switch and reinstall not mutually exclusive; purge reports busy during an install but already disabled
    cfg = small_cfg(tmp_path)

    def broken(argv, **kw):
        r = fake_run(b"weights", [])(argv, **kw)
        return subprocess.CompletedProcess(argv, 1, "", "dlopen") if install.IMPORTS in argv else r
    with pytest.raises(VoiceFail):
        install.build(cfg, run=broken)
    assert not (engine.home_of(cfg) / "engines/t-2.0/engine.json").exists()
    install.build(cfg, run=fake_run(b"weights", []))
    home, real = engine.home_of(cfg), engine.lock
    monkeypatch.setattr(engine, "lock", lambda h, wait, **kw: real(h, 0.1, **kw))
    with real(home, 1, **install.LOCK):
        for act in (lambda: install.switch(cfg, "t-2.0", run=local_nas), lambda: install.purge(cfg, yes=True, nas=False)):
            with pytest.raises(VoiceFail):
                act()
    assert not (home / engine.OFF).exists() and not (home / "current").exists()


def test_synth_ok_inline_and_file(ready, tmp_path):
    # Red if: default voice is not elsa; audio not delivered / permissions too open; temp dir left; wrong summary readings
    out = tmp_path / "scratch/a.wav"
    r = synth(ready, out=str(out))
    assert r["ok"], r
    assert r["voice"]["voice_id"] == "elsa" and r["voice"]["version"] == "v1" and r["engine"]["tag"] == "t-1.0"
    assert out.read_bytes() == b"RIFFfake" == base64.b64decode(r["audio"]["wav_b64"])
    assert out.stat().st_mode & 0o077 == 0
    assert r["metrics"]["free_pct"] == 40 and r["metrics"]["leftover"] is False and r["metrics"]["swapouts_delta"] == 0
    assert list((tmp_path / "scratch/voice/tmp").iterdir()) == []


def test_verify_failure_never_hands_out_audio(ready, tmp_path):
    # Red if: audio is delivered although the check failed
    out = tmp_path / "scratch/a.wav"
    r = synth(ready, out=str(out), expect="外面下雪啦。")
    assert (r["ok"], r["code"], r["stage"]) == (False, "verify_failed", "asr")
    assert not out.exists() and "wav_b64" not in json.dumps(r)


def test_failures_are_explicit(ready, tmp_path):
    # Red if: low memory / timeout / disabled / bad request / unexpected error is not a clear failure, so the caller cannot fall back to Xiaoxiao
    assert synth(ready, probe=Probe(free=[10]))["code"] == "low_memory"
    (tmp_path / "worker.py").write_text("import time; time.sleep(30)")
    r = synth(ready, {"text": "你好。", "timeout_s": 1})
    assert r["code"] == "timeout" and r["metrics"]["leftover"] is False and r["metrics"]["wall_s"] < 5
    assert synth(ready, {"text": ""})["code"] == "bad_request"
    assert synth(ready, inline=False)["code"] == "bad_request"
    assert engine.synth([], cfg=ready, probe=Probe())["code"] == "bad_request"

    class Broken(Probe):
        def free_pct(self):
            raise RuntimeError("x")
    assert synth(ready, probe=Broken())["code"] == "engine_error"
    install.set_enabled(ready, False)
    assert synth(ready)["code"] == "disabled"
    assert install.set_enabled(ready, True) is True


def test_one_at_a_time(ready):
    # Red if: two requests load models at once, doubling memory
    ready["limits"]["lock_wait_s"] = 0.2
    with engine.lock(engine.home_of(ready), 1):
        assert synth(ready)["code"] == "busy"


def test_stale_job_dirs_swept(ready, tmp_path):
    # Red if: temp audio left by a killed run stays on disk
    old = tmp_path / "scratch/voice/tmp/job-1-dead"
    old.mkdir(parents=True)
    (old / "out.wav").write_bytes(b"x")
    assert synth(ready)["ok"] and not old.exists()


def test_output_path_rules(ready, tmp_path):
    # Red if: audio is written to the main disk / a git worktree / escapes via a symlink
    repo = tmp_path / "scratch/repo"
    (repo / ".git").mkdir(parents=True)
    (tmp_path / "scratch/link").symlink_to(tmp_path)
    for bad in (tmp_path / "a.wav", repo / "a.wav", tmp_path / "scratch/link/a.wav", tmp_path / "scratch/a.mp3",
                tmp_path / "scratch/none/a.wav", Path("a.wav")):
        assert synth(ready, out=str(bad))["code"] == "bad_request", bad


def test_child_env_offline_and_without_secrets(tmp_path, monkeypatch):
    # Red if: the parent's secret environment reaches third-party code; the model library can go online
    monkeypatch.setenv("SOME_TOKEN", "s3cret")
    env = engine.child_env(tmp_path)
    assert "s3cret" not in env.values() and env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"


def test_nas_reads_stay_inside_request_deadline(tmp_path):
    # Red if: a stuck NAS makes each profile read wait 8 / 15 s, far past the request deadline; the NAS is still contacted after the deadline
    seen = []
    nas = Nas({"elsa": voice_files()})

    def run(argv, **kw):
        seen.append(kw["timeout"])
        return nas(argv, **kw)
    profiles.sync(CFG, tmp_path, "elsa", run, deadline=time.monotonic() + 3)
    assert len(seen) == 2 and all(0 < t <= 3 for t in seen)
    with pytest.raises(VoiceFail) as e:
        profiles.sync(CFG, tmp_path, "elsa", run, deadline=time.monotonic() - 1)
    assert e.value.code == "timeout" and len(seen) == 2


def test_engine_resolved_after_waiting_for_lock(ready, monkeypatch):
    # Red if: a version switch while queued still uses the old one (the per-tag recording library records wrongly); or a purge while queued shows as an unclear engine_error
    home = engine.home_of(ready)
    new = home / "engines/t-2.0"
    shutil.copytree(home / "engines/t-1.0", new, symlinks=True)
    (new / "engine.json").write_text(json.dumps({"tag": "t-2.0"}))
    real = engine.lock

    def switched(h, wait):
        (home / "current").unlink()
        (home / "current").symlink_to("engines/t-2.0")
        return real(h, wait)
    monkeypatch.setattr(engine, "lock", switched)
    r = synth(ready)
    assert r["ok"], r
    assert r["engine"]["tag"] == "t-2.0" and "/engines/t-2.0/" in r["audio"]["model"]

    @contextmanager
    def purged(h, wait):
        with real(h, wait):
            shutil.rmtree(home)
            yield
    monkeypatch.setattr(engine, "lock", purged)
    assert synth(ready)["code"] == "not_installed"


def test_tag_pile_and_profile_gap_are_bounded():
    # Red if: hundreds of tags bypass the length limit (estimated minutes); a bad ref_gap_s in the profile builds an overlong reference; placeholders crash cleaning
    with pytest.raises(VoiceFail):
        director.plan(PROFILE, {"text": "好。" + "[sigh]" * 200})
    assert director.clean_text("好\ue0000\ue001[sigh]啊", []) == "好 0 [sigh]啊"
    for raw, want in ((900, 1.0), (-1, 0.0), (0, 0.0), (None, 0.30)):
        assert director.plan({**PROFILE, "ref_gap_s": raw}, {"text": "好。"})["segments"][0]["ref_gap_s"] == want


# ---------- install / switch / delete ----------

def small_cfg(tmp_path, body=b"weights") -> dict:
    cfg = copy.deepcopy(CFG)
    cfg["engine"] |= {"home": str(tmp_path / "scratch/voice"), "tag": "t-2.0"}
    sha = hashlib.sha256(body).hexdigest()
    cfg["models"] = {n: {"repo": f"o/{n}", "revision": "r", "files": {"sub/m.bin": sha}} for n in ("omnivoice", "whisper")}
    cfg["profiles"]["dir"] = str(tmp_path / "nas/profiles")      # switch records the version number on the NAS
    (tmp_path / "scratch").mkdir(exist_ok=True)
    return cfg


def fake_run(served: bytes, calls: list):
    def run(argv, **kw):
        calls.append(argv)
        if "venv" in argv:
            p = Path(argv[-1]) / "bin/python"
            p.parent.mkdir(parents=True)
            p.touch()
        elif argv[0].endswith("curl"):
            Path(argv[argv.index("-o") + 1]).write_bytes(served)
        return subprocess.CompletedProcess(argv, 0, "", "")
    return run


def test_install_copies_or_downloads_pinned_and_switches(tmp_path):
    # Red if: checksum not verified; downloads despite a local model; a rerun reinstalls; current not switched
    cfg, calls = small_cfg(tmp_path), []
    src = tmp_path / "src"
    (src / "omnivoice/sub").mkdir(parents=True)
    (src / "omnivoice/sub/m.bin").write_bytes(b"weights")
    d = install.build(cfg, source=src, run=fake_run(b"weights", calls))
    urls = [a[-1] for a in calls if a[0].endswith("curl")]
    assert urls == ["https://huggingface.co/o/whisper/resolve/r/sub/m.bin"] and (src / "omnivoice/sub/m.bin").exists()
    assert install.switch(cfg, "t-2.0", run=local_nas)["tag"] == "t-2.0" and (d.parents[1] / "current").resolve() == d
    n = len(calls)
    install.build(cfg, run=fake_run(b"weights", calls))
    assert [a[-1] for a in calls[n:]] == [install.IMPORTS]          # a rerun only tries the import, no install or download


def test_install_repairs_missing_pieces(tmp_path):
    # Red if: only engine.json is checked, so a lost model file or venv is not repaired by rerunning install
    cfg, calls = small_cfg(tmp_path), []
    d = install.build(cfg, run=fake_run(b"weights", []))
    install.switch(cfg, "t-2.0", run=local_nas)
    (d / "models/whisper/sub/m.bin").unlink()
    install.build(cfg, run=fake_run(b"weights", calls))
    assert (d / "models/whisper/sub/m.bin").read_bytes() == b"weights"
    (d / "venv/bin/python").unlink()
    calls.clear()
    install.build(cfg, run=fake_run(b"weights", calls))
    assert (d / "venv/bin/python").exists() and any("install" in a for a in calls)

    def broken(argv, **kw):                        # first import fails, passes after rebuild
        first = install.IMPORTS in argv and not any(install.IMPORTS in a for a in calls)
        calls.append(argv)
        r = fake_run(b"weights", [])(argv, **kw)
        return subprocess.CompletedProcess(argv, 1, "", "") if first else r
    calls.clear()
    install.build(cfg, run=broken)
    assert any("install" in a for a in calls)


def test_install_and_purge_do_not_overlap(tmp_path, monkeypatch):
    # Red if: two installs write one venv at once; delete runs while another install is in progress
    cfg = small_cfg(tmp_path)
    home = install.ensure_home(cfg)
    real = engine.lock
    monkeypatch.setattr(engine, "lock", lambda h, wait, **kw: real(h, 0.1, **kw))
    with real(home, 1, **install.LOCK):
        for act in (lambda: install.build(cfg, run=fake_run(b"weights", [])), lambda: install.purge(cfg, yes=True, nas=False)):
            with pytest.raises(VoiceFail) as e:
                act()
            assert e.value.code == "busy"
    assert home.exists()


def test_install_never_mutates_the_engine_in_use(tmp_path):
    # Red if: deps / model changed under the same tag and pip installs into the venv in use (no fallback if it breaks); or it silently counts as installed
    cfg = small_cfg(tmp_path)
    install.build(cfg, run=fake_run(b"weights", []))
    install.switch(cfg, "t-2.0", run=local_nas)
    reqs = tmp_path / "reqs.txt"
    reqs.write_text("mlx==9.9\n")
    newer = copy.deepcopy(cfg)
    newer["models"]["whisper"]["revision"] = "r2"
    for kw, c in (({"reqs": reqs}, cfg), ({}, newer)):
        calls: list = []
        with pytest.raises(VoiceFail) as e:
            install.build(c, run=fake_run(b"weights", calls), **kw)
        assert e.value.code == "bad_request" and not calls
    assert install.engine.engine_info(cfg)["tag"] == "t-2.0"


def test_switch_and_repair_protect_the_engine_in_use(tmp_path, monkeypatch):
    # Red if: switching to a set without an interpreter overwrites a working current; synthesis can enter while the one in use is repaired; a stale local file blocks install
    cfg = small_cfg(tmp_path)
    d = install.build(cfg, run=fake_run(b"weights", []))
    install.switch(cfg, "t-2.0", run=local_nas)
    bad = d.parent / "t-3.0"
    bad.mkdir()
    (bad / "engine.json").write_text("{}")
    with pytest.raises(VoiceFail):
        install.switch(cfg, "t-3.0", run=local_nas)
    assert (d.parents[1] / "current").resolve() == d
    home, real = engine.home_of(cfg), engine.lock
    monkeypatch.setattr(engine, "lock", lambda h, wait, **kw: real(h, 0.1, **kw))
    with real(home, 1):
        with pytest.raises(VoiceFail) as e:
            install.build(cfg, run=fake_run(b"weights", []))
    assert e.value.code == "busy"
    (d / "models/whisper/sub/m.bin").unlink()
    stale = tmp_path / "src/whisper/sub"
    stale.mkdir(parents=True)
    (stale / "m.bin").write_bytes(b"old")
    install.build(cfg, source=tmp_path / "src", run=fake_run(b"weights", []))
    assert (d / "models/whisper/sub/m.bin").read_bytes() == b"weights"


def test_cli_bad_config_still_answers_json(tmp_path, monkeypatch, capsys):
    # Red if: a broken config raises a traceback and the caller cannot read ok=false
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    (tmp_path / "v.toml").write_text("[engine")
    assert cli.main(["--config", str(tmp_path / "v.toml"), "status"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_install_bad_checksum_leaves_no_usable_engine(tmp_path):
    # Red if: tampered downloaded weights count as installed; an uninstalled version can be switched to
    cfg = small_cfg(tmp_path)
    with pytest.raises(VoiceFail):
        install.build(cfg, run=fake_run(b"tampered", []))
    with pytest.raises(VoiceFail):
        install.switch(cfg, "t-2.0", run=local_nas)
    assert engine.synth({"text": "你好。"}, cfg=cfg, probe=Probe(), inline=True)["code"] == "not_installed"


def test_install_refuses_missing_disk_or_foreign_dir(tmp_path):
    # Red if: writes to the main disk when the external disk is not mounted; takes over someone's directory
    cfg = copy.deepcopy(CFG)
    cfg["engine"]["home"] = str(tmp_path / "nodisk/voice")
    with pytest.raises(VoiceFail):
        install.build(cfg, run=fake_run(b"", []))
    assert not (tmp_path / "nodisk").exists()
    cfg = small_cfg(tmp_path)
    (tmp_path / "scratch/voice").mkdir()
    (tmp_path / "scratch/voice/mine.txt").write_text("x")
    with pytest.raises(VoiceFail):
        install.build(cfg, run=fake_run(b"", []))


def test_purge_lists_first_then_deletes_only_marked(ready):
    # Red if: deletes without --yes; deletes a directory without the marker; the NAS is deleted by default; a wrong NAS dir still gets rm
    home, calls = engine.home_of(ready), []

    def run(argv, **kw):
        calls.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    assert install.purge(ready, yes=False, nas=True, run=run)["dry_run"] and home.exists() and not calls
    bad = copy.deepcopy(ready)
    bad["profiles"]["dir"] = "/volume1/homes/ai_agent/profiles"
    with pytest.raises(VoiceFail):
        install.purge(bad, yes=True, nas=True, run=run)
    assert home.exists()
    install.purge(ready, yes=True, nas=False, run=run)
    assert not home.exists() and len(calls) == 1 and calls[0].endswith("test -e /volume1/homes/ai_agent/gideon/voice/DISABLED")

    class Rows:
        forgot = False

        def check(self):
            pass

        def forget_all(self):
            assert not any("rm -rf" in c for c in calls)        # records first, then files
            Rows.forgot = True
    install.purge(ready, yes=True, nas=True, run=run, library=Rows())
    assert Rows.forgot and "rm -rf -- /volume1/homes/ai_agent/gideon/voice/profiles /volume1/homes/ai_agent/gideon/voice/clips" in calls[-1]
    with pytest.raises(VoiceFail):                              # store unreachable: must not delete files and keep records and vectors
        install.purge(ready, yes=True, nas=True, run=run)

    class Dead(Rows):
        def check(self):
            raise VoiceFail("nas_unavailable", "x")
    home.mkdir()
    (home / engine.MARK).touch()
    n = len(calls)
    with pytest.raises(VoiceFail):                              # dead store: the local engine is not deleted either
        install.purge(ready, yes=True, nas=True, run=run, library=Dead())
    assert (home / engine.MARK).is_file() and len(calls) == n
    shutil.rmtree(home)
    home.mkdir()
    with pytest.raises(VoiceFail):
        install.purge(ready, yes=True, nas=False, run=run)
    assert home.exists()


# ---------- entry points ----------

def test_client_remote_roundtrip_and_failures():
    # Red if: text reaches the command line on remote calls; broken returned audio counts as success; an unreachable host raises
    seen = {}

    def reply(res, rc=0):
        def run(argv, **kw):
            seen.update(argv=argv, input=kw["input"])
            return subprocess.CompletedProcess(argv, rc, "motd\n" + json.dumps(res) + "\n", "")
        return run
    good = {"ok": True, "audio": {"wav_b64": base64.b64encode(b"W").decode(), "sha256": hashlib.sha256(b"W").hexdigest()}}
    r = client.speak({"text": "密"}, cfg=CFG, host="server", run=reply(copy.deepcopy(good)))
    assert r["wav"] == b"W" and "wav_b64" not in r["audio"]
    assert "密" not in " ".join(seen["argv"]) and json.loads(seen["input"]) == {"text": "密"}
    good["audio"]["sha256"] = "0"
    assert client.speak({"text": "x"}, cfg=CFG, host="server", run=reply(good))["code"] == "unreachable"
    assert client.speak({"text": "x"}, cfg=CFG, host="server", run=reply({"ok": False, "code": "low_memory"}, 1))["code"] == "low_memory"
    for broken in ({"ok": True}, {"ok": True, "audio": {"wav_b64": "%%%", "sha256": "0"}}, {"ok": True, "audio": "x"}):
        assert client.speak({"text": "x"}, cfg=CFG, host="server", run=reply(broken))["code"] == "unreachable"
    assert client.speak(["x"], cfg=CFG, host="server", run=reply(good))["code"] == "bad_request"

    def down(*a, **k):
        raise subprocess.TimeoutExpired("ssh", 1)
    assert client.speak({"text": "x"}, cfg=CFG, host="server", run=down)["code"] == "unreachable"
    assert client.speak({"text": "x"}, cfg=CFG, host="server",
                        run=lambda a, **k: subprocess.CompletedProcess(a, 255, "", ""))["code"] == "unreachable"


def test_cli_only_on_engine_host_and_min_free_only_stricter(monkeypatch, capsys):
    # Red if: runs directly on another machine; --min-free can lower the safety floor
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    assert cli.main(["status"]) == 1 and "friday" in json.loads(capsys.readouterr().out)["message"]
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    got = {}
    monkeypatch.setattr(engine, "synth", lambda req, cfg, **kw: got.update(req=req, low=cfg["limits"]["min_free_pct"]) or {"ok": True})
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    assert cli.main(["synth", "--text", "好", "--voice", "sam", "--mood", "warm", "--inline", "--min-free", "5"]) == 0
    assert got["low"] == 20 and got["req"] == {"text": "好", "voice_id": "sam", "mood": "warm"}
    assert cli.main(["synth", "--json", "/nonexistent", "--inline"]) == 1
    capsys.readouterr()


# ---------- repo-wide locks ----------

def test_config_and_requirements_are_pinned():
    # Red if: the floor is loosened; models / deps not pinned; tag and installed version disagree
    lim = CFG["limits"]
    assert lim["min_free_pct"] >= 20 and lim["kill_free_pct"] >= 12 and lim["cache_mb"] <= 512
    assert CFG["engine"]["host"] == "friday" and CFG["engine"]["home"].startswith("/Volumes/Models/gideon/")
    assert CFG["engine"]["default_voice"] == "elsa"
    reqs = [x for x in (ROOT / "requirements-voice.txt").read_text().splitlines() if x and not x.startswith("#")]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][\w.]*", x) for x in reqs)
    ver = next(x.split("==")[1] for x in reqs if x.startswith("mlx-audio=="))
    assert CFG["engine"]["tag"] == f"omni-{ver}-{CFG['models']['omnivoice']['revision'][:8]}"
    for m in CFG["models"].values():
        assert re.fullmatch(r"[0-9a-f]{40}", m["revision"]) and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in m["files"].values())


def engine_venv_violations(root: Path) -> list[str]:
    hits = []
    for base in ("src", "services", "bin"):
        for p in (root / base).rglob("*"):
            rel = str(p.relative_to(root))
            if p.is_file() and p.suffix in ("", ".py", ".sh") and not rel.startswith("src/gideon/voice/") \
                    and re.search(r"gideon/voice/(current|engines)", p.read_text("utf-8", "ignore")):
                hits.append(rel)
    return hits


def test_engine_venv_only_used_by_voice_package(tmp_path):
    # Red if: other code uses the speech engine venv directly (the runtime.venv-only exception covers gideon.voice only)
    assert engine_venv_violations(ROOT) == []
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/x.sh").write_text("/Volumes/Models/gideon/voice/current/venv/bin/python x.py")
    assert engine_venv_violations(tmp_path) == ["bin/x.sh"]


def test_no_recordings_in_git():
    # Red if: recordings / synthesized audio get into git
    r = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.wav", "*.m4a", "*.mp3", "*.flac"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == ""


def test_worker_is_sealed_and_has_no_noise_whisper():
    # Red if: the engine process runs without cutting the network; someone re-adds "whisper by mixing noise" (it crackles)
    src = (ROOT / "src/gideon/voice/worker.py").read_text("utf-8")
    body = src.split("def main()")[1]
    assert body.index("watchdog(") < body.index("seal()") < body.index("synth, ")
    assert src.index("sf.info(src)") < src.index("sf.read(src") and "is silent" in src
    assert "socket.socket.sendto" in src and "Style.TONE3" in src and "15 * 24000" in src and "ensure_ascii=False), flush" not in src
    assert 'instruct="None"' in src and "set_cache_limit" in src
    for f in ("worker.py", "wavpost.py"):
        assert not re.search(r"standard_normal|random\.normal|resample", (ROOT / "src/gideon/voice" / f).read_text("utf-8"))
