+++
id = "echo-announce"
title = "Office Echo English announcements (ha.echo_announce)"
summary = "Speaks one English line on the office Echo via HA alexa_media notify.alexa_media_echo_dot (type=announce); Echo offline -> failed with echo-offline, no fallback speaker; read-back = 2xx + no new alexa_media ERRORs in the HA log. Used by charger unplug reminders."
expert = "gideon-ha"
paths = ["src/gideon/connectors/echo.py", "src/gideon/node/ha_announce.py"]
design = ["docs/design/echo-announce.md"]
tests = ["tests/test_echo_announce.py"]
+++
- Scope is pinned in `node/ha_announce.py`: entity / service / type hard-coded, only printable ASCII <= 200 (Alexa doesn't speak Mandarin; Chinese returns 200 but stays silent).
- Reads the Echo state before calling: unavailable / unknown / unreadable -> offline, no call; HA 4xx = rejected (failed); 5xx / timeout = unknown, ⛔ no replay.
- The node output's top-level `error` is only for "the script didn't run" (`_remote` relies on it); call details go in `detail`.
- Dev sessions default to dry-run; only `real=true` plays (count-capped by `haset._guard`).
