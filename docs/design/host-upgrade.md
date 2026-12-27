# Upgrading installed packages on hosts (hosts.pkg_upgrade)

> Feature card `docs/features/host-upgrade.md`; code `src/gideon/connectors/hostupgrade.py` (decision logic) + `src/gideon/node/brew_upgrade.py` (runs on rusty).

## Why

Upgrade tasks used to carry an outdated note ("brew over ssh on rusty hangs; only the owner can run it in a GUI terminal") and agents blocked
on the owner, while `ssh rusty brew upgrade gh` worked first try (the hang was specific to an old macOS point release). On the server, apt
upgrades of third-party packages need root and `sudo -n` asks for a password, so every upgrade blocked on the owner.

=> Code decides "can it run over ssh / does it need a human": every upgrade first runs for real through `hosts.pkg_upgrade`; the owner is
involved only when it returns "needs a human".

## Rules (the code is the source of truth)

| Situation | Result |
| --- | --- |
| brew on rusty / mac | Upgrade directly over ssh (mac in the local shell); never assume "needs a GUI terminal" |
| A real keychain error (`User interaction is not allowed` etc.), `sudo:` asking for a password (cask installing a pkg), `Operation not permitted` under `/Applications/` (GUI authorization) | `needs_human`: the owner runs the same command in a GUI terminal / terminal on that host |
| On timeout, a sandbox extraction (`sandbox_operation.rb`) among this brew run's descendants has been alive >= `HANG_SECS` (5 min) | `needs_human` (hang): killtree <this brew's pid>, then hand to the owner's GUI terminal |
| Other failures (rc != 0, formula not at target, network) | Report rc / log as-is; never suggest a GUI terminal |
| Cross-major | Not upgraded without `allow_major=true` (design decision: minor auto, major asks the owner) |
| While dev-harness is awake, the target or a dependency upgraded / newly installed along is node / node@N / pm2 | Not upgraded; handed back to dev-harness (the pm2 daemon is shared). Once it is dormant this is allowed and judged by the other rows (node / pm2 ownership section of `host-upgrade-deps.md`) |
| target given and installed >= target | `already`, untouched (often upgraded by another path before the task arrives) |
| Target or an outdated dependency listed in `config/swscan.toml [[brew.busy]]` (colima / docker / tmux ...) is in use | Not upgraded; retry with a new request_id when idle |
| An outdated dependency `brew upgrade` would pull along crosses a major / is pinned / formula older than installed / needs a source build (apt: `apt-get -s` shows other packages installed / upgraded / removed / configured) | Not upgraded (apt / source builds go to a human); `allow_major` only covers the target; dependencies judged by the in-use keg (`host-upgrade-deps.md`) |
| Another brew already running on rusty; fresh read differs from plan; apt simulation version != candidate | Nothing done (failed); retry with a new request_id to re-plan |
| Unclear result (timeout, readback not at target, version reached but brew still finishing on timeout, version reached but rc != 0, readback crossed an unapproved major, apt run touched other packages) | unknown; hold host + package, further calls return "needs a human" (`host-upgrade-held.md`) |
| Installed list changed across plan's `brew update` (`update_changed`) / plan disconnected or timed out after connecting | Not upgraded; unknown + whole-host rusty brew hold, "needs a human" for the owner to check (`host-upgrade-brew-run.md`) |

