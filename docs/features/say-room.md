+++
id = "say-room"
title = "Per-room announcements (ha.say_room)"
summary = "One sentence → find which room is occupied → speak it on that room's speaker (default Azure Xiaoxiao 'affectionate' voice, copy softened to a warm tone); nobody / no speaker → all Google speakers; reads back the speaker playback state."
expert = "gideon-ha"
paths = ["src/gideon/connectors/sayroom.py", "src/gideon/node/ha_say.py", "config/sayroom.toml"]
design = ["docs/design/say-room.md", "docs/generated/capabilities.md"]
tests = ["tests/test_sayroom.py"]
+++
- Room → occupancy sensor → speaker mapping lives entirely in `config/sayroom.toml`; speaker choice is the pure function `sayroom.plan` (tests lock: unavailable does not count as occupied, a speaker is never named twice, fallback).
- Voice: configured once under `[voice]`; the node reads the key on HA, calls Azure SSML (express-as affectionate / degree 2 / prosody), writes a randomly named mp3 → play_media, deletes it after a delay and cleans old files. If Azure fails it falls back to `tts.microsoft_say` and the receipt records engine / note. Copy goes through `sayroom.sweeten` (`[tone]`) for a consistent warm tone.
- Write capability `ha.say_room`: the node script can only POST play_media (its own file) or `tts.microsoft_say`, then polls speaker state as readback (counts as played only if playing / buffering or the media content id changed); HA rejection = failed, timeout = unknown and is never replayed.
- Dev sessions default to dry-run; only `real=true` makes sound, at most 2 times per session.
- Only Google speakers verified on real hardware are used: speakers in `unverified_speakers` (currently the kitchen HomePod, whose playback cannot be read back) are treated by `plan` as absent and fall through to the fallback; if that room is occupied and another room has a speaker, the other speaker and the fallback play together (test `test_unverified_homepod_is_never_named`).
