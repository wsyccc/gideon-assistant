# -*- coding: utf-8 -*-
"""Per-room announcements: speaker-selection pure function, dev-session dry-run, read-back criteria, node script
input whitelist. All via a fake ctx.run; no network.

Chinese text inputs/expected outputs below exercise the Chinese speech wording (Chinese by design)."""
from __future__ import annotations

import base64
import importlib.util
import json
import urllib.error
from pathlib import Path

import pytest

from gideon.connectors import sayroom
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from gideon.connectors._remote import RemoteOutcomeUnknown
from tests.test_connectors import Ctx

ROOT = Path(__file__).resolve().parents[1]
CFG = sayroom.load()
FALLBACK = CFG["fallback"]["speakers"]


def test_config_is_consistent():
    # Fails if: a room speaker/sensor is not media_player./binary_sensor., or fallback includes a non-Google speaker (HomePod)
    for r in CFG["room"]:
        assert all(s.startswith("binary_sensor.") for s in r["sensors"])
        assert r["speaker"] == "" or r["speaker"].startswith("media_player.")
    assert "media_player.kitchen_homepod" not in FALLBACK and len(FALLBACK) == 3
    # Fails if: an unverified speaker sneaks into fallback (fallback is not filtered, so this locks the config)
    assert not set(FALLBACK) & set(CFG.get("unverified_speakers") or [])


def test_occupied_room_uses_its_speaker():
    # Fails if: an occupied room's speaker is not chosen (either bedroom sensor on = occupied)
    p = sayroom.plan(CFG, {"binary_sensor.bedroom_human_motion": "on", "binary_sensor.mia_room_human_motion": "off"})
    assert p["speakers"] == ["media_player.bedroom"] and p["occupied"] == ["bedroom"]


def test_living_room_and_kitchen_share_homepod_once():
    # Fails if: with living room + kitchen occupied the HomePod is named twice (sentence read twice).
    # Config after the HomePod is verified = empty unverified list
    cfg = {**CFG, "unverified_speakers": []}
    p = sayroom.plan(cfg, {"binary_sensor.livingroom_fp1_presence": "on", "binary_sensor.kitchen_human_motion": "on"})
    assert p["speakers"] == ["media_player.kitchen_homepod"]


def test_unverified_homepod_is_never_named():
    # Fails if: the unverified HomePod is named -> silence when living room / kitchen is occupied or explicitly targeted
    assert "media_player.kitchen_homepod" in CFG["unverified_speakers"]
    p = sayroom.plan(CFG, {"binary_sensor.livingroom_fp1_presence": "on", "binary_sensor.kitchen_human_motion": "on"})
    assert p["speakers"] == FALLBACK and p["occupied"] == ["kitchen", "living_room"]
    for room in ("living_room", "kitchen"):
        assert sayroom.plan(CFG, None, room)["speakers"] == FALLBACK
    # Fails if: with living room + Mia's room occupied only Mia's room plays (living room hears nothing);
    # expect Mia's speaker + fallback, deduped
    p = sayroom.plan(CFG, {"binary_sensor.livingroom_fp1_presence": "on", "binary_sensor.mia_room_human_motion": "on"})
    assert p["speakers"][0] == "media_player.mia" and sorted(p["speakers"]) == sorted(FALLBACK)
    # Without an unverified speaker involved, only occupied rooms' speakers (a room with no speaker is not "unverified")
    p = sayroom.plan(CFG, {"binary_sensor.working_room_human_motion": "on", "binary_sensor.mia_room_human_motion": "on"})
    assert p["speakers"] == ["media_player.mia"]


def test_nobody_home_falls_back_to_all_google():
    p = sayroom.plan(CFG, {"binary_sensor.kitchen_human_motion": "off"})
    assert p["speakers"] == FALLBACK and "nobody" in p["reason"]


def test_occupied_room_without_speaker_falls_back():
    # Fails if: only the study (no speaker) is occupied and nothing plays
    p = sayroom.plan(CFG, {"binary_sensor.working_room_human_motion": "on"})
    assert p["speakers"] == FALLBACK and p["occupied"] == ["working_room"]


