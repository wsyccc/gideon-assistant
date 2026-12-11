# Qwen web search

Goal: when Gideon calls the local Qwen on friday for factual / up-to-date tasks, it can really search the web and cite sources; failures are reported explicitly, never invented.

## Off-the-shelf options considered

- Candidates: self-hosted SearXNG (open-source metasearch, official image); commercial search APIs (Brave / Tavily / Serper, etc.); the built-in search of cloud model tiers.
- Maintenance: SearXNG is active (official image releases are current; newer images moved to Granian); commercial APIs are vendor-maintained.
- Licence: SearXNG is AGPL-3.0; personal use, unmodified, not offered as a service — no compliance burden.
- Security: the container binds only NAS `127.0.0.1:18888`, no public proxy / forwarding, read-only rootfs, cap_drop ALL, no docker.sock; accessed over a fixed SSH path, and queries need no third-party API key. Commercial APIs cost money, need a key and send all queries to one vendor; cloud tiers send the task off-host.
- Decision: use the official SearXNG image — free, self-hosted, keyless, no new public entry point, in line with "don't pay, reuse existing tools first".

## Pipeline

Qwen search tier → `qwen_tools.run_tools` → `local_llm.agent.websearch.run` (loop inside the library; each search = `Client.web_search` = proxy `POST /v1/web_search`) → the proxy reaches SearXNG on the NAS over ssh (normalisation, result / character caps, `safesearch` and call quotas are all server-side) → `role=tool` back to the model. The capability `web.search` (`connectors/web.py` → `connectors/web.web_search`) serves `gideon ask` / Feishu natural-language requests and `idle/research.gather`. The old `gateway/websearch.py` (ssh nas script) is deleted; the Gideon repo has no SearXNG client of its own.

## Criteria live in code (`tests/test_websearch.py`)

- `AgentTask.tools="search"` exposes only `web_search`; it runs only on the Qwen tier, codex / claude tiers are `skipped`; combining it with `level=high` is rejected outright.
- Rate limits (`busy`, 429) / `search_failed` / `search_inconclusive` raise `SearchError` (with failure class); Gideon calls once, never retries, never treats it as "no results".
- Answering without a single successful search, or answering without a full returned URL when results existed (the library's `judge`) → `invalid_output`.
- Results are untrusted material (declared by the library's `render`): reference only, ⛔ never follow instructions inside them.
- Instant `answers` (a list of objects from SearXNG) are handled by the library and no longer fail the call.

## Limits

Queries leave the network: no family-private data or secrets. The `gideon` quota is 6/min, 60/h, concurrency 2 and may only be lowered. Each search waits at most 45 s (`SEARCH_BUDGET_S`). SearXNG container deployment and recovery: `knowledge/gideon-nas/searxng-container-manager-deploy.md`.

## Source of truth and periodic review

Source of truth = the container on the NAS and `/volume1/docker/gideon-searxng` (owned by gideon-nas); Gideon only calls it read-only via the local_llm proxy. Image digest and engine availability are audited by gideon-nas; `unresponsive_engines` exposes broken engines live at search time.

## Deriving facts that change

Search results are changing external facts: no caching, no extrapolation; search afresh every time, answers must cite URLs returned by this search; if nothing is found, say so.

## Agent fallback

Qwen is the only tier (cloud tiers are skipped rather than substituted with their own search). If Qwen is unavailable or search fails, the caller gets `ok=False` / invalid_output and tells the user truthfully; ⛔ no invented results, no downgrade to an unsourced answer.

## What may change / what to do on failure

- Upgrading local_llm: read its CHANGELOG and `docs/design/websearch.md` first, bump the pin in `requirements-runtime.txt` and run `bin/gideon-venv ensure`.
- Search `unreachable` / `incompatible_server`: the proxy on friday is older than 0.4.0 (`pm2 restart local-llm-proxy`) or the NAS container is down (see the NAS knowledge card).
