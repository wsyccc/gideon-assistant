# Browser call-site registry

Design decision: don't use the dedicated browser / CDP where an API works; use it only as a last resort. Order: official API -> the site's own JSON / GraphQL endpoints -> reading the page -> clicking the page.

## Build vs. buy

- Use directly: there is no general off-the-shelf option (what is registered are this repo's own call sites); reuse the `agent_uses.toml` pattern of "scanner + registry + test", zero new dependencies, free.
- Fork / build: only a regex scanner is written, because the conventions to detect (`owned_tab` / `pg.evaluate` / `pg.click`) are this repo's own; no external tool knows them.

## How

- Scanner `src/gideon/dev/browseruse.py`: scans files under `src/` and `services/` (excluding tests and `cdp.py`) that call `owned_tab(`, `pg|page.evaluate(` or `pg|page.click(`.
- Registry `config/browser_uses.toml`: one entry per file; `api_checked` lists the APIs checked, `why_no_api` says why they can't be used (each >= 10 chars); `followup` may hold a backlog id for an API migration.
- Red: unregistered call sites / empty or too-short fields / entries pointing at missing files / stale entries whose calls disappeared. Test `tests/test_browser_uses.py`; deliberate-violation fixture `test_unregistered_browser_site_is_red`.
- Inventory: klasso_watch reads the ss2_gql API, the post feed via its own endpoint; school_search uses intercepted API responses; exs_watch uses GraphQL; the exs_portal login must use the page.
- Rule `workflow.api-before-browser` is a machine rule.
