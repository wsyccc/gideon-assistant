# -*- coding: utf-8 -*-
"""Source plugin for Elsa / system bot conversations (docs/design/inbox-sources/lark_chat.md): read-only on the NAS `convo_turn` (written by
feishu_bot's `remember()`, conversation memory), one source per opts.bot (elsa / system). Watermark = convo_turn.id.
People: a user row's speaker is the actor name (Alex / Sam) the bot wrote after recognising the Feishu principal -> actor id; bot row = Gideon (sender_actor empty).
The bot replies in the original thread itself; the unified table only reads."""
from __future__ import annotations

import json
from datetime import timedelta

from .. import core as C
from ...dev.backlogdb import lit

#: U+2028 / U+2029 / U+0085 in psql output break JSON when split by splitlines and rejoined (backlogdb.Pg.run): replaced by spaces in the database first
SEPS = "chr(8232) || chr(8233) || chr(133)"

#: The paired <mid>:reply row is written only after the bot finishes replying (bot.remember archives twice); an unpaired user row this new is not taken yet,
#: the watermark stops before it until the next round (⛔ else it is marked "unverified" for good once read). Only older unpaired rows count as backfill.
HOLD = timedelta(minutes=10)
MODES = ("poll",)
CAN_REPLY = False
REPLY_VIA: tuple[str, ...] = ()


def poll(src: C.Source, state: dict, ctx: C.Ctx) -> C.Batch:
    pg = ctx.deps.get("pg")
    if pg is None:
        raise C.SourceError("no NAS database connection")
    schema = ctx.deps.get("schema", "gideon")
    bot = str(src.opts.get("bot") or "").strip()
    if not bot:
        raise C.SourceError("opts.bot is not set")
    last = int(state.get("last_id") or 0)
    lim = int(src.opts.get("batch", 500))
    rows = json.loads(pg.run(
        f"SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.id), '[]'::jsonb) FROM "
        f"(SELECT t.id, t.thread_key, t.message_id, t.role, t.speaker, "
        f"translate(t.body, {SEPS}, '   ') AS body, t.created, "
        f"EXISTS (SELECT 1 FROM {schema}.convo_turn p WHERE p.bot = t.bot AND p.thread_key = t.thread_key "
        f"AND p.message_id = t.message_id || ':reply' AND p.role = 'bot') AS answered "
        f"FROM {schema}.convo_turn t WHERE t.bot = {lit(bot)} AND t.id > {last} ORDER BY t.id LIMIT {lim}) r;") or "[]")
    keep, held = [], False
    for r in rows:
        if r.get("role") == "user" and not r.get("answered") and ctx.now - C.parse_time(r.get("created"), ctx.now) < HOLD:
            held = True                          # the bot may still be replying: this row and later ones wait for next round
            break
        keep.append(r)
    msgs = [_msg(ctx, bot, r) for r in keep]
    new_last = max([last, *[int(r["id"]) for r in keep]])
    note = "new messages the bot has not finished replying to, read next round" if held else ("more to read next round" if len(rows) >= lim else "")
    return C.Batch(msgs, {"last_id": new_last}, note)


def _msg(ctx: C.Ctx, bot: str, r: dict) -> C.Msg:
    user = r.get("role") == "user"
    speaker = str(r.get("speaker") or "")
    # Only speakers the bot answered at the time (paired <mid>:reply row exists) were identified by principal; history backfilled when a thread
    # first enters the DB has the then asker as speaker (bot.remember), ⛔ not an identity: others' words in a group would be credited to Alex
    verified = user and bool(r.get("answered"))
    who = ctx.actor_named(speaker) if verified else None
    if user and not verified:
        speaker = "(补录,发言人未核)"                # Chinese by design: stored label shown with the family's messages (backfill, speaker unverified)
    return C.Msg(ext_id=f"{r['thread_key']}:{r['message_id']}:{r['role']}", sent_at=C.parse_time(r.get("created"), ctx.now),
                 thread=str(r.get("thread_key") or ""), sender=speaker or ("Gideon" if not user else ""),
                 sender_actor=who, participants=(speaker,) if speaker else (), body=str(r.get("body") or ""),
                 ref={"table": "convo_turn", "id": int(r["id"]), "bot": bot})
