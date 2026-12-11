+++
id = "test-hygiene"
title = "Test hygiene lint + doc default parity"
summary = "Pure functions scan tests/*.py for hand-written traps (bare env edits, hard-coded write paths, build_script subprocesses without a pinned PATH) + directly lock the socket/psql legs of the network seal; docs <-> code default-value parity."
expert = "gideon-dev"
paths = ["src/gideon/dev/testhygiene.py", "src/gideon/dev/docdefaults.py"]
design = ["docs/design/test-hygiene.md"]
tests = ["tests/test_test_hygiene.py", "tests/test_doc_default_parity.py"]
+++
- Criteria live only in `testhygiene.py` / `docdefaults.py` (pure functions, zero IO, static AST/regex shape checks) -- **not** a real run;
  the authoritative check is always a mutation test (`bin/gideon-dev mutate` or a manual edit).
- `testhygiene`: bare `os.environ[...]=`/`.pop(...)`/`del` without `monkeypatch` (not guaranteed to be restored); hard-coded absolute paths
  as write targets (use `tmp_path`, ⛔ may write into the real state dir) -- only real write calls count, not incidental `/tmp/...`
  literals in strings (many tests pass them as CLI arguments and never write); subprocesses running `fleet.build_script(...)` whose
  `env` expands `os.environ` without explicitly pinning `PATH` (similar binaries installed on the host make probe results machine-dependent; only the
  `build_script(...)` call shape counts). The socket/psql legs of the network seal are exercised for real in
  `test_test_hygiene.py`, so breaking those two legs in `conftest.py` blows up in this one file.
- `docdefaults`: a hand-written registry (`DefaultSpec`) whose `single_default` is always **read from code** (`dataclasses.fields`,
  a real `build_parser().parse_args(...)`, a real call to the decision function); copying literals into the registry as a fallback is forbidden. Any "default X" in docs
  needs a single-source anchor and goes red if it disagrees with code. When adding a "the default is X" sentence to docs, check whether it belongs in `build_registry()`.
- Residual false positives on either side use their own escape-hatch comments (the reason must be real; spot-checked):
  `# testhygiene: ok(<reason>)` / `<!-- docdefaults: ok(<reason>) -->`.
