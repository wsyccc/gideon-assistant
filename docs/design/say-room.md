# Per-room announcements

Gideon receives a sentence → checks which room is occupied → speaks it on that room's speaker (the in-car Grok assistant calls it through the `announce` tool on the public MCP gateway).

## Approach
`ha.say_room` (runs on server / mac, runs `node/ha_say.py` on HA over SSH): read `binary_sensor.*` occupancy → `sayroom.plan` picks speakers → by default Azure Xiaoxiao, warm and sweet (on failure falls back to `tts.speak`, entity `tts.microsoft_text_to_speech`, zh-cn female voice). Room / sensor / speaker tables live in `config/sayroom.toml`. Fallback (owner's choice): nobody home, occupied room without a speaker, or sensors unreadable → the three Google speakers (master bedroom, Mia's room, master bathroom) play together. Living room / kitchen map to the kitchen HomePod, but it is in `unverified_speakers` (never verified to produce sound), so `plan` treats it as absent → fallback; remove it from the list once verified. The studio (Echo) has no Mandarin TTS, so no speaker there for now.

## Voice and copy
- Default Chinese voice = Azure Xiaoxiao "affectionate": zh-CN-XiaoxiaoNeural + `mstts:express-as` style=affectionate styledegree=2 + `prosody` pitch=+6% rate=-8%; params only in `config/sayroom.toml [voice]`. HA's built-in Microsoft TTS (`tts.speak`) has no style support, so `node/ha_say.py` on the HA host reads `microsoft_tts` from `/config/secrets.yaml` → issueToken (westus) → POST SSML → writes `/config/www/gideon_tts/s_<random 32>.mp3` → `media_player.play_media` (url `http://<ha-host>:8123/local/gideon_tts/…`, type music) → same polling readback. The key lives only in node process memory, ⛔ never in argv / output / error text (test-locked).
- `/local` is unauthenticated and reachable via ha.home.example: file names are random; after writing, a detached `sleep 300; rm` is started (if that fails → delete the file immediately and fall back to tts.speak, never leaving a public file); before each write, clean our own old files (older than 300 s, or beyond the latest 5 and older than 2 minutes — newer ones may still be playing; a file already gone is not an error), other files untouched; a half-written failure is deleted immediately; delete_after_s minimum is 60 s (deleting too fast leaves the speaker nothing to fetch). The directory is owned by hassio.
- Failure fallback (`tts.speak`, avoiding the legacy `tts.microsoft_say` removed in 2027.6.0): any Azure step (read key / token / synthesis / write file) fails → first check `tts.microsoft_text_to_speech` exists and is not `unavailable` (else refuse; preflight / baseline timeouts 5 s each to stay within the 120 s budget), then read the speaker baseline and `POST /services/tts/speak` (`entity_id=tts.microsoft_text_to_speech`, `media_player_entity_id=<speaker>`, the UI integration entry, voice XiaoshuangNeural, no style); receipt `engine=tts_speak` + `note` with the reason. If the speaker was already playing before the call or the baseline is unusable (`unavailable`/`unknown`/timeout), it counts as played only if `media_content_id` changes from the known baseline (or matches this synthesis URL), or it goes through a stopped state (`idle`/`off`/`paused`/`standby`) / `playing→buffering→playing`.
- Copy: all announcement text is warm and gentle ("记得…哦" "remember to…", "辛苦啦" "thanks for your hard work"), documented in the gideon-ha expert md and usage card; code `sayroom.sweeten` (rules in `[tone]`) applies uniformly: soften harsh words (赶紧→快 "hurry"→"quick", 必须→要 "must"→"need to"…; ⛔ 立刻 / 立即 / 警告 "immediately / at once / warning" are kept, urgency is never lowered; skip if the result exceeds 200 chars), drop exclamation marks, append the soft particle "哦" to Chinese sentences lacking a final particle (not for questions / English, not over 200 chars). Receipt `spoken` = what was actually spoken.
- English announcements (`ha.echo_announce`) are unchanged.
- Verified on real hardware (master bedroom): engine=azure, played.

## Cloned voice in the master bedroom, and replay

<!-- flowgraph:say-room -->
```mermaid
graph TD
    START --> route
    choose -.->|clone| synthesize
    choose -.->|plain| play
    play --> END
    replay --> END
    route -.-> replay
    route -.->|fresh| choose
    synthesize --> play
```

