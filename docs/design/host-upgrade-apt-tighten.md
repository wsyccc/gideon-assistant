# Tightening server's passwordless apt grant: proposal (awaiting Alex's decision)

> The current grant is in `docs/design/host-upgrade-apt.md` (option B). Changing it needs Alex's decision and Alex installs it;
> **until then neither code nor sudoers change**.

## The problem now

The entry `apt-get install --only-upgrade -y gh` lets any process running as alex bypass Gideon:

- upgrade gh to any version in the source, **including a new major** (Gideon's level check cannot stop a direct run);
- while resolving, apt may install new dependencies, upgrade some and remove packages (`-y` agrees for you);
- via Gideon: the source can refresh between simulation and install, so another version may be installed.

Still only gh from a signed source with its declared dependencies; the arguments are fixed.

## Read-only checks (server)

- sudo 1.9.15p5, apt 2.8.4; `sudo -n -l` shows only that one passwordless entry; installed gh = candidate.
- gh (cli.github.com) now has `Depends: git`; the installed git satisfies it, so upgrading gh does not touch it today.
- The C line below passes `visudo -cf -` and `cvtsudoers` prints it unchanged; the same regex with `grep -E` matches `gh=2.x`,
  and not `gh=3.0.0`, no version, Ubuntu's `2.45.0-1ubuntu0.3`, or extra arguments. **Real sudo matching can only be verified
  after installing** (the two readback lines below).

## Options

| | Approach | Blocks | Remaining / cost |
| --- | --- | --- | --- |
| **C (recommended)** | allow only apt-get with "pinned version, 2.x only, no removals, no recommends" | no new major or removals even when run directly; installs the simulated version | new dependencies of a new gh may still be installed / upgraded; gh 3.x needs the entry reinstalled |
| D | root-owned wrapper that simulates and checks the version before installing | direct runs also pass the "gh only" check | another script running as root; Alex installs every change |
| A | switch to unattended-upgrades, drop passwordless | alex has no passwordless at all | needs a version pin; upgrade time not set by dispatch |
| keep | B as is | — | the three risks above |

C: one sudoers line blocks major versions and removals without a self-written root script.

## If C is chosen, Alex runs on server

```sh
cat > /tmp/gideon-apt-upgrade <<'EOF'
# Gideon hosts.pkg_upgrade: passwordless ONLY gh 2.x upgrade, pinned version, never removes; any change needs Alex's approval
alex ALL=(root) NOPASSWD: /usr/bin/apt-get ^install --only-upgrade --no-remove --no-install-recommends -y gh=2\.[0-9]+\.[0-9]+$
EOF
sudo visudo -cf /tmp/gideon-apt-upgrade && sudo install -m 0440 -o root -g root /tmp/gideon-apt-upgrade /etc/sudoers.d/gideon-apt-upgrade && rm /tmp/gideon-apt-upgrade
sudo -k; sudo -n /usr/bin/apt-get install --only-upgrade --no-remove --no-install-recommends -y gh=$(dpkg-query -W -f='${Version}' gh)   # should succeed, no change
sudo -k; sudo -n /usr/bin/apt-get install --only-upgrade --no-remove --no-install-recommends -y gh=3.0.0   # should answer "a password is required"
```

Between installing the entry and updating the code, `_granted` does not match → a real upgrade answers "needs a human".

## Changes after the decision (not done)

- `apt_argv(pkg, version)` adds the two flags and `gh=<candidate>`; the allowlist records each package's allowed major, and
  `sudoers_text()` / `grant_line` emit the regex line.
- `_granted` expects this regex entry verbatim; a major beyond the allowed one → "needs a human".
- `apt-get -s` simulates with the same arguments; if the pinned version vanished after a refresh (`Version … was not found`,
  nothing touched) = untouched (failed), not unknown.
- Tests lock the above; update the security section and decision record of the main page and merge this page back.

Choosing D / A means another implementation and these commands are void.

## Existing options evaluated

C uses sudo's argument regex (1.9.10+) plus apt's `--no-remove` / `--no-install-recommends` / `pkg=version`; D a custom wrapper;
A Ubuntu's unattended-upgrades. All updated by Ubuntu; ISC / GPL, no new dependency; security as in the table (D adds root code,
A grants nothing). Conclusion: C — all system built-ins, one entry line and its readback expectation.

## Truth, derivation, fallback

- Grant truth: `/etc/sudoers.d/gideon-apt-upgrade` on server and the full `sudo -n -l` list (`_granted` reads it before every
  upgrade); gh versions and dependencies: `apt-cache policy` / `apt-cache show`. This page is one-off decision material; merge
  back into the main page and delete afterwards.
- Versions are read live. The allowed major is part of the grant and is not derived from the source: at 3.x the readback
  mismatches → "needs a human". No model involved.

## What may change / what to do on errors

- A sudo upgrade changing regex matching or `-l` printing: `_granted` mismatches → "needs a human", nothing is allowed.
- More packages: one regex line and allowed major each, reinstalled after Alex's approval.
- Broken install: `visudo -cf` failing means nothing is installed; to revert, reinstall option B's entry.
