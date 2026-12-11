+++
id = "workflow.progress-first"
title = "Read progress first, update it last"
trigger = "global"
enforcement = "machine"
enforced_by = ["src/gideon/dev/hooks.py"]
summary = "Start by reading progress.md and planning/feature_list.json; finish by updating them (done, verification, what's left)."
+++
- SessionStart injects only the first 40 lines of progress.md; read the full section before feature work.
- Finish: "done / live evidence / needs Alex / next"; mark anything unverified.
