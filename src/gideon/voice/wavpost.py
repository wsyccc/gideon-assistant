# -*- coding: utf-8 -*-
"""Audio post-processing (runs in the engine venv). The checks use only the stdlib (tested directly by repo tests); the filters import numpy / scipy on use.

Pitfall list items (bl-c5fd4743 log) handled here: ⑩ normalize by RMS loudness + tanh soft limiting; ⑨ pad silence at the end of reference audio; trim an isolated little pulse at the start;
① only filters and gain, no noise synthesis (fake whispers crackle); ⑦ no resampling pitch shift.
"""
from __future__ import annotations

import math

FRAME_S = 0.01
FADE_S = 0.022


def frames_db(x, sr: int) -> list[float]:
    import numpy as np
    n = max(1, int(sr * FRAME_S))
    k = len(x) // n
    if not k:
        return []
    e = np.sqrt(np.mean(np.asarray(x[:k * n], dtype=np.float64).reshape(k, n) ** 2, axis=1))
    return [20 * math.log10(max(float(v), 1e-6)) for v in e]


def lead_cut_frames(db: list[float]) -> int:
    """Is there an "isolated little pulse + silence" at the start (OmniVoice sometimes emits a stray "ah" with multi-clip references)? Yes → first frame to keep; no → 0.
    Counts only if the pulse is ≤0.15 s, starts within the first 0.15 s and is followed by ≥0.05 s of silence; normal speech does not match."""
    if len(db) < 40:
        return 0
    top = sorted(db)[int(len(db) * 0.95)]
    on = [v > top - 32 for v in db]
    try:
        a = on.index(True)
    except ValueError:
        return 0
    if a > 15:
        return 0
    b = next((i for i in range(a, len(on)) if not on[i]), len(on))
    c = next((i for i in range(b, len(on)) if on[i]), len(on))
    if b - a > 15 or c - b < 5 or c == len(on):
        return 0
    return max(0, c - 3)


def tail_pad_s(db: list[float], want_s: float) -> float:
    """Reference audio must end with want_s seconds of quiet; if short, return the seconds to pad (pad only, no trimming: cutting trailing breath is manual work when registering a voice)."""
    if not db:
        return want_s
    top = sorted(db)[int(len(db) * 0.95)]
    quiet = 0
    for v in reversed(db):
        if v > top - 28:
            break
        quiet += 1
    return max(0.0, want_s - quiet * FRAME_S)


def process(x, sr: int, eq: dict, trim_lead: bool):
    """Trim the leading pulse → fade in / out → three filters → RMS loudness + soft limit. → (float32 audio, seconds trimmed)"""
    import numpy as np
    from scipy.signal import butter, sosfiltfilt
    x = np.asarray(x, dtype=np.float64).reshape(-1)
    cut = lead_cut_frames(frames_db(x, sr)) * int(sr * FRAME_S) if trim_lead else 0
    x = x[cut:].copy()
    k = min(int(sr * FADE_S), len(x) // 4)
    if k:
        ramp = np.linspace(0.0, 1.0, k)
        x[:k] *= ramp
        x[-k:] *= ramp[::-1]

    def filt(kind: str, hz: float, v):
        return sosfiltfilt(butter(2, hz / (sr / 2), kind, output="sos"), v)
    x = filt("highpass", eq["highpass_hz"], x)
    x = x + eq["low_boost_gain"] * filt("lowpass", eq["low_boost_lp_hz"], x)
    x = x - eq["high_tame_gain"] * filt("highpass", eq["high_tame_hp_hz"], x)
    rms = float(np.sqrt(np.mean(x ** 2) + 1e-12))
    gain, d, peak = min(4.0, eq["target_rms"] / max(rms, 1e-6)), eq["tanh_drive"], eq["peak_target"]
    y = np.tanh(x * gain * d) / np.tanh(d)
    return np.clip(y * peak, -peak, peak).astype(np.float32), cut / sr


def stats(x, sr: int) -> dict:
    import numpy as np
    x = np.asarray(x, dtype=np.float64)
    return {"audio_s": round(len(x) / sr, 2), "rms": round(float(np.sqrt(np.mean(x ** 2) + 1e-12)), 3),
            "peak": round(float(np.abs(x).max()) if len(x) else 0.0, 3)}
