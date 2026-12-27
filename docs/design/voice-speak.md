# Cloned voice for announcements: voice-speak graph + recording library on the Synology

A sentence comes in → colloquial rewrite → director sheet → look for an existing recording → synthesise only if none → verify the words and store; if it can't produce sound, hand back to the caller to use Xiaoxiao.
Engine: `voice-engine.md`; HA wiring (voice dropdown, replay, master bedroom only) is a separate item. This page **only decides which audio to use; it never touches speakers**.

<!-- flowgraph:voice-speak -->
```mermaid
graph TD
    START --> rewrite
    direct -.->|fail| give_up
    direct -.->|ok| exact
    exact -.-> similar
    exact -.->|fail| give_up
    exact -.->|hit| END
    exact -.->|synth| synthesize
    give_up --> END
    rewrite --> direct
    similar -.->|hit| END
    similar -.->|synth| synthesize
    store --> END
    synthesize -.->|fail| give_up
    synthesize -.->|ok| store
```

## How to call

```python
from gideon.voice.speakflow import speak
r = speak("下午三点有芭蕾课", origin="broadcast", voice_id="elsa")   # voice_id / mood / alert optional
# sound: {"ok": True, "use": "clone", "wav": bytes, "source": "exact"|"similar"|"synth", "spoken", "stored", "notes"}
# fallback: {"ok": False, "use": "xiaoxiao", "text": original, "code", "reason"}
```

Command line (any machine): `bin/gideon-voice speak --text "…" --origin broadcast [--voice sam] [--out /path/a.wav]`.

**Who may enter the graph**: `origin` is only `broadcast` / `departure` / `chat`. Safety alerts (`alert=True`), other origins (including in-car Grok, public MCP,
unspecified) and voice xiaoxiao → back to Xiaoxiao before the graph, touching no model, library or engine.

## Rewrite and director sheet

The local model returns a sentence-by-sentence rewrite and mood in one go (local tier only, no consulting: someone is waiting; on failure read the original). Code checks the rewrite with `samecontent`: if the content changed, ask once more with the reason,
still changed → read the original. Director sheet: moods are whitelisted, the caller's choice wins, the model can't pick the good-night whisper itself; square-bracket markers are removed; adjacent same-mood parts are merged,
different moods are synthesised in segments (the engine joins the pauses); two sentences split by a newline get a comma when merged. Speed, EQ etc. always use the tuned values in the voice profile; the model doesn't touch them.

## Content equality (one criterion for rewrite checks and recording reuse)

Both sides are normalised alike: digital clock times read one way, written words to spoken ones (携带→带, 请勿→别…; bring, don't), filler removed (clause-initial 提醒一下 / 请 / 记得; 「一下」) and final particles; symbols such as ≥ % + - count as content;
the remaining clauses must match **one by one, characters in the same order** to be the same thing (clause breaks count too). Questions and statements are distinct.

No name / place / activity word lists: one missing name would slip through. The cost is that rephrasings (「带伞」 vs 「记得拿伞」, take an umbrella) aren't reused and are synthesised again.
Local embeddings rate "3 o'clock / 4 o'clock" at 0.91 similarity and "bring / don't bring" at 0.87, so vectors only pick candidates; usability is decided by this criterion.

## Recording library

- Audio: Synology `[clips].dir/<voice_id>/<checksum>.wav`, dirs 700, files 600; written to a temp name, renamed only after the checksum matches, read back.
- Records: Synology PG `gideon.voice_clip` (migration 0036): spoken text, vector (`real[]` + friday embedding), path, voice version,
  profile fingerprint, engine tag, per-segment moods and clause count. If any key item changes, old recordings aren't found.
- Lookup: exact match on the text actually to be read first; else vector candidates through the criterion. Checksum verified on fetch; broken = absent.
- Store: under the voice version the engine **actually used** (no misattribution when the NAS just changed voice and the engine still uses its cache). Audio exists to store only after the engine verified the words.
- Disable or purge during storing: checked before writing the file and after inserting the row; what was just written is withdrawn. Replaced or unrecorded old files are deleted (every write uses a new file name).
- Degradation: NAS / DB unavailable → no lookup / store, synthesise anyway; vectors unavailable → exact match only; any synthesis failure → Xiaoxiao.
- Disable: `bin/gideon-voice disable` puts a flag on the engine host and on the NAS, and old recordings in the library stop playing too (the fetch command checks the flag once more). `purge --yes --nas` deletes records,
  vectors, recordings and voice profiles. `purge` (without --nas) also sets the NAS flag; `enable` after reinstalling.

## Where it runs

The graph runs on the caller's machine (production = server: local model gateway, vector service, direct NAS DB); synthesis via ssh to friday; recordings via ssh to the NAS.
friday has no model gateway configured, so running there = no rewrite, exact match only. After migration, `bin/gideon-dev backlog db migrate` applies 0036 before anything can be stored.

## Existing-solution review

- Candidates: (1) cache by text hash only; (2) vector DB / semantic cache (GPTCache, pgvector threshold hit); (3) LangGraph graph + NAS PG + code criterion.
- Maintenance: (1)(3) use only parts already in the repo; (2) adds a service or extension.
- License: LangGraph MIT; GPTCache in (2) MIT; no extension on NAS PG.
- Security: audio, text and vectors stay on home machines; rewriting uses only the local model.
- Conclusion: build it — (2) hits by similarity threshold and can't tell "3 o'clock / 4 o'clock" apart; vectors reuse the school cache's `real[]`, no new service.

## Source of truth and periodic review

Voice version follows the NAS profile (fingerprint computed on each lookup); engine version follows NAS `voice/engine.tag` (written when the engine host changes version; `[engine].tag` in
`config/voice.toml` only if never recorded); timeouts and thresholds are in `[speak]`.
Recordings are only added, never removed; set a retention policy when the directory grows.

## How changing facts are derived

Profile fingerprint and disable flag are read from the NAS every time, not cached.

## Agent fallback

Only the rewrite asks a model and code checks its output; model unavailable / timeout / content changed → read the original. Everything else is code.

## Future changes / failure handling

- Engine upgrade changes the tag (`voice-upgrade.md`): old recordings naturally stop matching. If `director.py` defaults change without tag or profile changing, old recordings still play; clear the records to re-record.
- Word verification still misses some: a misread clip would be stored and replayed; fix that before wiring announcements; delete the record of anything already stored wrongly.
- A rephrasing never matches: add to the substitution table in `samecontent` (tests lock: negation and numbers may not change).
