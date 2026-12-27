+++
id = "owner-dm"
title = "Shared send entry and decision cards"
summary = "dev-harness / account pool / local_llm DM Alex verbatim via bin/gideon-owner-dm (verbatim categories, command lines checked by read-back, returns message_id); decisions get a 「做 / 不做」 (do / don't) card, do = queue the Gideon backlog item."
expert = "gideon-dev"
paths = ["src/gideon/ownerdm.py", "src/gideon/ownerdecide.py", "src/gideon/decidegraph.py", "bin/gideon-owner-dm"]
design = ["docs/design/owner-dm.md", "docs/design/owner-dm-bark.md", "docs/design/owner-decide.md", "docs/design/decide-graph.md"]
tests = ["tests/test_ownerdm.py", "tests/test_ownerdm_bark_fallback.py", "tests/test_ownerdecide_graph.py", "services/feishu_bot/test_ownerdecide_button.py"]
+++
- Entry `bin/gideon-owner-dm send|decide|status|categories` (locally on server / mac / rusty; friday via `ssh server-remote`): a thin shell over
  executor `notify.owner_push`, ⛔ no separate send channel; body on stdin, one line of JSON on stdout, exit 0 delivered / 1 not sent / 3 unknown ⛔ don't retry / 2 usage.
- Verbatim categories (`shared.*` in `config/notify.toml`): skip the plain-language gate, verbatim card, read the raw card back to check command lines (`notifyfeishu.read_back_verbatim`);
  `notifycat.load` restricts them to system-bot DMs to Alex; this entry accepts only `shared.*`.
- `notify.owner_decide` (server): only Gideon backlog items can be decided; 「做」 = `queue.add`, 「不做」 = `backlog.note`; ⛔ callbacks run no arbitrary commands.
  LangGraph graph + generic decision node `decidegraph.py` (shared by all graphs waiting for Alex, `decide-graph.md`): buttons carry thread_id + round + version,
  `run_thread(resume, interrupt_id)` claims, only Alex, failure changes request_id, unknown isn't released again, old cards void when the version changes.
- `serve` (pm2 service `pool-notify`): HTTP receiver for the `gideon` channel in the pool's table; listens on numeric addresses only (rejects 0.0.0.0 / :: / hostnames), request timeout, Bearer token file read each time,
  POST /notify → same path as `send`; delivered 200 / unknown 202 (pool ⛔ no resend) / not sent 502 / usage 400; body and the title taken from its first line (may hold session-page keys) ⛔ never logged.
- Bark fallback: `shared.*` set `bark_fallback`; only when Feishu sent nothing at all (secret unreadable / NAS unreachable / rejected) use server Bark, returning `channel=bark-fallback`; on Feishu success ⛔ no copy; if Bark fails too it goes to `sent.jsonl` + stderr; test `tests/test_ownerdm_bark_fallback.py`.
- Dedup key, contracts with dev-harness / local_llm, command format for the four machines: see the manual.
