+++
id = "say-room"
title = "Per-room announcements (ha.say_room)"
summary = "One sentence → find which room is occupied → speak it on that room's speaker (default Azure Xiaoxiao 'affectionate' voice, copy softened to a warm tone); nobody / no speaker → all Google speakers; reads back the speaker playback state."
expert = "gideon-ha"
paths = ["src/gideon/connectors/sayroom.py", "src/gideon/node/ha_say.py", "config/sayroom.toml"]
design = ["docs/design/say-room.md", "docs/generated/capabilities.md"]
tests = ["tests/test_sayroom.py", "tests/test_sayroom_clone.py"]
+++
- Cloned voice / replay (graph say-room): `clone_block` is an allow-list, ⛔ never turn it into a deny-list; cloned audio ⛔ never goes into `/config/www`, not fetched by the speaker = not played; replay ⛔ never re-synthesizes or changes voice.
- Room → sensor → speaker in `config/sayroom.toml`; speaker choice is the pure function `sayroom.plan` (unavailable isn't occupied, no speaker named twice, fallback).
- Voice: configured once under `[voice]`; the node reads the key on HA, calls Azure SSML, writes a random-named mp3 → play_media, deletes later; failure falls back to `tts.speak`, noted in the receipt. Copy goes through `sayroom.sweeten` for a warm tone.
- Write capability: the node script only sends play_media (its own file) or `tts.speak`, polls speaker state as readback (criteria in the doc); HA rejection = failed, timeout = unknown, never replayed.
- Dev sessions default to dry-run; only `real=true` makes sound, at most 2 times per session.
- `unverified_speakers` (kitchen HomePod) are treated as absent and fall to the fallback (test `test_unverified_homepod_is_never_named`).
