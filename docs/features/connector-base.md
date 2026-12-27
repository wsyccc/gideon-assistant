+++
id = "connector-base"
title = "Shared skeleton of read-only connectors"
summary = "Handler signature and the base64 JSON protocol for running fixed node/ scripts over SSH; every domain connector (connector-ha / -hosts / -nas / -ubuntu / -android) reuses it."
expert = "gideon-dev"
paths = ["src/gideon/connectors/__init__.py", "src/gideon/connectors/_remote.py", "src/gideon/node/__init__.py"]
design = ["docs/design/deployment-hosts.md", "docs/generated/capabilities.md", "docs/design/writeretry.md"]
tests = ["tests/test_connectors.py"]
+++
- Handler signature `(params, ctx) -> dict`; anything needing secrets or target-local resources runs a registered fixed script in `node/` over SSH,
  with parameters as base64 JSON (`_remote.py`); ⛔ the model never builds commands or invents new SSH usage.
- node scripts run on the target's own python3 (Synology: 3.8): standard library only, allowlisted inputs, secrets never printed, the last line prints JSON.
- Carrying secrets to the remote: `run_node_script(secrets={key: value})` substitutes the values, via stdin together with the script source, into the single line
  `GIDEON_SECRETS = {}  # gideon:secrets` (missing line -> BeforeEffectError); ⛔ never in argv; values are masked in responses / errors.
- What can run on each machine and SSH paths: `docs/design/deployment-hosts.md`.
- This is infrastructure (auth, protocol, error handling), not a domain decision -- which expert owns a capability is set by `expert` in
  `config/capabilities.toml`; this card only governs the "how to write a connector" pattern.
- Carrying a set of files over: `run_node_script(bundle={relative path: base64})`, substituted via stdin into the single line
  `GIDEON_BUNDLE = {}  # gideon:bundle` (⛔ never argv, it has a length limit).
- `run_node_script(script_error_before=True)`: raise BeforeEffectError when the script's `error` key can only occur before the request is sent.
