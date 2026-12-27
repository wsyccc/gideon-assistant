# -*- coding: utf-8 -*-
"""Per-room announcements: one sentence -> find the occupied room -> speak it on that room's speaker
(used by the in-car Grok connector).

All decisions live in code (`plan`, a pure function): room -> presence sensors -> speaker come from
`config/sayroom.toml`; sensor states are read via the read-only `states` op of `ha.py`. Fallback: nobody present /
no speaker in any occupied room / sensors unreadable -> all Google speakers play together.
Voice: Azure Xiaoxiao "affectionate" by default, parameters only in `config/sayroom.toml [voice]`;
`node/ha_say.py` reads the key on HA, synthesizes the mp3 and calls play_media. If Azure fails it falls back to
`tts.speak` (tts.microsoft_text_to_speech, no speaking style).
Cloned voice (`[clone]`, master bedroom only for now): the HA dropdown `input_select.gideon_voice`
picks the voice -> the voice-speak graph synthesizes -> the audio goes to HA over stdin and the temporary LAN server
of `[local]` serves it to the speaker. Whether to clone is decided only by `clone_block` (pure function); saying
「没听清 / 再说一遍」 (didn't catch that / say it again) = replay the one from the last few minutes. The whole thing
is the graph say-room (`Flow`).
Wording: every announcement passes through `sweeten` (config [tone]) for a uniformly gentle tone.
Read-back: after the call the node script polls the speaker; only playing / buffering (or a changed media id)
counts as played.

Dev sessions (`GIDEON_DISPATCH_SESSION`) default to dry-run (return the speakers that would play, no sound);
`real=true` plays for real, at most `DEV_REAL_LIMIT` times per session (same approach as Bark: enforced in code,
not by prompt).
"""
from __future__ import annotations

import base64
import os
import re
import sys
import tomllib
from datetime import timedelta
from typing import TypedDict

from ..adapters import flowgraph as FG
from ..config import REPO_ROOT
from ..core.executor import DISPATCH_SESSION_ENV, BeforeEffectError
from . import ha
from ._remote import RemoteOutcomeUnknown, run_node_script

CAP_ID = "ha.say_room"
CONFIG = REPO_ROOT / "config" / "sayroom.toml"
DEV_REAL_LIMIT = 2          # one live test each for a Google speaker and the HomePod
SESSION_LOOKBACK = timedelta(days=30)


def load(path=None) -> dict:
    return tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))


_CJK = re.compile(r"[\u4e00-\u9fff]")
_TRAIL = re.compile(r"[!！。.\s]+$")
_MID_BANG = re.compile(r"[!！]+")
VOICE_KEYS = ("name", "lang", "style", "styledegree", "pitch", "rate", "region", "secret_key",
              "output_format", "dir", "url_base", "keep_files", "delete_after_s")
# replay only when the whole sentence is just "didn't catch that / say it again" ("我们再说吧" etc. is announced as usual); matched words are Chinese by design
_AGAIN = (r"(?:请|麻烦|帮我)?(?:刚刚|刚才|刚)?(?:的)?我?(?:没听清楚?|没听到|没听见|听不清楚?|再(?:说|播|念)一[遍次下]|"
          r"重新(?:说|播|念)(?:一[遍次下])?|重播(?:一[遍次下])?|say (?:that |it )?again)")
_REPLAY = re.compile(rf"^(?:{_AGAIN}[啊呀吧哦呢啦嘛\s,，、。.!！?？~～]*)+$", re.I)
# phrasings the cloned voice still misreads / drops (the text check can't catch them), use Xiaoxiao; remove a line once its backlog item is fixed
_RISKY = (
    (re.compile(r"\d\s*[.．,]\s*\d|(?<!\d)[.．]\d|\d，\d{3}"), "decimals / thousands separators"),
    (re.compile(r"[?？]"), "a question"),
    (re.compile(r"[<>|\[\]]"), "symbols that get deleted"),
    (re.compile(r"[酒网水贴氧话书茶]吧|吧台"), "a noun containing 「吧」"),
)
_LATIN = re.compile(r"[A-Za-z]{3,}")


def sweeten(text: str, tone: dict, limit: int) -> str:
    """Uniformly gentle announcement wording (pure; all rules in config [tone]): soften harsh words, drop
    exclamation marks, append a sentence-final particle to Chinese text lacking one.
    Never changes meaning or exceeds `limit`; questions get no particle."""
    t = text.strip()
    for hard, soft in (tone.get("replace") or {}).items():
        t = t.replace(hard, soft)
    if len(t) > limit:                 # replacements pushed it over the limit -> skip them (node rejects overlong text)
        t = text.strip()
    t = _TRAIL.sub("", t)
    t = _MID_BANG.sub("\uff0c", t)          # full-width comma
    if not t:
        return text.strip()
    end = tone.get("end_particle") or ""
    gentle = tuple(tone.get("particles") or ()) + ("?", "\uff1f")
    if end and _CJK.search(t) and not t.endswith(gentle) and len(t) + len(end) <= limit:
        t += end
    return t


