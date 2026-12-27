# -*- coding: utf-8 -*-
"""Cloned master-bedroom voice + replay + audio reachable only at home (bl-d1722896): who may use the cloned voice (pure function), graph say-room, the node's
temporary LAN server and replay records. Synthesis, ssh and process launches are all fakes; only the temp server really runs, on loopback."""
from __future__ import annotations

import base64
import http.client
import io
import json
import os
import socket
import sys
import threading
import time
import wave

import pytest

from gideon.adapters import flowgraph as FG
from gideon.connectors import sayroom
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from tests.test_connectors import Ctx
from tests.test_sayroom import CFG, ROOT, _node

CLI, MCP = "cli:alex", "mcp:owner"
BED, BATH = "media_player.bedroom", "media_player.master_bathroom"
OK = {"entity_id": BED, "call": "ok", "played": True}


@pytest.fixture(autouse=True)
def _no_dev_session(monkeypatch):
    monkeypatch.delenv(DISPATCH_SESSION_ENV, raising=False)


# ---------------------------------------------------------------- who may use the cloned voice

def _block(**kw):
    args = {"text": "下午三点有芭蕾课哦", "speakers": [BED], "principal": CLI, "alert": False, **kw}
    return sayroom.clone_block(CFG, **args)


def test_clone_only_for_home_entry_in_master_bedroom():
    # Red if: the master bedroom's own entry can't use the cloned voice; or other rooms / multi-room / external entry (in-car Grok) / no principal can
    assert _block() == "" and _block(principal="feishu:ou_x") == "" and _block(principal="ha_user:u") == ""
    assert "master bedroom" in _block(speakers=["media_player.mia"])
    assert "master bedroom" in _block(speakers=[BED, BATH])
    assert "Xiaoxiao" in _block(principal=MCP) and "Xiaoxiao" in _block(principal="") and "Xiaoxiao" in _block(principal="mystery:x")


def test_clone_config_only_opens_master_bedroom():
    # Red if: other rooms are opened before Alex has listened to it
    assert CFG["clone"]["speakers"] == [BED]
    assert CFG["clone"]["default"] == "elsa" and CFG["clone"]["voices"] == ["elsa", "mia", "sam", "xiaoxiao"]


def test_safety_alerts_always_use_xiaoxiao():
    # Red if: a safety alert (explicit alert or alert-like text) uses the cloned voice
    assert "safety alerts" in _block(alert=True)
    for text in ("厨房漏水啦", "烟雾报警器响了哦", "燃气好像没关哦"):
        assert "safety alerts" in _block(text=text), text


@pytest.mark.parametrize("text", ["加 .5 毫升哦", "得了1.5分哦", "一共1,000块哦", "门关了?", "湿度<30哦",
                                  "一起去酒吧哦", "马上 stop 哦"])
def test_texts_clone_voice_still_gets_wrong_fall_back(text):
    # Red if: spellings the word check can't catch being misread (bl-dc1c7708 / a64d3ced / b81ad0fc / 3cd6e001 unfixed) still go to the cloned voice
    assert _block(text=text)


def test_family_names_and_plain_numbers_still_clone():
    # Red if: the guard is too wide and ordinary sentences (family English names, whole hours) fall back to 晓晓
    for text in ("Mia 该睡觉啦", "下午3点半出发哦", "快下来吃饭吧"):
        assert _block(text=text) == "", text


# ---------------------------------------------------------------- graph say-room

class Ssh:
    """Fake ssh: replies by script and op, records argv / stdin."""

    def __init__(self, say=None, voice="elsa", replay=None):
        self.say = say or {"engine": "clone", "results": [OK]}
        self.voice, self.replay, self.calls = voice, replay, []

    def __call__(self, argv, input=None, timeout=60):
        payload = json.loads(base64.b64decode(argv[-1].split()[-1].strip("'")))
        self.calls.append((payload, argv, input))
        if payload.get("op") == "state":
            if self.voice is None:
                return 255, "", "ssh: connect to host x port 22: Connection refused"
            return 0, json.dumps({"state": {"entity_id": "input_select.gideon_voice", "state": self.voice}}), ""
        return 0, json.dumps(self.replay if payload.get("op") == "replay" else self.say), ""

    def ops(self):
        return [c[0].get("op", "say") for c in self.calls]


