# Three "open a Claude session" entry points on the MacBook

In Raycast on the MacBook: `cc:mac`, `cc:server`, `cc:rusty`. Takes over the same-named dev-harness entries **without depending on its repo or environment**.
Code `src/gideon/ccopen/`, entry `services/cc_open/`, config `config/cc_open.toml`. Runs on the MacBook (host=mac, clicked by a person, not scheduled).

## Usage

| Entry | Opens on | Form |
| --- | --- | --- |
| `cc:mac [label] [account] [dir]` | the MacBook itself | claude runs directly in a Rex tab (no tmux); closing the page stops it, the same label resumes the conversation |
| `cc:server …` | server | persistent `tmux -L agent` session; survives a closed lid / lost network, reconnects automatically |
| `cc:rusty …` | rusty (ssh alias with ProxyJump) | same |

- **Label** = session key (`ws-<label>`): same name reattaches, a new name opens another, empty = `main`. Only `[A-Za-z0-9_-]` is kept.
- **Account**: default 「自动」 (auto) = the pool's `pick_owner_session` (most headroom first); `claude_all` / `claude` can be named (`account_env`).
- **Directory**: default **`~/cc`** (created if missing; previously the dev-harness repo). The third field takes another (`~/…`, absolute, or relative to home); change the default via
  `default_dir` in `config/cc_open.toml`. A label remembers its last directory; a new directory = a new conversation.
- Only one page per label on this machine (a second one says it is already open).
- Closing the tab (or detaching in tmux): if no other page is connected the remote session is closed and the last screen is saved to `~/.claude/cc-pane-snapshots/ws-<label>.last.txt` (on the target);
  the same label later resumes with `--resume`. A lost network / closed lid does not close the session.
- The original's "all-digit label → pull the Lark task card / share-link" is a company feature and was **not carried over**. `cc:ls`, `server`, `rusty`, `pod:*` are out of scope and unchanged.

## Flow (graph `cc-open`, run by the process inside the tab)

<!-- flowgraph:cc-open -->
```mermaid
graph TD
    START --> probe
    account -.-> fail
    account -.-> start
    attach -.-> fail
    attach -.->|changed| probe
    attach -.->|done| END
    attach -.->|down| wait
    fail --> END
    launch -.-> fail
    launch -.->|done| END
    probe -.-> account
    probe -.-> fail
    probe -.->|down| wait
    probe -.->|live| attach
    start -.-> attach
    start -.-> fail
    start -.->|changed| probe
    start -.->|down| wait
    start -.->|local| launch
    wait --> probe
```

- Session alive → attach directly, **without asking the pool** (it is already logged in), so it can be reattached even when the pool is unreachable.
- Starting a process (new / resuming a closed conversation) → the pool must answer; no answer / account not logged in / credentials not delivered to that host / token file missing or empty → stop at `fail`,
  print the reason, close on Enter. ⛔ Never guess an account locally, ⛔ never open a session that isn't logged in.
- Reconnecting keeps trying only for sessions that "were connected once" (a local mark on ssh auth success, or surviving 45 s); one never connected errors after 3 tries, no endless spinning.
  A disconnect during session start also goes back to `probe` to see whether it started.
- The marker check and attach happen in one step inside the target's tmux (`if-shell`): if the session was replaced by another start after probing → back to `probe` (`changed`), no wrong attach.
- Starting takes a lock on the target and re-checks: state changed by another page since probing (opened then closed) → back to `probe` (`changed`); an old session id never overwrites a new record.

## Account choice and login

- This is **a person's own interactive session**, not a Gideon model call, so it does not go through `runner` (the pool's `pick_owner_session` exists for it).
- Everything about accounts belongs to the pool (rule `safety.agent-via-runner`). The MacBook holds no pool key and asks through `broker_ssh` (server): it `ssh`es over and calls `poolclient` with that machine's
  `bin/gideon-python`. ⛔ The key is never copied to the MacBook.