def voice_params(cfg: dict) -> dict | None:
    """[voice] -> params for the node script (voice / paths / key *name* only, never the key value);
    not configured = None (use tts.speak)."""
    v = cfg.get("voice")
    if not v:
        return None
    missing = [k for k in VOICE_KEYS if k not in v]
    if missing:
        raise BeforeEffectError(f"config/sayroom.toml [voice] is missing {missing}")
    return {k: v[k] for k in VOICE_KEYS}


def plan(cfg: dict, states: dict[str, str] | None, room: str = "") -> dict:
    """-> {speakers, occupied, reason}. states = sensor entity_id -> state; None = unreadable.
    Explicit room -> only that room's speaker (no speaker / speaker in unverified_speakers -> fallback).
    unknown / unavailable never count as occupied."""
    rooms = {r["id"]: r for r in cfg["room"]}
    fallback = list(cfg["fallback"]["speakers"])
    bad = set(cfg.get("unverified_speakers") or [])

    def speaker(rid: str) -> str:   # speakers not verified on hardware (HomePod) count as absent -> fallback
        sp = rooms[rid].get("speaker") or ""
        return "" if sp in bad else sp
    if room:
        if room not in rooms:
            raise BeforeEffectError(f"unknown room: {room}")
        sp = speaker(room)
        if sp:
            return {"speakers": [sp], "occupied": [room], "reason": "explicit room"}
        return {"speakers": fallback, "occupied": [room], "reason": f"{room} has no usable speaker, using fallback"}
    if states is None:
        return {"speakers": fallback, "occupied": [], "reason": "sensors unreadable, using fallback"}
    occupied = [r["id"] for r in cfg["room"] if any(states.get(s) == "on" for s in r["sensors"])]
    speakers: list[str] = []
    for rid in occupied:
        sp = speaker(rid)
        if sp and sp not in speakers:
            speakers.append(sp)
    # an occupied room's speaker is unverified (HomePod): people there would hear nothing -> add fallback speakers (deduped)
    if speakers and any(rooms[r].get("speaker") in bad for r in occupied):
        speakers += [sp for sp in fallback if sp not in speakers]
        return {"speakers": speakers, "occupied": occupied, "reason": "occupied rooms' speakers + fallback (a room's speaker is unverified)"}
    if speakers:
        return {"speakers": speakers, "occupied": occupied, "reason": "occupied rooms' speakers"}
    why = "occupied rooms have no speaker, using fallback" if occupied else "nobody present, using fallback"
    return {"speakers": fallback, "occupied": occupied, "reason": why}


def is_replay(text: str) -> bool:
    return bool(_REPLAY.match(text.strip()))


def origin_of(cfg: dict, principal: str) -> str:
    """Authenticated principal -> voice-speak origin; outside the allow-list (public MCP etc.) = empty string = external entry point."""
    return (cfg.get("clone") or {}).get("origins", {}).get((principal or "").split(":", 1)[0], "")


def clone_block(cfg: dict, *, text: str, speakers: list[str], principal: str, alert: bool) -> str:
    """-> why this one can't use the cloned voice; empty = it can (the dropdown still decides whose). Pure function."""
    c = cfg.get("clone")
    if not c or not cfg.get("local"):
        return "cloned voice not configured"
    if alert or any(w in text for w in c.get("alert_words") or []):
        return "safety alerts always use Xiaoxiao"
    if not origin_of(cfg, principal):
        return "not a home announcement entry point, using Xiaoxiao"
    if not speakers or set(speakers) - set(c["speakers"]):
        return "cloned voice is only on in the master bedroom"
    for rx, what in _RISKY:
        if rx.search(text):
            return f"text has {what}, the cloned voice may misread it, using Xiaoxiao"
    names = {n.lower() for n in c.get("names") or []}
    if any(w.lower() not in names for w in _LATIN.findall(text)):
        return "text has English words, the cloned voice may misread them, using Xiaoxiao"
    return ""


def selected_voice(ctx, c: dict) -> str:
    """Voice now selected in the HA dropdown (read every time, switching takes effect at once); unreadable / unknown -> default."""
    try:
        st = ha.call(ctx, {"op": "state", "entity_id": c["select"]})["state"]["state"]
    except Exception:          # failing to read the setting must not block the announcement
        return c["default"]
    return st if st in c["voices"] else c["default"]


