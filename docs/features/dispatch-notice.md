+++
id = "dispatch-notice"
title = "Plain-language dispatch done notices"
summary = "Body of the dispatch summary notice: based on the notes right before done, full evidence, weak read-backs worded as 'call succeeded, but nobody confirmed hearing / seeing it'; LLM rewrites are checked in code, falling back to a code template if they fail."
expert = "gideon-dev"
paths = ["src/gideon/dev/donenotice.py"]
design = ["docs/design/plain-reply.md"]
tests = ["tests/test_donenotice.py"]
+++
- Motivation: a notice once rewrote an item's stale creation-time title and described `log=unknown` as live-tested.
- All criteria live in `donenotice.py` (`scope` / `weak_readback` / `check_for` / `fallback`); wired in via `plainout.gate(check=)`.
- Replay fixtures in `tests/fixtures/backlog_1116/`.