def _speaker(seen, result=None):
    def speak(text, *, origin, voice_id):
        seen.append((text, origin, voice_id))
        return result or {"ok": True, "use": "clone", "wav": b"RIFF-fake-wav", "spoken": text}
    return speak


def _ctx(ssh, principal=CLI):
    ctx = Ctx(ssh)
    ctx.principal = principal
    return ctx


def _say(ssh, seen, params=None, principal=CLI, speak=None):
    return sayroom.say_room(params or {"text": "吃饭了", "room": "bedroom"}, _ctx(ssh, principal),
                            speak=speak or _speaker(seen))


def test_bedroom_uses_selected_clone_voice_and_audio_goes_over_stdin():
    # Red if: the dropdown voice has no effect; audio goes into argv (too long / visible to remote ps)
    ssh, seen = Ssh(voice="sam"), []
    r = _say(ssh, seen)
    assert seen == [("吃饭了哦", "broadcast", "sam")]
    assert r["ok"] and r["engine"] == "clone" and r["voice"] == "sam" and r["spoken"] == "吃饭了哦"
    payload, argv, stdin = ssh.calls[-1]
    b64 = base64.b64encode(b"RIFF-fake-wav").decode()
    assert b64 in stdin and not any(b64 in a for a in argv)
    assert payload["voice_id"] == "sam" and payload["local"] == CFG["local"] and payload["voice"]   # 晓晓 kept as fallback


@pytest.mark.parametrize("state", [None, "unavailable", "unknown", "somebody"])
def test_unreadable_selection_uses_default_elsa(state):
    # Red if: unreadable or unknown dropdown value means no sound or a different voice
    seen = []
    _say(Ssh(voice=state), seen)
    assert seen[0][2] == "elsa"


def test_switch_to_xiaoxiao_takes_effect_immediately():
    # Red if: 晓晓 is selected yet synthesis runs; or the receipt doesn't show why
    ssh, seen = Ssh(voice="xiaoxiao", say={"engine": "azure", "results": [OK]}), []
    r = _say(ssh, seen)
    assert seen == [] and r["voice"] == "xiaoxiao" and "Xiaoxiao" in r["voice_note"] and "note" not in r
    assert "GIDEON_BUNDLE = {}" in ssh.calls[-1][2]


@pytest.mark.parametrize("params,principal", [
    ({"text": "吃饭了", "room": "bedroom"}, MCP),
    ({"text": "吃饭了", "room": "mia"}, CLI),
    ({"text": "吃饭了", "room": "bedroom", "alert": True}, CLI),
])
def test_not_eligible_never_synthesizes(params, principal):
    # Red if: external entry / other room / alert still synthesizes the cloned voice, or still reads the dropdown
    ssh, seen = Ssh(say={"engine": "azure", "results": [OK]}), []
    r = _say(ssh, seen, params, principal)
    assert seen == [] and r["voice"] == "xiaoxiao" and ssh.ops() == ["say"]


@pytest.mark.parametrize("speak", [
    lambda *a, **k: {"ok": False, "use": "xiaoxiao", "code": "disabled", "reason": "speech synthesis disabled"},
    lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
])
def test_synthesis_failure_falls_back_to_xiaoxiao(speak):
    # Red if: a synthesis failure silences the whole announcement, or the receipt doesn't say it fell back
    ssh = Ssh(say={"engine": "azure", "results": [OK]})
    r = _say(ssh, [], speak=speak)
    assert r["ok"] and r["voice"] == "xiaoxiao" and "not synthesized" in r["note"]
    assert "GIDEON_BUNDLE = {}" in ssh.calls[-1][2]


def test_unknown_play_outcome_is_not_retried():
    # Red if: an unknown call outcome is recorded failed or replayed via 晓晓
    ssh = Ssh(say={"engine": "clone", "results": [{"entity_id": BED, "call": "unknown", "played": False}]})
    with pytest.raises(RemoteOutcomeUnknown):
        _say(ssh, [])
    assert ssh.ops() == ["state", "say"]