def _speak(text: str, *, origin: str, voice_id: str) -> dict:
    from ..voice.speakflow import speak
    return speak(text, origin=origin, voice_id=voice_id)


class _State(TypedDict, total=False):
    text: str
    again: bool                 # replay wanted: judged once from the original words before entering the graph (auth follows it), ⛔ not re-judged in the graph
    plan: dict
    voice_id: str               # empty = no cloned voice
    voice_note: str             # why the cloned voice was not used (always in the receipt)
    failed: str                 # wanted but not synthesized (goes into the receipt note)
    spoken: str
    wav: bytes
    reply: dict                 # result returned by the node script


class Flow:
    """Graph say-room. Nodes = methods; synthesis (voice-speak graph) comes in through a constructor arg."""

    def __init__(self, cfg: dict, params: dict, ctx, *, speak=None):
        self.cfg, self.params, self.ctx, self.speak = cfg, params, ctx, speak or _speak

    def route(self, state: _State) -> dict:
        return {}

    def kind(self, state: _State) -> str:
        return "replay" if state.get("again") else "fresh"

    def choose(self, state: _State) -> dict:
        why = clone_block(self.cfg, text=state["text"], speakers=state["plan"]["speakers"],
                          principal=self._principal(), alert=bool(self.params.get("alert")))
        if why:
            return {"voice_id": "", "voice_note": why}
        voice = selected_voice(self.ctx, self.cfg["clone"])
        if voice == "xiaoxiao":
            return {"voice_id": "", "voice_note": "Xiaoxiao is selected in the dropdown"}
        return {"voice_id": voice}

    def after_choose(self, state: _State) -> str:
        return "clone" if state["voice_id"] else "plain"

    def synthesize(self, state: _State) -> dict:
        try:
            r = self.speak(state["text"], origin=origin_of(self.cfg, self._principal()), voice_id=state["voice_id"])
            if r["ok"]:
                return {"wav": r["wav"], "spoken": r["spoken"]}
            why = f"{r.get('code')}: {r.get('reason')}"
        except Exception as e:      # a broken synthesis must not silence the announcement
            why = type(e).__name__
        print(f"say-room: cloned voice not synthesized {why}", file=sys.stderr)
        return {"voice_id": "", "failed": f"cloned voice not synthesized ({why[:120]}), using Xiaoxiao"}

    def _principal(self) -> str:
        return getattr(self.ctx, "principal", "")       # no principal = treated as external entry point

    def play(self, state: _State) -> dict:
        payload = {"entities": state["plan"]["speakers"], "message": state["text"]}
        if voice := voice_params(self.cfg):
            payload["voice"] = voice
        if self.cfg.get("local"):
            payload["local"] = self.cfg["local"]
        extra = {}
        if state.get("wav"):
            payload["voice_id"], payload["spoken"] = state["voice_id"], state["spoken"]
            extra["bundle"] = {"wav": base64.b64encode(state["wav"]).decode()}
        return {"reply": run_node_script(self.ctx, ha.HA_SSH, "ha_say.py", payload, timeout=120,
                                         side_effect=True, **extra)}

    def replay(self, state: _State) -> dict:
        room = self.params.get("room") or ""
        payload = {"op": "replay", "entities": plan(self.cfg, None, room)["speakers"] if room else [],
                   "local": self.cfg["local"]}
        return {"reply": run_node_script(self.ctx, ha.HA_SSH, "ha_say.py", payload, timeout=120, side_effect=True)}

    def build(self):
        return FG.build(
            _State,
            {"route": self.route, "choose": self.choose, "synthesize": self.synthesize, "play": self.play,
             "replay": self.replay},
            entry="route",
            edges=[("synthesize", "play"), ("play", FG.END), ("replay", FG.END)],
            branches={"route": (self.kind, {"fresh": "choose", "replay": "replay"}),
                      "choose": (self.after_choose, {"clone": "synthesize", "plain": "play"})},
            name="say-room")


def _sensor_states(ctx):
    try:
        rows = ha.call(ctx, {"op": "states", "prefix": "binary_sensor."})["states"]
    except BeforeEffectError:
        return None
    return {s["entity_id"]: s["state"] for s in rows}


def _real_attempts(ctx, sid: str) -> int:
    store = getattr(ctx, "store", None)
    if store is None:
        return 0
    from .notify import _cutoff_iso
    return store.count_attempts(CAP_ID, sid, since_iso=_cutoff_iso(ctx, SESSION_LOOKBACK))


