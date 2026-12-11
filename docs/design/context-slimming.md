# Elsa context slimming

Pure code in `src/gideon/gateway/slim.py`; no model calls, no grammar constraints.

- Tool results: serialized over 12000 chars -> a dict becomes a per-key view with the budget split evenly across
  top-level keys; other types are head-truncated with the total length noted.
- Topic history: over `CONTEXT_CHARS` (6000) -> the latest `KEEP_RECENT` (4) messages stay verbatim, older ones become
  ~80-char gists; still over -> drop from the oldest and note how many were omitted.
- Call sites: tool results entering messages in `agent.handle`, and `bot.build_context`.