Criteria: `hostupgrade.HUMAN_SIGNS` / `needs_human` / `_busy_why` (same in-use check as swscan) / `_check_major`. mac is not in runs_on
(the laptop has no ssh path; mac upgrades belong to dev-harness's own sessions), but the rules are the same: non-GUI sessions can run brew,
and only the errors above go to a human.

## Flow

- **rusty**: `plan` (installed version from the in-use keg behind `opt/<pkg>` -> no other brew running -> `brew update` (no migration,
  installed list checked before/after) -> outdated list + dependencies upgraded / installed along (`host-upgrade-deps.md`) -> in-use check)
  -> severity on the server -> `apply` (`brew upgrade` only if the fresh read matches the plan, nothing in use, and no other brew right
  before launch; no kill on timeout) -> verify via `read`. Process, budget, hang and log details: `host-upgrade-brew-run.md`. A tiny
  window remains between the fresh read and the upgrade (brew cannot lock formula versions); a readback crossing a major is recorded as unknown.
- **server**: `dpkg-query` installed version -> `apt-cache policy` candidate -> severity -> `apt-get -s` simulation (no root) touches only
  this package at the candidate version -> whitelist + sudoers file present + the exact passwordless command really listed by `sudo -n -l`
  (`_granted`) -> `sudo -n apt-get install --only-upgrade -y <pkg>`; sudo refusing or the dpkg lock unavailable with nothing changed = failed;
  other packages seen as `Unpacking / Setting up / Removing` in the real run are recorded as `extra` (the repo may refresh after the
  simulation), `Processing triggers for` as `triggers` (part of the command, not unplanned); verify reads back with `dpkg-query` and compares
  with `dpkg --compare-versions`; any `extra` -> unknown.
- Return / readback fields: the `hosts.pkg_upgrade` section of usage card `docs/usage/gideon-hosts.md`; `next` in the receipt's verify is the
  session's next step.
- dev-harness upgrade-watch tasks pass `target=<target>` and request_id `upg-<ticket>`; on success, send the `upgrade-handoff notify` receipt.

## server apt authorization (option B, installed)

Options A / B and the one-time command the owner runs: `docs/design/host-upgrade-apt.md`. sudoers file missing -> sudo is not called; return
"needs a human (server sudo)" with the exact command. File present but the passwordless entry in `sudo -n -l` does not match (package added
to the whitelist without reinstalling) -> also "needs a human"; the real upgrade sudo is never attempted.

## Off-the-shelf evaluation

(1) Run by hand (every task stalls); (2) dev-harness's upgrade task flow (rules + asking the owner to run sudo; not a reusable executor);
(3) unattended-upgrades (apt option A, host-upgrade-apt.md); (4) swscan's `swscan_brew.apply_brew` (batch state machine, wrong shape for
per-package calls). All tools are upstream-maintained system tools (BSD-2 / GPL), no new dependencies, no ports or credentials.
Conclusion: build a thin custom layer reusing swscan's `swscan_brew.bkey / bmajor` and `[[brew.busy]]` for brew and dpkg's version comparison for
apt; it only adds "run for real, decide human-or-not from real errors, read back". apt authorization uses option B (verbatim whitelist).

## Source of truth

Installed versions: rusty `brew list --formula|--cask --versions`, server `dpkg-query -W`; versions to install: `brew outdated --json=v2`
(after `brew update`) / the `apt-cache policy` Candidate. Needs-a-human criteria live only in `HUMAN_SIGNS`. If a future macOS / Homebrew
reintroduces non-GUI restrictions, `needs_human` hands off based on the real error; no doc needs updating.

## Derived facts

Target versions are not hard-coded: the task gives target, otherwise the latest formula / candidate; major = first numeric component
(Debian epoch stripped); the brew path is the first existing one in `BINS`; with multiple versions installed, the largest `bkey` wins.

## Agent fallback

No LLM here; all decisions are code. The session (LLM) just follows the receipt's `next`: succeeded -> receipt; starts with "needs a human"
-> block for the owner; otherwise -> report as-is.

## What may change / failure handling

- New "really needs a human" error shapes: add to `HUMAN_SIGNS` with tests; never add a prose note like "host X needs a GUI terminal".
- More packages need passwordless upgrades on the server: extend `APT_PACKAGES` and have the owner reinstall the sudoers file (option B).
- brew timeout (still running): not killed; the receipt carries `running` and the log path; read back a few minutes later, never rerun.
