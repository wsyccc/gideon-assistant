+++
id = "voice-engine"
title = "Local speech synthesis (friday engine + voice-speak graph + NAS recording library)"
summary = "bin/gideon-voice synth / gideon.voice.client.speak: text + voice + director sheet → a text-verified 24kHz WAV; OmniVoice and Whisper each run in their own process, one model at a time; failures return an explicit code and callers fall back to 晓晓. Upper graph speakflow.speak: rewrite → find an existing recording → synthesize only if none → store."
expert = "gideon-dev"
paths = ["src/gideon/voice/**", "services/voice_upgrade/**", "bin/gideon-voice", "requirements-voice.txt", "config/voice.toml"]
design = ["docs/design/voice-engine.md", "docs/design/voice-speak.md", "docs/design/voice-upgrade.md"]
tests = ["tests/test_voice.py", "tests/test_voice_speak.py", "tests/test_voice_upgrade.py"]
+++
- The engine runs only on friday (the upper graph runs in the caller, production = server), everything on the external disk `/Volumes/Models/gideon/voice` (`config/voice.toml`); other machines use `client.speak` (over ssh, text on stdin).
- Voice profile truth = NAS `profiles/<id>/`, the local copy is just a following cache; missing tone / speed rules are in `director.py`, ⛔ don't change NAS profiles to suit the code.
- What can be tuned upstream is only the allowlist and ranges in `director.py`; ⛔ no openings for instruct, noise whisper, resampling (pitfall list, locked by `test_voice.py`).
- The memory gate may only get stricter: don't load below 20% free, stop own process group below 12% or when Swapouts grow by 3200 pages; ⛔ don't touch omlx / other processes.
- ⛔ Never hand out audio that failed text verification; delete temp dirs after use; audio is not committed to git; the engine process is cut off from the network at system level via `sandbox-exec`.
- The engine venv is only for this package's `worker.py` (3.15, `test_engine_venv_only_used_by_voice_package`); `director` / `textcheck` / `wavpost` use only the standard library at top level.
- Engine version changes: automatic nightly (`upgrade.py`, install alongside → smoke test → switch, major asked first); only a manual pin change edits `[engine].tag`. The in-use version is only the engine machine's `current` and the NAS `engine.tag`, ⛔ never treat the repo tag as in use.
- Graph: only the own entries in `speakflow.ORIGINS` may use the cloned voice, alert / external entries fall back to 晓晓 before the graph; ⛔ don't loosen into a blocklist.
- Recording reuse and rewrite checks only accept `samecontent` (any difference in time / name / negation etc. = not the same); ⛔ vector similarity alone is not enough to reuse.
