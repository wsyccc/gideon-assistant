# gideon-android capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## android.checkin_status
- Summary: Wandou / Wukong check-in status
- Purpose: Did today's check-in happen, why did it fail, when is the next re-upload, is the check-in phone powered. Call it first for follow-ups in checkin.ok / checkin.failed notification threads. Reads server-local state only; ⛔ never triggers a check-in or connects to the phone.
- Asks: 「今天豌豆打卡了吗」(Wandou done today?)「悟空为什么失败」(why did Wukong fail)「打卡手机在充电吗」(phone charging?)「phase2 什么时候传」(when is phase 2)
- Params: app = wandou / wukong to show one app; omitted = all.
  e.g. {}; {"app":"wandou"}
- Returns: apps.<app> has last_share_local (last share) / phase1_last, phase2_last (latest log: date / modified / outcome / exit_code) / phase2_due_pending (scheduled re-upload time) / phase2_due_consumed_at (when the schedule was consumed); phone_power + phone_power_observed = phone power observation; cron[] = registered jobs; non-empty missing_cron_tags = a gate / usbwatch job is missing.
- Pitfalls: outcome comes from the check-in service's own notify marker; ⛔ "ok in the log" != approved in the app / points credited (see caveat). outcome=unknown = the log has no verdict. The gate consumes the schedule before probing the phone, so an offline phone loses one run. The server runs in UTC; read times using the time zone in the result.
- Related: gideon-android/gate-consumes-due-before-preflight, gideon-android/server-utc-phase1-tick, gideon-android/usb-watch-wifi-adb-self-heal, gideon-android/alex-agent-chain-dead-on-server
