# Agent fallback for calendar capabilities (gideon-calendar)

Requirement: every calendar feature needs an intelligent agent fallback. Previously most calendar failure paths either
"raise when the source is unreadable" or "silently apply known rules and swallow anything unrecognised" (see
`docs/features/school-watch.md`, "never silently swallow unrecognised new markers"). This change gives three calendar
capabilities one shared fallback: code first decides "is this something I cannot handle?"; if so it hands the case to
`gideon.agents.runner` (Qwen -> Codex -> Claude), labelling the result "agent-interpreted + evidence". If all three tiers
fail, it honestly says "cannot tell" and sends Alex one Bark.

**Reuse evaluation** (`workflow.reuse-before-build`): this is Gideon's own failure-handling policy; no HA integration /
open-source project covers it. The three-tier model call reuses the existing `gideon.agents.runner`.

## Triggers -> code criteria

| Situation | Criterion (code) | Where |
| --- | --- | --- |
| Source unreachable / parse failure | `ha.call(...)` raises | `calendar.py::events` |
| Implausible times | `detect_time_drift`: the same uid (excluding reschedule exceptions) reads back with more than one local wall-clock time across dates | `calendar.py::events` |
| Unknown entry (campus) | `unrecognized_campus_marker`: an `XX:` prefix where `XX` is not a known EC/MC/SC | `school.py::day_status` |
| Unknown entry (closure wording) | `possibly_closure_event`: "looks like a closure" keywords broader than `CLOSURE_RE` | `school_watch/watch.py::run` |
| Conflicting sources | family calendar has a pick-up but the school calendar says no school (existing `conflicts`) | `school.py::day_status` |

All criteria are deterministic code (`code_part` in `agent_uses.toml`); the agent only helps interpret once code has flagged a problem.

## Single entry point: `calendar_fallback.judge()`

```python
judge(name="calendar.events", situation="...", evidence="...", today=d) -> dict
# {"situation", "judged": bool, "verdict": str, "label": str, "attempts": str}
```

- `judged=True`: one tier returned a non-empty answer; `label` is the "agent-interpreted + evidence" label, `verdict` is the model's raw text (not post-processed).
- `judged=False`: all three tiers failed or returned nothing; `label` says all tiers failed, `verdict` is an honest
  "cannot tell" message; one Bark via `svchealth.executor_push`, `request_id` from `name|situation|today`, so the same
  situation is pushed at most once a day. `situation` must not carry volatile raw error text, or dedupe breaks.
- This is the only file that calls `run_agent` (`calendar-fallback` in `agent_uses.toml`); `calendar.py` / `school.py` /
  `watch.py` only call `judge()` and need no registration of their own.

## Three integration points

- **`calendar.events`**: catch the `ha.call` exception, get a diagnosis from `judge()`, and **re-raise the same exception
  type** with the diagnosis in the message. Never swallow it into a fake success: a failed read stays failed
  (`code.connector-semantics.md`, locked by `test_day_status_propagates_ha_failure`). After a successful read, if
  `detect_time_drift` finds something, add `fallback` / `time_drift` fields without affecting the read's success.
- **`school.day_status`**: failures of the inner `events()` still propagate. After a successful read, ask at most once,
  in priority order: (1) `unrecognized_campus_marker` -> unknown entry; (2) else `conflicts` -> conflicting sources;
  (3) else reuse the drift `fallback` that `events()` already produced. With no trigger the output is unchanged.
- **`school-calendar-watch` reminder generation**: additionally scan with `possibly_closure_event`; hits go to `judge()`
  and the verdict is appended to the Bark body (`message()` / `request_id_for()` gain optional params; omitted = old
  behaviour). Push even when `worthy` is empty but `fallback` is not.
- Queries of the read-only tier are not judged (`family-readonly.md`).

## Why not "swallow every exception"

Any exception in a read capability is recorded as `failed` by `Executor._run`, by design. The fallback's value is
**explaining an unclear cause**, not disguising failure as success, so the exception path re-raises the same type with
a diagnosis. Only the last three triggers question data plausibility after a successful read; there, returning the data
plus a side note is correct.

## Tests

`tests/test_calendar_fallback.py` (`judge()` itself), `tests/test_calendar.py` (`detect_time_drift` + `events()`
exception / drift wiring), `tests/test_school.py` (`unrecognized_campus_marker` + `day_status` priority),
`services/school_watch/test_watch.py` (`possibly_closure_event` + all-fail fallback). All inject fake
`run_agent_fn` / `push` / `judge`; no real network.

## Review findings (each fixed with a test, verified red/green with `mutate`)

- `watch.py::request_id_for` hashed only `situation` (often a bare count) in the fallback branch, so different dates /
  events with the same count collided and the second real change was rejected as a replay. Fix: include the event
  signatures of `maybe_closure` (`fallback_events`).
- `calendar.events` put raw exception text into `situation`, defeating once-a-day dedupe during a persistent outage.
  Fix: `situation` keys only on calendar / exception type; the text moves to `evidence`.
- `school.day_status` passed the queried date as `today` instead of the actual run date, so a recurring problem on the
  same target date only ever pushed once. Fix: `today=ctx.now().date()`.
- `normalize_event` / sorting sat outside the `try`, so malformed events skipped the diagnosis. Fix: moved inside.
- `watch.py` only scanned `added` / `changed`, so a withdrawn unrecognised closure was swallowed. Fix: include `diff["removed"]`.
- `type(e)(diagnosis)` could fail for exception classes needing several constructor args. Fix: fall back to `RuntimeError`.
- `judge()` did not isolate its own failures: a bug in `run_agent_fn` or the final Bark could mask the original fault.
  Fix: `judge()` wraps everything and never raises (same stance as `runner.run_agent`).
- For `changed`, only the new version was checked; edit a closure into a normal activity and the old meaning was lost.
  Fix: check both sides (`_maybe(o) or _maybe(n)`, as `notify_worthy` does).
- An unrecognised campus prefix was treated by `applies_to_campus` as "untagged = whole school" and applied to Mia,
  contradicting the "cannot tell" path. Fix: such entries get `applies_to_mia = False`, are not counted in `closed_by`,
  and go only to the agent fallback; code does not decide on Alex's behalf.

Discussed, not changed: the value of the HA-failure fallback was questioned (no more evidence than the exception text)
but it stays as one of the required triggers. `detect_time_drift` assumes one local time per uid, so a legitimate
multi-time RRULE would be a false positive; the family calendar has none, and the cost is one extra agent call.

## Exemptions (`gate.exemption-ratchet`)

A few broad `except Exception` (read-failure fallback, `judge()` must never raise) and one `pytest.raises(Exception)`
(the malformed-event exception type depends on implementation) are deliberate, matching `runner.run_agent`; approved via
an `Exemption:` trailer.

## Live verification

On server, a real HA connection failure (`rc=255 Connection refused`) was triggered and `calendar.events()` called,
going through the real `judge()` -> real `gideon.agents.runner` chain (Codex, nothing injected). The exception message
carried the model's interpretation and the type was still `BeforeEffectError` (not swallowed); re-run after the review
fixes. See knowledge card `default-arg-backend-binds-at-def-time.md`.
