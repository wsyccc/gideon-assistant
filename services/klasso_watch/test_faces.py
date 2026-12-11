# -*- coding: utf-8 -*-
"""klasso-watch x family face recognition: guess section, image renumbering, model chain, correction records, missing-engine fallback.
Reuses test_watch.py's fake fetch / download / push (that file is already long, so new tests live here)."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TW = importlib.import_module("klasso_watch.test_watch")

W = TW.W


@pytest.fixture(autouse=True)
def _face_state(monkeypatch, tmp_path):
    # services/ lacks tests/conftest.py state-dir isolation: without this the gallery / correction records would land in the real state dir
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "gideon-state"))


def _face(img, level, name="Mia", member="mia", pos="左侧近景", sim=0.6):
    f = {"img": img, "pos": pos, "level": level, "member": member if level != "none" else "", "name": name if level != "none" else "",
         "sim": sim, "bbox": [0, 0, 50, 50]}
    if level != "none":
        f["emb"] = [1.0, 0.0]
    return f


class FaceEnv(TW.Env):
    def __init__(self, tmp_path, found):
        super().__init__(tmp_path, TW.data())
        self.found, self.hints, self.evidence = found, [], []

    def summarize(self, items, today, images=(), face_hint=""):
        self.hints.append(face_hint)
        return {"title": "秋游", "summary": "周五秋游", "guess": "Mia 在笑着摘南瓜",
                "images": [{"useful": False, "caption": "贴纸"}, {"useful": True, "caption": "摘南瓜"}]}

    def push(self, t, b, rid, images=(), evidence=""):
        self.evidence.append(evidence)
        return super().push(t, b, rid, images)


def test_recognized_family_gets_labelled_guess_and_record_for_corrections(tmp_path):
    # Fails if: the guess section is not labelled as a guess / recognized people are not hinted to the model / a classmate is named /
    # image numbers do not follow the images sent / the push lacks face: evidence (thread corrections cannot find it) / classmates' faces are kept
    # Face hints, captions and guesses are family-facing Chinese text (by design).
    e = FaceEnv(tmp_path, [_face(2, "named"), _face(2, "none", pos="右侧")])
    e.run(faces=lambda paths: e.found)
    TW.with_images(e, [TW.IMG1, TW.IMG2])
    assert e.run(faces=lambda paths: e.found) == 0
    hint = e.hints[-1]
    assert "图2 左侧近景:Mia" in hint and "同学" in hint
    caps = [c for _, c in e.pushed_images]
    assert len(caps) == 1 and caps[0].startswith("摘南瓜\n")           # guess is attached to the caption of the image with recognized family (the body gets rewritten by the plain-language gate)
    assert W.GUESS_LABEL in caps[0] and "可能不准" in caps[0]
    assert "认出:Mia(图1 左侧近景)" in caps[0]                   # original image 1 is a sticker and is filtered out -> image 2 becomes image 1 in the push
    assert "Mia 在笑着摘南瓜" in caps[0] and "右侧" not in caps[0]
    assert W.GUESS_LABEL not in e.pushed[-1][1]
    rid = e.pushed[-1][2]
    assert e.evidence[-1] == f"face:{rid}"
    from gideon.face import gallery
    rec = gallery.load_record(rid)
    assert [f["img"] for f in rec["faces"]] == [1]


def test_no_family_face_means_no_guess_and_plain_summarize(tmp_path):
    # Fails if: a guess section is added without recognized family / a face hint is passed anyway (TW.Env.summarize takes no face_hint -> TypeError)
    e = TW.Env(tmp_path, TW.data())
    e.run(faces=lambda p: [])
    TW.with_images(e, [TW.IMG1])
    assert e.run(faces=lambda p: [_face(1, "none")]) == 0
    assert e.pushed and W.GUESS_LABEL not in e.pushed[-1][1] and all(W.GUESS_LABEL not in c for _, c in e.pushed_images)


def test_faces_real_survives_missing_engine(monkeypatch, tmp_path):
    # Fails if: a missing face venv breaks the whole Klasso round (should just skip the guess)
    from gideon.face import engine, gallery

    def boom(paths):
        raise engine.FaceUnavailable("not installed")
    monkeypatch.setattr(gallery, "recognize", boom)
    assert W.faces_real([tmp_path / "a.jpg"]) is None


def test_face_hint_reaches_model_via_standard_chain(monkeypatch):
    # Fails if: the hint misses the prompt / a Qwen-only side path is used (design decision: one standard chain everywhere; the chainuse gate also blocks it)
    from gideon.agents import runner
    calls = []

    def fake(task, backends=None, chain=runner.CHAIN):
        calls.append((chain, "Mia(比对" in task.prompt))
        return runner.AgentResult(ok=True, data={"title": "t", "summary": "s"}, attempts=[])
    monkeypatch.setattr(runner, "run_agent", fake)
    items = [{"kind": "动态", "when": "", "text": "Field trip"}]
    assert W.summarize_real(items, TW.TODAY, [], face_hint="图1 左侧:Mia(比对把握较高)")["title"] == "t"
    assert calls == [(runner.CHAIN, True)]


def test_prompt_asks_guess_only_with_face_hint():
    # Fails if: the model is asked to guess without recognized family / the prompt does not mention classmates
    items = [{"kind": "动态", "when": "", "text": "Field trip"}]
    assert "guess" not in W.build_prompt(items, TW.TODAY, 1)
    p = W.build_prompt(items, TW.TODAY, 1, "图1 左侧:Mia(比对把握较高)")
    assert '"guess"' in p and "同学" in p and "Mia(比对把握较高)" in p