def test_unknown_sensor_is_not_occupied_and_unreadable_falls_back():
    # Fails if: unavailable counts as occupied; unreadable sensors raise instead of falling back
    assert sayroom.plan(CFG, {"binary_sensor.kitchen_human_motion": "unavailable"})["speakers"] == FALLBACK
    assert sayroom.plan(CFG, None)["speakers"] == FALLBACK


def test_explicit_room_skips_sensors():
    assert sayroom.plan(CFG, None, "mia")["speakers"] == ["media_player.mia"]
    assert sayroom.plan(CFG, None, "laundry")["speakers"] == FALLBACK
    with pytest.raises(BeforeEffectError):
        sayroom.plan(CFG, None, "garage")


def _ctx(replies, seen):
    def run(argv, input=None, timeout=60):
        payload = json.loads(base64.b64decode(argv[-1].split()[-1].strip("'")))
        seen.append(payload)
        return 0, json.dumps(replies[payload.get("op", "say")]) + "\n", ""
    return Ctx(run)


def _states(**on):
    return {"states": [{"entity_id": "binary_sensor." + k, "state": v} for k, v in on.items()]}


def test_say_room_plays_and_reads_back(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    seen = []
    ok = {"results": [{"entity_id": "media_player.mia", "call": "ok", "states": ["playing"], "played": True}]}
    ctx = _ctx({"states": _states(mia_room_human_motion="on"), "say": ok}, seen)
    r = sayroom.say_room({"text": "吃饭了"}, ctx)
    assert r["ok"] and r["played"] == ["media_player.mia"]
    # Fails if: text skips the gentle template / no [voice] sent (would fall back to plain tts.speak)
    assert seen[-1] == {"entities": ["media_player.mia"], "message": "吃饭了哦", "voice": sayroom.voice_params(CFG),
                        "local": CFG["local"]}
    assert r["spoken"] == "吃饭了哦"
    assert sayroom.verify_say({}, r, ctx)[0] is True


def test_say_room_not_played_is_not_ok(monkeypatch):
    # Fails if: ok is reported although no playing state was observed
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    bad = {"results": [{"entity_id": "media_player.mia", "call": "ok", "states": ["idle"], "played": False}]}
    ctx = _ctx({"states": _states(), "say": bad}, [])
    r = sayroom.say_room({"text": "x", "room": "mia"}, ctx)
    assert r["ok"] is False and sayroom.verify_say({}, r, ctx)[0] is False


def test_rejected_is_before_effect_unknown_is_unknown(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    rej = {"results": [{"entity_id": "media_player.mia", "call": "rejected", "played": False}]}
    with pytest.raises(BeforeEffectError):
        sayroom.say_room({"text": "x", "room": "mia"}, _ctx({"say": rej}, []))
    unk = {"results": [{"entity_id": "media_player.mia", "call": "unknown", "played": False}]}
    with pytest.raises(RemoteOutcomeUnknown):
        sayroom.say_room({"text": "x", "room": "mia"}, _ctx({"say": unk}, []))


def test_text_limits(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    for t in ("  ", "字" * 201):
        with pytest.raises(BeforeEffectError):
            sayroom.say_room({"text": t, "room": "mia"}, _ctx({}, []))


def test_dev_session_dry_run_never_calls_node(monkeypatch):
    # Fails if: a dev session without real=true actually plays (disturbs the family)
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-1")
    seen = []
    with pytest.raises(BeforeEffectError, match="dry-run"):
        sayroom.say_room({"text": "x", "room": "mia"}, _ctx({}, seen))
    assert seen == []


def test_dev_session_real_limit(monkeypatch, tmp_path):
    from gideon.core.store import Store
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-2")
    ok = {"results": [{"entity_id": "media_player.mia", "call": "ok", "states": ["playing"], "played": True}]}
    ctx = _ctx({"say": ok}, [])
    ctx.store = Store(tmp_path / "s.db")
    for _ in range(sayroom.DEV_REAL_LIMIT):
        assert sayroom.say_room({"text": "x", "room": "mia", "real": True}, ctx)["ok"]
    with pytest.raises(BeforeEffectError, match="no more allowed"):
        sayroom.say_room({"text": "x", "room": "mia", "real": True}, ctx)


def _node():
    spec = importlib.util.spec_from_file_location("ha_say", ROOT / "src/gideon/node/ha_say.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_node_rejects_bad_input(monkeypatch):
    # Fails if: the node script accepts non-media_player entities / overlong text / empty text
    n = _node()
    import sys
    for p in ({"entities": ["light.x"], "message": "a"}, {"entities": [], "message": "a"},
              {"entities": ["media_player.x"], "message": ""}, {"entities": ["media_player.x"], "message": "a" * 201}):
        monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(p).encode()).decode()])
        assert "error" in n.main()


def test_node_say_one_readback():
    n = _node()
    calls = []
    seq = iter([("idle", None), ("idle", None), ("playing", "tts://a")])

    def req(path, data=None, timeout=30):
        calls.append((path, data))
        if data is not None:
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "2026-12-11T22:39:27+00:00", "attributes": {}}
        st, cid = next(seq)
        return {"state": st, "attributes": {"media_content_id": cid}}
    t = [0.0]
    out = n.say_one("media_player.x", "hi", req=req, sleep=lambda s: None, clock=lambda: (t.__setitem__(0, t[0] + 1) or t[0]))
    # Red if: the fallback does not check the TTS entity before reading the speaker baseline, does not call /services/tts/speak, writes entity_id/media_player_entity_id wrong, or polls the wrong entity on read-back
    assert out["played"] and out["call"] == "ok" and out["states"][-1] == "playing"
    assert calls[0] == ("/states/tts.microsoft_text_to_speech", None)
    assert calls[1] == ("/states/media_player.x", None)
    assert calls[2] == ("/services/tts/speak", {
        "entity_id": "tts.microsoft_text_to_speech",
        "media_player_entity_id": "media_player.x",
        "message": "hi",
    })
    assert all(c == ("/states/media_player.x", None) for c in calls[3:])


