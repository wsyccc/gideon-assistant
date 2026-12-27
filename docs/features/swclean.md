+++
id = "swclean"
title = "Clean old shared-software versions and package caches on four machines"
summary = "friday daily cleans over SSH old claude·codex·node·Playwright browser versions and npm·npx·yarn·node-gyp·pip·brew caches on friday / rusty / server / mac; in-use, previous, symlinked or process-held ones are kept."
expert = "gideon-hosts"
paths = ["src/gideon/node/swclean.py", "src/gideon/hostguard/swclean.py", "services/sw_clean/**", "config/swclean.toml", "tests/test_swclean.py"]
design = ["docs/design/swclean.md", "docs/design/swclean-playwright.md"]
tests = ["tests/test_swclean.py"]
+++
- Judging and deletion only in the node script (judged on the target; apply re-judges before deleting and reads back); ⛔ no paths as arguments, don't delete what can't be judged.
- The flow is graph `swclean`; to see the list first use `services/sw_clean/run.py plan` (no delete, no push).
