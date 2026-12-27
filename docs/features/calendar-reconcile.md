+++
id = "calendar-reconcile"
title = "Calendar reconcile subgraph (read → plan → write by segment → read back)"
summary = "School-day segments, school activity days and recognize-before-write share one LangGraph graph: missing / partial sources freeze removal, remove only after two runs, dry only reports, one segment per node; each writes only a Job."
expert = "gideon-calendar"
paths = ["src/gideon/calendar_reconcile.py"]
design = ["docs/design/calendar-reconcile.md"]
tests = ["tests/test_calendar_reconcile.py"]
+++
- No checkpoint (`FG.invoke_detached`): the cross-round truth is state files and receipts, ⛔ never resume a half-run old plan mid-graph.
- At most one external write per node; node exceptions propagate unchanged (failed / retryable / unknown depends on them).
- Changing the graph means updating the diagram in the doc (`FG.doc_problem`); a new calendar reconcile writes a `Job`, ⛔ not another graph.
- Importing the adapter takes seconds: all three import it lazily inside functions.
