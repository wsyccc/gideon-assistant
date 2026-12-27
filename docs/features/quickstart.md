+++
id = "quickstart"
title = "Run it on your own machine: demo, setup, site file, direct Home Assistant, plain model client"
summary = "For a fresh clone: `bin/bootstrap --standalone` builds only the .venv; `bin/gideon demo` walks through the executor without touching anything outside a temporary directory; `bin/gideon setup` checks what is configured; a private site file replaces the example names, addresses and ids in config/."
expert = "gideon-dev"
paths = ["src/gideon/site.py", "src/gideon/demo.py", "src/gideon/gateway/plainclient.py"]
design = ["docs/dev/quickstart.md"]
tests = ["tests/test_site.py"]
+++
- Site file: `~/.config/gideon/site.toml` (or `GIDEON_SITE`) replaces example values when the config is loaded; ⛔ it is never written into the repository, and the example values in `config/` stay as they are.
- Direct Home Assistant: with a URL and token in the site settings the connector talks to it from this machine; without them it goes over ssh to the registered host as before.
- Plain model client: any OpenAI-compatible endpoint can stand in for the local model service; it only offers chat, everything else fails with a clear message.
- The demo uses the real registry, executor and receipts with a pretend home; it must keep passing on a machine with nothing configured.
