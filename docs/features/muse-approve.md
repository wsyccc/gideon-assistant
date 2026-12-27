+++
id = "muse-approve"
title = "Verify Muse's approval sheet and tap it (muse.approve)"
summary = "The \"Allow / Deny\" sheet Muse shows before calling a tool: Gideon checks it against the caller's kind + expectations (final title / price / description / photo count); match -> allow, mismatch -> deny, unrecognized -> no tap; after tapping, reads back that the sheet is gone."
expert = "gideon-muse"
paths = ["src/gideon/connectors/museapprove.py"]
design = ["docs/design/muse-approve.md"]
tests = ["tests/test_museapprove.py"]
+++
- Owner only; phone gates as for muse.chat (check-in windows / device.lock / screen off with read-back); judge only after two identical consecutive reads.
- The tappable "Allow" is the parent node; options inside bubbles don't count; multiple "Allow" / only "Always allow" -> no tap.
- publish: create + title / price required; allow only if every field matches, deny otherwise; renew / read likewise; price: needs "action" = edit + only price fields, new price = the amount Alex approved, identify the item by link when present (titles may change after listing), skip if neither link nor title checks out; a different / unrecognized action -> skip, no tap.
- Error before tapping = failed; after tapping, sheet not read back as gone / Muse not continuing -> unknown, never re-tap.
