# Family face recognition: spot family members in Klasso photos -> model writes a "Gideon guess"

Goal: recognize registered family members (`config/actors.toml`: Mia / Alex / Sam) in Klasso photo pushes and hand them, with positions,
to the summary model, which combines them with the teacher's text to guess activity / expression. The guess is appended as
"🔮 Gideon guess (face matching + inference, may be wrong)" **after the caption of the image where family was recognized** (the push body
passes the plain-language gate `plainout.gate`, which would rewrite it and drop the guess; captions are sent verbatim).
All other children are "classmates" and their embeddings are never stored; reference photos, gallery and embeddings stay on the server
and are never given to any model tier. The guess comes from the same Klasso summary call on the standard chain (Qwen -> Codex -> Claude);
only text like "who is in which image, where" enters the prompt.

## Existing options evaluated (`workflow.reuse-before-build`)

- A: InsightFace (pip `insightface` + buffalo_s: SCRFD det_500m detection + MobileFaceNet w600k_mbf recognition, ~16MB). Maintenance: official, active.
  License: code MIT, **pretrained models non-commercial research only** (fine for private family use). Security: local CPU inference (onnxruntime); models downloaded once at `ensure`.
- B: dlib / face_recognition. Mostly unmaintained; Boost / MIT; local. dlib must be compiled (slow on the small server); less accurate than ArcFace models.
- C: Synology Photos "People". Local, bundled with DSM. Rejected: its DB is unreadable without sudo and there is no matching API.
- D: cloud face APIs (AWS Rekognition etc.). Children's photos would leave home; excluded. Also paid.
- Conclusion: use A. Rationale: free, local, smallest model; the missing Python 3.15 onnxruntime wheel is solved with a separate venv.

## Runtime exception (the only approved exception to `runtime.venv-only`)

onnxruntime has no 3.15 wheel. `bin/gideon-face-venv ensure` uses pyenv to build `<state dir>/face/venv` (Python 3.13.18, deps pinned in
`requirements-face.txt`), downloads buffalo_s and deletes the 3 unused models.
**Single entry point** `src/gideon/face/engine.py`: spawns `worker.py` on demand (`-I`), JSON over stdin/stdout, exits when done, never resident.
Machine gate `tests/test_face.py::test_face_interpreter_only_used_here` (other references to the face interpreter / worker importing gideon -> fail).
Peak memory on the server: load + 1 small image ~190MB; 20 12MP originals ~300MB — fits the 3.7G server, which also holds the gallery.

## Source of truth and periodic checks

- Family list = `config/actors.toml` (aliases too; corrections and naming parse against it); never copied elsewhere.
- Reference photos = `config/face.toml [enroll]` (NAS `iPhone/2026`, skipping videos / HEIC / `@eaDir`); read-only ssh `cat` to a temp dir, deleted per batch.
- Gallery = server `<state dir>/face/gallery.json` (mode 600; <= `MAX_EXEMPLARS` embeddings per person + correction-raised `min_sim`).
  Push records `records.json` (only named / "maybe" family-candidate faces, 30-day expiry); correction log `corrections.jsonl`.
- No scheduled job: enrollment is one-off (`bin/gideon face enroll` -> `propose`); matching runs per `klasso-watch` round; an empty gallery never starts the worker.

## Enrollment flow

1. `bin/gideon face enroll [--limit N]` (server): extract faces in batches of 20 (score >= 0.6, face >= 40px), resumable; greedy clustering at cosine 0.5;
   the top 12 clusters with >= 4 faces get a 6-face montage. Prints cluster sizes and worker peak memory.
2. `bin/gideon face propose --real`: DM montages to the owner via `notify.owner_push` (category `face.enroll`, `to=alex`, evidence `face-enroll:<batch>`).
   request_id `face-enroll-<batch>-real` (real) vs `face-enroll-<batch>` (dry-run); sharing one would make the executor reject the real send.
   A batch already really sent (matched by evidence, any request_id; dry-run doesn't count) is not re-sent -> `already-sent:<receipt>`.
   Montages show other children, so this category is owner-DM-only: `enroll.check_route` checks before sending (dm, not also Sam, no chat_id,
   no Bark fallback, channel=feishu); the same criterion `notifycat.alex_dm_only_problems` runs at config load and in the Feishu outlet `deliver`
   with the config actually used. Never switch back to the klasso category (it goes to groups and to Sam).
3. Owner replies "1 Mia,3 Sam" in the thread -> feishu-bot routes to `face.feedback` before the model -> `enroll.name_reply`: named clusters enter the
   gallery, **then the whole `enroll/` directory is deleted** (unnamed clusters keep nothing). Or on the server: `bin/gideon face name 1=mia 3=sam`
   (names must match an actors.toml id / alias; typos / non-family reject the whole command).

## Deriving facts that change

- Thresholds are code constants (`gallery.py`): best family cosine >= 0.45, beating the runner-up by 0.05, face short side >= 36px -> named; >= 0.33 -> "maybe"; else not mentioned.
  Children grow fast: the gallery uses current-year photos and corrections keep adding samples; code is authoritative.
- Position: face-box center in the left / middle / right third; area >= 4% = close-up, < 0.4% = far away.
- "Image N" is numbered by **images actually sent** (Qwen may filter some), so correction image numbers match the push.

## Agent fallback

Matching, thresholds, named / maybe / classmate, positions, guess labels and the "recognized: …" line are **all code**; the model only adds a `guess`
field in the existing Klasso summary call (registered as `klasso-watch` in `config/agent_uses.toml`). No `guess` -> only the code line remains;
chain unavailable -> Klasso's existing fallback. Engine missing / worker error (`FaceUnavailable`) -> push as usual without a guess.

## Concurrency, permissions, expiry and dedup

See `face-id-safety.md`.

## Corrections (thread replies)

feishu-bot gets a thread reply from Alex / Sam -> root message id looked up in `notify_ctx.json`; only evidence `face:<request_id>` enters correction;
anything else goes back to the regular assistant turn. Phrasings (Chinese, names per actors.toml):
- "这不是 Mia,是妈妈" (not Mia, it's Mom) -> face joins Sam's gallery; similar correction-added samples are removed from Mia's;
- "这不是 Mia" (not Mia) -> remove samples as above; Mia's threshold rises to this face's similarity +0.02 (cap 0.6); the classmate face is not stored;
- "是 Mia" (it is Mia) -> confirm the "maybe Mia" face; "图2" / "左边" (image 2 / left) narrow it down; ambiguity triggers a follow-up question.

## What may change / what to do on errors

- Klasso pushes moving to group threads: the bot handles only DMs today; group corrections need feishu-bot group-thread support.
- Larger model (buffalo_l): rebuild the gallery and recalibrate thresholds.
- New family members: add an actor in `actors.toml` (can_invoke=false), rerun enroll / propose.
- Many misrecognitions: check `corrections.jsonl`, tune `gallery.py` thresholds with tests; never rely on prompting.
- Corrupt gallery: delete `<state dir>/face/gallery.json` and re-enroll.
