# Bark notifications (push to the iPhone)

> Linked from the `services/android_checkin/AGENT.md` index. Pushes task results / alerts to the iPhone.

- The service runs on **server-remote**, reached directly on the LAN: `POST $BARK_BASE/push`
  with body `{"device_key":"<BARK_KEY>","title":"...","body":"...","level":"timeSensitive","sound":"alarm"}`.
  `code:200` in the response = delivered. Callers must be on the service's firewall allow list.
- The full calling guide lives on the server next to the Bark service.
- **The path prefix is required** (otherwise 404); failures / important alerts use `level=timeSensitive` to break
  through Focus mode, with `sound=alarm`.
- auto_checkin's `autocheckin/notify.py` no longer calls Bark directly; everything goes through the executor
  `notify.owner_push` (categories in `config/notify.toml`). The above describes the Bark service itself.
