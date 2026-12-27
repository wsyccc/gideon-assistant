# gideon-ha capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## ha.entity_state
- Summary: Current state of one HA entity
- Purpose: Read a live value when the entity_id is known: Tesla battery / range / charging / where parked (sensor.tesla_* / binary_sensor.tesla_located_*), a light / sensor / person. If the id is unknown use ha.find_entities first, ⛔ don't guess.
- Asks: 「车还有多少电」「特斯拉在充电吗」「车停在家吗」「Alex 现在在哪」 (car battery? charging? parked at home? where's Alex?)
- Params: entity_id = entity id (lowercase domain.name, required).
  e.g. {"entity_id":"person.alex"}; {"entity_id":"sensor.tesla_battery_level"} (use the id from find results)
- Returns: entity_id / state / attributes (only friendly_name / unit_of_measurement / device_class / current_temperature / temperature / hvac_action) / last_changed / last_updated. Freshness: last_updated (moves even if the value didn't change); last_changed moves only on a real change.
- Pitfalls: malformed entity_id or missing entity = failed, go back to ha.find_entities; state unknown / unavailable = unreadable, ⛔ not 0 or "away"; Tesla is read from the HA cache only, ⛔ never ask to wake the car.
- Related: gideon-ha/tesla-no-wake, gideon-ha/tesla-state-interval-throttle, gideon-ha/tesla-mqtt-entities

## ha.find_entities
- Summary: Find HA entities by name / domain
- Purpose: Use first when the entity_id is unknown; results include current state. For Tesla questions find with query=tesla then read; same for lights, covers, sensors, climate. For "how warm is it at home" use home.overview's indoor temperature, not temperature sensors here.
- Asks: 「车电量多少」(find tesla first)「客厅有哪些灯」「有没有湿度传感器」「Nest 空调现在设的几度」 (car battery, living-room lights, humidity sensors, Nest setpoint)
- Params: query = keywords, space-split, all must match entity_id or name (case-insensitive); domain = entity type prefix (climate / sensor / light…); device_class = e.g. temperature / humidity; all optional and combinable.
  e.g. {"query":"tesla battery"}; {"domain":"climate"}
- Returns: entities[] with the same fields as ha.entity_state; total = match count; truncated=true = only the first 20, narrow with keywords / domain. Empty entities = no match; rephrase (English id words, Chinese names) and retry.
- Pitfalls: broad queries get truncated; device_class=temperature sensors are mostly device / machine / car / outdoor temps, ⛔ not room temperature; if nothing is found say so, ⛔ never invent an entity_id.
- Related: gideon-ha/tesla-mqtt-entities, gideon-ha/tesla-no-wake

## ha.presence
- Summary: Who is home
- Purpose: Who is home / who went out. Gives only person entities' home / away / zone name; per-room occupancy (to pick a speaker) is done inside ha.say_room.
- Asks: 「谁在家」「Sam 回来了吗」「家里有人吗」 (who's home? is Sam back? anyone home?)
- Params: No params.
  e.g. {}
- Returns: people[] each with who (family name) / entity_id / state (home / not_home / zone name) / home (true home, false away, null unknown) / since (time of the state change).
- Pitfalls: home=null (unknown / unavailable) = no reliable location, ⛔ don't call it away; this is a snapshot and phone location may lag, include since in the answer.
- Related: None

## notify.owner_push
- Summary: Push a notification to Alex
- Purpose: Proactively alert Alex (or Sam); tier, Bark level and Feishu destination come from category in config/notify.toml. ⛔ Don't push something you can simply reply with in the chat.
- Asks: 「提醒我一下…」「推个通知给我」「把这个发到我手机上」
- Params: title (required) / body; category = notification class id (e.g. calendar.issue, school, tesla.charge), callers should always pass it, then the table sets level; level = passive (default, silent) / active / timeSensitive; force = resend even if same title+body was pushed within 24h (logged); service / evidence / images (JSON [[path, caption]]) / evidence_files (JSON [path…], this run's evidence screenshots, snapshotted + hashed for the system bot) / mail / klasso (Klasso conversation pin) are Feishu context; reply_to = go back to the thread Alex asked in (JSON {bot,message_id,thread_id,chat_id}; refused -> private message); to = alex / sam / alex,sam; real: dev only.
  e.g. {"title":"明早 8 点牙医","body":"记得带保险卡","category":"calendar.issue"}
- Returns: ok; deduped=true = same content pushed within 24h, not resent; channel = feishu / bark-fallback (Feishu failed, fell back to Bark), absent = Bark; message_ids / readback = Feishu read-back.
- Pitfalls: write op, held in the Feishu thread until Alex taps the confirmation card; unknown (no response from Bark / Feishu) = may have been delivered, ⛔ don't retry; the body is rewritten by the plain-language output gate (except shared.* send-on-behalf classes, sent as-is); wrong category = failed.
- Related: None

## ha.say_room
- Summary: Speak Chinese on the occupied room speaker
- Purpose: When the family should *hear* something (dinner call, reminder). Speaker by occupancy sensors; nobody / no usable speaker / unreadable -> all Google speakers. ⛔ Wording must be sweet and gentle (甜美温柔): 「记得…哦」「辛苦啦」「该睡觉啦」, ⛔ never commanding / warning; code re-softens it.
- Asks: 「跟家里说一声吃饭了」「喊 Mia 下楼」
- Params: text = what to say (required, <=200 chars, tone as above); if someone says 「没听清 / 再说一遍」 -> pass that phrase unchanged as text = replays the last message (5 minutes), ⛔ don't rewrite it; room = specific room (bedroom / mia / kitchen / living_room / working_room / laundry …), omitted = auto by occupancy; alert = pass true for safety alerts (always Xiaoxiao); service / evidence / images / evidence_files / to: unused for speech; real: dev only.
  e.g. {"text":"吃饭啦,快下来哦"}; {"text":"没听清"}
- Returns: played[] = speakers read back as playing; spoken = text actually spoken; engine = clone (master bedroom only) / azure / tts_speak (fallback, no tone); voice_note = why no clone; note = what went wrong; replayed = a replay; speakers / occupied / reason; results[] per speaker.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; unknown = may have played, ⛔ don't replay; HA rejects all = failed; first clone synthesis takes ~20 s; at night it wakes people; voice is chosen in HA 「播报声音」; English: ha.echo_announce.
- Related: gideon-ha/homepod-apple-tv-entity-off-ignores-play-media, gideon-ha/azure-tts-sweet-voice-on-ha, gideon-ha/say-room-clone-voice-private-audio

## ha.echo_announce
- Summary: Speak English on the office Echo
- Purpose: Used automatically for charger unplug reminders (free time ending / over); also when the office Echo should call out in English. This one Echo only, ⛔ no other speakers; Chinese is silent on Alexa, use ha.say_room (Google speakers) for Chinese.
- Asks: 「让 Echo 说一句 dinner is ready」「用 Alexa 播报一下 please unplug」 (have Echo / Alexa say ...)
- Params: text = the English line (required, printable ASCII, <=200 chars); real is for dev sessions only (default dry-run, silent).
  e.g. {"text":"Free parking time at the charger is over. Please unplug."}
- Returns: ok = service call 2xx and no new alexa_media errors in the HA log; log = clean / unknown (log unreadable) / alexa_error; state = Echo state before the call. ⛔ There is no played: the Echo can't report whether it is playing.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; failed with echo-offline = Echo offline, nothing played (common when the alexa_media login expired; Alex must re-login to Amazon in HA); Chinese / too long = failed, not called; unknown = may have played, ⛔ don't replay.
- Related: None

## ha.climate_set
- Summary: Set Nest thermostat (18-26°C)
- Purpose: Change climate.nest's setpoint; mainly used by Grok in the car via the public MCP endpoint. Temperature only, ⛔ never turns it on or changes mode. Current temperature / setpoint: home.overview or ha.find_entities domain=climate.
- Asks: 「空调调到 22 度」「家里暖气设 24」「回家前把温度调高点」 (set to 22 / heat to 24 / warm up before we're home)
- Params: temp_c = target, integer 18-26 (required); real is for dev sessions only (default dry-run), not accepted via public MCP.
  e.g. {"temp_c":22}
- Returns: ok = setpoint read back matches; mode = HVAC mode (heat_cool sets range temp_c±1.5, heat / cool set directly); readback = setpoint read back.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; thermostat off = failed (won't turn it on for you), say so; outside 18-26 or non-integer = failed; unknown (timeout / no matching read-back in 20 s) = may have applied, ⛔ don't retry, read climate.nest first.
- Related: None

## ha.cover_set
- Summary: Open / close the living-room curtain
- Purpose: Open or close cover.living_room_curtain; mainly used by Grok in the car via the public MCP endpoint. Other curtains are out of scope; say it can't be done.
- Asks: 「把客厅窗帘拉上」「打开窗帘」「窗帘关了吗」 (close / open the curtains; "are they closed" is state only: ha.entity_state)
- Params: action = open / close (required); real is for dev sessions only (default dry-run), not accepted via public MCP.
  e.g. {"action":"close"}; {"action":"open"}
- Returns: ok = within 20 s the read-back reaches the target motion or end state (open: opening / open; close: closing / closed); state = curtain state read back.
- Pitfalls: write op, held in Feishu until Alex taps the confirmation card; HA explicitly refuses = failed; unknown (timeout / not confirmed) = may be moving, ⛔ don't retry, read cover.living_room_curtain with ha.entity_state first.
- Related: None