def test_node_say_one_rejects_missing_or_unavailable_tts_entity_and_guards_already_playing():
    # Red if: tts.speak is still POSTed and reported successful when the TTS entity is disabled / renamed (404) or unavailable;
    # or this announcement is judged successful when the speaker was already playing and media_content_id did not change
    n = _node()
    posted = []

    def missing_tts(path, data=None, timeout=30):
        if data is not None:
            posted.append(path)
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            raise urllib.error.HTTPError("u", 404, "not found", {}, None)
        return {"state": "playing", "attributes": {"media_content_id": "old://track"}}
    out = n.say_one("media_player.x", "hi", req=missing_tts, sleep=lambda s: None)
    assert out["call"] == "rejected" and not out["played"] and "404" in out["error"] and posted == []

    def unavail_tts(path, data=None, timeout=30):
        if data is not None:
            posted.append(path)
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "unavailable", "attributes": {}}
        return {"state": "idle", "attributes": {}}
    out = n.say_one("media_player.x", "hi", req=unavail_tts, sleep=lambda s: None)
    assert out["call"] == "rejected" and not out["played"] and "unavailable" in out["error"] and posted == []

    # before the first announcement the TTS entity state is unknown: let it through normally
    t = [0.0]

    def already_playing_unchanged(path, data=None, timeout=30):
        if data is not None:
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "unknown", "attributes": {}}
        return {"state": "playing", "attributes": {"media_content_id": "old://track"}}
    out = n.say_one("media_player.x", "hi", req=already_playing_unchanged, sleep=lambda s: None,
                    clock=lambda: (t.__setitem__(0, t[0] + 5) or t[0]))
    assert out["call"] == "ok" and out["played"] is False

    # already playing, but the content id changes to the new TTS audio -> only then played
    t = [0.0]
    seq = iter([("playing", "old://track"), ("playing", "tts_proxy/new.mp3")])

    def already_playing_changed(path, data=None, timeout=30):
        if data is not None:
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "unknown", "attributes": {}}
        st, cid = next(seq)
        return {"state": st, "attributes": {"media_content_id": cid}}
    out = n.say_one("media_player.x", "hi", req=already_playing_changed, sleep=lambda s: None,
                    clock=lambda: (t.__setitem__(0, t[0] + 1) or t[0]))
    assert out["call"] == "ok" and out["played"] is True

    # already playing, polling first sees idle or buffering and then playing again (same cached cid) -> also played
    for mid in ("idle", "buffering"):
        t = [0.0]
        seq = iter([("playing", "tts_proxy/cached.mp3"), (mid, "tts_proxy/cached.mp3"), ("playing", "tts_proxy/cached.mp3")])
        out = n.say_one("media_player.x", "hi", req=already_playing_changed, sleep=lambda s: None,
                        clock=lambda: (t.__setitem__(0, t[0] + 1) or t[0]))
        assert out["call"] == "ok" and out["played"] is True and out["states"] == [mid, "playing"], mid

    # already playing, briefly drops (unavailable / unknown) and resumes the same track (cid unchanged) -> ⛔ not success
    for drop_st in ("unavailable", "unknown"):
        t = [0.0]
        seq = iter([("playing", "old://track"), (drop_st, None), ("playing", "old://track")])
        out = n.say_one("media_player.x", "hi", req=already_playing_changed, sleep=lambda s: None,
                        clock=lambda: (t.__setitem__(0, t[0] + 5) or t[0]))
        assert out["call"] == "ok" and out["played"] is False, drop_st

    # baseline before playing times out or is unavailable/unknown, then the old playing state shows -> ⛔ not judged success; Azure only counts with this url
    for bad_before in ("unavailable", "unknown", "timeout"):
        t = [0.0]
        n_snap = [0]

        def bad_base(path, data=None, timeout=30):
            if data is not None:
                return []
            if path == "/states/tts.microsoft_text_to_speech":
                return {"state": "unknown", "attributes": {}}
            n_snap[0] += 1
            if n_snap[0] == 1:
                if bad_before == "timeout":
                    raise TimeoutError()
                return {"state": bad_before, "attributes": {}}
            return {"state": "playing", "attributes": {"media_content_id": "old://track"}}
        out = n.say_one("media_player.x", "hi", req=bad_base, sleep=lambda s: None,
                        clock=lambda: (t.__setitem__(0, t[0] + 5) or t[0]))
        assert out["call"] == "ok" and out["played"] is False, bad_before

    url = "http://h/local/gideon_tts/s_ok.mp3"
    n_snap = [0]

    def timeout_before_azure_match(path, data=None, timeout=30):
        if data is not None:
            return []
        n_snap[0] += 1
        if n_snap[0] == 1:
            raise TimeoutError()
        return {"state": "playing", "attributes": {"media_content_id": url}}
    assert n.say_one("media_player.x", "hi", req=timeout_before_azure_match, sleep=lambda s: None, url=url)["played"] is True

    # precheck and baseline reads are very short (<=5s) so the slow fallback stays within the outer 120s
    timeouts = []

    def check_timeouts(path, data=None, timeout=30):
        timeouts.append((path, timeout))
        if data is not None:
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "unknown", "attributes": {}}
        return {"state": "idle" if len(timeouts) <= 2 else "playing", "attributes": {}}
    out = n.say_one("media_player.x", "hi", req=check_timeouts, sleep=lambda s: None)
    assert out["played"] and timeouts[0] == ("/states/tts.microsoft_text_to_speech", 5) and timeouts[1] == ("/states/media_player.x", 5)


