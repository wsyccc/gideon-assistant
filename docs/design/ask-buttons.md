# Anything Alex has to decide comes as a button card

Rule: deciding "fix / do it" must never require Alex to type; there is a button. Confirm / cancel is the basic form, multiple choice gets one button per option;
only free content (a date, a draft edit, a price) asks for typing. Typing still works for compatibility, but ⛔ is never prompted.

Failure this prevents: typed words like 「加」 / 「修」 / 「可以」 got no reaction or were rejected because the asked word didn't match the check.

## How

- Topic card `services/feishu_bot/askcard.py`: the generic decision node (`decide-graph.md`), thread `topic-ask:<id>`, button key `topicask`, Alex only.
  Four kinds: `plan` (reviewed plan → file a backlog item), `fix` (go fix → repair flow), `coord` (coordinator plan → file and queue), `backlog` (the text promised something with
  no confirmable object → register first, then card). After a click the card shows the result (with the item id); repeated clicks, or typing after clicking, run once; a failed card keeps its buttons.
- Exit gate `askwords.strip_asks` (`bot.say`): 「回「X」我就…」 ("reply X and I'll…") is removed from model text. Undecided card in the thread → resend; reviewed plan without a card → plan card;
  about filing / changing code → register a `backlog` card; none of these → just remove, ⛔ never send a promise without a button. Pending drafts are untouched.
- Typed compatibility `askwords.YES / NO`: 修 / 做 / 加 / 可以 / 好 / 好的 / 行 = confirm, 取消 / 不做 / 撤 = no; accepted the first time, resumes the same interrupt.
  Ambiguous (several cards / newest not seen) → don't run, resend; a short unrecognized line → resend, ⛔ never invent "the system didn't receive it".
- Not attached / not accepted: plan text not read back complete → no buttons; no message id for the card, or a revived old version not yet resent → typing can't confirm
  (a button click still counts); typing resends the card, ⛔ never falls to the old entry. Promised object not in the card / plan (`askwords.object_of`) → just removed.
  A plan longer than the review limit isn't reviewed; "I won't file it" isn't a promise; an "I need you to do something" fix can get a card later.
- Superseding (`askcard.REPLACES`): a new plan / fix card replaces the other; running the plan flow in a thread (reviewed or not) voids old plan and fix cards at once.
  Review failed / errored: the previous approval is void and promise sentences are removed (⛔ not turned into a filing card that bypasses review).
