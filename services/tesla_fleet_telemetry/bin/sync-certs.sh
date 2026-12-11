#!/bin/sh
# Sync NPM's npm-3 wildcard certificate into this dir; overwrite and restart the container only when it changed (fleet-telemetry doesn't hot-reload)
set -eu
D=$HOME/services/tesla-fleet-telemetry
T=$(mktemp -d); trap "rm -rf $T" EXIT
docker exec nginx_proxy cat /etc/letsencrypt/live/npm-3/fullchain.pem > $T/server.crt
( umask 077; docker exec nginx_proxy cat /etc/letsencrypt/live/npm-3/privkey.pem > $T/server.key )
if ! cmp -s $T/server.crt $D/certs/server.crt; then
  ( umask 077; cp $T/server.key $D/certs/server.key.new && mv $D/certs/server.key.new $D/certs/server.key )
  cp $T/server.crt $D/certs/server.crt.new && mv $D/certs/server.crt.new $D/certs/server.crt
  chmod 600 $D/certs/server.key; chmod 644 $D/certs/server.crt
  docker ps -q -f name=tesla-fleet-telemetry | grep -q . && docker restart tesla-fleet-telemetry >/dev/null
  echo "$(date -Is) certs updated"
else echo "$(date -Is) no change"; fi
