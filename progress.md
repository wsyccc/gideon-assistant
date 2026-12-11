# Progress log (public export stub)

The real progress log is a private, append-only engineering diary (one section per backlog item: cause, change,
tests, live verification, review rounds, follow-ups, "what the owner needs to do"). It was removed from this
public export because it references private machines, accounts and household events.

Format of an entry:

## YYYY-MM-DD <one-line outcome> (bl-xxxxxxxx)

- Cause: what broke / what was asked.
- Change: which modules changed, which design doc / feature card was updated.
- Tests: new tests, and which mutations ("put the bug back") turn them red.
- Live verification: what was run on the real host and what was read back.
- Review: dev-review rounds; leftovers filed as new backlog items.
- Needs owner: none / concrete action.