def test_node_say_one_failures():
    n = _node()

    def rej(path, data=None, timeout=30):
        if data is not None:
            raise urllib.error.HTTPError("u", 500, "e", {}, None)
        return {"state": "idle", "attributes": {}}
    assert n.say_one("media_player.x", "hi", req=rej)["call"] == "rejected"

    def boom(path, data=None, timeout=30):
        if data is not None:
            raise TimeoutError()
        return {"state": "idle", "attributes": {}}
    out = n.say_one("media_player.x", "hi", req=boom)
    assert out["call"] == "unknown" and not out["played"]



# ---------------------------------------------------------------- Azure Xiaoxiao "affectionate" voice + wording tone

V = sayroom.voice_params(CFG)


def test_default_voice_is_alex_pick_and_from_config():
    # Fails if: the default voice is not the chosen one, or parameters are not read from config [voice] alone
    assert (V["name"], V["style"], V["styledegree"], V["pitch"], V["rate"]) == (
        "zh-CN-XiaoxiaoNeural", "affectionate", 2, "+6%", "-8%")
    assert _node().check_voice(V) is None
    cfg = {**CFG, "voice": {**CFG["voice"], "style": "cheerful"}}
    assert sayroom.voice_params(cfg)["style"] == "cheerful"
    with pytest.raises(BeforeEffectError):
        sayroom.voice_params({**CFG, "voice": {"name": "x"}})


