# System bot repair flow `sys-fix`

Each step of `sysbot.run_fix` (the one-reply rule is in `sysbot-one-reply.md`, the investigation chain in `sysbot-agent.md`).
Code `services/feishu_bot/fixflow.py`; tests `test_fixflow.py` (every edge) + `test_sysbot*.py` (business).

Read context → dedupe (fix / file only once per thread) → acknowledge → repair program → fixed / only needs him to do one thing: reply directly; otherwise: file a backlog item → receipt.

<!-- flowgraph:sys-fix -->
```mermaid
graph TD
    START --> read_context
    dedupe -.->|done| END
    dedupe -.->|file| file_ticket
    dedupe -.->|session| send_ack
    direct_reply --> END
    file_ticket -.->|filed| receipt
    file_ticket -.->|replied| END
    fix_session -.->|direct| direct_reply
    fix_session -.->|file| file_ticket
    read_context -.->|found| dedupe
    read_context -.->|missing| END
    receipt --> END
    send_ack -.->|go| fix_session
    send_ack -.->|superseded| END
```

## Side effects and checkpoints

- The repair program can write devices: **no checkpoint**, ⛔ never resumed mid-graph. Dedup relies on `fixes.json` (by thread root) and the button card's `fix_started`.
- Duplicate check and filing are under one thread lock (the single node `file_ticket`); after filing, read the truth back, and say honestly if it only reached the local outbox.
- This graph is also called from the button card's decision graph (with checkpoint): run via `FG.invoke_detached`; a direct `invoke` would inherit the parent checkpoint and raise.

## Verified sentences are not truncated away

The investigation conclusion ends with the verbatim 「已核证据」 (verified evidence) sentences; what goes to the repair program (1500 chars), the backlog note (800) and the button card (1500) is capped.
Truncation always goes through `evcheck.keep_proof`: when it doesn't fit, the diagnosis in front is cut and the verbatim section stays at the end (recognizable even after being cut on the card and again at filing);
the verbatim section takes at most half by default, more when the first sentence is longer, and the diagnosis (what to change) keeps at least 1/4.

## Off-the-shelf evaluation

Candidates: LangGraph (already used) / keep the old functions. Maintenance: released continuously by the LangChain team, 1.3.3 installed here. License: MIT.
Security: pure local library, no egress.

Conclusion: use as-is — an existing dependency, no new service, free.

## Source of truth, derivation, agent fallback, what may change

Truth: nodes and edges only in `fixflow.py`. Changing facts (thread records, notification context) are read each time. Agent fallback: repair program crashed / didn't fix → code files a backlog item.
Adding a step = node + named conditional edge + an edge test.
