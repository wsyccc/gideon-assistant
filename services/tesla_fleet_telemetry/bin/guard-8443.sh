#!/bin/sh
# Ingress hardening for 8443 (Tesla fleet-telemetry) on 1.4: ipset allows only CA/US sources + hashlimit/connlimit rate limiting.
# ⚠ Needs root (no passwordless sudo on 1.4, so this script lives in the repo for the owner to run once with sudo on 1.4):
#     sudo sh guard-8443.sh refresh   # download CA/US address ranges (ipdeny aggregated lists) into /var/lib/tesla8443/
#     sudo sh guard-8443.sh apply     # create the ipset + TESLA8443 chain in DOCKER-USER (idempotent, safe to rerun)
#     sudo sh guard-8443.sh status | remove
# Why DOCKER-USER and not ufw: docker-published ports go through FORWARD (after DNAT), which ufw's INPUT rules don't cover;
#   DOCKER-USER is the chain docker leaves for users and doesn't clear on restart. --ctorigdstport 8443 matches the original destination port.
# Allowed: LAN 10.0.1.0/24 (incl. hairpin: on home Wi-Fi the car loops back via WAN with the router/LAN as source), established connections, CA/US ranges.
# Persistence: guard-8443.service (After=docker) runs apply at boot; ipset contents are rebuilt from /var/lib/tesla8443/*.zone.
# Rollback: remove (unhook the chain, delete the ipset); if vehicle pushes misbehave, remove first and then investigate.
set -eu
CHAIN=TESLA8443
SET=tesla8443_allow
DIR=/var/lib/tesla8443
LAN=10.0.1.0/24

refresh() {
  mkdir -p "$DIR"
  for cc in ca us; do
    curl -fsS -m 60 -o "$DIR/$cc.zone.new" "https://www.ipdeny.com/ipblocks/data/aggregated/$cc-aggregated.zone"
    [ "$(wc -l < "$DIR/$cc.zone.new")" -gt 100 ] || { echo "$cc range count looks wrong; not overwriting" >&2; exit 1; }
    mv "$DIR/$cc.zone.new" "$DIR/$cc.zone"
  done
}

apply() {
  [ -s "$DIR/ca.zone" ] && [ -s "$DIR/us.zone" ] || { echo "run refresh first" >&2; exit 1; }
  ipset create "$SET" hash:net maxelem 65536 -exist
  ipset create "$SET.new" hash:net maxelem 65536 -exist
  ipset flush "$SET.new"
  cat "$DIR/ca.zone" "$DIR/us.zone" | while read -r net; do ipset add "$SET.new" "$net" -exist; done
  ipset swap "$SET.new" "$SET"
  ipset destroy "$SET.new"
  iptables -N "$CHAIN" 2>/dev/null || true
  iptables -F "$CHAIN"
  iptables -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  iptables -A "$CHAIN" -s "$LAN" -j RETURN
  iptables -A "$CHAIN" -m set ! --match-set "$SET" src -j DROP
  iptables -A "$CHAIN" -m connlimit --connlimit-above 20 --connlimit-mask 32 -j DROP
  iptables -A "$CHAIN" -m hashlimit --hashlimit-name t8443 --hashlimit-mode srcip \
    --hashlimit-above 30/minute --hashlimit-burst 30 -j DROP
  iptables -A "$CHAIN" -j RETURN
  iptables -C DOCKER-USER -p tcp -m conntrack --ctorigdstport 8443 -j "$CHAIN" 2>/dev/null ||
    iptables -I DOCKER-USER 1 -p tcp -m conntrack --ctorigdstport 8443 -j "$CHAIN"
}

remove() {
  while iptables -D DOCKER-USER -p tcp -m conntrack --ctorigdstport 8443 -j "$CHAIN" 2>/dev/null; do :; done
  iptables -F "$CHAIN" 2>/dev/null || true
  iptables -X "$CHAIN" 2>/dev/null || true
  ipset destroy "$SET" 2>/dev/null || true
}

status() { iptables -S DOCKER-USER; iptables -S "$CHAIN"; ipset list "$SET" -terse; }

case "${1:-}" in
  refresh) refresh ;;
  apply) apply ;;
  remove) remove ;;
  status) status ;;
  *) echo "usage: $0 refresh|apply|remove|status" >&2; exit 2 ;;
esac
