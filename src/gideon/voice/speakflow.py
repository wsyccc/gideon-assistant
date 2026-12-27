# -*- coding: utf-8 -*-
"""voice-speak graph (design: docs/design/voice-speak.md): colloquial rewrite -> director sheet -> find an existing recording -> synthesize only if none ->
verify text and store; any step that can't produce sound hands back to the caller to use Xiaoxiao. Externally only `speak()`, which only decides "which audio / fall back to Xiaoxiao" and never touches speakers.

Security alerts and external entry points (in-car Grok / public MCP) fall back to Xiaoxiao before entering the graph: only our own entry points in `ORIGINS` may enter.
"""
from __future__ import annotations

import re
import sys
from typing import TypedDict

from ..adapters import flowgraph as FG
from . import VoiceFail, client, director, engine, samecontent

ORIGINS = frozenset({"broadcast", "departure", "chat"})      # home announcements, departure reminders, chat with Elsa; everything else is Xiaoxiao
FALLBACK = "xiaoxiao"
_SENTENCE = re.compile(r"[^。！？!?…\n]+[。！？!?…]*[”」』）)]*\s*")
_CLAUSE = re.compile(r"[^，；,;]+[，；,;]*")
_STOPPED = re.compile(r"[。！？!?…，；,;、：:~～][”』」）)]*$")


class State(TypedDict, total=False):
    text: str
    voice_id: str
    mood: str | None
    draft: list | None          # rewrite result; None = not rewritten, read the original
    segments: list
    spoken: str                 # the text actually to be read (recording library key)
    key: dict | None            # None = recording library unusable this time
    wav: bytes
    source: str                 # exact | similar | synth
    result: dict                # what the engine returned
    code: str
    reason: str
    stored: bool
    notes: list


def split_sentences(text: str) -> list[str]:
    """Split at full-stop-like punctuation; sentences longer than one segment's limit are further split at commas."""
    out: list[str] = []
    for s in (m.group(0).strip() for m in _SENTENCE.finditer(text)):
        out += [m.group(0) for m in _CLAUSE.finditer(s)] if len(s) > director.MAX_CHARS_SEG else [s]
    return [s for s in out if s]


def merge(sentences: list[dict]) -> list[dict]:
    """Merge adjacent sentences with the same mood (only mood changes synthesize separately); over the segment limit, the whole text uses the first sentence's mood."""
    out: list[dict] = []
    for s in sentences:
        if out and out[-1]["mood"] == s["mood"] and len(out[-1]["text"]) + len(s["text"]) < director.MAX_CHARS_SEG:
            gap = "" if _STOPPED.search(out[-1]["text"]) else "，"    # two sentences split by a newline must not be glued into one word
            out[-1]["text"] += gap + s["text"]
        else:
            out.append(dict(s))
    if len(out) > director.MAX_SEGMENTS and len({s["mood"] for s in sentences}) > 1:
        return merge([{**s, "mood": sentences[0]["mood"]} for s in sentences])
    return out


def sheet(sentences: list[dict], want: str | None) -> list[dict]:
    """Per sentence -> segments: mood from the whitelist (caller's choice first; the model may not pick the goodnight whisper itself), markers all removed. Over the engine limit -> []."""
    allowed = set(director.MOODS) - {"bedtime"}
    kept = []
    for s in sentences:
        text = director.strip_tags(director.clean_text(s["text"], []))
        if re.search(r"[0-9A-Za-z\u3400-\u9fff]", text):
            mood = want if want in director.MOODS else s["mood"] if s["mood"] in allowed else "warm"
            kept.append({"text": text, "mood": mood})
    segments = merge(kept)
    if len(segments) > director.MAX_SEGMENTS or len(" ".join(s["text"] for s in segments)) > director.MAX_CHARS \
            or any(len(s["text"]) > director.MAX_CHARS_SEG for s in segments):
        return []
    return segments