- A fix card states what will change (the same text handed to the repair program); a repair started with no result = judged per thread, ⛔ no rerun whichever card.
- Typing 「好」 while something else is also waiting (pending write, gap plan, plan without a card) → nothing runs, all are laid out to click.
- A typed confirmation records the event id first (redelivery recognized); an error halfway through filing = unknown, ⛔ no second filing; only an explicit rejection by the backlog allows another click.
- User words go through `modelturn.redact`, plan / repair results through `mask_secrets` (including passwords in URLs) before checkpoints and notes.
- The button callback only reads local `asks.json` and replies "received" (Feishu's 3s reply); mismatches / unreadable DB are reported in the thread.
- Code gate `tests/test_ask_by_button.py`: scans copy templates, `config/*.toml`, `docs/usage/`; a new 「回「X」」 turns it red; allowed entries name a follow-up item.
- `asks.json` (shared state dir) only records which thread has which undecided card; progress is in the checkpoints.
- Record in `asks.json` (voiding old cards) before sending. ⛔ A voided card never runs on resume; repair results are recorded and replayed on re-entry. Result card not updated → click again, only the update is redone.
- A typed event recorded but unfinished and redelivered → resend. With two or more waiting, 「取消」 also needs a click. Resent card copies are updated together.
- Item receipts report what was read back (outbox only / read-back failed said as such); a new plan version = new item, full text in notes.
- Only promises to Alex are removed: asking a third party to reply and reported facts stay; "check item status" isn't a filing request.

## Exits

Converted:

| Exit | Before | Now | Test |
| --- | --- | --- | --- |
| System thread plan | reply 「做」 | plan card ✅ / ❌ | `test_askcard` replay |
| System thread "shall I fix it" | reply 「修」 | `fix` card | `test_askcard` retry after failure |
| Coordinator root-cause plan | reply 「就这样派吧」 | `coord` card | `test_askcard` click files via executor |
| Promises in both bots' text | 「回「加」我就…」 | removed, card instead | `test_askcard` replay |
| Elsa files after investigating | say 「写排期」 | `backlog` card | same card mechanism |
| Capability gap card | buttons, text still asked 「可以」 | points to buttons only; unrecognized → resend | `test_gap_yes_words` replay |
| Gap filing failed | reply 「可以」 again | click to retry | `test_gaps` |
| Coordinator retry / pause / list hints | quoted commands | removed | `test_coordbot` |
| Draft hint | reply before it's sent | confirm card before sending | `test_plain_drafts` |
| Write docs and usage cards (mail / Klasso / calendar / home) | runs after 「做」 | confirm card, his click | gate scans `docs/usage`, `config` |
| Echo when the confirm card can't be sent | reply 「做」 | say the button card wasn't sent | `test_bot`, `test_cardconfirm` |

Already buttons: write confirms, mail schedules, `notify.owner_decide`, MCP kill switch, courses, recipients, Muse decisions.
Still typed (free content): closure date range, resale price / draft edits, face naming, mail draft edits.

Not converted yet (each has a backlog item):

| Exit | Asks now | Should be |
| --- | --- | --- |
| Resale preview (`idle/sell.py`, `sellflow.py`) | 「发吧」 / 「不卖了」 / 「加上这几张」 | one button each |
| Dispatch breaker, self-heal gate card, awaiting-live-test card | say 「恢复派活」 「重开这单」 / change a gate / judge | buttons |
| swscan major version | 「升」 (**nothing receives it**) | decision card |
| Coordinator numbered list, resume auto-dispatch | reply a number / say resume | a button per item |
| "Suggest adding to calendar, please confirm" in mail | text only | confirm / cancel |
| Deals write hold, tracking cancel | 「做」 / 「取消」 | buttons |
| Calendar duplicate hint, Klasso / EXS calendar suggestions | 「做」 / text only | confirm card |
| `gideon ask` gateway hint | sent after 「做」 | confirm-card wording |
| Login / authorization phrases | typed phrase | buttons |

## Off-the-shelf evaluation

- Candidates: Feishu approval flow (built in, free; needs an approval definition and a separate event path, doesn't fit threads or typing); the repo's `decidegraph` node
  (already used by gap / decision cards and mail schedules); LangGraph prebuilt human-in-the-loop (MIT, only interrupt; cards, claiming, resending still to write).
- License: LangGraph MIT; Feishu approval is a platform feature; `decidegraph` is in the repo. No new dependency.
- Security: button callbacks use the existing long connection, Alex only, no new port / credential / egress.
- Decision: use `decidegraph`; only the per-kind recheck / execute hooks and exit checks are written here.

## Source of truth and periodic checks

Card state = checkpoints in the NAS PG; backlog truth = backlog DB; `asks.json` is only an index. No timer: cards wait in the thread.

## Deriving facts that change

No snapshots: on click, re-read plan / coordinator state / backlog; mismatch (new version, already filed, cancelled) voids the card and says so on it.

## Agent fallback

No new model calls. Promises written by the model are removed / replaced by code; if the checkpoint DB is unreachable, say the button card wasn't sent and nothing was done.

## Change / failure handling

- New decision exit: add a `KINDS` entry via `askcard.offer` (a separate flow uses `decidegraph` with a button key registered in `WIRED_BUTTONS`).
- The code gate only knows the quoted / 「回 X 我就…」 forms; other phrasings are caught by the `cardconfirm` / `promise` exit gates.
- Click does nothing: check the feishu-bot log for 「拍板卡」 (decision card) and the checkpoints.
