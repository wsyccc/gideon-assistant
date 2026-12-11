# swscan pin detection: do other packages' constraints block the fix?

> Before `swscan --fix` (`src/gideon/dev/swscan_fix.py::requirements_on / pinned_by / _caps / upgrade_target`) upgrades
> a high-severity package, it reads other packages' `Requires-Dist` on it in the same env: constraints that block the
> fixed version make it report-only; otherwise it runs `pip install -U` carrying those constraints.
> Overview `swscan.md`; tests `tests/test_swscan_fix.py`.

## Rules

- With a known fixed version, pinned only if a constraint excludes the fixed version and everything after it (PEP 440). Lower bounds (`>=`, `>`, a single `!=`) are always satisfiable by a newer version, so they do not pin.
- Without a known fixed version, conservative: any `==` / `<=` / `<` / `~=` upper bound counts as pinned.
- pip ignores installed packages' constraints, so the target string carries every applicable constraint (with pymongo needing `dnspython<3.0.0,>=2.7.0`, a bare `-U` pulls 3.x and pip check then rolls it back).
- Which constraints count: markers are evaluated with `packaging` (reused, already in the venv) for the target env (platform = local host, `python_version` from the env's `lib/pythonX.Y`); non-applicable ones neither pin nor enter the pip target. Constraints under `extra == "x"` (also reversed `"x" == extra`) count, since pip check ignores extras, unless every other dep of that extra is absent (the extra cannot be in use). `python_full_version` comes from the env's pyvenv.cfg / pyenv path (pre-releases kept); unreadable, or a marker using `implementation_version`, conservatively applies; unparseable markers apply. `~=V` splits into a lower bound + `==prefix.*` and only the prefix half is checked (fixed in 2.9.2, `~=2.9.3` does not pin); a `==X.*` range entirely newer than the fix (fixed in 2.8.9, `~=2.9.3` / `==3.*`) does not pin either.

## Why conservative

Over-detecting a pin only means no automatic upgrade this time; under-detecting can break an app, and since pip check ignores extras the breakage would go unreported.
Known gap: for a PyPy-style target env, `implementation_name` is still the scanner's own.