def test_dry_run_neither_synthesizes_nor_calls_ha(monkeypatch):
    # Red if: a dev session without real=true still synthesizes / reads HA
    monkeypatch.setenv(DISPATCH_SESSION_ENV, "sid-9")
    ssh, seen = Ssh(), []
    with pytest.raises(BeforeEffectError, match="dry-run"):
        _say(ssh, seen)
    with pytest.raises(BeforeEffectError, match="replay"):
        _say(ssh, seen, {"text": "再说一遍"})
    assert seen == [] and ssh.calls == []


@pytest.mark.parametrize("text", ["没听清", "没听清楚啊", "再说一遍", "请再说一次", "没听清，再说一遍。", "重播", "Say again"])
def test_replay_phrases(text):
    assert sayroom.is_replay(text)


@pytest.mark.parametrize("text", ["吃饭了", "明天再说吧", "再说一遍给奶奶听的话要大声", "没听清的话可以问我"])
def test_ordinary_sentences_are_not_replay(text):
    # Red if: a normal sentence containing 「再说 / 没听清」 is treated as replay and not read out
    assert not sayroom.is_replay(text)


def test_replay_does_not_resynthesize():
    # Red if: 「没听清」 goes through synthesis / dropdown read / sensor read
    got = {"replay": "ok", "engine": "clone", "voice": "elsa", "text": "吃饭了哦", "speakers": [BED], "results": [OK]}
    ssh, seen = Ssh(replay=got), []
    r = _say(ssh, seen, {"text": "没听清"})
    assert seen == [] and ssh.ops() == ["replay"]
    assert ssh.calls[0][0]["entities"] == []
    assert r["replayed"] and r["spoken"] == "吃饭了哦" and r["voice"] == "elsa" and r["played"] == [BED]
    _say(ssh, seen, {"text": "再说一遍", "room": "bedroom"})
    assert ssh.calls[-1][0]["entities"] == [BED]


def test_outside_entry_cannot_replay():
    # Red if: in-car Grok / public MCP reads the words played at home via 「再说一遍」 (receipt carries the text)
    ssh = Ssh()
    with pytest.raises(BeforeEffectError, match="home entry points"):
        _say(ssh, [], {"text": "再说一遍"}, MCP)
    assert ssh.calls == []


def test_replay_with_nothing_recent_fails_cleanly():
    with pytest.raises(BeforeEffectError, match="last 5 minutes"):
        _say(Ssh(replay={"replay": "none", "results": []}), [], {"text": "没听清"})


def test_graph_matches_design_doc_and_every_edge():
    ssh = Ssh()
    flow = sayroom.Flow(CFG, {}, _ctx(ssh), speak=_speaker([]))
    app = flow.build()
    assert FG.doc_problem(app, ROOT / "docs/design/say-room.md", "say-room") is None
    assert flow.kind({"text": "没听清", "again": True}) == "replay" and flow.kind({"text": "吃饭了"}) == "fresh"
    assert flow.after_choose({"voice_id": "elsa"}) == "clone" and flow.after_choose({"voice_id": ""}) == "plain"


# ---------------------------------------------------------------- node: temporary LAN server

def _serve_ns():
    ns = {"__name__": "served"}
    exec(compile(_node().SERVE_SRC, "serve", "exec"), ns)
    return ns


def _start(tmp_path, ttl=1.0, allow="127.0.0.0/8", deny=()):
    path = tmp_path / "a.wav"
    path.write_bytes(b"0123456789")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]
    t = threading.Thread(target=_serve_ns()["serve"], args=(sock, str(path), "n.wav", ttl, allow, set(deny)), daemon=True)
    t.start()
    return port, t


