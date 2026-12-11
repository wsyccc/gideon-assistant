+++
id = "safety.secrets-stay-on-host"
title = "Secrets never leave their machine"
trigger = "global"
enforcement = "judgment"
summary = "Secrets (e.g. the HA token) are read on their host by node scripts or injected via stdin from the secret table; never in the repo, logs, chats or argv."
+++
- Secret-using calls are `src/gideon/node/*.py` run over SSH on the holding machine.
- Config holds only key names / file paths; outputs, receipts and errors never contain secrets (tests assert none in argv).
