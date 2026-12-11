+++
id = "connector-ubuntu"
title = "Ubuntu container connector"
summary = "Container status on Ubuntu4 / server; handler skeleton in the connector-base card."
expert = "gideon-ubuntu"
paths = ["src/gideon/connectors/ubuntu.py", "src/gideon/node/docker_status.py"]
design = ["docs/design/deployment-hosts.md", "docs/generated/capabilities.md"]
tests = ["tests/test_connectors.py"]
+++
- `ubuntu.py` / `node/docker_status.py`: runs the target's own python3 over SSH to read `docker ps` and other container state, read-only.
- Protocol / handler signature / node script constraints: `connector-base` card.
