+++
id = "code.langgraph-for-flows"
title = "Write multi-step flows with LangGraph"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/flowcheck.py", "src/gideon/dev/commitgate.py", "tests/test_flowcheck.py"]
summary = "Flows of ≥3 steps with branches / tier changes / retries / decisions / resume: judge before designing, prefer a LangGraph graph (only via the adapter); ⛔ not for single calls, gates, CLI, rendering."
+++
Details `docs/design/langgraph-flows.md`, `langgraph-start.md`
**Required for**: `live.answer_flow/run_job dispatch._drive/_leg_outcome/_heal publish.step doctor/run.process executor.execute ownerdecide.owner_decide/handle_action notifyfeishu.deliver gapwatch.propose klasso_watch/watch.run gmail_watch/watch.handle_one caldiff.process bot._handle gateway/agent.handle say.say sell.handle keepalive.tick buyers.tick high.run_high`.
**One external message goes through one flow**: ⛔ no new standalone watchers; join the unified entry graph + replay tests.
