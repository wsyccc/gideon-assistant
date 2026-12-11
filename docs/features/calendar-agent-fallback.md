+++
id = "calendar-agent-fallback"
title = "Agent fallback for calendar capabilities"
summary = "When calendar.events / school.day_status / school-calendar-watch reminder generation cannot fetch its source, fails to parse, meets an unknown entry or detects time drift, an agent interprets it via gideon.agents.runner (labelled agent-interpreted + evidence); if all three tiers fail, say so honestly and Bark once."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/calendar_fallback.py"]
design = ["docs/design/calendar-agent-fallback.md"]
tests = ["tests/test_calendar_fallback.py", "tests/test_calendar.py"]
+++
- The only caller of `gideon.agents.runner.run_agent`; `calendar.py` / `school.py` / `services/school_watch/watch.py`
  only call `judge()` here and never touch the runner (registered as `calendar-fallback` in `config/agent_uses.toml`).
- The sanity checks themselves are code (`calendar.py::detect_time_drift`, `school.py::unrecognized_campus_marker` /
  `possibly_closure_event`); the agent only helps explain "what happened and on what evidence" after code has flagged an anomaly.
- Bark is pushed only when `judge()` fails entirely (once per situation per day); a successful interpretation is not
  pushed, only carried back into the caller's output / error message, so Alex is not disturbed every time.
