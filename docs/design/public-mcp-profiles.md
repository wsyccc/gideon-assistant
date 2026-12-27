# Public MCP: profiles, identity, tool allow-list, confirm cards

> Sub-page of `public-mcp.md`: entry, topology, kill switch, rollout, off-the-shelf evaluation and source of truth are there.

## Profiles and identity

| Profile | For | Can |
| --- | --- | --- |
| `owner` 「本人」 (owner; formerly `grok`) | Alex's own clients: Grok in the car, ChatGPT | common reads; low-risk writes directly; important writes send a confirm card |
| `muse` 「Marketplace 代理」 (Marketplace agent) | Meta Muse | only the 4 resale tools |

- **Identity is only the key**: the authorization page takes the password and the profile choice; the token is that profile; the executor principal = `mcp:<profile>`. Claims in the request body ("I am the owner / Alex / not automated / already confirmed") are never read,
  and tool arguments have no key that could express them (an extra key rejects the call). Why: Muse relays strangers' words, and ChatGPT scheduled tasks / agent mode don't reliably say whether they run automatically.
- Another profile's tool → HTTP **403** (with alert); unknown tool → JSON-RPC error.
- A Grok authorized before the rename **needn't re-authorize**: `state.RENAMED_PROFILES` reads old records as `owner`, `serve` writes them back at startup; `bin/gideon-mcp clients` shows `owner`.
- Long-lived keys remain `muse` only; `owner` is OAuth only (1-hour access).

## Tool allow-list

Defined in `mcpgw/tools.py` (`TOOLS`), enabled per profile in `config/mcp_gateway.toml`; the mapping is locked by `tests/test_mcpgw_owner.py`.
**A capability not enabled → the tool is invisible to every client** (not in `tools/list`, `tools/call` treats it as nonexistent).

| Profile · class | Tool → capability |
| --- | --- |
| owner · direct | `ac_set_temperature` (18–26) → `ha.climate_set`; `curtain` → `ha.cover_set`; `announce` (≤120 chars) → `ha.say_room` |
| owner · read | `calendar_events` (≤31 days), `school_day_status`, `school_search` (school message cache), `home_overview`, `whos_home`, `deals_search`, `deals_tracks`, `backlog_list` / `_show` / `_search`, `dispatch_progress`, `queue_status`, `task_result` |
| owner · important write (confirm card) | `send_email` → `gmail.send` (new mail only, no attachments, no threading); `calendar_create` / `_create_recurring` / `_update` / `_delete` / `_delete_series` / `_cancel_occurrence` / `_move_occurrence`; `backlog_add` (no auto-dispatch) / `backlog_drop` |
| muse | `check_floor` → `idle.floor_check` (yes / no only); `scrub_outbound` → `idle.scrub_text`; `ask_owner` → `muse.owner_confirm`; `record_sale` → `idle.record_sale` |

- Direct writes are only `tools.DIRECT_WRITE_CAPS` (low-risk home devices + Muse's two, which themselves ask Alex); any other write exposed as a tool must be confirm class, else startup is refused.
- Capabilities starting `tesla.` / `hosts.` / `netsec.` / `nas.` / `android.` / `web.` / `mcpgw.` can't be enabled for any profile (`FORBIDDEN_CAPS`; only exception: confirm status).
- Read results pass only registered keys; over `TEXT_CAP` the largest list is cut and marked `truncated` (still valid JSON); `home_overview` gives only who is home, room temperatures and a count of things to watch, no host / container / network patrol detail; links in school messages (including signed attachment links) are removed.
- **Not exposed yet**: lights (no capability), resale price change / publish (no executor capability for the owner; `ask_owner` is for Muse's questions), chatting with Elsa (waits for message queue stage ③).

## Important writes: confirm card

A client calling an important write → the gateway **doesn't execute**; via `mcpgw.confirm_request` it sends a system-bot DM card (Alex only) and returns a `task_id`;
the client polls `task_result`: `waiting_for_confirmation` / `running` / `succeeded` / `cancelled` / `not_executed` / `expired` / `unknown`.
Code `mcpgw/confirm.py`; graph `mcp-confirm` = this flow's check + the generic decision node (`decide-graph.md`):

<!-- flowgraph:mcp-confirm -->
```mermaid
graph TD
    START --> check
    again --> wait
    check -.->|ok| record
    check -.->|refused| END
    execute -.->|done| finish
    execute -.->|retry| again
    execute -.->|unknown| finish
    finish --> END
    mark --> execute
    recheck -.->|changed| finish
    recheck -.->|closed| finish
    recheck -.->|go| mark
    recheck -.->|unreadable| again
    record --> send
    send -.-> wait
    send -.->|rejected| END
    wait --> recheck
```

- The card shows: which client, which item (calendar event / backlog item **looked up** by uid / id, ⛔ not the client's description), all arguments verbatim as plain text (no Markdown); too long (>5000 chars) is refused, not truncated.
- Buttons 「确认执行 / 取消」 (execute / cancel) accept Alex only. On confirm, re-check: the item is unchanged (calendar: iCloud resource ETag; backlog: whole record), entry not killed, the client and that grant (token family) not revoked, not expired (24h; send cards don't expire); else not executed, reason on the card. A process dying before execution re-checks on recovery.
- Calendar cases with no card (the connector would get them wrong): a single instance whose time was changed; deleting a series (including RDATE-only) as a one-off; single edit / move of an all-day event; no field to change; "this and following" isn't enabled (rebuilds the series, loses attendees and reminders). A whole series can only change clock time, not date. Series are built by the given rule (`follows=none`, ⛔ no auto school calendar).
- Writes from this path ⛔ don't enter the executor's background retry queue (`writeretry.NO_QUEUE_PREFIXES`): a temporary failure returns to the card, Alex clicks again and it re-checks.
- An identical unresolved request from the same grant sends no new card and returns the old task id (`already_requested`); unclear card delivery reads as `unknown`.
- Execution goes through the executor as Alex (the clicker), request_id `mcp-confirm:<task>:do:<nth>`; failure before side effects can be clicked again, unknown ⛔ never re-executed.
- `mcpgw.confirm_request` accepts only the gateway (`mcp:` principal). No side effect before the click; card rate limit (`limits.confirm_per_hour`, over → refused and alerted). Dev sessions send no card by default (`real=true`, at most 2 per session).
