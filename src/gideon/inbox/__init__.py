# -*- coding: utf-8 -*-
"""Inbox secretary P0: pluggable source layer + unified message table (design doc docs/design/inbox.md).

- `core`: plugin contract (Source / Msg / Batch / Ctx), config validation, message -> table row (redaction / direction / identity).
- `scrub`: redaction rules; `store`: `gideon.inbox_msg` on the NAS; `sync`: per-source pull + write and read back + watermark + archive, CLI.
- `sources/<plugin>`: the source plugins (docs in docs/design/inbox-sources/).
"""