def _get(port, path="/n.wav", method="GET", headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read(), dict(r.getheaders())
    finally:
        c.close()


def test_server_serves_one_file_marks_fetch_then_expires(tmp_path):
    # Red if: the URL doesn't expire; HEAD counts as "speaker fetched it"; other paths can be fetched
    port, t = _start(tmp_path)
    marker = tmp_path / "n.wav.fetched"
    assert _get(port, method="HEAD")[0] == 200 and not marker.exists()
    for bad in ("/", "/a.wav", "/n.wav/../a.wav", "/n.wav?x=1"):
        assert _get(port, bad)[0] == 404, bad
    status, body, head = _get(port)
    assert (status, body, head["Content-Type"]) == (200, b"0123456789", "audio/wav") and marker.exists()
    status, body, head = _get(port, headers={"Range": "bytes=2-4"})
    assert (status, body, head["Content-Range"]) == (206, b"234", "bytes 2-4/10")
    assert _get(port, headers={"Range": "bytes=-3"})[1] == b"789"
    t.join(5)
    with pytest.raises(OSError):
        _get(port)


@pytest.mark.parametrize("kw,headers", [
    ({"allow": "10.0.1.0/24"}, None),             # outside the subnet
    ({"deny": ("127.0.0.1",)}, None),                # router / reverse proxy
    ({}, {"X-Forwarded-For": "8.8.8.8"}),            # came through a reverse proxy
])
def test_server_refuses_outsiders(tmp_path, kw, headers):
    # Red if: requests from outside the home subnet, router hairpin or a reverse proxy get the audio
    port, _ = _start(tmp_path, **kw)
    assert _get(port, headers=headers)[0] == 403
    assert not (tmp_path / "n.wav.fetched").exists()


# ---------------------------------------------------------------- node: play, record, replay

LOCAL = {"host": "10.0.1.252", "allow": "10.0.1.0/24", "deny": ["10.0.1.1"], "replay_s": 300}


def _wav(seconds=1.0):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * int(24000 * seconds))
    return buf.getvalue()


@pytest.fixture
def node(monkeypatch, tmp_path):
    n = _node()
    monkeypatch.setattr(n, "PRIVATE_DIR", str(tmp_path / "private"))
    monkeypatch.setattr(n, "schedule_delete", lambda *a, **k: None)     # tests start no sleep process
    monkeypatch.setattr(n.time, "sleep", lambda s: None)
    return n


class Speakers:
    """Fake speaker + fake temp server: fetches=False means the speaker never fetched it."""

    def __init__(self, node, fetches=True):
        self.node, self.fetches, self.served, self.said, self.markers = node, fetches, [], [], {}

    def pub(self, path, local):
        url = "http://10.0.1.252:5000/%d-%d.%s" % (id(self), len(self.served), path.rsplit(".", 1)[1])
        with open(path, "rb") as fh:
            self.served.append((url, fh.read()))
        self.markers[url] = os.path.join(os.path.dirname(path), url.rsplit("/", 1)[1] + ".fetched")
        return url, self.markers[url]

    def check(self, url):
        pass

    def say(self, entity, message, url=None):
        self.said.append((entity, message, url))
        if url in self.markers and self.fetches:
            with open(self.markers[url], "w") as fh:
                fh.write("10.0.1.59")
        return {"entity_id": entity, "call": "ok", "states": ["playing"], "played": True}


def _run(node, monkeypatch, sp, payload, wav=None, make=None):
    monkeypatch.setattr(node, "GIDEON_BUNDLE", {"wav": base64.b64encode(wav).decode()} if wav else {})
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(payload).encode()).decode()])
    return node.main(make=make or (lambda *a: pytest.fail("must not synthesize 晓晓")), say=sp.say, pub=sp.pub, check=sp.check)


def _payload(**kw):
    return {"entities": [BED], "message": "吃饭了哦", "local": LOCAL, "voice_id": "elsa", **kw}


def test_clone_audio_stays_private_and_replays_same_bytes(node, monkeypatch):
    # Red if: cloned audio is written to a public dir / permissions opened; replay re-synthesizes or plays something else
    sp, wav = Speakers(node), _wav()
    out = _run(node, monkeypatch, sp, _payload(), wav=wav)
    assert out["engine"] == "clone" and out["results"][0]["played"] and out["results"][0]["fetched"]
    assert sp.said[0][2].startswith("http://10.0.1.252:") and "/local/" not in sp.said[0][2]
    d = node.PRIVATE_DIR
    assert os.stat(d).st_mode & 0o777 == 0o700
    assert all(os.stat(os.path.join(d, f)).st_mode & 0o777 == 0o600 for f in os.listdir(d) if f.startswith(("a_", "last_")))
    before = len(sp.served)
    again = _run(node, monkeypatch, sp, {"op": "replay", "entities": [], "local": LOCAL})
    assert again["replay"] == "ok" and again["speakers"] == [BED] and again["text"] == "吃饭了哦" and again["voice"] == "elsa"
    assert sp.served[before][1] == wav and sp.said[-1][2] == sp.served[before][0] != sp.said[0][2]


