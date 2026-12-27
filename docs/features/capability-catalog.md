+++
id = "capability-catalog"
title = "Injected capability catalog + gap pre-check"
summary = "Code injects a \"what Gideon can do\" catalog (≤LIMIT) into every Qwen call; before declaring a capability gap, match against data sources / stored credentials and, on a hit, send it back to look first."
expert = "gideon-dev"
paths = ["src/gideon/gateway/capcatalog.py", "src/gideon/gateway/toolpick.py", "config/datasources.toml", "config/toolpick.toml"]
design = ["docs/design/capability-gap.md"]
tests = ["tests/test_capcatalog.py", "tests/test_toolpick.py", "services/feishu_bot/test_gaps.py"]
+++
- `capcatalog.py` builds it from capabilities / services / datasources TOML + secret names (never values; cached
  6h); `LocalLLM.chat` / runner Qwen tier / `qwen_tools` / `agent.handle` merge it into system (⛔ not via prompt).
- New data source / cache / credential: register it in `datasources.toml` first (keywords drive gap matching), then
  `bin/gideon-dev gen`; the config part is generated into `docs/generated/gideon-catalog.md`.
- No tools given → `inject(tools=False)` appends `NO_TOOLS`; removed when tools are given. Only system messages count.
- Per-item detail tool `gideon_catalog_detail` (given in the Elsa chat loop). Gaps: `asks_stored_credential`
  (asking for an already-stored credential) is always rejected (gapwatch marks it `covered`); a `gap_hit` without
  having tried existing tools → rejected, look first.
- Tool picking: `toolpick.py` picks ≤8 schemas for `agent.handle` by domain keywords in `config/toolpick.toml`
  (school → school.*); no match → only `gideon_list_all_capabilities`, after which the next round gets all
  (except `hidden_caps`). New prefixes must register a domain; a domain prefix may be a full id (Tesla carries
  `ha.entity_state`).
- Multi-step limits: `max_rounds` / `deadline_s` in `config/agent_loop.toml`, read by `agent.py`;
  `test_replay_real_topics_pick_the_right_tools` replays three real topics.
- Not done here: context slimming (separate card).
- Capability section = all capabilities + usage-card one-liner (`index_lines`, inverse `expand_caps`; tests check
  full coverage). Services sharing a first id segment merge into `prefix-{a|b}` (`_group_ids`); `_short` is legacy.
