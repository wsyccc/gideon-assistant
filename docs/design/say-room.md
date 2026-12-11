# Per-room announcements

Gideon receives a sentence → checks which room is occupied → speaks it on that room's speaker (the in-car Grok assistant calls it through the `announce` tool on the public MCP gateway).

## Approach
`ha.say_room` (runs on server / mac, runs `node/ha_say.py` on HA over SSH): read `binary_sensor.*` occupancy → `sayroom.plan` picks speakers → calls `tts.microsoft_say` (HA's configured Microsoft TTS, zh-cn female voice). Room / sensor / speaker tables live in `config/sayroom.toml`. Fallback (owner's choice): nobody home, occupied room without a speaker, or sensors unreadable → the three Google speakers (master bedroom, child's room, master bathroom) play together. Living room / kitchen map to the kitchen HomePod, but it is in `unverified_speakers` (never verified to produce sound), so `plan` treats it as absent → fallback; remove it from the list once verified. The studio (Echo) has no Mandarin TTS, so no speaker there for now.

## Voice and copy
- Default Chinese voice = Azure Xiaoxiao "affectionate": zh-CN-XiaoxiaoNeural + `mstts:express-as` style=affectionate styledegree=2 + `prosody` pitch=+6% rate=-8%; params only in `config/sayroom.toml [voice]`. HA's built-in `tts.microsoft_say` has no style support, so `node/ha_say.py` on the HA host reads `microsoft_tts` from `/config/secrets.yaml` → issueToken (westus) → POST SSML → writes `/config/www/gideon_tts/s_<random 32>.mp3` → `media_player.play_media` (url `http://<ha-host>:8123/local/gideon_tts/…`, type music) → same polling readback. The key lives only in node process memory, ⛔ never in argv / output / error text (test-locked).
- `/local` is unauthenticated and reachable via ha.home.example: file names are random; after writing, a detached `sleep 300; rm` is started (if that fails → delete the file immediately and fall back to microsoft_say, never leaving a public file); before each write, clean our own old files (older than 300 s, or beyond the latest 5 and older than 2 minutes — newer ones may still be playing; a file already gone is not an error), other files untouched; a half-written failure is deleted immediately; delete_after_s minimum is 60 s (deleting too fast leaves the speaker nothing to fetch). The directory is owned by hassio.
- Failure fallback: any Azure step (read key / token / synthesis / write file) fails → fall back to `tts.microsoft_say` (HA's XiaoshuangNeural, no style); receipt `engine=microsoft_say` + `note` with the reason.
- Copy: all announcement text is warm and gentle ("记得…哦" "remember to…", "辛苦啦" "thanks for your hard work"), documented in the gideon-ha expert md and usage card; code `sayroom.sweeten` (rules in `[tone]`) applies uniformly: soften harsh words (赶紧→快 "hurry"→"quick", 必须→要 "must"→"need to"…; ⛔ 立刻 / 立即 / 警告 "immediately / at once / warning" are kept, urgency is never lowered; skip if the result exceeds 200 chars), drop exclamation marks, append the soft particle "哦" to Chinese sentences lacking a final particle (not for questions / English, not over 200 chars). Receipt `spoken` = what was actually spoken.
- English announcements (`ha.echo_announce`) are unchanged.
- Verified on real hardware (server, via executor room=bedroom real=true): engine=azure, played; HA history shows the bedroom speaker idle → buffering → playing 5.5 s → idle, content id = that run's random file.

## Status
- Google speaker `media_player.master_bathroom`: call 200, media content id becomes `tts_proxy/….mp3`, readback played=True.
- HomePod `media_player.kitchen_homepod`: call 200 but the entity stays `off`, still off after `turn_on`, zero state / attribute change within 12–30 s, the service returns immediately (no sign of real streaming); the HomePod itself responds to ping. **Sound not confirmed**, listed in `unverified_speakers`.
- Decision: ship with the Google speakers first → capability enabled, scope = the three Google speakers; real playback via executor room=master_bathroom: call ok, readback played (off→idle). The capability title starts with "播报" (announce; the capability catalog takes the first segment as the short name, close to the 2000-char limit).
- Echo (studio) not tried.

## Existing options
- Candidates: HA built-in tts + media_player.play_media (Microsoft TTS already configured), Google Translate TTS, Piper.
- Maintenance: all official / built-in HA integrations, active.
- License: HA is Apache-2.0; Microsoft TTS reuses the existing key (in HA secrets, never leaves HA).
- Security: token and TTS key stay on the HA host; the node script only allows media_player entities + fixed TTS / play_media services; play_media URLs can only be the file it just wrote; voice fields are allowlist-validated.
- express-as styles require calling the Azure Speech REST API directly (the HA microsoft integration only has type / rate / pitch etc., no style); no extra integration, one stdlib node script suffices.
- Decision: use HA's existing TTS and media_player services; choosing the room speaker is just a config table plus a few checks, no new wheel.

## Source of truth and periodic checks
Room / sensor / speaker tables: `config/sayroom.toml`; entity ids follow HA itself — renames in HA must be mirrored in this table.

## Deriving changing facts
Occupancy is read live from sensors every time, never cached; unreadable → fallback, never treated as anything beyond "nobody".

## Agent fallback
No agent: speaker selection is all code.

## What may change / failure handling
- Once the HomePod works and is verified played, remove it from `unverified_speakers`; configure the studio if Echo can play Mandarin.
- Unknown call results (timeout) are recorded as unknown and never replayed.
