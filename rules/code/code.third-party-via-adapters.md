+++
id = "code.third-party-via-adapters"
title = "Third parties only via adapters; small functions, centralised decisions"
trigger = "path"
paths = ["src/gideon/adapters/**", "docs/design/adapters.md"]
enforcement = "judgment"
summary = "One adapter module per third party (Feishu / MCP·bot routes / HA / mail / CalDAV / adb / PG / ssh / git / web) with stable functions; business code ⛔ builds no commands, URLs, card JSON or protocol fields, ⛔ edits no sys.path across directories; new or changed functions ≤150 lines, ⛔ no branches stuffed into big functions. Applies to the whole repo (src/, services/); required reading only when editing adapters until a gate enforces it."
+++
Set by Alex. Template `src/gideon/notifyclient.py`.