def test_ssml_has_affectionate_degree_prosody_and_escapes_text():
    # Fails if: SSML loses express-as style / degree / prosody, or < & in the text are not escaped (broken SSML)
    x = _node().ssml("记得<喝水> & 早点睡哦", V)
    assert "<mstts:express-as style=\"affectionate\" styledegree=\"2\">" in x
    assert "<prosody pitch=\"+6%\" rate=\"-8%\">" in x and "name=\"zh-CN-XiaoxiaoNeural\"" in x
    assert "记得&lt;喝水&gt; &amp; 早点睡哦" in x


def test_check_voice_rejects_injection_and_bad_paths():
    # Fails if: voice fields can inject quotes / arbitrary paths / arbitrary URLs into SSML or the filesystem
    n = _node()
    for k, bad in (("style", "a' onload='x"), ("dir", "/etc"), ("dir", "/config/www/../x"),
                   ("url_base", "http://evil.com/local/gideon_tts/"), ("pitch", "+6%'"), ("styledegree", 5),
                   ("keep_files", 0), ("secret_key", "a b"), ("delete_after_s", 1)):
        assert n.check_voice({**V, k: bad}), (k, bad)
    # match strings below are node/ha_say.py error texts
    assert "does not match" in n.check_voice({**V, "url_base": "http://10.0.1.252:8123/local/other/"})


def _key_file(tmp_path, val="SEKRET-KEY-123"):
    f = tmp_path / "secrets.yaml"
    f.write_text(f"other: 1\nmicrosoft_tts: {val}\n", encoding="utf-8")
    return f


def test_synthesize_flow_and_key_stays_in_headers(tmp_path):
    # Fails if: the key ends up in URL / body, or TTS is called without issueToken -> Bearer first
    n = _node()
    calls = []

    def http(url, body, headers, timeout=20):
        calls.append((url, body, headers))
        return b"TOKEN" if "issueToken" in url else b"\xff" * 5000
    audio = n.synthesize("你好哦", V, http, _key_file(tmp_path))
    assert len(audio) == 5000
    assert calls[0][0] == "https://westus.api.cognitive.microsoft.com/sts/v1.0/issueToken"
    assert calls[0][2]["Ocp-Apim-Subscription-Key"] == "SEKRET-KEY-123"
    assert calls[1][0] == "https://westus.tts.speech.microsoft.com/cognitiveservices/v1"
    assert calls[1][2]["Authorization"] == "Bearer TOKEN" and "SEKRET" not in json.dumps(calls[1][2])
    assert calls[1][2]["X-Microsoft-OutputFormat"] == "audio-24khz-96kbitrate-mono-mp3"
    assert b"affectionate" in calls[1][1] and b"SEKRET" not in calls[1][1]


