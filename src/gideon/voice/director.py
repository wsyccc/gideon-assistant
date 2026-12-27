# -*- coding: utf-8 -*-
"""Director sheet -> synthesis parameters (pure functions, standard library): whitelist + min/max clamping all live here; a wrong upstream model value is only corrected and recorded in `notes`.

Pitfalls handled here: ③ invented [tags] are deleted; ④ broadcast-style written phrases get a hint; ⑤ full-width punctuation, class_temperature must not be 0;
⑥ tags become a single character before estimating duration; ⑪ no [laughter] at slow speed; ① there is no "layer noise to fake a whisper" parameter at all; ② no entry for free-text voice descriptions.
"""
from __future__ import annotations

import math
import re

from . import VoiceFail

MOODS = ("warm", "cheerful", "curious", "reminder", "notice", "calm_poised", "bedtime")
#: which mood to use when the profile lacks this one
MOOD_FALLBACK = {"curious": "warm", "notice": "reminder", "calm_poised": "warm", "reminder": "warm", "cheerful": "warm",
                 "bedtime": "warm"}
#: OmniVoice's 13 native tags (= _NONVERBAL_PATTERN in mlx_audio omnivoice.py; selftest reconciles with the installed package). Anything else is read aloud as English.
TAGS = frozenset({"laughter", "sigh", "confirmation-en", "question-en", "question-ah", "question-oh", "question-ei",
                  "question-yi", "surprise-ah", "surprise-oh", "surprise-wa", "surprise-yo", "dissatisfaction-hnn"})
SLOW = 1.20                     # lower bound of base speed on speakers; at this speed [laughter] drags into two sounds
MAX_SEGMENTS, MAX_CHARS_SEG, MAX_CHARS = 6, 120, 240
BEDTIME_RMS = 0.14

#: range a director sheet (written by a model) may adjust
SHEET_RANGE = {"duration_scale": (1.03, 1.28), "guidance_scale": (1.18, 1.45), "class_temperature": (0.42, 0.58),
               "t_shift": (0.10, 0.20)}
#: range allowed for a voice profile (tuned by ear), slightly wider
PROFILE_RANGE = {"duration_scale": (1.0, 1.35), "guidance_scale": (1.1, 1.6), "class_temperature": (0.35, 0.65),
                 "t_shift": (0.05, 0.3), "num_steps": (16, 64), "position_temperature": (3.0, 6.0),
                 "layer_penalty_factor": (3.0, 7.0), "seed": (0, 2**31 - 1)}
DEFAULTS = {"duration_scale": 1.22, "guidance_scale": 1.35, "class_temperature": 0.50, "t_shift": 0.15, "num_steps": 48,
            "position_temperature": 4.5, "layer_penalty_factor": 5.0, "seed": 101}
EQ_RANGE = {"highpass_hz": (50, 120), "low_boost_lp_hz": (200, 350), "low_boost_gain": (0.0, 0.45),
            "high_tame_hp_hz": (5000, 8000), "high_tame_gain": (0.0, 0.55), "tanh_drive": (1.0, 1.25),
            "peak_target": (0.4, 0.95)}
EQ_DEFAULT = {"highpass_hz": 75, "low_boost_lp_hz": 270, "low_boost_gain": 0.18, "high_tame_hp_hz": 6600, "high_tame_gain": 0.24}
#: two bedtime timbres missing from the v1 profiles, present only in the trial script (these are what Alex heard). The profile's presets.bedtime.eq wins if set.
V1_BEDTIME_EQ = {
    ("elsa", "v1"): {"highpass_hz": 75, "low_boost_lp_hz": 240, "low_boost_gain": 0.44, "high_tame_hp_hz": 5000, "high_tame_gain": 0.52},
    ("sam", "v1"): {"highpass_hz": 85, "low_boost_lp_hz": 260, "low_boost_gain": 0.15, "high_tame_hp_hz": 7500, "high_tame_gain": 0.15},
}
V1_REF_GAP = {("sam", "v1"): 0.15}      # silence between multiple reference clips, otherwise 0.30
BROADCAST = ("提醒一下", "请注意", "温馨提示")
SEG_KEYS = {"text", "tagged_text", "mood", "ref_ids", "eq", *SHEET_RANGE}
TOP_KEYS = {"voice_id", "segments", "pause_s", "timeout_s", *SEG_KEYS}

