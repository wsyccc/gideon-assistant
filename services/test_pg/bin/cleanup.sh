#!/bin/sh
# Remove leftover databases in gideon-testpg older than MAXH hours (default 24); ops.py cleanup pipes it over ssh into sh on 1.4, or run it by hand there.
# Only databases owned by the two business roles (gideon_test / pool_verify) and the three nologin roles gideon_test can make owners; postgres / template* and others are untouched.
# Age = mtime of PG_VERSION in the database directory (written at creation; PG has no "database created at"); DROP ... WITH (FORCE) kicks leftover connections.
set -eu
MAXH=${MAXH:-24}
case "$MAXH" in ''|*[!0-9]*) echo "MAXH must be a whole number of hours" >&2; exit 2;; esac
C=gideon-testpg
P="docker exec -i $C psql -U postgres -d postgres -X -q -v ON_ERROR_STOP=1"
docker ps -q -f name="^$C$" -f health=healthy | grep -q . || { echo "$C is not running or unhealthy" >&2; exit 1; }
LIST=$($P -At -c "SELECT format('DROP DATABASE IF EXISTS %I WITH (FORCE)', d.datname)
  FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba
  WHERE r.rolname IN ('gideon_test', 'pool_verify', 'gideon_admin', 'gideon_rw', 'gideon_ro')
    AND (pg_stat_file('base/' || d.oid || '/PG_VERSION')).modification < now() - make_interval(hours => $MAXH)
  ORDER BY d.datname")
N=0
# docker exec -i in the loop body would eat the loop's stdin (only the first db dropped), hence </dev/null on each; count in the current shell, only on success.
while IFS= read -r stmt; do
  [ -n "$stmt" ] || continue
  $P -c "$stmt" </dev/null >/dev/null
  echo "dropped: $stmt"
  N=$((N + 1))
done <<EOF
$LIST
EOF
echo "$(date -Is) cleanup ok: ${N} leftover databases older than ${MAXH}h removed"
