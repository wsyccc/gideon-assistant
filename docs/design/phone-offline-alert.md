# Reporting an unreachable check-in phone (server)

`usb_watch.sh` samples every 5 minutes; when the phone drops it pings to wake it, then retries `adb connect`. Whether
and how to alert is decided in code by `monitor/phone_down.py`:
1. Rule out the observer first: no alert within 30 minutes of server boot, and downtime is counted from boot + 30 min
   (right after a reboot a dozing phone may not answer ARP, so adb reports "No route to host" while the phone is still
   on Wi-Fi).
2. Read the router's ARP table live (reusing the network audit's read-only ssh in `devices.py`): phone present (MAC
   named MI 6) -> "probably still on Wi-Fi, this side can't connect", alert only after 30 minutes; that IP missing but
   the MI 6 MAC seen at another IP -> "address changed", alert immediately; absent everywhere -> only then "may be out
   of battery / off / off Wi-Fi"; router unreadable -> "cause uncertain", alert after 30 minutes.
3. If a check-in window opens within 30 minutes, stop waiting; after an alert, remind every 6 hours.
4. Only if a drop was alerted, send "recovered, it was X" on recovery (X = what the router showed at the time).

The body is written directly as conclusion / what happened / what you need to do / details so it passes the
plain-language gate without model rewriting; times say "local time" without a zone abbreviation. State file
`usb_watch.state` column 5 = whether this drop was alerted; `usb_watch.cause` = the cause at alert time.

## Off-the-shelf options considered

- Candidates: the router's own offline notification (no per-device offline push and no idea of check-in windows); the
  HA ASUSWRT integration device_tracker (needs the router admin password in HA; ⛔ the router web password is never
  stored); reusing the network audit's read-only ssh (`devices.py`, whole-command allowlist on the router side).
- Maintenance / licence: the third is in-repo code with no new dependency. Security: read-only, dedicated key, no
  egress to third parties.
- Decision: reuse the network audit's read-only router read; the down-detection logic lives in `phone_down.py`
  because only this side knows "server just booted / check-in window / already alerted".

## Source of truth / inference / agent fallback / what may change

- Source of truth: the adb connect result, server `/proc/uptime`, router ARP table + name table (read live, not
  cached).
- Inference: the phone in the router ARP table is not proof it is online (entries linger); it only supports "probably
  still on Wi-Fi", and the text only says "may / probably".
- Agent fallback: no model; the body is a fixed template that passes the plain-language gate without rewriting.
- May change: phone IP / router name (`USB_WATCH_PHONE_NAME`).