_TAG = re.compile(r"\[([^\[\]]*)\]")
_HALF = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；", "(": "（", ")": "）"}
_SAY = re.compile(r"[0-9A-Za-z\u3400-\u9fff]")
VOICE_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def number(v) -> float | None:
    """Only finite numbers count (bool / NaN / strings do not)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        x = float(v)
    except OverflowError:            # huge integer
        return None
    return x if math.isfinite(x) else None


def clamp(key: str, v, rng: dict, notes: list[str], what: str) -> float | None:
    x = number(v)
    if x is None:
        notes.append(f"{what}.{key} is not a number, ignored")
        return None
    lo, hi = rng[key]
    y = min(max(x, lo), hi)
    if y != x:
        notes.append(f"{what}.{key} {x:g} out of range, changed to {y:g}")
    return y


def clean_text(raw, notes: list[str]) -> str:
    """Drop model control tokens and invented tags, switch to full-width punctuation."""
    if not isinstance(raw, str):
        raise VoiceFail("bad_request", "text must be a string", "plan")
    s = re.sub(r"<\|.*?\|>", "", raw)
    s = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202e\ue000\ue001\ufeff]+", " ", s)

    def tag(m: re.Match) -> str:
        if m.group(1) in TAGS:
            return m.group(0)
        notes.append("removed an unknown tag")
        return ""
    while (less := _TAG.sub(tag, s)) != s:          # [giggle[foo]]: the outer tag exposed after removing the inner one must go too
        s = less
    keep: list[str] = []

    def hold(m: re.Match) -> str:
        keep.append(m.group(0))
        return f"\ue000{len(keep) - 1}\ue001"
    s = _TAG.sub(hold, s)
    s = re.sub(r"\[[A-Za-z-]*|[\[\]<>|{}]", "", s)      # remove an unclosed [giggle entirely, so no English is left to be read aloud
    s = re.sub(r"\.{3,}", "……", s)
    s = re.sub(r"(?<![0-9])[,:]|[,:](?![0-9])", lambda m: _HALF[m.group(0)], s)
    s = re.sub(r"[?!;()]", lambda m: _HALF[m.group(0)], s)
    s = re.sub(r"\.(?![0-9A-Za-z])", "。", s)
    s = re.sub(r"\ue000(\d+)\ue001", lambda m: keep[int(m.group(1))], s)
    return re.sub(r"\s+", " ", s).strip()


def strip_tags(s: str, sub: str = "") -> str:
    return _TAG.sub(sub, s)


def pick_mood(want, presets: dict, notes: list[str]) -> str:
    mood = want if want in MOODS else "warm"
    if want is not None and want not in MOODS:
        notes.append("unknown mood, using warm")
    for _ in MOODS:
        if mood in presets:
            return mood
        nxt = MOOD_FALLBACK.get(mood)
        if nxt is None:
            break
        notes.append(f"profile has no {mood} mood, using {nxt}")
        mood = nxt
    raise VoiceFail("profile_bad", "no usable mood in the profile (at least warm is required)", "plan")


def presets_of(profile: dict) -> dict:
    out = {k: v for k, v in (profile.get("presets") or {}).items() if k in MOODS and isinstance(v, dict)}
    if "bedtime" not in out and isinstance(profile.get("bedtime_preset"), dict):
        out["bedtime"] = profile["bedtime_preset"]
    return out


def _eq(profile: dict, preset: dict, mood: str, sheet, notes: list[str]) -> dict:
    key = (profile.get("voice_id"), profile.get("version"))
    base = {**EQ_DEFAULT, **(profile.get("eq") or {})}
    if mood == "bedtime":
        base |= V1_BEDTIME_EQ.get(key, {})
    base |= preset.get("eq") or {}
    loud = profile.get("loudness") or {}
    out = {k: clamp(k, base[k], EQ_RANGE, notes, "profile eq") for k in EQ_DEFAULT}
    out = {k: EQ_DEFAULT[k] if v is None else v for k, v in out.items()}
    peak = [number(x) for x in (loud.get("peak_max", 0.95), preset.get("peak_target", 0.95))]
    low, high = EQ_RANGE["peak_target"]          # 0 / negative in a profile would give silence
    out["peak_target"] = max(min([x for x in peak if x is not None] + [high]), low)
    low, high = EQ_RANGE["tanh_drive"]
    out["tanh_drive"] = min(max(number(loud.get("tanh_drive")) or 1.10, low), high)
    rms = number(preset.get("target_rms", BEDTIME_RMS if mood == "bedtime" else loud.get("target_rms", 0.22)))
    out["target_rms"] = min(max(rms if rms is not None else 0.22, 0.05), 0.25)
    cap = out["peak_target"]                     # the profile's peak is the cap; the director sheet can only lower it
    for k, v in (sheet if isinstance(sheet, dict) else {}).items():
        if k not in EQ_RANGE:
            notes.append("unknown field in eq, ignored")
        elif (y := clamp(k, v, EQ_RANGE, notes, "eq")) is not None:
            out[k] = y
    out["peak_target"] = min(out["peak_target"], cap)
    return out


def _refs(profile: dict, preset: dict, want, notes: list[str]) -> list[str]:
    texts = profile.get("ref_texts") or {}
    base = [str(i) for i in (preset.get("ref_ids") or (profile.get("defaults") or {}).get("ref_ids") or [])]
    if want is not None:
        ids = [str(i) for i in want] if isinstance(want, list) else []
        if 1 <= len(ids) <= 2 and len(set(ids)) == len(ids) and all(i in texts for i in ids):
            return ids
        notes.append("ref_ids not in the profile, using this mood's own")
    if not base or any(i not in texts for i in base):
        raise VoiceFail("profile_bad", "the profile's ref_ids lack matching transcripts", "plan")
    return base


def check_profile(profile: dict) -> None:
    """Whether a profile is usable: it needs warm, and every mood's clips need transcripts. Checked before swapping the cache."""
    presets = presets_of(profile)
    if "warm" not in presets:
        raise VoiceFail("profile_bad", "the profile has no warm mood", "profile")
    for preset in presets.values():
        _refs(profile, preset, None, [])


