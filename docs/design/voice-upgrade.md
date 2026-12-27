# Daily upgrade check for the speech engine

friday checks nightly for new versions of `mlx-audio` (PyPI) and the OmniVoice weights (Hugging Face): if any, it installs a separate copy alongside and switches only after the smoke test passes,
else keeps the old one and tells Alex; major versions are asked first. The engine: `voice-engine.md`, the recording library: `voice-speak.md`.

<!-- flowgraph:voice-upgrade -->
```mermaid
graph TD
    START --> check
    ask -.-> build
    ask -.->|done| finish
    build -.-> fail
    build -.->|ok| smoke
    check -.-> ask
    check -.-> build
    check -.->|done| finish
    fail --> finish
    finish --> END
    smoke -.-> fail
    smoke -.->|ok| switch
    switch -.-> fail
    switch -.->|ok| finish
```

## Commands

```bash
bin/gideon-voice upgrade --check                 # look only: current version, what can be installed, what needs asking
bin/gideon-voice upgrade                         # do it once now
bin/gideon-voice upgrade --allow mlx-audio-0.7   # an approved major version (the dispatched run after 「做」 on the decision card)
bin/gideon-voice upgrade --retry                 # retry versions given up on
bin/gideon-voice rollback                        # back to the previous install; the dropped version is not auto-installed again (only --retry lifts it)
```

Schedule: `voice-upgrade` in `config/services.toml` (friday launchd, hourly tick `upgrade --scheduled`; once a day,
inside `config/voice.toml [upgrade].window`; a whole missed day is made up on the next tick).

## Rules (all in code)

- **Which versions count**: final releases, no release file yanked, published at least `min_age_days` days. Weight repo changes to README only are not a new version.
  Only the newest version is tried: if it fails, wait for the next one, no intermediate version.
- **Major**: mlx-audio major changes, or minor changes in 0.x; the weight repo's file list or model type changes (upstream omitting the type counts). Only a backlog item + one "做 / 不做" (do / don't)
  card (`notify.owner_decide`, via ssh to server), asked once per major; 「做」 enqueues and dispatch runs `--allow`. Same-day minors are still installed.
- **Separate install**: `engines/<new tag>/` (tag = `omni-<mlx-audio>-<8 chars of weights>`). Dependencies are first installed from the in-use `requirements.txt`, then only mlx-audio is upgraded; the networked pip
  does not load site (installed packages' startup code doesn't run), all other new-environment Python steps run in the offline sandbox; `pip check` reconciles, the freeze result is kept in the new engine dir; identical weights are hard-linked, changed ones downloaded and verified (sha256 for large files, git blob for small).
  The Whisper version is unchanged.
- **Smoke test**: selftest (tag allowlist, offline) → synthesize one sentence in the default voice and verify it → peak memory ≤ `max_peak_gb`, no leftover processes →
  verify the same audio against another sentence, which must fail (guards against a new verifier passing anything).
- **Failure**: delete that install, the old one stays. A problem of the new version itself (selftest / verification / process error / memory over) is given up at once; install failure, tight memory, timeout,
  NAS unreachable etc. are retried another day and given up after `max_attempts`. If the in-use version also fails now, treat it as temporary. Giving up tells Alex once.
  If mlx-audio and weights are both new and fail together, they are tried separately the next day.
- **Switch**: first record the new tag in the NAS `voice/engine.tag` and read back (no switch if it can't), then swap the `current` symlink atomically. Other machines look up the recording library
  by this marker, not `[engine].tag` in their own repo, so old recordings stop hitting at once. A mismatched marker is corrected by the hourly tick.
- **Version record**: `current/engine.json` (tag, mlx, mlx_audio, model and verifier revisions, dependency list checksum, which install it came from);
  the recording library is isolated by tag and also stores mlx_audio / model_revision.
- **Pins in the repo** are the install baseline, upgrades are not written back. When the in-use one was auto-installed and the pin unchanged, `bin/gideon-voice install` only repairs, never swaps;
  it swaps when the pin changed.
- Disk: keep in use, previous and the repo-pinned install; older auto-installed engines are deleted (identical weights are hard links).

State in `upgrade.json` in the engine dir (given-up versions, asked majors, unsent notices); if unreadable the whole run stops, not treated as empty.
Upstream unreachable 3 days in a row tells Alex once. No checks or installs while `disable`d.

## Off-the-shelf evaluation

- Candidates: (1) `pip install -U` in place; (2) Renovate / Dependabot PRs for the repo pins; (3) separate install + smoke test + atomic switch in this repo.
- Maintenance: (3) reuses `install` / `engine.synth` / decision cards; (2) is another service and can't watch Hugging Face weights.
- License: only public PyPI / Hugging Face APIs, no new dependency.
- Security: new code is installed and run on friday, so only versions published for a few days, wheels only, import and synthesis in the offline sandbox; pip itself goes online.
- Conclusion: build it — (1) leaves no old version to fall back to; (2) does not smoke-test or switch on the engine machine.

## Source of truth and periodic checks

The in-use version is friday's `current/engine.json`, other machines read the NAS `voice/engine.tag`; upstream is PyPI / Hugging Face, checked daily.

## Deriving changing facts

Versions, publish times and weight file lists are queried each time, never cached. "Major" follows version-number rules, not a hard-coded current value.

## Agent fallback

No model: whether to install or switch is all code; failing keeps the old version and tells Alex.

## What may change / failure handling

- mlx-audio changes its API: `worker.py` breaks → smoke test fails → old version kept, the notice carries the reason; code changes go through the backlog.
- The smoke test speaks one sentence: worse timbre or tone can't be heard; `rollback` if noticed.
- Whisper weights and other direct dependencies are not auto-upgraded (change the repo pin by hand).
- New friday or rebuilt external disk: `install` restores the repo pin, upgraded again the next night.