def test_key_never_in_argv_output_or_errors(tmp_path, monkeypatch, capsys):
    # Fails if: the key appears in node argv / output JSON / error text (secrets never leave HA)
    n = _node()
    import sys

    def http(url, body, headers, timeout=20):
        raise urllib.error.HTTPError(url + "?k=" + headers.get("Ocp-Apim-Subscription-Key", ""), 401,
                                     "bad key SEKRET-KEY-123", {}, None)
    with pytest.raises(n.AzureError) as ei:
        n.synthesize("你好", V, http, _key_file(tmp_path))
    assert "SEKRET" not in str(ei.value) and "401" in str(ei.value)
    argv = ["x", base64.b64encode(json.dumps({"entities": ["media_player.x"], "message": "你好", "voice": V}).encode()).decode()]
    monkeypatch.setattr(sys, "argv", argv)
    out = n.main(make=lambda m, v: n.make_audio(m, v, http, _key_file(tmp_path)),
                 say=lambda e, m, url=None: {"entity_id": e, "call": "ok", "played": True, "url": url})
    assert "SEKRET" not in json.dumps(out) and "SEKRET" not in " ".join(argv) and "SEKRET" not in capsys.readouterr().out
    # connector side: argv / stdin sent to HA carry only the key name, no key field
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    raw = []

    def run(argv, input=None, timeout=60):
        raw.append((argv, input))
        return 0, json.dumps({"engine": "azure", "results": [{"entity_id": "media_player.mia", "call": "ok", "played": True}]}), ""
    sayroom.say_room({"text": "x", "room": "mia"}, Ctx(run))
    payload = json.loads(base64.b64decode(raw[0][0][-1].split()[-1].strip("'")))
    assert set(payload["voice"]) == set(sayroom.VOICE_KEYS) and payload["voice"]["secret_key"] == "microsoft_tts"
    assert not any("Ocp-Apim" in a or "Bearer" in a for a in raw[0][0])


def test_make_audio_random_name_delayed_delete_and_prune(tmp_path):
    # Fails if: filenames are guessable, no delayed delete is scheduled, old files are not pruned, or foreign files are deleted
    n = _node()
    d = tmp_path / "gideon_tts"
    d.mkdir()
    import os
    import time as _t
    old = [d / ("s_%032x.mp3" % i) for i in range(7)]
    for i, f in enumerate(old):
        f.write_bytes(b"x")
        os.utime(f, (_t.time() - 130 - i, _t.time() - 130 - i))
    fresh = [d / ("s_%032x.mp3" % (50 + i)) for i in range(4)]      # younger than 2 minutes: may be playing, count-based pruning keeps them
    for f in fresh:
        f.write_bytes(b"x")
    stale = d / ("s_%032x.mp3" % 99)
    stale.write_bytes(b"x")
    os.utime(stale, (_t.time() - 4000, _t.time() - 4000))
    other = d / "keep_me.mp3"
    other.write_bytes(b"x")
    v = {**V, "dir": str(d), "keep_files": 3, "delete_after_s": 300}
    popens = []

    def http(url, body, headers, timeout=20):
        return b"T" if "issueToken" in url else b"\x00" * 4000
    url1, p1 = n.make_audio("你好", v, http, _key_file(tmp_path), popen=lambda *a, **k: popens.append((a, k)))
    url2, p2 = n.make_audio("你好", v, http, _key_file(tmp_path), popen=lambda *a, **k: popens.append((a, k)))
    assert url1 != url2 and n.FILE_RE.match(os.path.basename(p1)) and url1 == V["url_base"] + os.path.basename(p1)
    mine = sorted(x for x in os.listdir(d) if n.FILE_RE.match(x))
    assert not any(f.exists() for f in old) and all(f.exists() for f in fresh)
    assert os.path.basename(p2) in mine and not stale.exists() and other.exists()
    argv, kw = popens[0]
    assert argv[0][:3] == ["sh", "-c", 'sleep "$1"; rm -f -- "$2"'] and argv[0][-2:] == ["300", p1]
    assert kw["start_new_session"] is True

    # Fails if: when the delayed delete cannot start, the public file silently stays -> must delete it and raise AzureError (fallback)
    def bad_popen(*a, **k):
        raise OSError("no fork")
    before = set(os.listdir(d))
    with pytest.raises(n.AzureError, match="delayed delete"):
        n.make_audio("你好", v, http, _key_file(tmp_path), popen=bad_popen)
    assert set(os.listdir(d)) <= before


