> **Gideon deployment note**: the code lives in this directory (`services/bark_server`). On `server` it runs as the pm2 process `bark-server` (registered in `config/services.toml`; `bin/gideon-dev deploy check` verifies that pm2 runs the repo copy). The runtime directory is still `~/services/bark_notification/` on `server`: `ecosystem.config.cjs` (contains the private path prefix, mode 600) and `data/devices.json` never enter the repo. `<BARK_PATH_PREFIX>` / `<BARK_KEY>` below are placeholders. Pushes from dev-harness, network audits, check-in automation and Gideon all go through this service.

# bark-server (Node) — self-hosted Bark push server

A zero-dependency, pure Node.js implementation of the [Bark](https://github.com/finb/bark) push server.
Fully compatible with the **official App Store Bark iOS app** — no re-signing or custom build required.

> How it works: the official open-source `bark-server` ships the Bark app's APNs signing key (p8) in its public
> repository so it can push to the store app `me.fin.bark`. This project reuses the same credentials, so the
> official Bark app on your iPhone can talk to your own server. Credentials are supplied via `BARK_APNS_KEY_FILE`
> (`src/apns.js` does not embed them) and can be overridden for your own app with the `BARK_APNS_*` env vars.

## Features

- No third-party dependencies; only Node built-ins `http` / `http2` / `crypto` (Node 18+).
- Talks to Apple APNs directly (`api.push.apple.com`) with ES256 JWT auth.
- Compatible with the full official API: `/register`, `/push`, path-style push, batch push, `/ping` `/healthz` `/info`.
- Device key → token mapping persisted to `data/devices.json` (atomic writes).
- Optional Basic Auth.

## Quick start

```bash
cd ~/services/bark_notification
node src/server.js            # listens on 0.0.0.0:8080 by default
# or: PORT=9000 HOST=0.0.0.0 node src/server.js
```

Smoke test:

```bash
curl http://127.0.0.1:8080/ping        # {"code":200,"message":"pong",...}
curl http://127.0.0.1:8080/info        # version / device count
```

## Connecting the iOS Bark app

1. Install the official **Bark** app from the App Store.
2. Open the app → "Servers" / "+" → enter your server address:
   - LAN / testing: `http://<server-ip>:8080`
   - Production: `https://bark.example.com` (see "HTTPS")
   - **Private mode** (recommended, see below): include the secret prefix, e.g. `https://bark.example.com/<32-hex-secret>`
3. The app calls `/register`, receives a `device_key`, and shows your personal push URL:
   `https://bark.example.com/<device_key>/`
4. Send notifications to that URL (see below).

> ⚠️ iOS ATS restricts plain HTTP by default. `http://IP:8080` is fine for LAN/debugging (Bark allows adding
> HTTP servers); use HTTPS for anything internet-facing.

## Sending notifications

```bash
KEY=your_device_key

# Path style (most common)
curl "http://server:8080/$KEY/Title/Body"
curl "http://server:8080/$KEY/BodyOnly"

# With parameters (group, sound, badge, link, icon, ...)
curl "http://server:8080/$KEY/Title/Body?group=alerts&sound=minuet&badge=1&url=https://example.com"

# JSON (API v2)
curl -X POST http://server:8080/push \
  -H 'content-type: application/json' \
  -d '{"device_key":"'$KEY'","title":"Title","body":"Body","sound":"minuet","group":"alerts"}'

# Batch push to several devices
curl -X POST http://server:8080/push \
  -H 'content-type: application/json' \
  -d '{"device_keys":["key1","key2"],"title":"Broadcast","body":"hi"}'
```

Common parameters: `title` `subtitle` `body` `sound` `badge` `icon` `group` `url` `copy` `level`
(`active`/`timeSensitive`/`passive`) `isArchive` `id` (replaces an earlier notification with the same id).
Silent push: add `delete=1` (`content-available`, no banner).

## Making the server private (most important)

A default Bark server is **open**: anyone who reaches it can `POST /register` their own device and use your server
and the bundled APNs credentials as a free relay. Lock the whole server behind a **secret path prefix**,
`BARK_PATH_PREFIX`:

```bash
openssl rand -hex 16          # 1) generate a secret, e.g. <32-hex-secret>
BARK_PATH_PREFIX=<32-hex-secret> node src/server.js   # 2) start with it
```

- In the iOS app, set the server to `https://bark.example.com/<32-hex-secret>`; the app prepends it to every
  register/push request.
- **Any request without the prefix gets 404**, including registration — only you can use the server.
- Under HTTPS the prefix is encrypted in transit and acts as a gateway password. **Always pair it with HTTPS.**

> Why a prefix: the iOS app has no field for server credentials, but it uses whatever address you enter verbatim
> as a prefix. A secret in the URL prefix is the only thing the app carries automatically that also locks down
> registration.

For an extra layer, also set `BARK_USER`/`BARK_PASSWORD` so senders must supply a password (see below).

## Security notes

Bark is **one-way push**: it can send notifications to your phone but cannot read any data. Besides making the
server private, note that each device has a random **`device_key`**; whoever holds it can notify that device (worst
case: spam/phishing notifications, not a data leak).

Layers, in order of importance:

0. **Private server**: set `BARK_PATH_PREFIX` (above) so strangers cannot even register.
1. **HTTPS (required)**: the key is in the URL; plain HTTP exposes it to MITMs and logs. Terminate TLS at a reverse proxy.
2. **Open only 443**: never expose `8080` publicly; only let the proxy in (`ufw allow 443/tcp`, keep `8080` closed,
   or bind locally with `HOST=127.0.0.1`).
3. **Keep `device_key` secret**: don't share full push URLs or paste them into public logs/screenshots. If leaked,
   reset the server in the app to re-register with a new key.
4. **Rate limiting** (built in): `BARK_RATE_LIMIT` defaults to 300/min per IP against abuse/DoS/junk registrations.
   Behind a proxy set `BARK_TRUST_PROXY=1`, otherwise you rate-limit the proxy's IP.
5. **Basic Auth** (optional): with `BARK_USER` / `BARK_PASSWORD` set, **sending** requires the password:

   ```bash
   curl -u user:password "https://bark.example.com/$KEY/Title/Body"
   ```

   > The official iOS app has no server-password field, so the password **only protects senders**; registration
   > stays open. The app can still add the server, but a leaked key alone cannot send.

**Don't**: expose `8080` on the internet, serve plain HTTP long term, or commit URLs containing keys to git.

## HTTPS (production)

Terminate TLS at a reverse proxy and forward to this service. Caddy with automatic certificates:

```
bark.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

nginx:

```nginx
server {
    listen 443 ssl;
    server_name bark.example.com;
    # ssl_certificate / ssl_certificate_key ...
    location / { proxy_pass http://127.0.0.1:8080; }
}
```

## Deployment option B: PM2 (managed with the other pm2 services)

If you already run pm2 with boot-time startup, just add it there. Config is in `ecosystem.config.cjs` (contains the
private prefix; `chmod 600` and gitignored):

```bash
cd ~/services/bark_notification
pm2 start ecosystem.config.cjs
pm2 save                         # persist the process list for boot-time startup

pm2 logs bark-server
pm2 restart bark-server --update-env   # after changing env in ecosystem.config.cjs
```

> ⚠️ Trade-off: pm2 runs as your login user, so bark does too — **no home isolation** as in option A (a compromise
> could reach your home / SSH keys / git repos). This path relies on **private prefix + firewall + rate limit**.
> If isolation matters more, use option A. Pick one.

## Deployment option A: dedicated user + /opt + sandbox (strongest isolation)

The setup script creates a no-login system user `bark`, copies the code and node binary to `/opt/bark-server`
(**fully outside your home**), generates a random private prefix, and installs/starts a hardened systemd unit.

```bash
cd ~/services/bark_notification
sudo bash setup.sh          # if node isn't found: sudo NODE_BIN=/path/to/node bash setup.sh
```

It prints the local address, your private prefix, the full URL to enter in the app, and next steps for the proxy
and firewall.

> Rationale: the service runs as a dedicated low-privilege user with `ProtectHome=yes`, so `/home` is invisible.
> A compromise can only touch `/opt/bark-server/data`.

**Upgrading**: re-run `sudo bash setup.sh` (the existing `bark.env` prefix is kept).

### Reverse proxy (Nginx Proxy Manager)

Example topology: bark server on this host (LAN `10.0.1.6:8080`), NPM in Docker on `10.0.1.4`. Add a Proxy Host:

| Field | Value |
|------|-----|
| Domain Names | `bark.example.com` |
| Scheme | `http` |
| Forward Hostname / IP | `10.0.1.6` (this host's LAN IP) |
| Forward Port | `8080` |
| SSL tab | Request a Let's Encrypt certificate + enable **Force SSL** |

NPM (nginx) sends `X-Forwarded-For` by default; the service uses `BARK_TRUST_PROXY=1` and takes the **last hop** as the client IP.

### Firewall (only NPM may reach 8080)

Across hosts, 8080 must listen on the LAN. **`setup.sh` asks whether to apply the firewall before starting the
service** (it allows the real SSH port first, then enables ufw, so you can't lock yourself out). If you skipped
it, run manually (**⚠️ allow SSH before enabling**):

```bash
sudo ufw allow OpenSSH
sudo ufw allow from 10.0.1.4 to any port 8080 proto tcp
sudo ufw enable
```

> Script variables: `PROXY_IP=x.x.x.x` changes the allowed proxy IP; `AUTO_UFW=1` applies without asking,
> `AUTO_UFW=0` skips entirely.

Result: the internet reaches the service only via NPM HTTPS; other LAN hosts are blocked from 8080; even if
something slips through, requests without the prefix get 404.

> **Accepted risk**: the proxy (.4) ↔ origin (.6) hop is plain HTTP, so a sniffer on the same segment could see the
> prefix / `device_key`. Acceptable on a trusted home LAN; otherwise enable HTTPS upstream in NPM or isolate both
> hosts on a VLAN.

### Day-to-day operations

```bash
journalctl -u bark-server -f          # live logs
sudo nano /opt/bark-server/bark.env   # change prefix / password / device cap
sudo systemctl restart bark-server    # restart after changes
```

## Configuration (environment variables)

| Variable | Default | Description |
|------|------|------|
| `PORT` | `8080` | Listen port |
| `HOST` | `0.0.0.0` | Listen address |
| `BARK_DATA_DIR` | `./data` | Device mapping storage directory |
| `BARK_PATH_PREFIX` | empty | **The key to a private server.** When set, only requests with this prefix are served (registration included); everything else is 404. App server URL: `https://host/<prefix>` |
| `BARK_USER` / `BARK_PASSWORD` | empty | Enables Basic Auth for **push + `/info`**; `/register` `/healthz` `/ping` stay open (otherwise the iOS app cannot add the server) |
| `BARK_RATE_LIMIT` | `300` | Requests per IP per minute; over the limit returns 429; `0` disables |
| `BARK_TRUST_PROXY` | off | `1` takes the client IP from the **last hop** of `X-Forwarded-For` (**only behind your own proxy**, otherwise it can be spoofed to bypass rate limiting) |
| `BARK_MAX_BATCH` | `1000` | Max `device_keys` per batch push; over the limit returns 400 |
| `BARK_BATCH_CONCURRENCY` | `16` | Max concurrency for batch pushes (protects APNs / memory) |
| `BARK_MAX_DEVICES` | `0` | Max registered devices (`0` = unlimited). Protects the disk when registration is open; when full, new registrations return 429 |
| `BARK_APNS_KEY_FILE` | bundled | Path to a custom APNs p8 key file |
| `BARK_APNS_KEY_ID` | `LH4T9V5U4R` | APNs Key ID |
| `BARK_APNS_TEAM_ID` | `5U8LBRXG3A` | Apple Team ID |
| `BARK_APNS_TOPIC` | `me.fin.bark` | App bundle ID |

## API

| Method | Path | Description |
|------|------|------|
| GET | `/` `/healthz` | Returns `ok` |
| GET | `/ping` | `{"code":200,"message":"pong"}` |
| GET | `/info` | Version, device count |
| GET | `/register?devicetoken=...&key=...` | Register (used by the app); returns `device_key` |
| POST | `/register` | Register via JSON/form |
| GET | `/register/:device_key` | Check whether a key exists |
| GET/POST | `/:device_key` `/:device_key/:body` `/:device_key/:title/:body` `/:device_key/:title/:subtitle/:body` | Path-style push |
| POST | `/push` | JSON push (v2, supports batch `device_keys`) |

## Layout

```
src/server.js   HTTP routing + push orchestration
src/apns.js     APNs HTTP/2 + ES256 JWT (key supplied via BARK_APNS_KEY_FILE; not bundled in this export)
src/store.js    device_key → token persistence
data/           devices.json generated at runtime (gitignored)
bark-server.service  systemd unit
```
