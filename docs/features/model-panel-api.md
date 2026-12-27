+++
id = "model-panel-api"
title = "Read / write API of the model panel for HA"
summary = "server LAN 10.0.1.6:18766: GET /models and change order / model / restore default / undo, Bearer key + only Alex's HA user, read back after write."
expert = "gideon-dev"
paths = ["src/gideon/modelapi.py", "bin/gideon-model-api", "services/model_panel_api/**"]
design = ["docs/design/model-panel-api.md"]
tests = ["tests/test_model_api.py"]
+++
- Thin shell: reads and writes are the same as the command line (`modelpanel.build`, `set_order`, `set_model`, `undo`), ⛔ no separate criteria in the API.
- 401 regardless of path; 403 = not Alex; 409 not written; 502 unknown result ⛔ no direct retry. Responses carry only picked fields.
- ⛔ Don't bind `0.0.0.0`, ⛔ don't put it behind the public reverse proxy; changing address / port means updating the `expected_listeners` check.
- Undo must carry the change number (prevents replay from stepping back once more). Key: `bin/gideon-model-api token`.
