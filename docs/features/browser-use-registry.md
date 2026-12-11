+++
id = "browser-use-registry"
title = "Browser call-site registry (use an API whenever possible)"
summary = "Every file scraping or clicking pages via cdp.owned_tab / pg.evaluate / pg.click must register api_checked and why_no_api in config/browser_uses.toml; unregistered or empty reasons turn tests red."
expert = "gideon-dev"
paths = ["src/gideon/dev/browseruse.py", "config/browser_uses.toml"]
design = ["docs/design/browser-use-registry.md"]
tests = ["tests/test_browser_uses.py"]
+++
- `browseruse.call_sites()` regex-scans `src/` and `services/` (excluding tests and the implementation `services/klasso_watch/cdp.py`).
- `api_checked` / `why_no_api` are >= 10 chars each; entries pointing at missing files or stale entries no longer using a browser are red.
- If an API migration is possible, put the backlog id in `followup`. Rule `workflow.api-before-browser` (machine).
