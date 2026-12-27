+++
id = "flowgraph"
title = "Multi-step flow graphs (LangGraph adapter and commit gate)"
summary = "Multi-step flows are LangGraph graphs written only via src/gideon/adapters/flowgraph.py (build / mermaid / edge test tools), ⛔ no direct langgraph / langchain import; new or heavily changed flows without a graph are blocked at commit (flowcheck)."
expert = "gideon-dev"
paths = ["src/gideon/adapters/**", "src/gideon/dev/flowcheck.py", "src/gideon/dev/graphops.py", "requirements-runtime.txt"]
design = ["docs/design/langgraph-flows.md", "docs/design/langgraph-flows-notes.md", "docs/design/langgraph-start.md", "docs/design/graph-checkpoint.md", "docs/design/graph-checkpoint-notes.md",
          "docs/design/langgraph-inventory.md", "docs/design/langgraph-inventory-2.md", "docs/design/langgraph-ladder.md"]
tests = ["tests/test_flowgraph.py", "tests/test_flowcheck.py", "tests/test_flowgraph_pg.py"]
+++
- Rule `code.langgraph-for-flows` (global); the three lists, inventory and escalation fallback are in the docs.
- Importing the adapter first forces LangSmith tracing off (`adapters/__init__.py`).
- Routes named, exit tables complete; node / route ≤150 lines (`build` refuses); the `mermaid` diagram goes into the feature doc, checked by `doc_problem`.
- Side-effect nodes keep claim → pushing → result + request_id read-back; checkpoints re-enter at node boundaries, ⛔ never rely on them to rerun writes.
- Graphs with interrupt / resume use `pg_checkpointer()` + `run_thread` (NAS PG gideon_graph, thread_id `<flow>:<business id>`, ⛔ no secrets in state; `graph status|prune|selftest`); `memory_checkpointer` is for tests only: `graph-checkpoint.md`.
- Commit gate `flowcheck.verdict` (exemption `Flowgraph: n/a — reason` / `待迁移 bl-…`), done receipt, `graph flowcheck`, shared kit `KIT`: `langgraph-start.md`.
