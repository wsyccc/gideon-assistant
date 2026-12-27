# Plugin lark_chat (sources elsa-chat / system-chat)

- Code `src/gideon/inbox/sources/lark_chat.py`; reads NAS `convo_turn` only (conversation memory, written by `services/feishu_bot/bot.py::remember`).
  One plugin, two sources by `opts.bot`: `elsa` (Elsa DM / group threads), `system` (system bot); replays such as `elsa-replay` are excluded.
- Watermark `{last_id}` = convo_turn.id; at most `opts.batch` (500) rows per round. `bot.remember` writes the user message first and `<mid>:reply` only after the bot answers:
  unpaired user rows younger than `HOLD` (10 minutes) are held, the watermark stops before them and they are re-read next round (⛔ never judged "unverified" for good on first sight).
- One message: ext_id = `<thread_key>:<message_id>:<role>` (= convo_turn's unique key); thread = thread_key (topic root / message id);
  sent_at = convo_turn.created (archive time, seconds after sending); ref = `{table: convo_turn, id, bot}`.
- Identity: the speaker of a user row is the actor name the bot wrote after matching the Feishu principal (`actors.toml [[principal]]`) → actor id
  (Alex → alex, Sam → sam); **only rows the bot answered in that turn count** (a `<mid>:reply` row in the thread). History backfilled by `bot.remember` on a thread's first write
  has the later asker as speaker, ⛔ not an identity: sender = 「(补录,发言人未核)」 (backfilled, speaker unverified), sender_actor empty, in. Bot rows: sender = Gideon, sender_actor empty.
- U+2028 / U+2029 / U+0085 in text are replaced by spaces in the query (splitting psql output by line would break the JSON). Account `lark_bot:elsa|system` is owned by alex, so Sam's messages are "in".
- Read only: the bot itself replies in the thread, `CAN_REPLY = False`.