def test_speaker_that_never_fetches_is_not_played(node, monkeypatch):
    # Red if: counted as played once HA sets the media though the speaker never got the audio
    out = _run(node, monkeypatch, Speakers(node, fetches=False), _payload(), wav=_wav())
    assert out["results"][0]["played"] is False and "never fetched" in out["results"][0]["error"]


def test_server_failure_falls_back_to_xiaoxiao(node, monkeypatch):
    # Red if: a temp server that won't start silences it, or an unopenable URL is still played
    sp = Speakers(node)

    def broken(url):
        raise OSError("x")
    sp.check = broken
    public = os.path.join(node.PRIVATE_DIR, "..", "public.mp3")
    node.private_dir()
    with open(public, "wb") as fh:
        fh.write(b"\xff" * 2000)
    voice = sayroom.voice_params(CFG)
    out = _run(node, monkeypatch, sp, _payload(voice=voice), wav=_wav(), make=lambda m, v: ("http://ha/local/x.mp3", public))
    assert out["engine"] == "azure" and out["clone_error"] == "OSError"
    assert sp.said == [(BED, "吃饭了哦", "http://ha/local/x.mp3")]


REPLAY = {"op": "replay", "entities": [], "local": LOCAL}


def test_replay_keeps_latest_per_room_and_respects_ttl(node, monkeypatch):
    # Red if: expired ones can be replayed; a given room plays another room's; the same speaker digs up an older one
    sp = Speakers(node)
    _run(node, monkeypatch, sp, _payload(message="第一条哦"), wav=_wav())
    _run(node, monkeypatch, sp, _payload(entities=[BATH], message="第二条哦"), wav=_wav())
    assert node.recall([], 300)[1]["text"] == "第二条哦"
    assert node.recall([BED], 300)[1]["text"] == "第一条哦"
    assert node.recall([], 300, now=time.time() + 301) is None
    node.prune_private(300, now=time.time() + 301)
    assert os.listdir(node.PRIVATE_DIR) == []
    assert _run(node, monkeypatch, sp, REPLAY)["replay"] == "none"


def test_each_record_has_its_own_file_and_newest_time_wins(node, monkeypatch):
    # Red if: two writes use one file → the older one's delayed delete removes the new record; a late old write overwrites the new one
    deleted = []
    monkeypatch.setattr(node, "schedule_delete", lambda path, after, popen=None: deleted.append((path, after)))
    ok = [{"entity_id": BED, "call": "ok", "played": True}]
    node.remember(ok, {"id": "aa", "t": time.time(), "text": "新的"}, 300)
    node.remember(ok, {"id": "bb", "t": time.time() - 100, "text": "旧的"}, 300)
    assert len({p for p, _ in deleted}) == 2 and {a for _, a in deleted} == {300}
    assert node.recall([], 300)[1]["text"] == "新的"


def test_audio_outlives_record_so_late_replay_still_has_it(node, monkeypatch):
    # Red if: audio deleted on schedule first but the record remains → 「没听清」 at the deadline finds a record with no sound
    deleted = []
    monkeypatch.setattr(node, "schedule_delete", lambda path, after, popen=None: deleted.append((path, after)))
    _run(node, monkeypatch, Speakers(node), _payload(), wav=_wav())
    after = {os.path.basename(p)[:2]: a for p, a in deleted}
    assert after["a_"] == 300 + node.AUDIO_GRACE and after["la"] == 300


def test_replay_never_substitutes_a_missing_clone(node, monkeypatch):
    # Red if: that audio is gone and it is re-read in another voice
    sp = Speakers(node)
    _run(node, monkeypatch, sp, _payload(), wav=_wav())
    for f in os.listdir(node.PRIVATE_DIR):
        if f.startswith("a_"):
            os.remove(os.path.join(node.PRIVATE_DIR, f))
    said = len(sp.said)
    out = _run(node, monkeypatch, sp, REPLAY)
    assert out["results"][0]["call"] == "rejected" and len(sp.said) == said


