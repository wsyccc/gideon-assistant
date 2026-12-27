# fseventsd guard: root authorization and dev-harness handover (continued)

> Split from `fsevents-guard.md` (8KB page limit). Flow, notices and evaluation are there; this page covers installing / removing / checking the sudoers grant and the handover from the dev harness's monitor.

## Root grant (Alex reads it and installs it himself, once)

File `/etc/sudoers.d/gideon-fsevents` (0440 root:wheel); the command block matches `fsevents.INSTALL_CMDS` verbatim (tests compare):

```sh
T=$(mktemp) && cat > "$T" <<'EOF'
# Gideon fseventsd guard (bl-eb9f348c): passwordless ONLY for this exact command; any extra argument makes sudo ask for a password; any change needs Alex's approval
alex ALL=(root) NOPASSWD: /usr/bin/killall fseventsd
EOF
sudo visudo -cf "$T" && sudo install -m 0440 -o root -g wheel "$T" /etc/sudoers.d/gideon-fsevents; rc=$?; rm -f "$T"; test $rc -eq 0
```

(`mktemp` gives a new file only you can write; ⛔ no fixed `/tmp/…` path: validate and install open it twice, someone could plant other content in between. Root's group on macOS is `wheel`.)

- Read back: `sudo -n -l | grep -F '(root) NOPASSWD: /usr/bin/killall fseventsd'` (presence only); code `check` / `gate` is stricter: later sudoers entries override earlier ones,
  so the **last** entry in `sudo -n -l` that could permit killall must be exactly this one; any other NOPASSWD entry that could permit killall (wildcard / ALL) counts as "grant wider than agreed".
  ⛔ Don't judge with `sudo -l <command>`: alex has `(ALL) ALL`, so any command prints with rc 0.
- Remove: `sudo rm /etc/sudoers.d/gideon-fsevents` (gate then reports the grant isn't active and the guard only reminds).
- Exposure: any process running as alex can `sudo killall fseventsd` without Gideon (launchd restarts fseventsd at once; no data risk, file watching briefly rebuilt). Other process names or arguments need a password.
- Known and accepted: `killall` signals by name, hitting same-named processes of other users (none on a normal machine); a tiny window between the size recheck and the signal (a freshly started healthy instance killed = one more restart);
  the grant check doesn't parse sudoers `Defaults` (e.g. `!authenticate`, follow-up filed) — it only checks that the last entry that could permit killall is the agreed one.
- State dir `~/services/fseventsd-guard/`: `state.json` (consecutive count, claim, today's restart time, reminder dedup), `history.jsonl` (every restart / refusal / reminder), `guard.lock` (one flock; a rehearsal colliding with the timer exits).

## Registration

Notify categories `hosts.fsevents` / `hosts.fsevents.digest` in `config/notify.toml`, evidence path `~/services/fseventsd-guard`; timer `fseventsd-guard` in `config/services.toml`.

## Handover from the dev harness

The harness's `syshog` (`lib/autodevdispatch/syshog.py`) only monitors and DMs Alex "restart when idle"; **it never restarts itself** (no killall in its lib / scripts), so the two never both restart:
this one acts at 1GB × 3 ticks (about 6 minutes), the harness DMs only at its 4GB "danger line". After read-back on live, note that "dev-harness can stop its fseventsd monitor (the syshog watch + DM)" in progress.md / closing notes, and the main session tells the harness to stop it.
