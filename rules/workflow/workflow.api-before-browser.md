+++
id = "workflow.api-before-browser"
title = "Use an API whenever possible; browser scraping is the last resort"
trigger = "path"
paths = ["services/klasso_watch/watch.py", "services/klasso_watch/cdp.py", "services/exs_portal/session.py", "src/gideon/connectors/school_search.py", "config/browser_uses.toml"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/browseruse.py", "tests/test_browser_uses.py"]
summary = "Official API -> the site's JSON/GraphQL -> reading the page -> clicking the page; call sites using a browser must register the APIs checked and the reason in config/browser_uses.toml, otherwise tests go red."
+++
