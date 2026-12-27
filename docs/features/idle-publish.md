+++
id = "idle-publish"
title = "Idle listing publishing"
summary = "After approval: push photos -> Muse reviews -> owner taps for edits -> send photos -> Muse publishes -> read back and compare the link; failures stay pending a fix and resume publishing."
expert = "gideon-dev"
paths = ["src/gideon/idle/publish*.py", "src/gideon/dev/backlog_sql/0020_idle_publish.sql"]
design = ["docs/design/idle-publish.md"]
tests = ["tests/test_idle_publish.py", "tests/test_idle_publish_graph.py", "tests/test_idle_publish_heal.py", "tests/test_idle_publish_repair.py"]
+++
- Draft writes carry `expect_rev`; Muse edits are never adopted without a tap; prompts never contain the floor / angle brackets.
- Review / publishing block `deal_pickup`; other exceptions apply only to the current final draft text.
- No duplicates: persist before asking to publish / tapping approval (`muse.approve` once only, mismatch -> deny); unknown outcomes only notify the owner; only failed gets a new id.
- Photos first: publish is requested only after reading back N images and a receipt for N; unknown -> never resend; review status: `idle-publish-review.md`.
- Cards are stored in `publish.notice` and cleared only once sent; buttons carry `pk`.
- ⛔ Never publish by hand.