def test_xiaoxiao_without_private_copy_replaces_older_record(node, monkeypatch):
    # Red if: nothing is recorded when the 晓晓 copy fails to save → 「再说一遍」 plays the previous one
    sp = Speakers(node)
    _run(node, monkeypatch, sp, _payload(message="上一条哦"), wav=_wav())
    voice = sayroom.voice_params(CFG)
    missing = os.path.join(node.PRIVATE_DIR, "nope.mp3")
    _run(node, monkeypatch, sp, _payload(message="这一条哦", voice=voice), make=lambda m, v: ("http://ha/x.mp3", missing))
    said = len(sp.said)
    out = _run(node, monkeypatch, sp, REPLAY)
    assert out["text"] == "这一条哦" and out["voice"] == "xiaoxiao" and out["results"][0]["call"] == "rejected"
    assert len(sp.said) == said


def test_unfetched_play_does_not_replace_last_heard(node, monkeypatch):
    # Red if: one the speaker never fetched (surely silent) displaces the last one actually played
    _run(node, monkeypatch, Speakers(node), _payload(message="听到过的哦"), wav=_wav())
    _run(node, monkeypatch, Speakers(node, fetches=False), _payload(message="没出声的哦"), wav=_wav())
    assert node.recall([], 300)[1]["text"] == "听到过的哦"


def test_record_time_is_when_it_was_heard(node, monkeypatch):
    # Red if: sorted by synthesis start time, so one started first but heard later counts as older
    clock = [1000.0]
    monkeypatch.setattr(node.time, "time", lambda: clock[0])
    sp = Speakers(node)
    real = sp.say
    sp.say = lambda *a, **k: (clock.__setitem__(0, 1020.0), real(*a, **k))[1]
    _run(node, monkeypatch, sp, _payload(), wav=_wav())
    assert node.recall([], 300, now=1021.0)[1]["t"] == 1020.0


def test_tts_speak_message_is_never_resynthesized(node, monkeypatch):
    # Red if: for one without saved audio, 「没听清」 calls TTS again (re-synthesis) or digs up an older one
    sp = Speakers(node)
    _run(node, monkeypatch, sp, _payload(message="上一条哦"), wav=_wav())
    _run(node, monkeypatch, sp, _payload(message="退路那条哦"))
    said = len(sp.said)
    out = _run(node, monkeypatch, sp, REPLAY)
    assert out["text"] == "退路那条哦" and out["results"][0]["call"] == "rejected" and len(sp.said) == said


def test_no_fallback_note_when_no_voice_configured(monkeypatch):
    # Red if: 晓晓 isn't configured at all yet the receipt says "Azure failed, fell back"
    cfg = {k: v for k, v in CFG.items() if k != "voice"}
    monkeypatch.setattr(sayroom, "load", lambda: cfg)
    r = _say(Ssh(say={"engine": "tts_speak", "results": [OK]}), [], {"text": "吃饭了", "room": "mia"})
    assert r["engine"] == "tts_speak" and "note" not in r


def test_clone_server_failing_at_play_time_still_falls_back(node, monkeypatch):
    # Red if: probe uses one server and playback starts another, so a second failure silences it; receipt still says cloned after fallback
    sp, n_checks = Speakers(node), []

    def second_fails(url):
        n_checks.append(url)
        if len(n_checks) == 2:
            raise OSError("x")
    sp.check = second_fails
    node.private_dir()
    public = os.path.join(node.PRIVATE_DIR, "..", "public.mp3")
    with open(public, "wb") as fh:
        fh.write(b"\xff" * 2000)
    out = _run(node, monkeypatch, sp, _payload(entities=[BED, BATH], voice=sayroom.voice_params(CFG)), wav=_wav(),
               make=lambda m, v: ("http://ha/local/x.mp3", public))
    assert out["engine"] == "azure" and [s[2] for s in sp.said] == ["http://ha/local/x.mp3"] * 2
    assert node.recall([], 300)[1]["voice"] == "xiaoxiao"


