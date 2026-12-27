# -*- coding: utf-8 -*-
"""Engine process (runs inside engines/<tag>/venv, does one thing and exits). `python -I -B worker.py <job.json>`, the last line printed is JSON.

Modes: synth (OmniVoice synthesis + post-processing) / asr (Whisper recognition + pinyin) / selftest (no model loaded, checks post-processing and the tag whitelist).
⛔ Runs offline: socket connect is blocked first thing so recordings and text cannot leave. Exits by itself if the parent is gone / on timeout, leaving nothing behind.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path


def _sealed(*_a, **_k):
    raise OSError("speech engine runs offline")


def seal() -> None:
    """Block at the Python layer first (the system-level block is sandbox-exec in the parent; selftest checks the system-level one)."""
    socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = socket.socket.sendmsg = _sealed
    socket.create_connection = socket.getaddrinfo = _sealed


def watchdog(parent: int, ttl_s: float) -> None:
    """parent is written into the job by the parent process (recognised even if it died before start); the deadline uses the monotonic clock, unaffected by system time changes."""
    deadline = time.monotonic() + ttl_s

    def loop() -> None:
        while os.getppid() == parent and time.monotonic() < deadline:
            time.sleep(0.2)
        os._exit(70)
    threading.Thread(target=loop, daemon=True).start()


def synth(job: dict) -> dict:
    import mlx.core as mx
    mx.set_cache_limit(int(job["cache_mb"]) << 20)
    import numpy as np
    import soundfile as sf
    from mlx_audio.tts.models.omnivoice.duration import RuleDurationEstimator
    from mlx_audio.tts.models.omnivoice.utils import create_voice_clone_prompt
    from mlx_audio.tts.utils import load_model

    from gideon.voice import wavpost
    model = load_model(Path(job["model"]))
    mx.eval(model.parameters())
    est, refs, parts, info, sr = RuleDurationEstimator(), {}, [], [], 24000
    for n, seg in enumerate(job["segments"]):
        key = tuple(seg["ref_ids"])
        if key not in refs:
            buf = []
            for i, rid in enumerate(key):
                src = os.path.join(job["ref_dir"], f"{rid}.wav")
                head = sf.info(src)             # header first: don't decode an overlong file into memory
                if head.samplerate != 24000 or head.channels != 1 or not 0 < head.frames <= 15 * 24000:
                    raise ValueError(f"reference recording {rid} must be 24kHz mono, at most 15 seconds and non-empty")
                x, rate = sf.read(src, dtype="float32")
                if np.abs(x).max() < 1e-3:
                    raise ValueError(f"reference recording {rid} is silent")
                pad = wavpost.tail_pad_s(wavpost.frames_db(x, rate), job["tail_s"])
                gap = seg["ref_gap_s"] if i < len(key) - 1 else 0.0
                buf += [x, np.zeros(int(rate * (pad + gap)), dtype="float32")]
            joined = np.concatenate(buf)
            if len(joined) > 15 * 24000:        # the encoder would truncate the excess while the transcript stays complete
                raise ValueError("joined reference recordings exceed 15 seconds, use shorter ones")
            path = os.path.join(job["dir"], f"ref-{n}.wav")
            sf.write(path, joined, 24000)
            refs[key] = create_voice_clone_prompt(path, tokenizer=model.audio_tokenizer, max_duration_s=15.0)
            mx.eval(refs[key])
        tok = refs[key]
        dur = est.estimate_duration(seg["estimate_text"], seg["ref_text"], tok.shape[0]) / 25.0 * seg["duration_scale"]
        mx.random.seed(seg["seed"])
        # instruct fixed to "None": retested, it changes the waveform but isn't obeyed with reference audio (design doc "instruct retest"), no opening for upstream
        r = next(model.generate(
            text=seg["text"], language="zh", instruct="None", ref_tokens=tok, ref_text=seg["ref_text"], duration_s=dur,
            num_steps=seg["num_steps"], guidance_scale=seg["guidance_scale"], class_temperature=seg["class_temperature"],
            position_temperature=seg["position_temperature"], layer_penalty_factor=seg["layer_penalty_factor"],
            t_shift=seg["t_shift"]))
        sr = r.sample_rate
        y, cut = wavpost.process(np.array(r.audio, dtype=np.float32), sr, seg["eq"], seg["trim_lead"])
        if parts:
            parts.append(np.zeros(int(sr * job["pause_s"]), dtype="float32"))
        parts.append(y)
        info.append({**wavpost.stats(y, sr), "lead_cut_s": round(cut, 3)})
    z = np.concatenate(parts)
    sf.write(job["out"], z, sr, subtype="PCM_16")
    return {"sample_rate": sr, "segments": info, **wavpost.stats(z, sr), "mlx_peak_gb": round(mx.get_peak_memory() / 1e9, 2)}


def asr(job: dict) -> dict:
    import mlx.core as mx
    mx.set_cache_limit(int(job["cache_mb"]) << 20)
    from mlx_audio.stt.utils import load_model
    from pypinyin import Style, lazy_pinyin

    from gideon.voice import textcheck
    model = load_model(Path(job["model"]))
    heard = model.generate(job["wav"], language="zh").text.strip()
    want_n, heard_n = textcheck.norm(job["text"]), textcheck.norm(heard)

    return {"heard": heard, "want_n": want_n, "heard_n": heard_n,
            "want_py": textcheck.pinyin(want_n, lazy_pinyin, Style.TONE3),
            "heard_py": textcheck.pinyin(heard_n, lazy_pinyin, Style.TONE3)}


def selftest(job: dict) -> dict:
    import _socket
    import re

    import numpy as np
    from mlx_audio.tts.models.omnivoice import omnivoice
    from pypinyin import Style, lazy_pinyin

    from gideon.voice import director, textcheck, wavpost
    sr = 24000
    t = np.arange(int(sr * 2.0)) / sr
    voice = 0.12 * np.sin(2 * np.pi * 220 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))
    lead = np.concatenate([0.10 * np.sin(2 * np.pi * 300 * t[:int(sr * 0.08)]), np.zeros(int(sr * 0.12)), voice])
    eq = {**director.EQ_DEFAULT, "tanh_drive": 1.1, "peak_target": 0.95, "target_rms": 0.22}
    a, cut = wavpost.process(lead, sr, eq, True)
    b, cut0 = wavpost.process(lead, sr, eq, False)
    c, cut1 = wavpost.process(voice, sr, eq, True)
    loud, _ = wavpost.process(voice * 5, sr, eq, True)
    tags = set(re.findall(r"[a-z]+(?:-[a-z]+)?", omnivoice._NONVERBAL_PATTERN.pattern))
    try:                    # send UDP directly past the Python-level patch: only the system-level block stops it
        _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", 9))
        sealed = False
    except PermissionError:
        sealed = True
    sa, sl = wavpost.stats(a, sr), wavpost.stats(loud, sr)
    checks = {"leading pop trimmed": 0.15 <= cut <= 0.2, "no trim when not allowed": cut0 == 0, "normal onset kept": cut1 == 0,
              "same loudness at different volumes": abs(sa["rms"] - sl["rms"]) < 0.02, "peak within limit": max(sa["peak"], sl["peak"]) <= 0.951,
              "tag whitelist matches engine": tags == set(director.TAGS), "offline": sealed,
              "tones counted in word check": textcheck.pinyin("买", lazy_pinyin, Style.TONE3) != textcheck.pinyin("卖", lazy_pinyin, Style.TONE3)}
    del b, c, job
    return {"checks": checks, "rms": [sa["rms"], sl["rms"]], "ok": all(checks.values())}


def main() -> int:
    job = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    watchdog(job["parent"], job["ttl_s"])
    seal()
    sys.path.insert(0, job["src"])
    res = {"synth": synth, "asr": asr, "selftest": selftest}[job["mode"]](job)
    print("\n" + json.dumps(res), flush=True)          # fully escaped: U+2028 etc. in the recognition result won't split this line
    return 0


if __name__ == "__main__":
    sys.exit(main())
