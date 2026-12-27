# Test hygiene lint + doc default-value parity

> Mirrors the dev harness's `lib/testhygiene.py` / `lib/docdefaults.py` (design decision: copy its battle-tested hard gates). The originals total
> 2000+ lines after 7 adversarial review rounds -- defences piled on the harness's own historical "bookkeeping check helper" style. Gideon's `tests/`
> are plain `assert`/`pytest.raises` without that style, so **not ported wholesale**: only the **idea** of judging "is this a real problem" is
> taken, implemented as narrow rules fitting Gideon's actual test shapes. Logic only in `src/gideon/dev/testhygiene.py` / `docdefaults.py` (pure
> functions, zero IO); tests `tests/test_test_hygiene.py` / `test_doc_default_parity.py`.

## Why

- **Test hygiene**: the repo-root `conftest.py` installs the network seal for `tests/` and `services/` and gives every test a
  `tmp_path` state dir. New tests **can bypass this without noticing**: bare `os.environ[...]` edits (without
  `monkeypatch`, not guaranteed to be restored, leaking into later cases on the same worker), hard-coded absolute paths as write targets (no
  `tmp_path`, unaffected by `TMPDIR`, possibly writing into the real `~/.local/state/gideon`). Both are typical "well-meaning agent took a wrong
  turn" shapes, worth a static lint that goes red while the test is being written rather than after state is polluted.
- `test_test_hygiene.py` checks the socket and psql blocks directly. `services/test_outbound_seal.py` checks in the services subtree
  that SSH and similar commands are blocked before the process starts.
- **Doc default parity**: the lesson (quoted in the `docdefaults.py` docstring) -- "docs can say four different things without complaint; a parity
  lock can't". Gideon's docs are still small, but `--nudge-idle-min` defaulting to 20, `AgentTask.tools` defaulting to `none`, and file mode when
  `GIDEON_BACKLOG_STORE` is unset are restated across four docs (`docs/design/dispatch.md`, `docs/design/agents-usage.md`,
  `docs/features/agents-runner.md`, `docs/features/test-seal.md`), with **no mechanism reminding anyone to update them** when code defaults change.

## `testhygiene.py`: three static rules + two direct regression locks

**Positioning**: static AST shape checks, **not** a real run. It guards against **well-meaning agents going astray**, not adversaries; the
authoritative check is always a mutation test (`bin/gideon-dev mutate` or a manual edit).

1. `raw_env_mutations(src) -> list[int]`: line numbers of `os.environ[...] = …`, `os.environ.pop(...)`, `del os.environ[...]`, `os.putenv/unsetenv(...)`
   -- none go through `monkeypatch` and aren't guaranteed to be restored. Correct: `monkeypatch.setenv/delenv` (as `_isolated_test_env` in the root `conftest.py` does).
2. `hardcoded_write_paths(src) -> list[int]`: calls that really write to the filesystem with a **literal absolute path** (`open("/…", "w"/"a"/"x"/...)`,
   `Path("/…").write_text/write_bytes/mkdir(...)`, `os.makedirs("/…")`, `os.mkdir("/…")`, `tempfile.mkdtemp(dir="/…")`,
   `tempfile.NamedTemporaryFile(dir="/…")`). Covers both consequences: not using `tmp_path`/`TMPDIR` (leftovers, cross-test pollution) and the worse
   "the literal happens to be the real state dir / repo". **Only real write calls count**, ⛔ not "`/tmp/...` appearing in a string" -- many tests pass
   `/tmp/x` as a **command-line literal** to the function under test (e.g. `hooks.bash_pre_write(..., "echo x > /tmp/y")`) to test classification
   logic without ever writing.
3. `build_script_env_leaks_path(src) -> list[int]`: `subprocess.run/Popen` calls running `fleet.build_script(...)` whose `env=` spreads `os.environ`
   without an explicit `"PATH"` key -- similar binaries installed on the host (found by `command -v`) make probe results machine-dependent. Only this
   call shape counts. Narrow: it only fixes the `PATH` half; host absolute-path candidates in `fleet._PG_SERVER_DIRS` aren't affected by env, see
   `knowledge/gideon-dev/test-subprocess-env-spread-must-pin-path-too.md`.
