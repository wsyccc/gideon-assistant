+++
id = "web-search"
title = "Qwen web search (local_llm built-in web_search)"
summary = "Uses local_llm v0.5.1 /v1/web_search: connectors/web.web_search adapter; the Qwen search tier uses the library WebSearch + judge. Rate limits / failures reported faithfully, no retry, answers must cite returned URLs."
expert = "gideon-nas"
paths = ["src/gideon/connectors/web.py"]
design = ["docs/design/web-search.md"]
tests = ["tests/test_websearch.py"]
+++
- Gideon no longer talks to SearXNG itself: the old `gateway/websearch.py` (ssh nas) and `t_web_search` parsing are gone (locked by `test_no_own_searxng_left`). The backend is still SearXNG on the NAS, reached by the local_llm proxy on friday; the `gideon` quota is 6/min, 60/h, concurrency 2 (deployment config `callers.gideon.web_search`; raising it is an owner / llm-dev decision).
- Two entry points: capability `web.search` (`connectors/web.py` → `connectors/web.web_search`; queries leave the network, ⛔ no private data) and the Qwen tool loop `AgentTask.tools="search"` (`qwen_tools.run_tools` calls the library's `websearch.run`, with accounting + citation check; cloud tiers skipped). Idle research `idle/research.gather` also uses `web_search`.
- Failures are reported faithfully: `busy` (429, with retry_after) / `search_failed` / `search_inconclusive` raise `SearchError` (with failure class); ⛔ no retry (Gideon calls once), ⛔ not treated as no results, ⛔ no invented answers. An answer that does not include a full returned URL (or no successful search at all) = `invalid_output`.
- Instant answers (SearXNG `answers` object list) are handled by the library; the old string-validation bug went away with the old code.
- Pinned in `requirements-runtime.txt`: local-llm v0.5.1 (web_search since v0.4.0); read its CHANGELOG before upgrading.
