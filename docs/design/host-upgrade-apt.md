# One-time authorization for server apt package upgrades (apt side of hosts.pkg_upgrade; option B, installed)

> Main design `docs/design/host-upgrade.md`; code `src/gideon/connectors/hostupgrade.py` (`_apt_upgrade` / `sudoers_text`).
> Why: upgrading packages from third-party repos (gh etc.) needs root, and `sudo -n` in dev sessions asks for a password, so every
> upgrade blocked on the owner. Touching sudoers is a security change: the owner approves the design and installs it; any later change
> to the authorization surface (new packages, new args) goes through the owner again.

## Current state

Server (Ubuntu noble): `unattended-upgrades` is on but Allowed-Origins covers only Ubuntu's own repos (noble / security / ESM); gh comes from
`cli.github.com` (apt origin = `gh`, codename = `stable`); Tailscale and Google Chrome are other third-party repos. The owner's account is in
the sudo group (`(ALL : ALL) ALL`) but needs a password.
Installed: `/etc/sudoers.d/gideon-apt-upgrade` (0440 root:root, size = len(`sudoers_text()`); unreadable to the user), and `sudo -n -l` lists
`(root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh`; every other command still needs a password.

## Option B (adopted)

**Option B: sudoers whitelist with verbatim argument matching.** The owner runs once on the server (visudo check first; a broken file
disables sudo entirely):

```sh
cat > /tmp/gideon-apt-upgrade <<'EOF'
# Gideon hosts.pkg_upgrade: passwordless ONLY for upgrading these installed packages; args must match exactly; any change needs Alex's approval
alex ALL=(root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh
EOF
sudo visudo -cf /tmp/gideon-apt-upgrade && sudo install -m 0440 -o root -g root /tmp/gideon-apt-upgrade /etc/sudoers.d/gideon-apt-upgrade && rm /tmp/gideon-apt-upgrade
sudo -n -l | grep -F '(root) NOPASSWD: /usr/bin/apt-get install --only-upgrade -y gh'   # readback: this line listed = active
```

- Never verify with `sudo -n -l <command>`: with `(ALL : ALL) ALL` it prints any command with rc 0, so it cannot prove passwordless access.
  The code check `hostupgrade._granted` is stricter: later sudoers rules override earlier ones, so the **last** entry in the full `sudo -n -l`
  list that may match this command (`ALL`, path / argument wildcards, `!` negation, runas ALL / group / comma lists all count) must be runas
  root, no options, tag exactly NOPASSWD, command verbatim = `apt_argv`; the grep above only checks presence. The server's sudo reads only
  local sudoers (no sudoers line in nsswitch, no LDAP / SSSD), so the list is the complete rule set.
- How "may match" is decided (directories / regexes / alias paths / digests / inherited options / splitting) over-counts per the sudo source;
  details and experiments in `docs/design/host-upgrade-sudoers.md`.

- File content = `hostupgrade.sudoers_text()` (the block above is reconciled verbatim by a test); whitelist = `APT_PACKAGES`; adding a package
  changes both and the owner reinstalls.
- Security surface: can only "upgrade the installed gh to the apt repo's candidate"; args match verbatim, so any other args / package needs a
  password; sudo's default env_reset blocks APT_CONFIG injection; the candidate comes from a root-only, signed repo list. `apt-get update` is
  not whitelisted (apt-daily refreshes daily).
- Residual surface (reviewed and accepted with option B): any process running as the user can run this command directly, bypassing
  Gideon's severity check / simulation; apt dependency resolution may install / upgrade / remove other packages (gh now has `Depends: git`, read back);
  the repo may refresh between simulation and the real run. A tightening proposal awaits the owner's decision: `docs/design/host-upgrade-apt-tighten.md`;
  changing the authorization surface is a new security change needing another reinstall.
- Gideon side: auto only within the same major (`_check_major`); before upgrading, `apt-get -s` simulates (no root) and sudo is skipped if
  anything besides this package would be installed / upgraded / removed / configured (Conf: other packages pending configuration would run
  their maintainer scripts as root) or the version != candidate; with the file present, `_granted` still has to confirm the entry is active
  (package added without reinstall / file modified -> "needs a human", the real sudo is never tried); versions are read back; dev-harness
  tasks can finish the same day and close with a receipt.
- dpkg triggers (gh upgrades run `Processing triggers for man-db`) run as root and are not listed by `apt-get -s`: they are part of the command;
  the receipt lists them as `triggers`, not unplanned.
- Pitfall: the needrestart apt hook may restart services using upgraded libraries; gh itself is not a library and is unaffected, but evaluate before adding
  other packages (especially libraries / docker.io).

## Option A (not adopted, kept for reference)

**Option A: let unattended-upgrades accept this repo.** The owner runs once:

```sh
echo 'Unattended-Upgrade::Origins-Pattern { "origin=gh,codename=stable"; };' | sudo tee /etc/apt/apt.conf.d/52gideon-third-party
```

- Pro: Gideon holds no sudo at all; minor versions upgrade daily via apt-daily-upgrade (around 06:00 UTC + random delay).
- Con: gh's stable repo also ships major versions -> needs an extra `/etc/apt/preferences.d/` pin to keep "ask on major"; upgrade timing is not
  driven by the task (usually not yet upgraded when the task arrives; readback waits a day); whether / why it upgraded is only in
  `/var/log/unattended-upgrades/`.

## Decision record

- Options A / B were presented with the residual surface above; **option B was chosen** and installed. Readback: `sudo -n -l` lists the gh
  line, `sudo -n` on that exact command returns rc 0, `sudo -n true` still needs a password. Because `sudo -n -l <command>` cannot prove
  passwordless access, readback is the code check `_granted` + the grep above. A real executor run on the server succeeded (already).
- Changing the authorization surface (`APT_PACKAGES` / `apt_argv`) is a new security change; until reinstalled, `_granted` -> "needs a human".

## Existing options considered

Candidates: (1) the owner runs every upgrade by hand (status quo); (2) unattended-upgrades accepting the third-party repo (option A);
(3) verbatim sudoers whitelist + Gideon code for severity / readback (option B); (4) passwordless `apt-get` entirely (rejected: equals root).
Maintenance: unattended-upgrades / sudo are maintained by Ubuntu; licenses GPL / ISC, no new dependencies. Security: A gives Gideon no sudo but
majors need an extra apt pin; B allows exactly one verbatim command, with an `apt-get -s` simulation confirming only this package and the same
major. Decision: option B (system tooling, smallest surface, all checks in code); A remains the fallback if no sudo should be granted.

## Sources of truth

Authorization = whether `/etc/sudoers.d/gideon-apt-upgrade` exists on the server (`SUDOERS_FILE`) + `grant_line(pkg)` present in the full
`sudo -n -l` list (`_granted`); whitelist = `APT_PACKAGES`.

## Derived facts

Candidate versions are read fresh from `apt-cache policy` each time, and `apt-get -s` confirms the version matches; major = first numeric
component of the Debian version with epoch stripped (`deb_major`).

## Agent fallback

No LLM; when a human is needed the code returns "needs a human (server sudo)" with the exact command.

## What may change / failure handling

- Adding a package: add to `APT_PACKAGES` -> the file content on this page is updated along with the test -> the owner reinstalls once.
- Authorization readback mismatch / sudo refused (file deleted, package added without reinstall, args mismatch): code returns "needs a human"
  with the command to run by hand; no retry.
