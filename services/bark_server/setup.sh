#!/usr/bin/env bash
#
# Method A setup: run bark-server as a dedicated low-privilege user under /opt,
# fully isolated from your home directory.
#
# Usage (from the project directory):
#     sudo bash setup.sh
#
# Idempotent: safe to re-run to redeploy code. It will NOT overwrite an existing
# bark.env (so your secret prefix is preserved across upgrades).

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST=/opt/bark-server
SERVICE_USER=bark
# The reverse proxy allowed to reach port 8080. Override: PROXY_IP=x.x.x.x
PROXY_IP="${PROXY_IP:-10.0.1.4}"
# Firewall control: AUTO_UFW=1 apply without asking, AUTO_UFW=0 skip entirely,
# unset = ask (default yes) when interactive, skip when non-interactive.
AUTO_UFW="${AUTO_UFW:-}"
# Resolve a node binary to copy. Override with NODE_BIN=/path/to/node if needed.
NODE_BIN="$(readlink -f "${NODE_BIN:-$(command -v node || true)}")"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo:  sudo bash setup.sh" >&2
  exit 1
fi

if [[ -z "$NODE_BIN" || ! -x "$NODE_BIN" ]]; then
  echo "node binary not found. Set NODE_BIN and re-run, e.g.:" >&2
  echo "  sudo NODE_BIN=$HOME/.nvm/versions/node/v23.9.0/bin/node bash setup.sh" >&2
  exit 1
fi

echo "[1/7] Create system user '$SERVICE_USER' (no login shell)"
id -u "$SERVICE_USER" &>/dev/null || useradd -r -s /usr/sbin/nologin "$SERVICE_USER"

echo "[2/7] Deploy code to $DEST"
mkdir -p "$DEST/data"
cp -r "$SRC_DIR/src" "$DEST/"
cp "$SRC_DIR/package.json" "$DEST/"

echo "[3/7] Copy node binary -> $DEST/node"
echo "      source: $NODE_BIN"
cp "$NODE_BIN" "$DEST/node"
"$DEST/node" --version >/dev/null || { echo "copied node binary does not run (missing system libraries?)" >&2; exit 1; }

echo "[4/7] Generate secret config $DEST/bark.env (first run only)"
if [[ ! -f "$DEST/bark.env" ]]; then
  PREFIX="$(openssl rand -hex 16)"
  cat > "$DEST/bark.env" <<EOF
# Private secret prefix — set the app server URL to https://your-domain/$PREFIX
BARK_PATH_PREFIX=$PREFIX
# Max registered devices (protects the disk); adjust as needed
BARK_MAX_DEVICES=50
# Optional: require a password for sending pushes (registration unaffected)
# BARK_USER=changeme
# BARK_PASSWORD=changeme
EOF
  echo "      generated new prefix: $PREFIX"
else
  PREFIX="$(grep -oP '^BARK_PATH_PREFIX=\K.*' "$DEST/bark.env" || true)"
  echo "      bark.env exists, keeping prefix: ${PREFIX:-<unset>}"
fi

echo "[5/7] Ownership and permissions -> $SERVICE_USER"
chown -R "$SERVICE_USER:$SERVICE_USER" "$DEST"
chmod 750 "$DEST"
chmod 640 "$DEST/bark.env"

echo "[6/8] Install systemd unit"
cp "$SRC_DIR/bark-server.service" /etc/systemd/system/bark-server.service
systemctl daemon-reload

echo "[7/8] Firewall (tightened before the service starts, so 8080 is never exposed)"
apply_firewall() {
  if ! command -v ufw &>/dev/null; then
    echo "  ⚠️ ufw not installed, skipping. Manually allow only ${PROXY_IP} to reach 8080, or the whole LAN can connect." >&2
    return
  fi
  # Detect actual SSH port(s) so we never lock ourselves out (custom ports too).
  local ssh_ports
  ssh_ports="$(sshd -T 2>/dev/null | awk '/^port /{print $2}')"
  [[ -z "$ssh_ports" ]] && ssh_ports=22

  local do_it="$AUTO_UFW"
  if [[ -z "$do_it" ]]; then
    if [[ -t 0 ]]; then
      echo "  Will run (ordered so SSH is never locked out):"
      echo "    ufw allow OpenSSH; allow SSH port(s) [$ssh_ports]"
      echo "    ufw allow from ${PROXY_IP} to any port 8080 proto tcp"
      echo "    ufw --force enable"
      read -r -p "  Apply firewall rules now? [Y/n] " ans
      [[ "$ans" =~ ^[Nn] ]] && do_it=0 || do_it=1
    else
      echo "  ⚠️ Non-interactive: firewall left unchanged. Run the ufw commands printed at the end later (or re-run with AUTO_UFW=1)." >&2
      do_it=0
    fi
  fi

  if [[ "$do_it" == "1" ]]; then
    ufw allow OpenSSH >/dev/null 2>&1 || true
    local p; for p in $ssh_ports; do ufw allow "${p}/tcp" >/dev/null 2>&1 || true; done
    ufw allow from "${PROXY_IP}" to any port 8080 proto tcp >/dev/null
    ufw --force enable >/dev/null
    echo "  ✅ Allowed SSH[$ssh_ports] + 8080 (only ${PROXY_IP}); all other access to 8080 denied."
  else
    echo "  ↷ Firewall skipped. Note: 8080 is now reachable from the whole LAN; only the private prefix protects it."
  fi
}
apply_firewall

echo "[8/8] Start service"
systemctl enable --now bark-server
sleep 1
systemctl --no-pager --lines=8 status bark-server || true

LAN_IP="$(hostname -I | awk '{print $1}')"
cat <<EOF

============================================================
✅ Deployed (option A: dedicated user + /opt + sandbox)

bark address     : ${LAN_IP}:8080
private prefix   : ${PREFIX:-<see $DEST/bark.env>}
iOS app server   : https://<your-domain>/${PREFIX:-<prefix>}

Next steps:
 1) In Nginx Proxy Manager (${PROXY_IP}) add a Proxy Host:
      Domain            = your domain (e.g. bark.example.com)
      Forward Hostname  = ${LAN_IP}
      Forward Port      = 8080
      Scheme            = http
      SSL tab           = request a Let's Encrypt cert + Force SSL
    (NPM sends X-Forwarded-For by default; this service uses BARK_TRUST_PROXY=1 and takes the last hop)

 2) Firewall: step [7/8] above offered to apply it. If you skipped it, run
    (⚠️ allow SSH before enabling so you don't lock yourself out):
      sudo ufw allow OpenSSH
      sudo ufw allow from ${PROXY_IP} to any port 8080 proto tcp
      sudo ufw enable

 3) Operations:
      journalctl -u bark-server -f        # logs
      systemctl restart bark-server       # restart after editing bark.env
      sudo nano /opt/bark-server/bark.env # change prefix/password/cap

 4) Upgrade: re-run  sudo bash setup.sh  in this directory (bark.env is kept)
============================================================
EOF