def test_make_audio_partial_write_removed_and_prune_tolerates_races(tmp_path, monkeypatch):
    # Fails if: a partial write (disk full) leaves a file in the public dir; prune crashes on a just-deleted file
    # (wrongly falling back to tts.speak)
    n = _node()
    import builtins
    import os
    d = tmp_path / "gideon_tts"
    d.mkdir()
    v = {**V, "dir": str(d)}

    def http(url, body, headers, timeout=20):
        return b"T" if "issueToken" in url else b"\x00" * 4000
    real_open = builtins.open

    class Full:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, b):
            self.f.write(b[:10])
            raise OSError(28, "No space left")

    def fake_open(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return Full(f) if str(path).startswith(str(d)) and "w" in mode else f
    monkeypatch.setattr(builtins, "open", fake_open)
    with pytest.raises(n.AzureError, match="write file failed"):
        n.make_audio("你好", v, http, _key_file(tmp_path), popen=lambda *a, **k: None)
    monkeypatch.setattr(builtins, "open", real_open)
    assert os.listdir(d) == []
    (d / ("s_%032x.mp3" % 1)).write_bytes(b"x")
    real_mtime = os.path.getmtime

    def racy(p):
        if p.endswith("%032x.mp3" % 1):
            raise FileNotFoundError(p)
        return real_mtime(p)
    monkeypatch.setattr(os.path, "getmtime", racy)
    assert n.prune(str(d), 1, 300) == 0


def test_azure_failure_falls_back_to_tts_speak(monkeypatch):
    # Fails if: Azure failure means no playback / no fallback note / the old tts.microsoft_say is still called / no engine does not default to tts_speak; or Azure succeeds but the fallback is still used
    n = _node()
    import sys
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(
        {"entities": ["media_player.x"], "message": "你好", "voice": V}).encode()).decode()])
    got = []

    def say(e, m, url=None):
        got.append(url)
        return {"entity_id": e, "call": "ok", "played": True}

    def boom(m, v):
        raise n.AzureError("tts HTTP 429")
    out = n.main(make=boom, say=say)
    assert out["engine"] == "tts_speak" and out["azure_error"] == "tts HTTP 429" and got == [None]
    out = n.main(make=lambda m, v: (_ for _ in ()).throw(OSError("disk")), say=say)
    assert out["engine"] == "tts_speak" and "OSError" in out["azure_error"]
    out = n.main(make=lambda m, v: ("http://h/local/gideon_tts/s_x.mp3", "/p"), say=say)
    assert out["engine"] == "azure" and got[-1] == "http://h/local/gideon_tts/s_x.mp3"
    # end-to-end fallback: after make fails, the real say_one calls /services/tts/speak (not microsoft_say) and reads the speaker state back
    calls = []
    states = iter(["idle", "playing"])

    def req(path, data=None, timeout=30):
        calls.append((path, data))
        if data is not None:
            return []
        if path == "/states/tts.microsoft_text_to_speech":
            return {"state": "2026-12-11T22:39:27+00:00", "attributes": {}}
        return {"state": next(states), "attributes": {}}
    out = n.main(make=boom, say=lambda e, m, url=None: n.say_one(e, m, req=req, sleep=lambda s: None, url=url))
    assert out["engine"] == "tts_speak" and out["results"][0]["played"] is True
    assert calls[2] == ("/services/tts/speak", {
        "entity_id": "tts.microsoft_text_to_speech",
        "media_player_entity_id": "media_player.x",
        "message": "你好",
    })
    assert not any("microsoft_say" in p for p, _ in calls)
    # without voice it goes straight to tts.speak, no azure_error
    calls.clear()
    states = iter(["idle", "playing"])
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(
        {"entities": ["media_player.x"], "message": "纯退路"}).encode()).decode()])
    out = n.main(make=boom, say=lambda e, m, url=None: n.say_one(e, m, req=req, sleep=lambda s: None, url=url))
    assert out["engine"] == "tts_speak" and "azure_error" not in out and out["results"][0]["played"] is True
    assert calls[2] == ("/services/tts/speak", {
        "entity_id": "tts.microsoft_text_to_speech",
        "media_player_entity_id": "media_player.x",
        "message": "纯退路",
    })
    # the connector records the fallback in the receipt; a missing engine defaults to tts_speak
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    fb = {"engine": "tts_speak", "azure_error": "tts HTTP 429",
          "results": [{"entity_id": "media_player.mia", "call": "ok", "played": True}]}
    r = sayroom.say_room({"text": "x", "room": "mia"}, _ctx({"say": fb}, []))
    assert r["ok"] and r["engine"] == "tts_speak" and "fell back" in r["note"] and "tts.speak" in r["note"] and "429" in r["note"]
    assert "microsoft_say" not in r["note"]
    assert "fell back" in sayroom.verify_say({}, r, None)[1]["note"]
    fb_no_eng = {"results": [{"entity_id": "media_player.mia", "call": "ok", "played": True}]}
    r2 = sayroom.say_room({"text": "x", "room": "mia"}, _ctx({"say": fb_no_eng}, []))
    assert r2["engine"] == "tts_speak" and "tts.speak" in r2["note"]


