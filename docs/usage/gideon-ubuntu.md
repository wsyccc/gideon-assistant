# gideon-ubuntu capability usage cards

> Read at runtime by Elsa / the system bot (injected by code on demand). Format and length are validated by `src/gideon/usagecards.py`; see `docs/design/usage-cards.md`.

## ubuntu.containers
- Summary: Ubuntu4 container status
- Purpose: Are the containers / Nginx reverse proxy / MongoDB / Redis on Ubuntu4 running, is a service down. Read-only docker ps; ⛔ never restarts or removes containers. If the machine itself is unreachable use hosts.reachability.
- Asks: 「Ubuntu 上的容器都正常吗」「nginx 反代挂了吗」「mongodb 在跑吗」 (containers ok? nginx proxy down? mongodb running?)
- Params: No params.
  e.g. {}
- Returns: containers[] (name / image / state / status / running_for / unhealthy / restarting); the four resident containers nginx_proxy / mongodb / redis / watchtower missing or not running is ⚠; unhealthy / restarting is ⚠; other stopped containers are a "note" (leftovers, can be cleaned up); findings[] summary, ok = no ⚠.
- Pitfalls: Ubuntu4 only; ⛔ services on server (1.6) are not here. SSH failure = failed: say it couldn't be read, ⛔ don't claim containers are down. When cleaning up the leftover mongodb container ⛔ never pass -v (shared anonymous volume).
- Related: gideon-ubuntu/ubuntu4-expected-containers, gideon-hosts/ubuntu4-mongodb-shared-volume