def test_symlinked_private_dir_is_never_read_or_pruned(node, monkeypatch, tmp_path):
    # Red if: that name under /tmp is pre-made as a symlink and cleanup deletes a file elsewhere
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    os.symlink(victim, node.PRIVATE_DIR)
    node.prune_private(1, now=time.time() + 100)
    assert (victim / "keep.txt").exists() and node.recall([], 300) is None
    with pytest.raises(OSError):
        node.private_dir()


@pytest.mark.parametrize("bad", [
    {**LOCAL, "host": "8.8.8.8", "allow": "8.8.8.0/24"}, {**LOCAL, "allow": "0.0.0.0/0"},
    {**LOCAL, "host": "0.0.0.0"}, {**LOCAL, "replay_s": 5}, {**LOCAL, "deny": ["x"]},
    {**LOCAL, "host": "fd00::2", "allow": "fd00::/64"},       # the server is IPv4 only: letting an IPv6 config through fails to start
])
def test_node_refuses_to_serve_outside_home(node, bad):
    # Red if: the temp server can be bound to a public address / all interfaces, or serves any source
    assert node.check_local(bad)
    assert node.check_local(CFG["local"]) is None


def test_publish_binds_lan_address_and_expires(node, tmp_path, monkeypatch):
    # Red if: binds 0.0.0.0; the server has no exit deadline (URL valid forever)
    path = tmp_path / "a.wav"
    path.write_bytes(_wav(3))
    started = []

    def popen(argv, **kw):
        started.append((argv, kw))
    url, marker = node.publish(str(path), {**LOCAL, "host": "127.0.0.1", "allow": "127.0.0.0/16"}, popen=popen)
    argv, kw = started[0]
    assert url.startswith("http://127.0.0.1:") and url.endswith(".wav") and marker.endswith(".wav.fetched")
    assert argv[1] == "-c" and argv[6] == "33" and kw["start_new_session"] and len(kw["pass_fds"]) == 1


def test_probing_part_of_the_audio_is_not_a_fetch(tmp_path):
    # Red if: the speaker only probed the audio head / tail and hung up, yet it counts as fetched (→ reports played)
    port, _ = _start(tmp_path, ttl=2.0)
    marker = tmp_path / "n.wav.fetched"
    assert _get(port, headers={"Range": "bytes=0-3"})[0] == 206 and not marker.exists()
    assert _get(port, headers={"Range": "bytes=-3"})[0] == 206 and not marker.exists()
    assert _get(port, headers={"Range": "bytes=4-"})[0] == 206 and marker.exists()      # ranges add up to the whole file


def test_unconfirmed_play_does_not_replace_last_heard(node, monkeypatch):
    # Red if: one HA accepted but didn't confirm displaces the last one actually played
    _run(node, monkeypatch, Speakers(node), _payload(message="听到过的哦"), wav=_wav())
    sp = Speakers(node)
    sp.say = lambda e, m, url=None: {"entity_id": e, "call": "ok", "states": ["idle"], "played": False}
    _run(node, monkeypatch, sp, _payload(message="不知道响没响哦", voice=None))
    assert node.recall([], 300)[1]["text"] == "听到过的哦"


def test_fetched_but_unconfirmed_play_is_not_recorded(node, monkeypatch):
    # Red if: audio fetched but HA didn't confirm, recorded as latest and covers the last really played one
    _run(node, monkeypatch, Speakers(node), _payload(message="听到过的哦"), wav=_wav())
    sp = Speakers(node)
    real = sp.say
    sp.say = lambda *a, **k: {**real(*a, **k), "played": False}
    out = _run(node, monkeypatch, sp, _payload(message="不知道响没响哦"), wav=_wav())
    assert out["results"][0]["fetched"] and node.recall([], 300)[1]["text"] == "听到过的哦"


def test_record_order_follows_dispatch_not_readback(node, monkeypatch):
    # Red if: sorted by readback completion time, so one sent first but read back slowly overrides the later one
    monkeypatch.setattr(node.time, "time", lambda: 1050.0)
    for text, at, rid in (("后下发的哦", 1010.0, "bb"), ("先下发但读回慢的哦", 1000.0, "aa")):
        node.remember([{"entity_id": BED, "call": "ok", "played": True, "at": at}],
                      {"id": rid, "t": 1050.0, "text": text}, 300)
    assert node.recall([], 300)[1]["text"] == "后下发的哦"
    calls = {"n": 0}

    def req(path, data=None, timeout=30):
        if data is not None:
            return {}
        calls["n"] += 1
        return {"state": "idle" if calls["n"] == 1 else "playing", "attributes": {}}
    out = node.say_one(BED, "x", req=req, url="http://10.0.1.252:1/a.wav")
    assert out["played"] and out["at"] == 1050.0


