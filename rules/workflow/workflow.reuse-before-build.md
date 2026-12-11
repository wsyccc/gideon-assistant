+++
id = "workflow.reuse-before-build"
title = "Use existing free open-source solutions first; don't reinvent or pay"
trigger = "path"
paths = ["docs/design/**", "config/services.toml", "config/capabilities.toml"]
enforcement = "machine"
enforced_by = ["src/gideon/dev/designeval.py", "src/gideon/dev/commitgate.py", "tests/test_designeval.py"]
summary = "For new features first evaluate existing community options (official HA / HACS integrations, open-source projects): free, working and safe -> use it; missing functionality -> fork and extend; only if neither works, build it. ⛔ No paid options (except free tiers that are sufficient)."
+++
Design principle for Gideon as a whole: evaluate existing open-source options first; if they work and have no safety issues, use them instead of
reinventing. The goal is to spend nothing: paid options are excluded unless a free tier (credit) covers the estimated usage.

Order (recorded in the design's build-vs-buy section, listing candidates and the conclusion):

1. **Use directly**: official HA integrations, HACS community integrations, mature open-source projects (containers / libraries).
2. **Fork and extend**: exists but doesn't meet the need -> clone and change it, record the upstream and what changed, send PRs upstream when possible.
3. **Build it**: only if neither works, stating why.

Evaluate: cost (free / whether the free tier suffices, estimated monthly usage), maintenance activity, license, security (permissions, ports,
where credentials live, outbound traffic to third parties), conflicts with existing constraints (e.g. never wake the Tesla, `knowledge/gideon-ha/tesla-no-wake.md`).
Security doubts go to the relevant expert first (network exposure: gideon-hosts). Workflow entry: step 2 of `docs/dev/workflow.md`.

Machine gate (`src/gideon/dev/designeval.py`, commit-msg): new docs/design/*.md, newly registered services and new connectors
need a build-vs-buy section in the design (headed 「现成方案评估」, off-the-shelf evaluation; candidates / maintenance / license / security + a
「结论:直接用 / fork / 自写」 (conclusion: use / fork / build) line with a reason) and the four expert-principles sections (source of truth, derivation, agent
fallback, what will change); old docs are not retrofitted; with no technology choice use `Design-Eval: n/a — <reason>`.
(The gate matches these Chinese keywords.)
