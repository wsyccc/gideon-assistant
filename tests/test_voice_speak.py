# -*- coding: utf-8 -*-
"""voice-speak graph + NAS recording library. Model, synthesis and embeddings are injected fakes; NAS scripts really run under sh on a local temp directory
(⛔ no network); PG is a throwaway DB from tests/pgtmp.py."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult, Attempt
from gideon.dev import backlogdb as BD
from gideon.voice import VoiceFail, clips, engine, profiles, rewrite, samecontent, speakflow
from gideon.voice import __main__ as cli

ROOT = Path(__file__).resolve().parents[1]
CFG = engine.load()


# ---------- same-content criterion ----------

@pytest.mark.parametrize("a,b", [
    ("下午三点有芭蕾课", "下午四点有芭蕾课"),                 # time
    ("下午三点有芭蕾课", "下午三点半有芭蕾课"),
    ("下午三点有芭蕾课", "上午三点有芭蕾课"),
    ("今天有芭蕾课", "明天有芭蕾课"),
    ("记得带伞", "记得不带伞"),                               # bring / not bring
    ("记得带伞", "不记得带伞"),                               # "记得" after a negation is not filler
    ("不用提醒你起床", "不用起床"),
    ("车库门关了", "车库门没关"),
    ("下午三点有芭蕾课", "下午三点有游泳课"),                 # activity
    ("爸爸来接你", "妈妈来接你"),                             # who
    ("爸爸接妈妈", "妈妈接爸爸"),                             # same characters, swapped
    ("小明在门口", "小红在门口"),                             # names no word list has
    ("在学校门口等", "在公园门口等"),                         # place
    ("带3个苹果", "带4个苹果"),                               # number
    ("带伞", "带水壶"),                                       # thing
    ("你吃饭了吗", "你吃饭了"),                               # question
    ("你吃饭了？", "你吃饭了。"),
    ("不，要带伞", "不要带伞"),                               # where the negation's clause ends
    ("乒乓球拍，卖完了", "乒乓球，拍卖完了"),                 # where the sentence breaks
    ("我们去酒吧", "我们去酒"),                               # a word where "吧" is not a particle
    ("明天请假", "明天假"),
    ("车库门还没关", "车库门关"),
    ("立即出门", "即将出门"),                                 # leaving now / about to leave
    ("我提醒你今天出门", "我今天出门"),                       # "提醒你" mid-sentence is content
    ("爸爸记得带伞", "爸爸带伞"),
    ("湿度≥30%", "湿度≤30%"),
    ("水位+3", "水位-3"),
    ("价格$30", "价格¥30"),
    ("等3~5分钟", "等3，5分钟"),
    ("到家了吗？到家了。", "到家了。到家了吗？"),             # which sentence is the question
    ("带伞，记得吗", "带伞"),
])
def test_different_content_is_not_the_same(a, b):
    # Red if: any pair is judged the same (the wrong recording plays, or a wrong rewrite passes)
    assert not samecontent.same(a, b) and not samecontent.same(b, a)


@pytest.mark.parametrize("a,b", [
    ("下午三点有芭蕾课。", "下午3点有芭蕾课哦！"),
    ("下午3:30出门", "下午三点半出门啦"),
    ("外面下雨了，记得带伞啊。", "外面下雨啦，带伞哦"),
    ("请携带雨伞", "记得带伞哦"),
    ("提醒一下，下午三点有课，请准时出发。", "下午三点有课，记得准时出门哦。"),
    ("车库门请勿打开", "车库门别打开呀"),
    ("[sigh] 该睡觉了", "该睡觉啦"),
    ("要带水壶", "要记得带水壶哦"),
    ("等3~5分钟", "等3到5分钟"),
    ("看“海洋”书", "看海洋书"),
])
def test_wording_only_differences_are_the_same(a, b):
    # Red if: differences in particles / filler / formal words mean rewrites and recordings are never used
    assert samecontent.same(a, b), samecontent.difference(a, b)


def test_synonyms_and_fillers_never_touch_negation_or_numbers():
    # Red if: someone adds to the word swap table a word that eats a negation or a number
    for hard, soft in samecontent.SYNONYMS:
        plain = hard.split("(")[0]
        assert any(c in samecontent.NEGATION for c in plain) == any(c in samecontent.NEGATION for c in soft), (hard, soft)
    for word in (*samecontent.LEADING, *samecontent.INSIDE, samecontent.PARTICLES):
        plain = word.replace("(?<=[要该])", "").split("(")[0].replace("一下", "")
        assert not set(plain) & set(samecontent.NEGATION + "零一二三四五六七八九十0123456789"), word


# ---------- rewrite ----------

def fake_model(*replies):
    seen = []

    def run(task, **kw):
        seen.append((task, kw))
        data = replies[min(len(seen), len(replies)) - 1]
        if data is None:
            return AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable", "not deployed")])
        return AgentResult(ok=True, backend="qwen", data=data, attempts=[Attempt("qwen", "ok")])
    run.seen = seen
    return run


def said(*texts, mood="warm"):
    return {"sentences": [{"text": t, "mood": mood} for t in texts]}


def test_rewrite_accepts_colloquial_and_only_asks_local_model():
    # Red if: the rewrite takes a cloud chain / consulting is on (someone is waiting for sound)
    run = fake_model(said("下午三点有芭蕾课哦。", mood="reminder"))
    got = rewrite.rewrite("提醒一下，下午三点有芭蕾课。", timeout_s=20, run_fn=run)
    assert got == [{"text": "下午三点有芭蕾课哦。", "mood": "reminder"}]
    task, kw = run.seen[0]
    assert kw["chain"] == ("qwen",) and task.consults == 0 and task.tools == "none" and task.timeout_sec == 20


@pytest.mark.parametrize("bad", ["下午四点有芭蕾课。", "下午三点有游泳课。", "下午三点不用上芭蕾课。"])
def test_rewrite_that_changes_content_is_reasked_then_dropped(bad):
    # Red if: a rewrite that changes the time / activity / negation is read aloud
    run = fake_model(said(bad))
    assert rewrite.rewrite("下午三点有芭蕾课。", timeout_s=20, run_fn=run) is None
    assert len(run.seen) == 2 and "content changed" in run.seen[1][0].prompt


def test_rewrite_is_checked_on_what_will_actually_be_said():
    # Red if: the time hides in a control marker, passes the check and is gone when read
    assert rewrite.rewrite("下午三点开会", timeout_s=20, run_fn=fake_model(said("<|下午三点|>开会"))) is None
    assert rewrite.rewrite("下午三点开会", timeout_s=20, run_fn=fake_model(said("[下午三点]开会"))) is None


def test_rewrite_timeout_covers_the_retry():
    # Red if: the re-ask gets a full time limit again, doubling the total wait
    now = [0.0]
    run = fake_model(said("下午四点有课"))

    def slow(task, **kw):
        now[0] += 18
        return run(task, **kw)
    assert rewrite.rewrite("下午三点有课", timeout_s=20, run_fn=slow, clock=lambda: now[0]) is None
    assert len(run.seen) == 1


def test_rewrite_second_try_and_model_down():
    # Red if: a successful re-ask result is not used; an exception when the model is not deployed
    run = fake_model(said("下午四点有课"), said("下午三点有课哦"))
    assert rewrite.rewrite("下午三点有课", timeout_s=20, run_fn=run)[0]["text"] == "下午三点有课哦"
    assert rewrite.rewrite("下午三点有课", timeout_s=20, run_fn=fake_model(None)) is None


# ---------- graph ----------

class Lib:
    """In-memory recording library: looks up by the whole key like the real one, similar goes through the same criterion."""

    def __init__(self, version="v1", sha="aaaa", down=False, disabled=False, no_vector=False, broken=""):
        self.rows, self.ident_ = {}, None if down else {"version": version, "sha": sha, "disabled": disabled}
        self.no_vector, self.broken, self.calls = no_vector, broken, []

    def _hit(self, name):
        self.calls.append(name)
        if name in self.broken:
            raise BD.DbError("DB down")

    def identify(self, voice):
        self._hit("identify")
        return self.ident_

    def exact(self, key, spoken):
        self._hit("exact")
        return self.rows.get((*key.values(), spoken))

    def similar(self, key, spoken):
        self._hit("similar")
        if self.no_vector:
            return None
        return next((r for k, r in self.rows.items() if k[:-1] == tuple(key.values()) and samecontent.same(k[-1], spoken)), None)

    def fetch(self, row):
        self._hit("fetch")
        return row["wav"]

    def store(self, key, spoken, wav, meta):
        self._hit("store")
        self.rows[(*key.values(), spoken)] = {"wav": wav}


class Synth:
    def __init__(self, version="v1", sha="aaaa", fail="", tag=None, source="nas"):
        self.reqs, self.fail = [], fail
        self.voice = {"version": version, "sha": sha, "source": source}
        self.tag = tag or CFG["engine"]["tag"]

    def __call__(self, req):
        self.reqs.append(req)
        if self.fail:
            return {"ok": False, "code": self.fail, "message": "x"}
        wav = ("WAV" + json.dumps(req["segments"], ensure_ascii=False)).encode()
        return {"ok": True, "wav": wav, "voice": {"voice_id": req["voice_id"], **self.voice},
                "engine": {"tag": self.tag, "mlx_audio": "1", "model_revision": "r"}, "audio": {"audio_s": 1.0}}


def speak(text, lib=None, synth=None, draft=None, origin="broadcast", **kw):
    lib, synth = Lib() if lib is None else lib, synth or Synth()
    got = speakflow.speak(text, origin=origin, cfg=CFG, rewriter=lambda t: draft, library=lib, synth=synth, **kw)
    return got, lib, synth


def test_miss_synthesizes_stores_then_exact_hit():
    # Red if: no synthesis on a miss / not stored after synthesis / the same sentence synthesized again
    got, lib, synth = speak("开饭啦！")
    assert got["ok"] and got["source"] == "synth" and got["stored"] and got["voice_id"] == "elsa"
    again, _, _ = speak("开饭啦！", lib=lib, synth=synth)
    assert again["source"] == "exact" and again["wav"] == got["wav"] and len(synth.reqs) == 1


@pytest.mark.parametrize("first,then,source", [
    ("下午三点有芭蕾课哦。", "下午3点有芭蕾课啦！", "similar"),
    ("下午三点有芭蕾课。", "下午四点有芭蕾课。", "synth"),
    ("记得带伞。", "记得不带伞。", "synth"),
    ("下午有芭蕾课。", "下午有游泳课。", "synth"),
])
def test_similar_clip_only_reused_when_content_matches(first, then, source):
    # Red if: an old recording plays although the meaning changed; or only a particle differs and it synthesizes again
    _, lib, synth = speak(first)
    got, _, _ = speak(then, lib=lib, synth=synth)
    assert got["source"] == source and len(synth.reqs) == (1 if source == "similar" else 2)


@pytest.mark.parametrize("change", [{"version": "v2"}, {"sha": "bbbb"}, {"tag": "omni-new"}, {"voice": "sam"}, {"mood": "cheerful"}])
def test_other_voice_version_engine_or_mood_never_reuses(change):
    # Red if: an old recording plays after the voice / version / engine / mood changed
    _, lib, _ = speak("开饭啦！")
    cfg = copy.deepcopy(CFG)
    cfg["engine"]["tag"] = change.get("tag", CFG["engine"]["tag"])
    version, sha = change.get("version", "v1"), change.get("sha", "aaaa")
    lib.ident_ = {"version": version, "sha": sha, "disabled": False}
    synth = Synth(version=version, sha=sha, tag=cfg["engine"]["tag"])
    got = speakflow.speak("开饭啦！", origin="broadcast", cfg=cfg, rewriter=lambda t: None, library=lib, synth=synth,
                          voice_id=change.get("voice"), mood=change.get("mood"))
    assert got["source"] == "synth" and len(synth.reqs) == 1


def test_stored_under_what_the_engine_actually_used():
    # Red if: the NAS just switched voice while the engine used the cached old one and the old voice is filed under the new version
    lib = Lib(sha="new-sha")
    speak("开饭啦！", lib=lib, synth=Synth(sha="old-sha", source="cache"))
    assert [k[2] for k in lib.rows] == ["old-sha"]


@pytest.mark.parametrize("lib", [Lib(down=True), Lib(broken="identify"), Lib(broken="exact")])
def test_library_unavailable_still_synthesizes(lib):
    # Red if: no sound when the NAS / DB is down
    got, _, synth = speak("开饭啦！", lib=lib)
    assert got["ok"] and got["source"] == "synth" and not got["stored"] and len(synth.reqs) == 1
    assert "store" not in lib.calls


@pytest.mark.parametrize("lib", [Lib(no_vector=True), Lib(broken="similar"), Lib(broken="store")])
def test_embedding_or_store_failure_still_speaks(lib):
    # Red if: an unavailable embedding service / a failed store silences this run
    got, _, _ = speak("开饭啦！", lib=lib)
    assert got["ok"] and got["source"] == "synth"


@pytest.mark.parametrize("code", ["low_memory", "verify_failed", "timeout", "unreachable"])
def test_synth_failure_falls_back_to_xiaoxiao(code):
    # Red if: no fallback to Xiaoxiao when synthesis fails, or the rewrite / a partial result is handed to Xiaoxiao
    got, lib, _ = speak("开饭啦！", synth=Synth(fail=code), draft=[{"text": "开饭啦呀！", "mood": "warm"}])
    assert got == {"ok": False, "use": "xiaoxiao", "text": "开饭啦！", "code": code, "reason": "x"} and not lib.rows


@pytest.mark.parametrize("kw", [{"alert": True}, {"origin": "grok"}, {"origin": "mcp"}, {"origin": ""},
                                {"origin": "alert"}, {"voice_id": "xiaoxiao"}])
def test_alerts_and_outside_entrances_never_enter_the_graph(kw):
    # Red if: safety alerts / in-car Grok / public MCP use the cloned voice or touch the library or the model
    boom = []
    got = speakflow.speak("门没关", cfg=CFG, rewriter=boom.append, library=Lib(broken="identify"), synth=boom.append,
                          **{"origin": "broadcast", **kw})
    assert got["use"] == "xiaoxiao" and got["code"] == "bypass" and got["text"] == "门没关" and not boom


def test_disabled_flag_stops_reuse_and_synthesis():
    # Red if: after disable other machines still play old recordings from the library
    _, lib, synth = speak("开饭啦！")
    lib.ident_["disabled"] = True
    got, _, _ = speak("开饭啦！", lib=lib, synth=synth)
    assert got["code"] == "disabled" and got["use"] == "xiaoxiao" and len(synth.reqs) == 1


def test_moods_split_into_segments_and_model_cannot_pick_whisper():
    # Red if: moods are not synthesized in segments; the model picks the bedtime whisper itself; the caller's mood is ignored
    draft = [{"text": "起床啦。", "mood": "cheerful"}, {"text": "太阳出来咯。", "mood": "cheerful"},
             {"text": "今天穿哪件呀？", "mood": "curious"}, {"text": "[laughter]快点哦。", "mood": "bedtime"}]
    _, _, synth = speak("起床啦。太阳出来咯。今天穿哪件？快点。", draft=draft)
    assert synth.reqs[0]["segments"] == [{"text": "起床啦。太阳出来咯。", "mood": "cheerful"},
                                         {"text": "今天穿哪件呀？", "mood": "curious"}, {"text": "快点哦。", "mood": "warm"}]
    _, _, synth = speak("起床啦。今天穿哪件？", draft=draft[:3], mood="bedtime")
    assert [s["mood"] for s in synth.reqs[0]["segments"]] == ["bedtime"]


def test_too_long_draft_falls_back_to_the_original():
    # Red if: a few added particles push the rewrite over the limit and readable original words fall back to Xiaoxiao
    draft = [{"text": "好" * 130, "mood": "warm"}]
    got, _, synth = speak("开饭啦！", draft=draft)
    assert got["ok"] and synth.reqs[0]["segments"] == [{"text": "开饭啦！", "mood": "warm"}]


def test_clips_split_differently_are_not_interchangeable():
    # Red if: a recording of "one cheerful + two warm" serves "two cheerful + one warm"
    def split(*moods):
        return [{"text": t, "mood": m} for t, m in zip(("起床啦。", "吃饭啦。", "出门啦。"), moods)]
    _, lib, synth = speak("起床啦。吃饭啦。出门啦。", draft=split("cheerful", "warm", "warm"))
    got, _, _ = speak("起床啦。吃饭啦。出门啦。", lib=lib, synth=synth, draft=split("cheerful", "cheerful", "warm"))
    assert got["source"] == "synth" and len(synth.reqs) == 2


def test_lines_are_never_glued_into_another_word():
    # Red if: "不" and "要带伞" separated by a newline are merged and read as "不要带伞"
    _, _, synth = speak("不\n要带伞")
    assert synth.reqs[0]["segments"] == [{"text": "不，要带伞", "mood": "warm"}]


def test_segments_stay_inside_engine_limits():
    # Red if: segments longer / more than the engine limit are built and the whole synthesis fails
    long = "，".join(["今天记得带水壶去学校"] * 15) + "。"
    _, _, synth = speak(long)
    assert all(len(s["text"]) <= 120 for s in synth.reqs[0]["segments"])
    many = [{"text": f"第{c}句。", "mood": "warm" if i % 2 else "cheerful"} for i, c in enumerate("一二三四五六七八")]
    _, _, synth = speak("八句话。", draft=many)
    assert len(synth.reqs[0]["segments"]) <= 6
    assert speak("好" * 241)[0]["code"] == "bad_request" and speak("  ")[0]["code"] == "bad_request"
    assert speak("……")[0]["code"] == "bad_request"


def test_graph_edges_and_doc():
    # Red if: a conditional edge is not walked; the graph changed and the manual did not
    flow = speakflow.Flow(CFG, rewriter=lambda t: None, library=Lib(), synth=Synth())
    app = flow.build()
    paths = []

    def run(lib=None, synth=None, text="开饭啦。"):
        f = speakflow.Flow(CFG, rewriter=lambda t: None, library=lib, synth=synth or Synth())
        a = f.build()
        paths.append(FG.trace(a, {"text": text, "voice_id": "elsa", "mood": None})[1])
    lib = Lib()
    run(lib=lib)
    run(lib=lib)
    run(lib=lib, text="开饭咯！")
    run(lib=None)
    run(lib=Lib(disabled=True))
    run(text="……")
    run(synth=Synth(fail="busy"))
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, ROOT / "docs/design/voice-speak.md", "voice-speak") is None


def test_rewriter_or_config_blowing_up_still_answers():
    # Red if: a rewrite exception / broken config makes the whole broadcast throw
    def boom(t):
        raise RuntimeError("x")
    got = speakflow.speak("开饭啦！", origin="broadcast", cfg=CFG, rewriter=boom, library=Lib(), synth=Synth())
    assert got["ok"] and "not rewritten, reading the original" in got["notes"]
    assert speakflow.speak("开饭啦！", origin="broadcast", cfg={"engine": {}}, library=Lib(), synth=Synth())["use"] == "xiaoxiao"


# ---------- NAS scripts (really run under local sh) ----------

def nas_run(argv, **kw):
    assert argv[0] == "ssh" and argv[-2] == "nas"
    return subprocess.run(["/bin/sh", "-c", argv[-1]], env={"PATH": "/usr/bin:/bin:/sbin:/usr/sbin"}, **kw)


@pytest.fixture
def nascfg(tmp_path):
    cfg = copy.deepcopy(CFG)
    cfg["profiles"]["dir"] = str(tmp_path / "voice/profiles")
    cfg["clips"]["dir"] = str(tmp_path / "voice/clips")
    d = tmp_path / "voice/profiles/elsa"
    (d / "ref").mkdir(parents=True)
    (d / "ref/1.wav").write_bytes(b"ref-one")
    (d / "profile.json").write_text(json.dumps({"voice_id": "elsa", "version": "v1", "ref_texts": {"1": "一。"},
                                                "presets": {"warm": {"ref_ids": [1]}}}))
    return cfg


def test_fingerprint_matches_engine_sha_and_follows_changes(nascfg, tmp_path):
    # Red if: the lookup fingerprint differs from the engine's (never hits); the fingerprint does not change with new reference recordings (voices mixed)
    lib = clips.Library(nascfg, None, run=nas_run)
    d = Path(nascfg["profiles"]["dir"]) / "elsa"
    ident = lib.identify("elsa")
    assert ident == {"version": "v1", "sha": profiles.voice_sha(profiles._digest_lines(d)), "disabled": False}
    (d / "ref/1.wav").write_bytes(b"ref-two")
    assert lib.identify("elsa")["sha"] != ident["sha"]
    assert lib.identify("nobody") is None and lib.identify("../elsa") is None
    clips.set_enabled(nascfg, False, nas_run)
    assert lib.identify("elsa")["disabled"]
    clips.set_enabled(nascfg, True, nas_run)
    assert not lib.identify("elsa")["disabled"]


def test_nas_down_raises_for_switch_and_reads_as_nothing(nascfg):
    # Red if: success reported although the disable flag was not written; unreadable taken as present
    def down(*a, **k):
        raise subprocess.TimeoutExpired("ssh", 1)
    with pytest.raises(VoiceFail):
        clips.set_enabled(nascfg, False, down)
    lib = clips.Library(nascfg, None, run=down)
    assert lib.identify("elsa") is None
    with pytest.raises(VoiceFail):
        lib.store({"voice_id": "elsa"}, "x", b"w", {})


# ---------- real SQL ----------

@pytest.fixture
def db(pgdb):
    c, name = pgdb
    pending, problems = BD.migrate(c.pg("gideon_admin", name), execute=True)
    assert problems == [] and "0036_voice_clip.sql" in pending
    return c.pg("gideon_rw", name)


def vec(texts):
    """All point almost the same way: embeddings cannot tell "三点" from "四点", only the criterion can."""
    return [[1.0, len(t) / 1000] for t in texts]


KEY = {"voice_id": "elsa", "voice_version": "v1", "voice_sha": "aaaa", "engine_tag": "t", "moods": "warm"}


def test_library_roundtrip_permissions_and_isolation(db, nascfg):
    # Red if: recording permissions widen; a quote breaks the SQL; a changed key still hits; a close but different sentence is reused
    lib = clips.Library(nascfg, db, embedder=vec, run=nas_run)
    text = "下午三点有'芭蕾'课哦。"
    path = Path(lib.store(KEY, text, b"RIFF-1", {"audio_s": 1.5, "mlx_audio": "1", "model_revision": "r"}))
    assert path.read_bytes() == b"RIFF-1" and path.parent == Path(nascfg["clips"]["dir"]) / "elsa"
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    assert lib.fetch(lib.exact(KEY, text)) == b"RIFF-1"
    assert lib.fetch(lib.similar(KEY, "下午3点有'芭蕾'课啦！")) == b"RIFF-1"
    for other in ("下午四点有'芭蕾'课哦。", "下午三点有'游泳'课哦。", "下午三点没有'芭蕾'课哦。"):
        assert lib.exact(KEY, other) is None and lib.similar(KEY, other) is None
    for column in clips.KEY_COLUMNS:
        changed = {**KEY, column: KEY[column] + "x"}
        assert lib.exact(changed, text) is None and lib.similar(changed, text) is None
    lib.store(KEY, text, b"RIFF-2", {})                       # storing the same key again replaces it, no extra row
    assert lib.fetch(lib.exact(KEY, text)) == b"RIFF-2"
    assert db.run("SELECT count(*) FROM gideon.voice_clip;").strip() == "1"
    Path(lib.exact(KEY, text)["path"]).write_bytes(b"tampered")
    assert lib.fetch(lib.exact(KEY, text)) is None             # a broken file counts as none
    assert lib.fetch({"path": "/etc/hosts", "audio_sha256": hashlib.sha256(b"").hexdigest()}) is None
    other = copy.deepcopy(nascfg)
    other["clips"]["dir"] += "-acceptance"
    clips.Library(other, db, run=nas_run).forget_all()         # clearing another recording directory leaves these records alone
    assert lib.exact(KEY, text)
    lib.forget_all()
    assert lib.exact(KEY, text) is None


def test_disable_between_lookup_and_fetch_and_during_store(db, nascfg):
    # Red if: a just-disabled old recording is still handed out after lookup; a record, embedding or file is left by an in-flight store during disable / purge
    lib = clips.Library(nascfg, db, embedder=vec, run=nas_run)
    lib.store(KEY, "开饭啦。", b"RIFF", {})
    row = lib.exact(KEY, "开饭啦。")
    clips.set_enabled(nascfg, False, nas_run)
    assert lib.fetch(row) is None
    with pytest.raises(VoiceFail):                            # flag present: no file written
        lib.store(KEY, "新的一句。", b"RIFF-new", {})
    clips.set_enabled(nascfg, True, nas_run)

    def purged_midway(texts):
        clips.set_enabled(nascfg, False, nas_run)             # file written, purge starts elsewhere before the row is recorded
        return vec(texts)
    with pytest.raises(VoiceFail):
        clips.Library(nascfg, db, embedder=purged_midway, run=nas_run).store(KEY, "半路。", b"RIFF-mid", {})
    assert lib.exact(KEY, "半路。") is None
    assert len(list((Path(nascfg["clips"]["dir"]) / "elsa").iterdir())) == 1
    clips.set_enabled(nascfg, True, nas_run)

    def flaky(argv, **kw):                                    # NAS unreachable on the check after recording: must not count as deleted
        if "echo revoked" in argv[-1]:
            raise subprocess.TimeoutExpired("ssh", 1)
        return nas_run(argv, **kw)
    clips.Library(nascfg, db, run=flaky).store(KEY, "问不到。", b"RIFF-flaky", {})
    assert lib.exact(KEY, "问不到。")


def test_replaced_or_unrecorded_recordings_do_not_pile_up(db, nascfg):
    # Red if: old files stay when the same sentence gets a new recording; the record fails and the file becomes unowned garbage
    lib = clips.Library(nascfg, db, embedder=vec, run=nas_run)
    folder = Path(nascfg["clips"]["dir"]) / "elsa"
    lib.store(KEY, "开饭啦。", b"RIFF-1", {})
    lib.store(KEY, "开饭啦。", b"RIFF-2", {})
    assert [p.read_bytes() for p in folder.iterdir()] == [b"RIFF-2"]
    with pytest.raises(BD.DbError):
        lib.store({**KEY, "moods": "x" * 4000 + "\x00"}, "存不进。", b"RIFF-3", {})
    assert [p.read_bytes() for p in folder.iterdir()] == [b"RIFF-2"]


def test_two_libraries_sharing_a_table_stay_apart(db, nascfg):
    # Red if: the acceptance directory and the real one overwrite each other's index for the same voice and text
    other = copy.deepcopy(nascfg)
    other["clips"]["dir"] += "-acceptance"
    a, b = clips.Library(nascfg, db, run=nas_run), clips.Library(other, db, run=nas_run)
    a.store(KEY, "开饭啦。", b"RIFF-a", {})
    b.store(KEY, "开饭啦。", b"RIFF-b", {})
    assert a.fetch(a.exact(KEY, "开饭啦。")) == b"RIFF-a" and b.fetch(b.exact(KEY, "开饭啦。")) == b"RIFF-b"
    b.forget_all()
    assert a.exact(KEY, "开饭啦。") and b.exact(KEY, "开饭啦。") is None


def test_no_embedding_still_stores_and_exact_matches(db, nascfg):
    # Red if: storing fails when the embedding service is down, or exact match stops working too
    def down(texts):
        raise RuntimeError("friday is down")
    lib = clips.Library(nascfg, db, embedder=down, run=nas_run)
    lib.store(KEY, "开饭啦。", b"RIFF", {})
    assert lib.exact(KEY, "开饭啦。") and lib.similar(KEY, "开饭咯。") is None


def test_disable_after_voice_dir_is_gone_is_fine(nascfg, tmp_path):
    # Red if: purge --nas followed by another cleanup keeps failing because the NAS directory is gone
    cfg = copy.deepcopy(nascfg)
    cfg["profiles"]["dir"] = str(tmp_path / "gone/profiles")
    clips.set_enabled(cfg, False, nas_run)
    assert not (tmp_path / "gone").exists()


def test_library_check_reports_dead_database(nascfg):
    # Red if: the DB is unreachable and it goes on deleting the local engine
    class Dead:
        def run(self, sql):
            raise BD.DbError("cannot connect")
    with pytest.raises(VoiceFail) as e:
        clips.Library(nascfg, Dead()).check()
    assert e.value.code == "nas_unavailable"


def test_forget_all_without_table_is_fine(pgdb, nascfg):
    # Red if: purge --nas errors out when the table is not migrated yet
    c, name = pgdb
    clips.Library(nascfg, c.pg("gideon_admin", name), run=nas_run).forget_all()


# ---------- command line ----------

def test_cli_speak_runs_on_any_host_and_writes_only_outside_git(monkeypatch, capsys, tmp_path):
    # Red if: speak is limited to the engine host; audio written into a git work tree; audio bytes in the JSON
    monkeypatch.setenv("GIDEON_HOST_ID", "server")
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(speakflow, "speak", lambda text, **kw: {"ok": True, "use": "clone", "wav": b"W", "source": "synth"})
    out = tmp_path / "a.wav"
    assert cli.main(["speak", "--text", "好", "--origin", "broadcast", "--out", str(out)]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["path"] == str(out) and got["bytes"] == 1 and "wav" not in got and out.stat().st_mode & 0o777 == 0o600
    assert cli.main(["speak", "--text", "好", "--origin", "broadcast", "--out", str(ROOT / "x.wav")]) == 1
    assert not (ROOT / "x.wav").exists()
    capsys.readouterr()
