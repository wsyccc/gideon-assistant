# System-bot thread investigation chain: Qwen → Codex → Claude escalation

> Parent: `feishu-bot.md` (replies to the "Gideon System" bot). Code: `services/feishu_bot/sysagent.py` (investigation chain), `lanhint.py` (device hints). Tests: `test_sysagent.py` / `test_lanhint.py`.

## Why

- Asked "why" about a failed check-in, the bot only restated the card; asked about LAN device .248, it answered "send me the original alert" although the router table and scan reports already showed what it was doing.
- Design decision: Qwen, then Codex, then Claude; each tier uses every tool (including web search) and may not answer "I don't know". A tier fails when it finds no answer or cannot pin the root cause.

## Flow (system branch in `bot.py`)

1. The coordinator only takes messages that explicitly name backlog / dispatch / queue / ticket ids (`coordbot.COORD_TOPIC_RE`, see `coordinator.md`); "fix / dispatch" and "do it" are still recognized by code, never by a model.
2. Questions about a home device / LAN IP (full `10.0.1.N`, or a bare number next to a device word such as "that 248"; numbers in ports / dates / times / quantities do not count, see `lanhint.ips_in`) → `lanhint.block` looks it up in code first: router device table `state/devices.json` (given name + lease + ARP) → name + MAC; from the last 2 days of scan reports: per-port connection counts, the peak round, number of distinct targets on the bad-IP list; forensic batches (newest first, exact IP match) and an alert summary of the last 24 rounds. All three tiers get this block.
3. **Tier 1 Qwen** = the existing Qwen tool loop (Gideon capabilities + read-only evidence tools; the evidence allowlist includes network-scan data `readtools.NETSEC_READ`; `web.search` always on). Exit gate `qwen_escalates`: escalate on an empty reply, `sys_unsure` (`exhaust.is_unsure` uncertain / asks for material, or `ROOT_UNSURE_RE`: root cause not pinned and pushed back to the owner, e.g. "you need to confirm which program"), or a question answered (`ASKING_RE`) without reading any non-empty evidence (`has_evidence`). The check runs **again** after the plain-language rewrite (which can turn an answer into "not figured out yet"). Requests for the system to act (`wants_action`) do not escalate. Qwen unavailable / busy, or it concludes a fix is needed (`qwen_needs_fix`, judged in the cloud) → escalate. Prompts (`sysbot.PLAIN_RULE`, `plainout.REWRITE_PROMPT`) no longer ask "what should he provide".
4. **Tiers 2 and 3** `sysagent.investigate`: `CLOUD = codex, claude`, run through the runner with the read-only tool tier `tools="inspect"`; the prompt includes what the previous tier checked and answered (`tried_text`):
   - Readable (`roots`): the repo, each subdirectory of the Gideon state dir (⛔ not `agents` credential copies / throwaway CODEX_HOME, `worktrees`, `tmp`), `~/.pm2/logs`, network-scan data `~/services/home-network-monitor/{state,reports,cache}` (⛔ not the monitor dir itself: it holds the router private key), and notification evidence dirs = those recorded on the notification ∪ those **currently** registered for that category in `config/notify.toml`. Evidence counts only as directories: a registered file (e.g. `gideon.db`) ⛔ does not open its parent; home / root / the state dir itself or its ancestors are too broad and are refused.
   - Secrets (`secret_files`): every readable dir is scanned recursively; files whose names / contents look secret, symlinks, and dependency dirs go to `deny_paths` one by one; if a scan cannot finish, the whole root is refused (fail closed). Details: `sysbot-agent-secrets.md`.
   - Prompts and proxied results pass `scrub_for_cloud` before reaching the cloud.
   - For live data from Gideon read capabilities or **web search** (`web.search`: port usage, IP / range / hosting provider, software fingerprints) the model writes `reads` in its JSON; **code** admits only enabled kind=read capabilities, at most 4, runs them through the executor as the system bot, and appends results to the prompt for another round.
5. **Exit gate** `problems` (code): non-empty conclusion; at least one `evidence` item that **code can verify** (file + verbatim quote / screenshot path / quote from a proxied result; unverifiable items are dropped; a fix additionally needs file / screenshot evidence, `evcheck.py`, see `sysbot-agent-evidence.md`); asking the owner for material = fail; if unsure it must give `checked` + `best_guess` (not itself "don't know") + `verify` (a one-step check), and this tier must have actually got `web.search` results. Models say "needs online verification" without writing reads (observed in both tiers), so code searches on their behalf using the port + allowlisted proper nouns (`seed_searches` / `seed_vocab`: software / hosting-provider table + ASN cache, stripping device names, person names and token-like strings; falls back to the port only) and feeds the results back to the same tier. Fail → rejected with the reason and escalated; the last tier gets one retry, then None.
6. If the question was about a device and the reply does not name it as the router does, code adds "248 is the one the router calls 'My PC'" (`lanhint.name_line`, both cloud and Qwen paths). Reply (`render`, still passes the plainout gate): conclusion → what happened (real evidence) + most likely cause + what I already did → what you need to do (+ how to confirm in one step). If no tier produced a passing result: a confident Qwen answer is sent as is (marked "inferred from the thread" if no evidence was read), otherwise `honest` (states that the root cause is not pinned and how many files were read, ⛔ never "send me the alert"); Qwen unavailable and no cloud result → a plain "could not answer".
7. Don't push work onto the owner (design decision: if it can fix it or schedule it, do it). When the owner asks for a cause / a fix (`WANTS_FIX_RE`) and a fix is judged needed, fix directly; an ordinary query judged to need a fix, or a non-owner sender, gets one line "reply 'fix' if you want me to fix it"; a new message in the same thread after that does not start a fix. `todo_for_alex` matching `MANUAL_RE` → code rewrites to `action=fix`; `action=fix` (owner only) → `sysbot.run_fix(diag=)`, one reply only (`sysbot-one-reply.md`).

## "Fix / dispatch"

- **"Fix / dispatch"** (`sysbot.is_fix`: an explicit allowlist of confirmation words; questions like "is it fixed yet" do not count and go to the model) → code runs `backlog add` (bug / P1 / auto, note includes evidence and "notification thread <root>", deduplicated) → dispatch auto-assigns gideon-dev; no model involved. `fixes.json` maps root → backlog item, so a repeated "fix" does not create another.
- The fix flow itself is `sysbot.run_fix` (`handle_fix` only checks the confirmation word and identity); the investigation agent calls it directly when a fix is needed.

## Order

The chain is the standard Qwen → Codex → Claude (tier 1 in bot.py, tiers 2–3 in the runner); no order exception is registered. `tests/test_chainuse.py::test_system_bot_order_is_qwen_first_again` asserts sysagent has no order tuple demoting qwen and no cloud_first registration. The agent call site is registered as `sysbot-agent` in `config/agent_uses.toml`.

## Tool tier `inspect` (verified on the server)

- Codex `-P gideon_read`: add_dir files readable, deny entries → `Permission denied`, writes → `Read-only file system`. Verify by running `codex sandbox` directly, not by trusting the model.
- Claude ⛔ gets no Bash (`tail` / `grep` / `git diff --no-index` bypass Read denies; `git show` / `git log --output` write files): only Read / Grep / Glob; git history comes from the Codex tier.

## Why not an MCP server

Model choice and quota handling are deterministic caller logic; a one-shot proxy (model writes `reads`, code runs them) needs no new service. Build `gideon-mcp` only if multi-round interaction is needed.

Elsa reuse: `elsa-investigate.md`.
