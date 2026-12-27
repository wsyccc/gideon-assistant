# Storing site login credentials automatically

> Alex only has to tell Elsa or the Gideon system that they logged in; it picks the credential up from ego and adds it, using the Qwen model, with nothing else to do by hand.
> Code `src/gideon/sitelogin/` (`sources` registry / `ego` cookie fetch / `capture` store + readback + test read / `intent` local Qwen picks the source / `probes` test read),
> `src/gideon/connectors/sitelogin.py` (capability `login.capture`), `src/gideon/sitelogin/bot.py` (called by the Feishu entry; `services/feishu_bot/bot.py` only has the route `site_login`). Tests `tests/test_sitelogin.py`, `services/feishu_bot/test_loginbot.py`.

## Flow

1. Alex (only account alex, DM / thread reply, not groups) says 「知识星球登好了」 (logged in to Knowledge Planet) 「美卡101 我重新登了」 (logged in to 美卡101 again). `modelturn`'s router (local Qwen, medium thinking) picks `site_login`; same for Elsa and the system bot.
2. `sitelogin.bot.handle`: `sitelogin.intent.which_source` (local Qwen via runner, `think=medium`, pydantic check allowing only registry source ids or none) identifies the source; unrecognized / none → say honestly it didn't catch which site and list the supported ones, ⛔ fetch nothing.
3. Executor `login.capture` (write capability with request_id = message id + source, redelivery doesn't refetch; runs on server, `ssh friday` for the next step).
4. On friday `python -m gideon.sitelogin capture <source>` (**all deterministic code, ⛔ no model touches the credential value**):
   - ego: `ego-browser nodejs` (stdin script) opens its own TaskSpace → opens the source page → `Network.getCookies` → **the script keeps only the one registered cookie** (name + domain) → prints one marked JSON line → `task.finish` closes the space.
     Python reads the value through a pipe into **memory**, ⛔ never persisted, ⛔ ego script never writes the external disk (knowledge card `site-login-ego-capture`); Python re-checks domain and value shape, mismatch is not stored.
   - Before storing, one test read with the value: the site explicitly rejecting it (auth) = not logged in / an expired old login → "rejected by the site, existing one not overwritten", ⛔ never overwrite the live one with a bad one.
   - Store: `secretstore.put` (sha256 computed in the DB read back) → read the digest once more.
   - Test read again after storing (with the one in the secret table; if the site returns a new credential write it back, like the watcher): Knowledge Planet = `zsxq.Client` reads one page of topics (`probes.zsxq`), expiry computed from the site's own "seconds left" (X-Expire-In), else the cookie's own expiry.
   - Logs (`<state dir>/sitelogin/events.jsonl`) keep only the first 16 chars of sha256, expiry and stage; ⛔ no value in logs / messages / models.
   - The pre-store test read refuses only when the site explicitly says the login is invalid (auth); 200-style failure codes such as expired membership / signature / redesign don't block. A new credential returned (rolling renewal) → store the new one first, write back after storing and report the sha16 now in the DB to the executor (so readback matches).
   - Same-named cookies with different values on parent / sub domain → ambiguous, not fetched; an error while storing / the fetcher crashing = unknown result (⛔ no rerun).
   - Long credential-shaped strings in text sent to the model are masked first (router `modelturn.redact` and source identification `intent.redact`; if Qwen is unavailable the cloud is used). request_id uses the id of the earliest message in the batch: a new message in the thread that merges the old batch keeps the same id → the executor replays, no refetch.
   - Known and not handled: the watcher's auto renewal (Set-Cookie write-back) is on server, this is on friday, with no shared conditional write; Alex's fresh login is newer than a renewal and the window is tiny.
5. The reply is composed by code: 「接上了,登录到 YYYY-MM-DD 过期」 (connected, login expires on …); test read failed = 「凭证存好了但试读没通过:原因」 (stored but the test read failed: reason); no cookie (not logged in / wrong account / wrong site) = 「没取成:…」 (not fetched: …) asking to log in by QR in friday's ego and say so again.
6. After a new credential is stored, the next deals-watch round (within 2 hours) sees the changed sha and reads on (`deals-zsxq.md`); expiring / expired reminders now ask Alex to log in to friday's ego and tell it, ⛔ no more F12 cookie-copy steps.

## Source registry

`sitelogin.sources.REGISTRY`: source id / plain name / aliases / page to open / cookie name / allowed domains / secret table name / value shape / test-read function. **Currently only `zsxq`** (`zsxq_access_token` of wx.zsxq.com → secret `deals-zsxq.token`).
Adding a site = one registry entry + its test-read function in `probes.PROBES`, nothing else; not a byte of an unlisted cookie is fetched or stored.

## Source of truth / derivation / agent fallback / what may change

- Truth: the credential = the site cookie (from Alex's login in friday's ego); stored in the secret table (the gideon database on the NAS); expiry = the site's X-Expire-In header (fixed 30 days for Knowledge Planet) or the cookie's own expiry, **computed at each fetch**, never hard-coded.
- Agent fallback: the model is used only in (1) routing (`feishu-model-turn`, registered) and (2) identifying the source (`site-login-intent`, `config/agent_uses.toml`); total failure → say it wasn't understood, ⛔ fetch anything; fetch / store / readback / test read / reply are all code.
- May change: Knowledge Planet expires every 30 days, login only by WeChat QR or SMS + slider, ⛔ no automated login; ego's cookie-read flag (`ego://flags/#allow-ego-node-cdp-cookie-reads`) turned off / an ego upgrade changing output format → reply "ego gave no result", see the knowledge card.

## Off-the-shelf evaluation

- Candidates: (1) browser extensions / open-source cookie export tools (EditThisCookie, cookies.txt exporters); (2) ego's own `ego-browser import` (imports browser profiles); (3) own: ego script + CDP `Network.getCookies`.
- Maintenance: (1) needs Alex to export and move by hand, the very step to remove; (2) imports a whole profile, not one cookie, and not into the secret table; (3) a one-page script + standard library.
- License / cost: (3) no new dependency, free. Security: (1)(2) expose the value by hand / a whole profile; (3) the value exists only in process memory on friday, and only one registered cookie is taken.
- Conclusion: build (3) — only it needs nothing from Alex, takes just the registered value and never persists it.