- The reply carries only the config directory and the **token file path** (the pool's fleet-push already delivered it to each host); the token is read into claude's environment on the target only, never into command lines,
  the MacBook, logs or state files. Inherited `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` etc. are cleared. The default directory `~/.claude` does not set `CLAUDE_CONFIG_DIR` explicitly (judged on the target); if the resume record can't be written, the just-started session is torn down and not opened.
- **Local exception (`cc:mac`)**: if that config directory's own claude.ai login is still valid and its email is the account the pool picked (`claude auth status`, status only,
  no credential reads) → use it, Remote Control works; otherwise use the pool token. `server` / `rusty` always use the token (a setup-token **does not support
  Remote Control**; a tmux session cannot read the keychain).
- A conversation stays on the account that opened it (its files live in that account's directory): naming another account on reattach has no effect, use another label.
- Target state `~/.local/state/gideon/cc_open/<label>.json` (session id, account, directory; labels with capitals get `lowercase+capital positions` as filename,
  so `Foo` / `foo` don't collide). A conversation from a directory change / new open that **never had a message** (e.g. failed to start) does not replace the previous one that did: leave the directory empty or give the old one to resume it.

## Cleanup when the tab closes

Rex sends SIGHUP on close and kills about 0.2 s later, too short for the in-page process to finish an ssh. So **before** starting a remote session a detached `reap` process
(its own session group) is started: once the in-page process is gone it closes the session on the target. It recognizes only that start's session (tmux user option `@cc_gen`; a new marker once creation is confirmed, timeouts and retries reuse it and start no extra watchdog), never touching a later
same-named session; a session without a marker (a hand-made one with the same name) can be attached but is not touched on close; "any other client?" and closing happen in one step on the tmux server
(`if-shell`); if the screen can't be saved the session is kept; from marker check to close it holds the session-start lock (an in-flight start finishes first). If it can't see the session / connect, it keeps watching and gives up keeping after 60 s;
if other clients are attached it stops there (that page may only be temporarily offline, ⛔ don't use that to close it). Results go to
MacBook `~/.local/state/gideon/cc_open/close.log`.

## Install / move / revert

```bash
cd ~/Personal/Gideon && git pull --ff-only
bin/gideon-python services/cc_open/install.py                        # back up the old entries, then symlink this repo's
bin/gideon-python services/cc_open/install.py --restore <backup-dir>   # revert
```
Rerunning after a half-done install still leaves all three originals in the new backup (it alone can revert everything). Install / revert hold the script directory exclusively (a concurrent second one queues), temp names are fresh each time; a backup records which directory it is for: no borrowing originals across directories, no restoring into a different one.
Raycast already has `~/.raycast-scripts` registered, so nothing to click in the UI. The MacBook clone does not pull automatically; pull by hand after code changes.
Prerequisites: Rex installed on the MacBook; key-based `ssh server-remote` and `ssh rusty`; claude, tmux (remote) and the pool-delivered token on the target.

## Existing options evaluated

- Candidates: (1) port the dev-harness scripts as is (Warp tab config + generated long zsh strings); (2) Rex's own remote hosts (`rex hosts`, sessions live in a remote Rex service);
  (3) this page: Rex CLI opens the page + one Python process in it + tmux on the target.
- Maintenance: (1) depends on Warp, already removed from the MacBook, many quoting / history-expansion pitfalls; (2) needs a Rex service on server / rusty (beta, invite only), beyond this scope;
  (3) only existing ssh, tmux and Rex CLI, code in this repo.
- License / security: (3) adds no dependency and no port; credentials don't leave the target.
- Decision: write our own (thin shell + ssh + tmux); once Rex remote hosts mature, a separate item can replace the tmux layer.

## Source of truth and periodic checks

Accounts and credentials: the pool's `tools/list`. Whether a session is alive: `tmux -L agent ls` on the target. Rex CLI: `rex run --help` (beta, flags may change).

## How changing facts are derived

The Rex CLI is located each time (the service's current version → inside the app); claude / tmux paths are located on the target; which account is asked every time.

## Agent fallback

No model. Any uncertain step stops, prints the reason in the tab, and leaves the decision to a person.

## What may change / what to do on errors

- Another terminal: only replace `rex.py`. A Rex upgrade changes flags: `cc:*` shows an error, fix `rex.py`.
- 「问不到号池」 (can't reach the account pool): check the MacBook can `ssh server-remote` and server can reach friday's pool.
- A session not cleaned up: check `close.log`; manually `ssh <host> tmux -L agent kill-session -t ws-<label>`.