4. All three support the escape hatch `# testhygiene: ok(<real reason>)` (same or previous line); the reason must be clear and is spot-checked.
5. **Network-seal regression locks** (direct calls, not AST) in `test_test_hygiene.py`:
   - assert `tests.outbound.BLOCKED_CMDS` is a superset of `{"ssh","scp","rsync","curl","wget","psql","claude","codex"}`;
   - actually create a `socket.socket()` to a non-loopback address and assert `OutboundBlocked` (locking the `guarded_connect` leg);
   - actually run `subprocess.Popen(["psql", ...])` against a unix socket outside the temp dir and assert `OutboundBlocked`.

### Known boundaries (deliberate)

- Only files under `tests/*.py` named `test_*` are scanned; `conftest.py` and `pgtmp.py` (fixture infrastructure that must touch real env / paths) aren't.
- `hardcoded_write_paths` only knows **named** call shapes; paths passed via variables (`p = "/tmp/x"; open(p, "w")`) aren't detected --
  **misses over false reds** (the lock is part of the full suite like any test).

## `docdefaults.py`: a hand-written registry with values read from code

A minimal version (dropping the original's mode mapping table, `.env.example` leg and content-addressed cache -- not needed at Gideon's doc size):

```python
class DefaultSpec(NamedTuple):
    name: str                      # registered key / concept name
    source: str                    # where the single source of truth lives (an exact path for humans, printed in errors)
    mention_tokens: tuple[str, ...]
    pointers: tuple[str, ...]      # naming the source of truth in the doc counts as pointing to it
    single_default: str | None     # read from code; no literal fallbacks in the registry
```

- `default_claim(line, spec) -> str | None`: a line containing both a mention token and the word for "default" (within `near_chars` either way) ->
  extract the claimed value (backticks / `KEY=value` / a following bare word). If no value can be extracted -> the next `pointer_window` lines
  must name one of `pointers`, otherwise "claims a default without an anchor".
- `scan_text(path, text, registry) -> list[Violation]`: runs `default_claim` per line; value mismatch with `single_default` -> `stale-default`;
  no value and no anchor -> `restated-default-without-pointer`.
- `build_registry()`: currently registers `AgentTask.tools` (dataclass field default of `gideon.agents.base.AgentTask`, read via `dataclasses.fields`),
  `--nudge-idle-min` (argparse default of `dispatch run/queue/start`, obtained via a real `build_parser().parse_args(...)`) and
  `GIDEON_BACKLOG_STORE` (the real outcome of `backlogdb.load_conf` with empty config). Before adding a new doc claim about a default, consider registering it here.
- Escape hatch: `<!-- docdefaults: ok(<real reason>) -->` on the line or the previous one.
- Scope: `docs/**/*.md` + `AGENTS.md` + `REVIEW_GUIDE.md`.

### Known boundaries

- Only **same-line** "default" + mention-token combinations (or, when no value can be extracted, anchors within `pointer_window` lines);
  restatements across paragraphs (e.g. a table ending "all of the above are defaults") aren't recognized -- **misses over false reds**.
- No `<mode> -> <value>` mapping leg -- Gideon has no such multi-tier config yet.
- The registry lists only keys confirmed to drift and actually restated in docs, not every env key (that's `envreg.py`'s job, which covers
  "does a new env key have deployment notes", not "are doc defaults right").

## Test seal and temporary environment

- `tests/outbound.py` blocks non-loopback connections and direct external commands; business exception handlers can't swallow it.
- `psql` is allowed to a temporary Unix socket; `PGHOSTADDR` / `PGSERVICE` overrides are blocked.
- Fixtures clear Git repo env vars and isolate state, PM2, account pool and mistake-book paths. PM2 uses fake `deploy._pm2_jlist` / `_restart_pm2`.