def test_node_play_media_uses_url_only_from_make():
    # Fails if: the Azure path does not use play_media (music) or uses the wrong URL
    n = _node()
    calls = []
    states = iter(["idle", "playing"])

    def req(path, data=None, timeout=30):
        calls.append((path, data))
        return [] if data is not None else {"state": next(states), "attributes": {}}
    out = n.say_one("media_player.x", "hi", req=req, url="http://h/local/gideon_tts/s_a.mp3")
    assert out["played"] and calls[1] == ("/services/media_player/play_media", {
        "entity_id": "media_player.x", "media_content_id": "http://h/local/gideon_tts/s_a.mp3",
        "media_content_type": "music"})


@pytest.mark.parametrize("raw,want", [
    ("吃饭了", "吃饭了哦"),
    ("赶紧下楼!", "快下楼哦"),
    ("吃饭了!快下来!!", "吃饭了，快下来哦"),
    ("必须关窗。", "要关窗哦"),
    ("立刻关窗!", "立刻关窗哦"),          # never lower urgency: 立刻 is not softened
    ("辛苦啦", "辛苦啦"),
    ("要不要喝水?", "要不要喝水?"),
    ("Dinner is ready!", "Dinner is ready"),
])
def test_sweeten_uniform_gentle_tone(raw, want):
    # Fails if: wording skips the gentle template (harsh words / ! kept, no particle) or breaks questions / English
    assert sayroom.sweeten(raw, CFG["tone"], 200) == want


def test_sweeten_respects_limit_and_say_room_applies_it(monkeypatch):
    # Fails if: appending a particle exceeds the limit (node rejects); or say_room bypasses the template
    assert sayroom.sweeten("字" * 200, CFG["tone"], 200) == "字" * 200
    # Fails if: replacements push 200 chars over the limit (node rejects) -> must keep the original
    assert sayroom.sweeten("赶紧" * 100, {"replace": {"赶紧": "快快快"}}, 200) == "赶紧" * 100
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)
    seen = []
    ok = {"results": [{"entity_id": "media_player.mia", "call": "ok", "played": True}]}
    sayroom.say_room({"text": "赶紧睡觉!", "room": "mia"}, _ctx({"say": ok}, seen))
    assert seen[-1]["message"] == "快睡觉哦"