def _dev_gate(params: dict, ctx, will: str) -> None:
    sid = os.environ.get(DISPATCH_SESSION_ENV)
    if not sid:
        return
    if not params.get("real"):
        raise BeforeEffectError(f"dry-run (dev sessions are silent by default so the family is not disturbed): {will}. "
                                f"Add real=true for a live test (at most {DEV_REAL_LIMIT} per session).")
    if _real_attempts(ctx, sid) >= DEV_REAL_LIMIT:
        raise BeforeEffectError(f"this dev session already played {DEV_REAL_LIMIT} times live; no more allowed (use dry-run to preview).")
    store = getattr(ctx, "store", None)
    if store is not None:
        store.mark_attempt(CAP_ID, sid)       # persist before the real call


def _judge(results: list) -> list:
    """-> speakers that played; when none did, tell "HA rejected" from "outcome unknown"."""
    played = [x["entity_id"] for x in results if x.get("played")]
    if not played:
        if all(x.get("call") == "rejected" for x in results):
            raise BeforeEffectError(f"HA rejected the announcement: {results}")
        if any(x.get("call") == "unknown" for x in results):
            raise RemoteOutcomeUnknown(f"announcement outcome unknown (may already have played); not retrying: {results}")
    return played


def _fresh_result(state: dict, *, voiced: bool) -> dict:
    r, p = state["reply"], state["plan"]
    engine = r.get("engine") or "tts_speak"
    notes = [state["failed"]] if state.get("failed") else []     # note records only what went wrong
    if r.get("clone_error"):
        notes.append(f"cloned voice audio did not play ({r['clone_error']}), using Xiaoxiao")
    if engine == "tts_speak" and voiced:           # a fallback only if Xiaoxiao was configured and not used
        notes.append(f"Azure failed ({r.get('azure_error') or 'unknown reason'}); fell back to HA tts.speak (no gentle style)")
    played = _judge(r["results"])
    out = {"ok": bool(played), "played": played, "speakers": p["speakers"], "occupied": p["occupied"],
           "reason": p["reason"], "spoken": state["spoken"] if engine == "clone" else state["text"], "engine": engine,
           "voice": state["voice_id"] if engine == "clone" else "xiaoxiao", "results": r["results"]}
    if notes:
        out["note"] = ";".join(notes)
    if state.get("voice_note"):
        out["voice_note"] = state["voice_note"]
    return out


def _replay_result(cfg: dict, r: dict) -> dict:
    if r.get("replay") == "none":
        raise BeforeEffectError(f"no announcement to replay in the last {cfg['local']['replay_s'] // 60} minutes")
    played = _judge(r["results"])
    return {"ok": bool(played), "played": played, "speakers": r["speakers"], "occupied": [], "reason": "replayed the most recent announcement",
            "spoken": r["text"], "engine": r["engine"], "voice": r.get("voice") or "xiaoxiao", "replayed": True,
            "results": r["results"]}


def say_room(params: dict, ctx, *, speak=None) -> dict:
    cfg = load()
    text = (params.get("text") or "").strip()
    if not text:
        raise BeforeEffectError("text is empty")
    if len(text) > cfg["max_chars"]:
        raise BeforeEffectError(f"text exceeds {cfg['max_chars']} characters")
    again = is_replay(text)
    if again:
        if not cfg.get("local"):
            raise BeforeEffectError("[local] is not configured, cannot replay")
        if not origin_of(cfg, getattr(ctx, "principal", "")):
            # a replay returns someone else's original words in the receipt, which external entry points (in-car Grok / public MCP) must not read
            raise BeforeEffectError("replay is only for home entry points")
        p = None
        _dev_gate(params, ctx, "would replay the most recent announcement")
    else:
        text = sweeten(text, cfg.get("tone") or {}, cfg["max_chars"])
        voice_params(cfg)          # report missing config before acting
        p = plan(cfg, None if params.get("room") else _sensor_states(ctx), params.get("room") or "")
        why = clone_block(cfg, text=text, speakers=p["speakers"], principal=getattr(ctx, "principal", ""), alert=bool(params.get("alert")))
        _dev_gate(params, ctx, f"would speak {text!r} on {p['speakers']}; reason: {p['reason']} (occupied: {p['occupied']}); "
                               f"voice: {why or 'the cloned voice picked in the dropdown'}")
    state = FG.invoke_detached(Flow(cfg, params, ctx, speak=speak).build(),
                               {"text": text, "again": again, "plan": p or {}})
    return _replay_result(cfg, state["reply"]) if again else _fresh_result(state, voiced=bool(voice_params(cfg)))


def verify_say(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    return bool(result.get("played")), {"played": result.get("played"), "reason": result.get("reason"),
                                        "engine": result.get("engine"), "voice": result.get("voice"),
                                        "note": result.get("note", "")}
