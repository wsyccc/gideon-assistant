# Software upgrade and vulnerability scanning (swscan)

Design decision: Gideon owns scanning and upgrades; dev-harness only changes its own code. Source of truth: `src/gideon/dev/swscan.py` + `config/swscan.toml`.

## Stage 0: Python environments
- `bin/gideon-dev swscan [--home DIR] [--json]`: finds environments with `pyvenv.cfg` under HOME (depth 5, skipping node_modules etc.), reads dist-info for packages and versions, and tags ownership: Gideon / dev-harness / team repo / owner scripts / system / personal.
- Matching: static advisories (pip<26.2.2 emSign, the malicious LiteLLM 1.107.0) + OSV querybatch (`MAL-` = critical). A failed source goes to `sources[].ok=False` with rc=1, never "no vulnerabilities".
- Any critical/high finding gives rc=1 and an action suggestion (suggestion only; remediation is stage 4).

## Stage 1: other software (`swscan_sw.py`)
- Inventory: pyenv interpreters (fix threshold per minor line, `min_version_by_minor`), global npm (every nvm version + system prefixes, package.json, OSV npm), brew Cellar (inventory only; OSV has no Homebrew database), apt (dpkg versions + `-security` lines from `apt list --upgradable` = high), docker images (inventory only), command probes (`[[probe]]`: go / ollama / llama-server / node), cert bundles (system ca-certificates + each venv's certifi).
- Tool not installed (rc 127) is not a failure; installed but unreadable = `sources[].ok=False`. Commands go through an injected `run`; tests spawn no processes.
- Limits: npm globals are top-level only; brew / docker / ca-certificates have no vulnerability source yet.

## Stage 2: more sources (`swscan_src.py`)
- Only with `scan(get=...)` (the CLI passes `live_get()`; tests default to None and stay offline), all through an injected `get(url)`:
  - OSV severity: per id from `api.osv.dev/v1/vulns/<id>`; GHSA `database_specific.severity`, else the CVSS v3 base score banded low/medium/high/critical; `withdrawn` dropped; `MAL-` stays critical. The fixed version of the range containing the installed version is recorded as `fixed`.
  - CISA KEV: a CVE alias in the catalog -> critical, tagged `kev`, action "exploited in the wild".
  - GHSA malware: GitHub API `type=malware` (latest 100 per pip / npm; `GITHUB_TOKEN` raises the rate limit), matched on `vulnerable_version_range` -> critical.
  - PyPI yanked: one lookup per (package, version); yanked -> medium, reason mentioning malware/security/CVE -> high; 404 (private package) is not a failure.
  - python.org / Go: latest patch releases from python.org/ftp and go.dev/dl; same minor line behind -> medium.
- Limits: GHSA malware sees only the latest 100 (OSV `MAL-` is the main signal); CVSS v3 only.

## Stage 3: fleet (`swscan_fleet.py`)
- `swscan --fleet`: one daily run on server (services.toml `swscan-fleet`); hosts in `[[fleet]]`. server scans locally; clone hosts run `swscan --json` over ssh (pull model: one timer on server, nothing resident elsewhere); hosts without a clone use read-only inventories (`swscan-remote.md`).
- The mac is `optional` (lid closed = left out of the heartbeat, not a failure). A non-optional host that is unreachable or has no clone = ok=False, rc=1, service-health; never "no vulnerabilities"; the last good result is kept.
- Summary in `~/.local/state/gideon/swscan/fleet.json` (last success per host = heartbeat, high-severity list).
- New critical/high findings push `swscan.risk` with a pasteable command per item (remote: `ssh … '<env>/bin/python -m pip install -U pkg'`, malicious: `pip uninstall -y`; apt: `sudo apt-get install --only-upgrade`). Each finding is pushed once (`alerted`); pushes are merged per package; an unknown push result counts as sent.

## Stage 4: auto-remediation (`swscan_fix.py`)
- `swscan --fix` / fleet hosts with `autofix = true`: acts on each critical/high Python-environment finding.
- Safe move only: `pip install -U <the hit package>` carrying other packages' constraints; never forces the advisory version; deps upgraded along the way enter the snapshot diff. Malicious versions: `pip uninstall -y`, no rollback.
- Whitelist `[autofix] owners` (Gideon / owner scripts); everything else and `skip_paths` are report-only. Pinned packages are report-only (rules in `swscan-pin.md`).
- Per item: installed version matches report -> snapshot -> upgrade -> readback -> self-check (no new `pip check` conflicts vs baseline + `[[autofix.selfcheck]]`) -> otherwise roll back the changed packages to `pkg==old` -> if a rescan still reports the id, record failed (upgrade kept, needs a human). One upgrade per env+package+version.
- Failed / rolled back / unknown is recorded in `swscan/fix.json` `tried` and never retried automatically.
- Fleet pushes one "🛠 auto-remediation" summary; fixed findings leave the high-severity alerts, failed ones keep alerting with commands.
- Limits: Python venvs only; apt / npm / brew / interpreters still get commands.

## Stage 5: dev-harness handoff (`swscan_handoff.py`)
- After each fleet run: report `status=fixed` upgrades (merged by host+env+package+version pair; any critical/high -> `--security`) via `upgrade-handoff notify … --source gideon`, plus global / brew auto-upgrades; then one `heartbeat` (`--sweep-id swscan-<UTC date>`, `--machines` = ok hosts, `--upgraded N`).
- Exit codes: 0 done; 1 keep in `pending` and resend next run (idempotent); 2 bad arguments, recorded in `invalid`; 4 / 255 / 127 entry point broken, keep pending and push one alert per batch. Timeout = not done.
- Only upgrades are reported (uninstalls have no "after" version). Never import dev-harness code; only the CLI (`[handoff] bin` in `swscan.toml`); state in `swscan/handoff.json`.

## Later stages
Stage 6 global software: `swscan-global.md`; stage 7 remote inventory: `swscan-remote.md`; stage 8 autopull / brew: `swscan-brew.md`.
Stage 9 (apt first waits one auto-update round; alerts written per machine): last section of `swscan-remote.md`.
Stage 10 (wrap-up after dev-harness went dormant): `swscan-dormant.md`.

## Build vs reuse
Candidates (Apache-2.0): pip-audit (PyPI only), osv-scanner (a Go binary to maintain on every host), Dependabot (GitHub repos only). Security: only package names + versions go to api.osv.dev; dist-info is read, never executed. Conclusion: a thin in-house layer over the public OSV API (no key), because we need multi-environment discovery + ownership + static advisories + visible source failures.

## Sources of truth
OSV (osv.dev), GHSA, CISA KEV, and official advisories registered by hand in `config/swscan.toml`. A new incident = one `[[advisory]]` entry.

## Facts that change
Environment locations are discovered from pyvenv.cfg; versions come from dist-info; fix thresholds live in config, not code.

## Agent fallback
No LLM here. Any future agent reading advisories must go through `gideon.agents.runner` and be registered in agent_uses.toml.

## What will change / when things break
OSV API change or outage: `ok=False`, rc=1, and the summary says "this does NOT mean no vulnerabilities"; never silent. Unmatched ownership = "personal". `venv-backups` is not scanned.
