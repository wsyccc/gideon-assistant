+++
id = "site-login"
title = "Storing site login credentials automatically (「我登录了 X」, I logged in to X)"
summary = "Alex says 「X 登好了」 (logged in to X) → local Qwen picks the source → friday's ego takes the one registered cookie → secret table → readback → test read; the value is never persisted or put in logs / messages / models; new sites can be added to the source registry."
expert = "gideon-dev"
paths = ["src/gideon/sitelogin/**", "src/gideon/connectors/sitelogin.py"]
design = ["docs/design/site-login.md"]
tests = ["tests/test_sitelogin.py", "services/feishu_bot/test_loginbot.py"]
+++
- Alex's account only; the source registry `sitelogin.sources.REGISTRY` is the only truth, unlisted cookies are not taken.
- Fetching the cookie / storing / readback / test read are all code; the model only judges "which source" (`site-login-intent`, think ≥ medium).
- Capability `login.capture` (write): the handler calls `python -m gideon.sitelogin capture` on friday over ssh; verify = first 16 chars of the secret table's sha256 match.
- ⛔ The ego script never writes the external disk (it pops a permission dialog that blocks other programs); the value only goes through memory, logs keep only sha16 and expiry.
- The Knowledge Planet reminder (`deals-zsxq.md`) now says "log in to friday's ego, then tell me".
