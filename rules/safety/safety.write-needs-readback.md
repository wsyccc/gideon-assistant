+++
id = "safety.write-needs-readback"
title = "Writes are idempotent + read back; unclear outcomes are never rerun"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/core/executor.py", "src/gideon/config.py", "tests/test_core.py"]
summary = "Write capabilities need verify and a request_id; failure before the effect raises BeforeEffectError (failed), after it = unknown, never rerun."
+++
- Register handler + verify; side-effecting remote calls use `run_node_script(..., side_effect=True)`; use If-Match / ETag when possible.
- proposed -> disabled (offline tests) -> enabled (`verified` hardware evidence).
