# server apt authorization readback: proving passwordless sudo really works from `sudo -n -l` (hosts.pkg_upgrade)

> Split out of `docs/design/host-upgrade-apt.md` (which covers option B itself). Code: `_granted` / `_cmd_may_match` / `_shape` in
> `src/gideon/connectors/hostupgrade.py`; tests `tests/test_hostupgrade.py::test_apt_grant_*`.

## Criterion

Later sudoers rules override earlier ones: the **last** entry in the full `sudo -n -l` list that may match `apt_argv(pkg)` must be runas root,
no options, tag exactly NOPASSWD, and the command verbatim = `apt_argv`. "May match" follows sudo 1.9.15p5 (installed on the server)
`match_command.c` / `fmtsudoers.c` and over-counts on purpose: over-counting is only more conservative ("needs a human"); under-counting
would let `sudo -n` with a cached credential bypass a password rule added later.

- Directory rules (ending in `/` = any command **directly** in that directory, arguments ignored; neither build variant includes
  subdirectories, so `/usr/` does not count): rule dir = the command's dir, compared as-is or after realpath (usrmerge: `/bin/` is `/usr/bin/`);
  wildcards count.
- Regexes (command or args starting with `^`, 1.9.10+) always count. File rules compare the file name only (sudo also compares resolved
  parent dir and inode; `/bin/apt-get` is the same file); bracketed args (C fnmatch `[^...]`, which Python doesn't support) count.
  Pseudo-commands `sudoedit` / `list` don't count.
- A digest before the command (`sha256:...`) is stripped first; options (`CWD=` `TIMEOUT=` ...) and tags are printed only when they change and
  carry forward on the same line; our entry inheriting any option does not count.
- Variable-length options (`CWD=` `CHROOT=` ...) are printed raw with %s, so `CWD=/srv/a\ /b` prints as `CWD=/srv/a /b` and the command start is
  ambiguous -> the whole segment may match; only `TIMEOUT=` `NOTBEFORE=` `NOTAFTER=` (fixed-length values) are parsed normally.

## Splitting segments (pitfalls found in review)

- runas appears only at line start (a runas change starts a new line, display.c); after removing it, split on **every** comma -- never merge
  pieces to protect `\,` / parentheses, since merging can hide the next command (`[)]*` and even counts of backslashes defeat bracket /
  escape protection).
- Mis-split fragments are caught by "unparseable": contains a backslash (1.9.15p5 does not escape backslashes, so `a\\b` prints as `a\b`, and a
  trailing `\\` looks like `\,`), a bare `:` / `=` (sudo escapes `: , = #` in non-regex commands, so a bare one means misalignment), or anything
  not starting with `/` -> may match; after such a fragment or a regex (printed raw; commas split it into command-like pieces), the rest of the
  line's runas / options / tags are not trusted.
- `sudo -l` does not wrap lines when writing to a pipe (display.c: cols = 0 when stdout is a FIFO; verified on the server: with `COLUMNS=40` a pty
  wraps, a pipe doesn't), so one grant = one line.

## Testing without touching the real sudoers

Validate a hypothetical rule with `/usr/sbin/visudo -cf <file>`, print it with `cvtsudoers -f sudoers <file>` (runs without root; same
`sudoers_format_cmndspec` as `sudo -l`), replace `<user> ALL = ` with a 4-space indent, append it to the real `sudo -n -l` output and feed it to
`_granted`.

## Known over-blocking / gaps (backlog)

- An unrelated later rule containing a `\:` escape or `CWD=` also blocks (returns "needs a human").
- `setenv` / `!env_reset` / `env_keep` containing `APT_` in the Defaults section are not checked (pre-existing).
