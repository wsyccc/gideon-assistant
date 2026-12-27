+++
id = "muse-popup"
title = "Self-healing when a popup blocks the Muse chat page"
summary = "After muse.chat launches Meta AI, if a feature-intro / onboarding popup blocks the chat page: code taps \"later\"-type buttons -> otherwise the active_ladder tiers (claude before agy inside the window, restored after the engine_prefs.toml window) pick a safe button, healed only when the chat page reads back; on total failure Alex is notified with the title verbatim + screenshot."
expert = "gideon-muse"
paths = ["src/gideon/connectors/musepopup.py"]
design = ["docs/design/muse-popup.md"]
tests = ["tests/test_musepopup.py"]
+++
- Popup = no input box and not an approval sheet / photo picker / login page / generating; only nodes with `package=com.facebook.aura` are touched.
- The safe list `candidates` is decided by code: never enable-feature / talk / voice / authorize / send / pay / delete / login buttons (`FORBIDDEN`), chat-page controls or approval words.
- The model answers only a list index or none (`check_choice`); at most one tap per tier; healed only when `_settle` reads back the input box; result in `popup_dismissed`.
- Total failure: `muse.down` with title + buttons + per-tier results + screenshot; snapshot xml / png saved under the state dir `muse/popups/` (0600).