def plan_segment(profile: dict, seg: dict, notes: list[str]) -> dict:
    presets = presets_of(profile)
    mood = pick_mood(seg.get("mood"), presets, notes)
    preset = presets[mood]
    defaults = profile.get("defaults") or {}
    p: dict = {}
    for k, dv in DEFAULTS.items():
        v = clamp(k, preset.get(k, defaults.get(k, dv)), PROFILE_RANGE, notes, "profile")
        p[k] = dv if v is None else v
    # base speed is set by listening on the speaker (1.05–1.08 tuned on headphones is fast on a speaker): below SLOW, use the profile's speaker speed
    speaker = number(defaults.get("duration_scale_speaker"))
    if p["duration_scale"] < SLOW and speaker is not None:
        p["duration_scale"] = min(max(speaker, SLOW), PROFILE_RANGE["duration_scale"][1])
    for k in SHEET_RANGE:
        if k in seg and (v := clamp(k, seg[k], SHEET_RANGE, notes, "director sheet")) is not None:
            p[k] = v
    p["num_steps"], p["seed"] = int(p["num_steps"]), int(p["seed"])
    text = clean_text(seg.get("tagged_text", seg.get("text")), notes)
    if p["duration_scale"] >= SLOW and "[laughter]" in text:
        text = text.replace("[laughter]", "").strip()
        notes.append("[laughter] is not used at slow speed, removed")
    if not _SAY.search(strip_tags(text)):
        raise VoiceFail("bad_request", "nothing speakable", "plan")
    if len(strip_tags(text, "啊")) > MAX_CHARS_SEG:        # a tag counts as one character, so piles of tags count too
        raise VoiceFail("bad_request", f"at most {MAX_CHARS_SEG} characters per segment", "plan")
    if any(w in text for w in BROADCAST):
        notes.append("broadcast-style written phrases; suggest the upstream rephrase colloquially")
    ids = _refs(profile, preset, seg.get("ref_ids"), notes)
    key = (profile.get("voice_id"), profile.get("version"))
    gap = number(profile.get("ref_gap_s"))
    return {**p, "text": text, "mood": mood, "ref_ids": ids,
            "ref_text": " ".join(profile["ref_texts"][i] for i in ids),
            "ref_gap_s": V1_REF_GAP.get(key, 0.30) if gap is None else min(max(gap, 0.0), 1.0),
            "estimate_text": strip_tags(text, "啊"),
            # don't trim the leading blip when the text starts with a short word like "诶，", or the word gets clipped
            "trim_lead": not re.match(r".{1,2}[，。！？…、~]", strip_tags(text)),
            "eq": _eq(profile, preset, mood, seg.get("eq"), notes)}


def plan(profile: dict, sheet: dict) -> dict:
    """-> {"segments": [...], "pause_s", "text" (for the text check, without tags), "notes"}"""
    notes: list[str] = []
    if any(k not in TOP_KEYS for k in sheet):
        notes.append("unknown field in the director sheet, ignored")
    segs = sheet.get("segments")
    if segs is None:
        segs = [sheet]
    if not isinstance(segs, list) or not segs or len(segs) > MAX_SEGMENTS or not all(isinstance(s, dict) for s in segs):
        raise VoiceFail("bad_request", f"segments must be 1–{MAX_SEGMENTS} segments", "plan")
    out = [plan_segment(profile, s, notes) for s in segs]
    text = " ".join(strip_tags(s["text"]) for s in out)          # keep a gap between segments so digits / English words don't fuse
    if sum(len(s["estimate_text"]) for s in out) > MAX_CHARS:      # tags count as one character here too
        raise VoiceFail("bad_request", f"at most {MAX_CHARS} characters per request", "plan")
    pause = clamp("pause_s", sheet.get("pause_s", 0.28), {"pause_s": (0.25, 0.35)}, notes, "director sheet")
    return {"segments": out, "pause_s": 0.28 if pause is None else pause, "text": text, "notes": list(dict.fromkeys(notes))}
