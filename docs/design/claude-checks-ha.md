# ha-notes-read: required reading before changing Home Assistant (rusty only)

> Main page `docs/design/claude-checks.md` (install, what to do when missing / broken, commands); this page only covers this check's criterion and placement.

Before changing the home Home Assistant machines (HAOS / unRAID / Nginx Proxy Manager), this session must have read
`/homeassistant/AGENT_NOTES.md`, else exit 2; the block message gives the command that reads the notes. Signals and verb lists only in `checks.py`
(`needs_notes`); regression `tests/test_ha_notes_gate.py`.

- Blocked: the command has `10.0.1.252` / `.253` / `.4` (whole IP), `hassio@`, `/homeassistant`, `nginx_proxy`,
  `SUPERVISOR_TOKEN` or the root path `/config`, **and** is a modification.
- Allowed: reads; commands citing `AGENT_NOTES.md`; transcript unavailable / payload unreadable; the check itself errs (with a notice, see below).
- "Read" = the session transcript has a Bash command or Read path with that file name; mentions and echoed block messages don't count.
- Only the transcript given in the payload is scanned: a subagent's own read probably doesn't count (inferred, not tested).
- False positives: `/config` matches the root path only — a repo subdirectory named config doesn't count.

History: it lived on rusty, moved into the dev-harness repo as a symlink, then moved to this repo with the 8 items on the main page; old entries in rusty's two settings files are removed.
The old symlink `~/.claude/hooks/require-ha-notes-read` still points at the dev-harness repo with no settings referencing it; dev-harness should remove it.

**Install on the other three machines? (evaluated; no, rusty only)**: rough 30-day counts of real sessions by the criterion (including mentions):
rusty had 0 HA modification commands; the MacBook has several sessions changing HA; friday / server only have Gideon dispatch sessions, which use a separate config dir,
so `~/.claude` installs don't apply. Extending to the MacBook = a new block on Alex's interactive machine, his call.
