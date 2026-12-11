+++
id = "face-id"
title = "Family face recognition: local face matching + Klasso \"Gideon guess\" + thread corrections"
summary = "Local InsightFace on the server (buffalo_s, separate 3.13 venv, spawned on demand) matches registered family members in Klasso photos; recognized people and positions go to the Klasso summary model, which writes a clearly-labeled \"Gideon guess\"; other children are classmates and no embeddings are kept; Alex / Sam reply \"这不是 Mia\" (not Mia) in the thread and code corrects the gallery."
expert = "gideon-calendar"
paths = ["src/gideon/face/**", "bin/gideon-face-venv", "requirements-face.txt", "config/face.toml"]
design = ["docs/design/face-id.md", "docs/design/face-id-safety.md"]
tests = ["tests/test_face.py"]
+++
- The face interpreter is used only via `face/engine.py` spawning `worker.py` (the only `runtime.venv-only` exception, locked by `test_face_interpreter_only_used_here`); never use it elsewhere.
- Only family in `config/actors.toml` is recognized; `level=none` faces never leave `gallery.match` with embeddings, and push records keep only family candidates.
- Thresholds / positions / "recognized: …" / guess labels are all code; the model only adds a `guess` field (reusing the `klasso-watch` registration and standard chain; no Qwen-only side path).
- Enrollment intermediate data (`<state dir>/face/enroll/`) is deleted wholesale after naming; the gallery `face/gallery.json` lives only on the server.
- Corrections only in threads with `face:` / `face-enroll:` evidence, only from Alex / Sam; unparseable -> back to the regular assistant turn.
- Engine unavailable -> Klasso pushes as usual without a guess; empty gallery -> no worker.
- The guess section hangs after the caption of the first image with recognized family: never move it back into the body (the plain-language gate would rewrite it; locked by `test_faces.py`).
- Enrollment montages are DMed to the owner only via the `face.enroll` category (`enroll.check_route` checks before sending); montages are per-batch directories; corrections dedup by message_id; worker stdout carries only JSON.