- **Voice**: HA dropdown `input_select.gideon_voice` (elsa / mia / sam / xiaoxiao, display name 「播报声音」 "announcement voice"), read before each play; unreadable or unknown value = elsa.
- **Who may use it** (`sayroom.clone_block`, pure function, allowlist): target speakers all in `[clone].speakers` (master bedroom only; multi-room playback = Xiaoxiao), caller in `[clone.origins]` (cli / ha_user / feishu; public MCP such as in-car Grok stays Xiaoxiao), and not a safety alert (`alert=true` or the text hits alert words).
- **Text it cannot yet pronounce reliably** also goes to Xiaoxiao: decimals / thousands separators, questions, `<>|[]`, words like 「酒吧」 (bar), English words other than family names (remove the matching `_RISKY` / `_LATIN` line once fixed).
- **Synthesis**: `speakflow.speak` (`voice-speak.md`), about 20 s the first time, about 8 s on a recording-library hit; failure → Xiaoxiao, reason in receipt `note`. Why the clone was not used is in `voice_note`.
- **Reachable only at home**: the WAV goes over stdin to `/tmp/gideon_say` in the HA host add-on container (700 / 600); the speaker gets a per-play temporary server `http://10.0.1.252:<random port>/<random name>`: binds the LAN address only, accepts `10.0.1.0/24` only, rejects the router / reverse proxy / requests with `X-Forwarded-For`, exits after duration + 30 s (30–120 s). The router has no forwarding for that port; NPM forwards only 8123. Fetched only counts once the whole file is sent; not fetched = not played. Server cannot start → Xiaoxiao.
- **Replay**: a whole sentence like "didn't catch that / say it again" (`is_replay`) → no sensor read, no synthesis. Each speaker keeps its latest item for 5 minutes (`[local].replay_s`); no room given = the most recently played one; the Xiaoxiao one keeps a private copy and is replayed as is. With no audio kept (the `tts.speak` fallback) or audio gone it says so, ⛔ no re-synthesis or voice change. Only confirmed-audible plays are kept; if timed deletion cannot start, nothing is kept. Replay is for home entry points only (receipts carry the text, which outside entry points must not read).

## Status
- Enabled with the Google speaker scope; real playback to master_bathroom read back played.
- HomePod `kitchen_homepod`: the entity stays `off`, the call returns 200 with no change, **sound not confirmed** → `unverified_speakers`.
- The capability title starts with "播报" (announce; the capability catalog takes the first segment as the short name).
- Cloned voice: muted checks done (temporary server, outside timeout, dropdown switching, server synthesis); real playback and listening in the master bedroom await Alex.

## Off-the-shelf evaluation
- Candidates: HA built-in tts + media_player.play_media (Microsoft TTS already configured), Google Translate TTS, Piper.
- Maintenance: all official / built-in HA integrations, active.
- License: HA is Apache-2.0; Microsoft TTS reuses the existing key (in HA secrets, never leaves HA).
- Security: token and TTS key stay on the HA host; the node script only allows media_player entities + fixed TTS / play_media services; play_media URLs can only be the file it just wrote; voice fields are allowlist-validated.
- express-as styles require calling the Azure Speech REST API directly (the HA integration has no style).
- Conclusion: use as-is — HA's existing TTS and media_player services, no new wheel.
- Delivering cloned audio to the speaker: HA `/local` (readable from outside), signed media links (usable from outside with the signature) and a custom integration view (needs a core restart) don't fit → our own per-play temporary server (stdlib).

## Source of truth and periodic checks
Room / sensor / speaker tables: `config/sayroom.toml`; entity ids follow HA itself — renames in HA must be mirrored in this table.

## Deriving changing facts
Occupancy is read live from sensors every time, never cached; unreadable → fallback, never treated as anything beyond "nobody".

## Agent fallback
Speaker choice, voice choice and replay are all code. Only the clone voice's colloquial rewrite asks the local model (inside the voice-speak graph; output checked by code, original read on failure).

## What may change / failure handling
- To open other rooms after Alex has listened: add Google speakers to `[clone].speakers`. HA host address change: edit `[local].host` and `[voice].url_base`.
- Speaker on another subnet cannot fetch: receipt `fetched=false`, edit `[local].allow`. Dropdown deleted: elsa is used until it is recreated as below.
- How the dropdown was created: HA websocket `input_select/create` (name `Gideon voice` → entity id, then rename the display name to 「播报声音」), a UI helper, no YAML change, no restart.
- Once the HomePod works and is verified played, remove it from `unverified_speakers`; configure the studio if Echo can play Mandarin.
- Unknown call results (timeout) are recorded as unknown and never replayed.