def test_replay_servers_are_probed_together(node, monkeypatch):
    # Red if: probing one by one with a slow later one expires the first URL before any speaker gets the request
    both = threading.Barrier(2, timeout=5)
    sp = Speakers(node)
    path = os.path.join(node.private_dir(), "a.wav")
    with open(path, "wb") as fh:
        fh.write(_wav())
    served = node.prepare([BED, BATH], path, LOCAL, pub=sp.pub, check=lambda url: both.wait())
    assert set(served) == {BED, BATH}


def test_half_written_private_file_is_removed(node, monkeypatch):
    # Red if: a failed write / rename leaves a .part with words or audio and nobody schedules deletion
    def broken(*a, **k):
        raise OSError("disk full")
    node.private_dir()
    monkeypatch.setattr(node.os, "replace", broken)
    with pytest.raises(OSError):
        node.store_audio(_wav(), "wav", 300)
    assert os.listdir(node.PRIVATE_DIR) == []


def test_each_speaker_keeps_its_own_heard_time(node, monkeypatch):
    # Red if: one timestamp after all speakers read back → a slow speaker sorts an old announcement after a new one
    clock, sp = [1000.0], Speakers(node)
    monkeypatch.setattr(node.time, "time", lambda: clock[0])
    bed_done, real = threading.Event(), sp.say

    def say(entity, message, url=None):
        out = real(entity, message, url=url)
        if entity == BATH:
            assert bed_done.wait(5)
            time.monotonic()
            clock[0] = 1012.0
        return out
    sp.say = say
    pop = node.play_prepared

    def play(entity, *a, **k):
        r = pop(entity, *a, **k)
        if entity == BED:
            threading.Timer(0.05, bed_done.set).start()
        return r
    monkeypatch.setattr(node, "play_prepared", play)
    out = _run(node, monkeypatch, sp, _payload(entities=[BED, BATH]), wav=_wav())
    assert node.recall([BED], 300, now=1013.0)[1]["t"] == 1000.0
    assert node.recall([BATH], 300, now=1013.0)[1]["t"] == 1012.0
    assert all("at" not in r for r in out["results"])


def test_replay_receipt_reports_the_words_actually_spoken(node, monkeypatch):
    # Red if: text rewritten before synthesis but the replay receipt reports the original
    sp = Speakers(node)
    _run(node, monkeypatch, sp, _payload(message="吃饭了哦", spoken="开饭啦"), wav=_wav())
    assert _run(node, monkeypatch, sp, REPLAY)["text"] == "开饭啦"


def test_private_audio_is_not_kept_when_expiry_cannot_be_scheduled(node, monkeypatch):
    # Red if: the delayed delete can't start and the recording stays on disk
    def broken(*a, **k):
        raise OSError("fork")
    monkeypatch.setattr(node, "schedule_delete", broken)
    with pytest.raises(OSError):
        node.store_audio(_wav(), "wav", 300)
    assert os.listdir(node.PRIVATE_DIR) == []
    node.remember([{"entity_id": BED, "call": "ok", "played": True}], {"id": "aa", "t": time.time(), "text": "x"}, 300)
    assert os.listdir(node.PRIVATE_DIR) == []


def test_tone_rewrite_cannot_turn_a_sentence_into_replay(monkeypatch):
    # Red if: polishing turns ordinary text into 「再说一遍」 and an external entry triggers replay past auth
    cfg = {**CFG, "tone": {"replace": {"复述一遍": "再说一遍"}}}
    monkeypatch.setattr(sayroom, "load", lambda: cfg)
    ssh = Ssh(say={"engine": "azure", "results": [OK]})
    _say(ssh, [], {"text": "复述一遍", "room": "bedroom"}, MCP)
    assert ssh.ops() == ["say"]
