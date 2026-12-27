# Relay entry for shared components: DMing the owner for dev-harness / account pool / local_llm

The old company Lark (dev-harness's larkx) stops on 2026-12-31. Components shared by dev-harness and Gideon (account pool
model_accounts, local_llm on friday, software upgrade patrol) used to send some alerts / decisions there. They get one Gideon
exit: **the Gideon system bot DMs the owner** (Lark tenant Gideon). dev-harness's own business (pods, PRs, tickets, vendor
groups) is out of scope.

## Entry (command, paths on four machines, return value)

```
# server / mac / rusty: call locally (Gideon clone in ~/Personal/Gideon)
~/Personal/Gideon/bin/gideon-owner-dm send --category <class> --source <caller> [--title T] [--request-id KEY] [--evidence E] < body.md
# friday (runs local models only, ⛔ no Gideon clone): call server's copy over ssh, body on stdin
ssh server-remote '~/Personal/Gideon/bin/gideon-owner-dm send --category shared.local-llm --source local_llm' < body.md
```

- Classes are the verbatim `shared.*` ones in `config/notify.toml` (`bin/gideon-owner-dm categories`; the other verbatim class
  `doctor.family` is a doctor detail card, ⛔ not relayable, see `doctor-family.md`): `shared.accounts.alert` (auth alerts /
  how-to / re-auth receipts, urgent), `shared.accounts.notice` (credit / API key switch / back to subscription / reset coupons /
  codex settings overwritten / daily summary), `shared.local-llm` (Strata upgrade), `shared.upgrade` (patrol report /
  upgrade-handoff), `shared.ops` (shared component failures, urgent). Any other class → exit 2, ⛔ no borrowing normal classes.
- Body via stdin or `--body-file`; Markdown and ``` command blocks are sent **verbatim** (⛔ no plain-language rewrite: an
  alert's machine + pasteable command + where to run it is useless if one character changes). Without `--title`, the first line.
- stdout is one JSON line: `{"ok", "status", "request_id", "message_id", "message_ids", "deduped", "replayed", "readback", "error"}`.
  Exit codes: **0** delivered and read back; **1** certainly not sent (retry with a new `--request-id`); **3** unknown (may be
  delivered, ⛔ no retry, record a fault); **2** bad usage / class.
- `--request-id`: reuse it to retry the same message → the executor is idempotent (success replays, unknown is not rerun;
  ⛔ a failed id is not resent). Omitted: source + body hash + random tail. There is also a 24h dedup on same title + body,
  for relay classes only against receipts of **the same class** (`deduped=true` → `message_id` is the original's; if the
  original was not confirmed, this is unknown / exit 3 too).
- Each call logs one line to `<state dir>/owner-dm/sent.jsonl` (source, class, title, request_id, result; no body).

## Implementation (⛔ no separate sending channel)

`ownerdm.py` is a thin shell over the executor's `notify.owner_push`. Verbatim classes differ in three places:
`connectors/notify.py::owner_push` skips `plainout.gate`; `notifyfeishu.deliver` uses `lark_cards.verbatim_card` (body as one
markdown block, ⛔ no "label: content" layout / bullets / folding); after the DM, `read_back_verbatim` reads the **raw cards**
of the first and continuation messages by id (`raw_card=True`; a plain read gives only a preview): Lark renders fences as
`code_block`, one line = a list of tokens (spaces are tokens too), which are joined and compared character by character with
every command line inside the body's fences (only trailing whitespace stripped; ⛔ no substituting titles / paragraphs, ⛔ no
removing all whitespace). `readback=ok` only if all appear in order and count; `verify_push` accepts only ok (else unknown).
Only the two known JSON layers body.content / json_card are unpacked; a token that looks like JSON (`[]`) stays text.
A verbatim card explicitly rejected by Lark = not sent (failed), ⛔ no text fallback (it would reflow Markdown); a command
line over `VERBATIM_LINE_MAX` is refused (the splitter would cut it across two messages). Dedup ignores running receipts
(if a queued identical request fails, both would be lost; better duplicate than lose). `notifycat.load` enforces that verbatim
classes go only from the system bot as a DM to the owner, fixed on Lark, ⛔ no Bark, no partner, no groups. Long bodies are
split by `lark_long` (fences closed automatically). Server Bark fallback only when Lark cannot send: `owner-dm-bark.md`.

## Decision cards (notify.owner_decide)

`bin/gideon-owner-dm decide|status` (server only): the subject must be a Gideon backlog item, yes = `queue.add`, no =
`backlog.note`; see `owner-decide.md`.

## Account pool gideon channel (HTTP receiver)

`bin/gideon-owner-dm serve` (pm2 service `pool-notify`): level mapping, response codes, token and logging rules in the
"gideon channel" section of `model-accounts-handover.md`.

## Who sends what, dedup keys (agreement with dev-harness)

- Account pool alerts / reminders (dev-harness's notifier, daily digest, credit reminders, reset coupons): **sent by the
  dev-harness host** through this entry; dedup by its own cadence plus the 24h same-text dedup; suggested `--request-id`
  `<kind>:<account>:<date>`. Gideon's own pool view sends none of these, so no duplicates.
- local_llm Strata upgrade: `notify_cmd` in `deploy/friday/serve.json` becomes (argv, `{file}` is a temp file on friday):
  `["/bin/sh", "-c", "ssh server-remote '~/Personal/Gideon/bin/gideon-owner-dm send --category shared.local-llm --source local_llm' < \"$1\"", "sh", "{file}"]`
  — only exit 0 counts as notified.
- Upgrade patrol: Gideon sends the whole owner report itself; a cross-major dev-harness upgrade needing a decision → Gideon
  backlog item + `decide`; upgrade-handoff "dispatch a follow-up?" → `send --category shared.upgrade`.

## Existing options evaluated

(1) keep the company larkx (stops 12-31, not possible); (2) each caller uses the Lark open platform itself (every caller
needs the bot secret, against "secrets stay on their host"; no dedup / receipts); (3) Bark only (no message_id, long text +
commands get cut); (4) reuse `notify.owner_push` + system bot (maintained here, already in production; official Lark API;
secrets stay in the local secrets table, callers get only a command, friday holds no key / clone, decision buttons can only
queue Gideon items). Conclusion: a verbatim class and a thin CLI on the existing exit.

## Sources of truth, derivation, fallback

- Classes and destinations: `config/notify.toml`; delivery: executor receipts (`bin/gideon receipts`) + raw card readback;
  decisions: server `<state dir>/feishu/owner_decide.json`. `sent.jsonl` is only a log to find the request_id.
- Changing callers / classes: edit `notify.toml` only. Machine paths derive from `dev_clone` in `config/machines.toml` and
  ssh aliases; friday always goes via `server-remote`.
- No model: relaying is verbatim forwarding, ⛔ no rewriting / judging; callers use the exit code to retry or record a fault.

## What may change / what to do on errors

- After dev-harness goes dormant, the pool's scheduled jobs return to the pool repo (accounts-dev); only its notifier changes.
- `lines-missing` in readback: probably Lark changed the raw card format → check verify in `bin/gideon receipts`, adjust the line
  extraction in `notifyfeishu._rendered_lines`; meanwhile receipts are unknown (callers do not retry), usually delivered.
- A decision button does nothing: check the feishu-bot system bot log on server and the state in `owner_decide.json`; before
  rerunning queue.add for an unknown one, check `bin/gideon-dev dispatch status`.