class Flow:
    """Nodes = methods; external dependencies (rewrite / recording library / synthesis) come in via constructor arguments."""

    def __init__(self, cfg: dict, *, rewriter, library, synth):
        self.cfg, self.rewriter, self.library, self.synth = cfg, rewriter, library, synth

    def rewrite(self, state: State) -> dict:
        try:
            draft = self.rewriter(state["text"])
        except Exception as e:      # the rewrite is only a nice-to-have
            print(f"voice-speak: rewrite failed {type(e).__name__}", file=sys.stderr)
            draft = None
        return {"draft": draft, "notes": [] if draft else ["not rewritten, reading the original"]}

    def direct(self, state: State) -> dict:
        """Director sheet: if the rewrite is too long, lay out the original; if neither works -> Xiaoxiao."""
        want = state.get("mood")
        original = [{"text": x, "mood": "warm"} for x in split_sentences(state["text"])]
        for raw in (state.get("draft"), original):
            if raw and (segments := sheet(raw, want)):
                return {"segments": segments, "spoken": " ".join(x["text"] for x in segments)}
        return {"segments": [], "code": "bad_request", "reason": "nothing to read, or too long"}

    def after_direct(self, state: State) -> str:
        return "ok" if state["segments"] else "fail"

    def exact(self, state: State) -> dict:
        """Identify the voice version first (also checking the disable flag), then exact lookup by the text to be read."""
        try:
            ident = self.library.identify(state["voice_id"]) if self.library else None
            if ident is None:
                return {"key": None, "notes": state["notes"] + ["recording library unusable this time"]}
            if ident["disabled"]:
                return {"key": None, "code": "disabled", "reason": "speech synthesis is disabled"}
            key = {"voice_id": state["voice_id"], "voice_version": ident["version"], "voice_sha": ident["sha"],
                   # the one the engine host actually uses (after auto upgrade it differs from the tag pinned in the repo); config only if never recorded
                   "engine_tag": ident.get("engine_tag") or self.cfg["engine"]["tag"],
                   # the mood carries the clause count of the segment: two with different segmentation place mood and pauses differently and can't substitute
                   "moods": ",".join(f"{s['mood']}:{len(samecontent.clauses(s['text']))}" for s in state["segments"])}
            return {"key": key, **self._take(self.library.exact(key, state["spoken"]), "exact")}
        except Exception as e:      # NAS library unavailable: synthesize as usual
            print(f"voice-speak: recording lookup failed {type(e).__name__}", file=sys.stderr)
            return {"key": None, "notes": state["notes"] + ["recording library unusable this time"]}

    def _take(self, row: dict | None, source: str) -> dict:
        wav = self.library.fetch(row) if row else None
        return {"wav": wav, "source": source} if wav else {}

    def after_exact(self, state: State) -> str:
        if state.get("code"):
            return "fail"
        if state.get("wav"):
            return "hit"
        return "similar" if state.get("key") else "synth"

    def similar(self, state: State) -> dict:
        try:
            return self._take(self.library.similar(state["key"], state["spoken"]), "similar")
        except Exception as e:
            print(f"voice-speak: similar recording lookup failed {type(e).__name__}", file=sys.stderr)
            return {}

    def after_similar(self, state: State) -> str:
        return "hit" if state.get("wav") else "synth"

    def synthesize(self, state: State) -> dict:
        res = self.synth({"voice_id": state["voice_id"], "segments": state["segments"]})
        if not res.get("ok"):
            return {"code": res.get("code", "engine_error"), "reason": res.get("message", "")}
        return {"wav": res["wav"], "source": "synth", "result": res}

    def after_synth(self, state: State) -> str:
        return "ok" if state.get("wav") else "fail"

    def store(self, state: State) -> dict:
        """Store under the voice / engine version the engine actually used (the engine has verified the text). A failed store doesn't affect this playback."""
        if not state.get("key"):
            return {"stored": False}
        res = state["result"]
        voice, eng = res["voice"], res["engine"]
        key = {**state["key"], "voice_version": voice["version"], "voice_sha": voice["sha"], "engine_tag": eng["tag"]}
        try:
            self.library.store(key, state["spoken"], state["wav"], {**eng, "audio_s": res["audio"].get("audio_s")})
            return {"stored": True}
        except Exception as e:
            print(f"voice-speak: recording not stored {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
            return {"stored": False, "notes": state["notes"] + ["recording not stored"]}

    def give_up(self, state: State) -> dict:
        return {"wav": b"", "source": ""}

    def build(self):
        return FG.build(
            State,
            {"rewrite": self.rewrite, "direct": self.direct, "exact": self.exact, "similar": self.similar,
             "synthesize": self.synthesize, "store": self.store, "give_up": self.give_up},
            entry="rewrite",
            edges=[("rewrite", "direct"), ("store", FG.END), ("give_up", FG.END)],
            branches={"direct": (self.after_direct, {"ok": "exact", "fail": "give_up"}),
                      "exact": (self.after_exact, {"hit": FG.END, "similar": "similar", "synth": "synthesize",
                                                   "fail": "give_up"}),
                      "similar": (self.after_similar, {"hit": FG.END, "synth": "synthesize"}),
                      "synthesize": (self.after_synth, {"ok": "store", "fail": "give_up"})},
            name="voice-speak")


def _fallback(text: str, code: str, reason: str) -> dict:
    return {"ok": False, "use": FALLBACK, "text": text, "code": code, "reason": reason}


def bypass(origin: str, alert: bool, voice_id: str) -> str:
    """-> reason for not entering the graph; empty = enter."""
    if alert:
        return "security alerts always use Xiaoxiao"
    if origin not in ORIGINS:
        return "not one of our announcement entry points, always Xiaoxiao"
    return "Xiaoxiao is the selected voice" if voice_id == FALLBACK else ""


def speak(text: str, *, origin: str, voice_id: str | None = None, mood: str | None = None, alert: bool = False,
          cfg: dict | None = None, rewriter=None, library=None, synth=None) -> dict:
    """→ {"ok": True, "use": "clone", "wav", "source", "spoken", "voice_id", "stored", "notes"}
    or {"ok": False, "use": "xiaoxiao", "text" (original), "code", "reason"}. Never raises.
    origin: "broadcast" / "departure" / "chat"; any other value (including external entry points) is Xiaoxiao. alert=True = security alert."""
    try:
        cfg = cfg or engine.load()
        voice = voice_id or cfg["engine"]["default_voice"]
        if why := bypass(origin, alert, voice):
            return _fallback(text, "bypass", why)
        if not isinstance(text, str) or not text.strip():
            raise VoiceFail("bad_request", "nothing to read", "plan")
        if len(text) > director.MAX_CHARS:
            raise VoiceFail("bad_request", f"at most {director.MAX_CHARS} characters at a time", "plan")
        if rewriter is None:
            from .rewrite import rewrite

            def rewriter(t: str):
                return rewrite(t, timeout_s=cfg["speak"]["rewrite_timeout_s"])
        if library is None:
            from .clips import default_library
            library = default_library(cfg)
        flow = Flow(cfg, rewriter=rewriter, library=library, synth=synth or (lambda req: client.speak(req, cfg=cfg)))
        out = FG.invoke_detached(flow.build(), {"text": text, "voice_id": voice, "mood": mood})
    except VoiceFail as e:
        return _fallback(text, e.code, e.message)
    except Exception as e:      # the announcement must not go silent because something broke here
        return _fallback(text, "engine_error", f"{type(e).__name__}: {str(e)[:200]}")
    if not out.get("wav"):
        return _fallback(text, out.get("code", "engine_error"), out.get("reason", ""))
    return {"ok": True, "use": "clone", "wav": out["wav"], "source": out["source"], "spoken": out["spoken"],
            "voice_id": voice, "stored": bool(out.get("stored")), "notes": out.get("notes", [])}
