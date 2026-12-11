# Tab management for the dedicated browser on friday (port 9333)

> Split out of `klasso-watch.md` (8KB page limit). Code `services/klasso_watch/cdp.py`; tests `services/klasso_watch/test_cdp_tabs.py`, machine gate `tests/test_cdp_tab_gate.py`.

`cdp.owned_tab(port,url,task=)` is the only way to open a tab; finally + atexit always close it (closing a tab keeps the login), **together with any child tabs it spawned** (browser-level `Target.getTargets` openerId; Klasso conversations / attachments with `target=_blank` and `window.open` spawn them, and noopener links still carry openerId); ledger `~/.local/state/gideon/cdp/tabs.json`.

Before each round (klasso_watch / exs / klasso_search / egotool) `cdp.patrol`: logs the tab count and URLs; closes ledger leftovers older than 20 minutes and their children (SIGKILL fallback); **page tabs outside the ledger** (spawned by pages, or from killed processes) are closed 30 minutes after first seen, logging the URL first, with first-seen times in `cdp/seen.json`; ⛔ one resident page is always kept (the earliest seen outside the ledger; if all pages are due for closing, a blank page is opened first as the resident one, or if that fails one is kept and removed from the ledger) to keep the login alive; children of live ledger tabs aren't orphans; no orphan collection in rounds where openerId can't be read; URLs pass through `safe_url` (userinfo / query removed, fragment reduced to the route path) before reaching logs, seen.json and alerts; seen.json / ledger read-modify-write under file locks, concurrent first-seen times merged by taking the earlier.

9333 is Gideon's own instance and the owner doesn't browse in it, so orphans are collected (otherwise Klasso tabs piled up under the old "leave unrecognized tabs alone" rule).

More than 5 page tabs raises an alert (service.silent, system class, 24h dedupe).

Numbers live in `cdp.py`: TAB_TTL_S / ORPHAN_TTL_S / TAB_LIMIT.

Machine gate tests/test_cdp_tab_gate.py; exemption by ending the line with `# cdp-tab-ok: <reason>`.

Only friday's 9333 instance; ⛔ never touches the dev harness's browser.
