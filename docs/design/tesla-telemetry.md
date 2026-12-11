# Self-hosted Tesla telemetry push

> Requirement: hosted telemetry services (Teslemetry) cost too much; run Tesla's official open-source fleet-telemetry instead — the
> car pushes, nothing wakes it, and it stays free. Feature card `tesla-telemetry`. Certificates / failure and renewal / entity naming /
> code layout are on the [continuation page](tesla-telemetry-ops.md) (docs/design pages are capped at 8KB).

## 1. Existing options evaluated (`workflow.reuse-before-build`)

| Candidate | Verdict | Why |
| --- | --- | --- |
| **`teslamotors/fleet-telemetry`** (official open-source server, Apache-2.0) | **Use as is** | Officially maintained, built-in MQTT dispatcher (`datastore/mqtt`, config only, no code changes); free within Tesla's developer credit (see [continuation](tesla-telemetry-ops.md) §5); car pushes, no polling, no wake-ups. |
| `johnbr/ha-tesla-fleet-telemetry` (community HA custom component) | No | Exposes HA itself as a public mTLS endpoint. HA is the home's most critical execution plane (lights / locks / climate); public exposure belongs on a lower-risk single-purpose host, not HA (`docs/design/deployment-hosts.md`). |
| TeslaMate | No | Polls the Tesla API on a schedule, not car-initiated push; conflicts with the hard "never wake the car" requirement (`knowledge/gideon-ha/tesla-no-wake.md`). |
| Official HA `tesla_fleet` integration | Not now | Polling (`cloud_polling`), not push; setup runs another OAuth flow (may wake the car once). `KNOWN_STEPS["tesla_fleet"]` in `src/gideon/dev/onboard.py` serves **that** path (on-demand guidance when someone asks for the car's battery level) and is untouched here; revisit after `tesla.status` becomes `enabled`. |
| Teslemetry / Tessie (hosted) | No | Paid subscription, explicitly ruled out. |

## 2. Data path

```
Car (firmware 2023.20.6+)
  → public <domain>:<telemetry port>  (mTLS: the car verifies our server cert, we verify the car's client cert; no TLS-terminating proxy in between)
  → NPM (Ubuntu4 .4) nginx stream module, ssl_preread pure TCP passthrough (no decryption, no cert caching)
  → Ubuntu4 (.4) fleet-telemetry container (NPM stream forwards to the local container port; mTLS terminates in the container; official image, only config.json changes; all docker workloads live on Ubuntu4, not the server)
  → built-in MQTT dispatcher → HA's Mosquitto broker (10.0.1.252, LAN, plain MQTT + user/password)
  → HA MQTT sensors (built per the continuation page's "Entity naming")
  → Gideon `tesla.status`: reads only these HA entities' state + last_updated, ⛔ never touches the car or sends commands
```

Only two public entry points: `https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem` (public key proving the app's
identity; plain HTTPS, NPM terminates TLS normally) and `<domain>:<telemetry port>` (mTLS, hardened per §3). They are different in
nature; ⛔ do not configure them the same way.

## 3. Public-exposure security review (by gideon-hosts)

**Medium risk; acceptable with preconditions.** Key conclusions:

1. Router port-forward vs NPM stream TCP passthrough → **NPM stream**. DNS points to .4, so traffic enters through the existing,
   monitored Ubuntu4/NPM hop, reusing its access logs and source-IP records, instead of a new router forward the network audit cannot
   see. Precondition: NPM stream must be pure TCP passthrough (no unwrapping, no SNI termination, no cert handling). Cost: Ubuntu4
   becomes part of the attack surface and needs equal hardening.
2. Hardening: non-standard port (443 stays with NPM HTTPS); UFW opens exactly that one port, with no source-IP restriction (Tesla
   vehicle egress IPs are unreliable to maintain; range filters would block roaming cars); a fail2ban jail on mTLS handshake failures /
   bad certificates, looser than the SSH jail; logs go into the existing `services/home_network_monitor` evidence mechanism after the
   same secret/token redaction scan.
3. Container isolation: dedicated docker network, non-root user, mounts only the cert dir (read-only) and config; no debug log level in production.
4. `netsec-monitor` additions: abnormal connection counts on the new port and abnormal mTLS handshake failure rates; no "non-Tesla IP" detection (noise, not signal).
5. Whether to do it at all: the Fleet Telemetry protocol requires a publicly reachable mTLS endpoint; self-hosting vs Teslemetry only
   changes whose server is exposed. Go with NPM stream, and record the new public entry point in the `home_network_monitor` baseline
   (otherwise "no known public entry on the router" becomes false reassurance), adding the UFW rules / fail2ban jail to its checks.

**Rollout status**:
- Container compose follows "dedicated network, non-root, read-only mounts, one port" (`services/tesla_fleet_telemetry/docker-compose.yml`).
- Port 8443 is forwarded to 1.4; the container runs hardened (non-root, cap_drop ALL, read_only, 256m/0.5 CPU, no-new-privileges,
  handshake error logging on). The audit probes 8443, plus `ubuntu4_monitor.py` (ufw, container, handshake-failure spikes, image
  version / new releases). The router's stock firmware has no ipset / GeoIP, so nothing is filtered at the router. **CA/US source
  filtering + rate limiting** is in `services/tesla_fleet_telemetry/bin/guard-8443.sh` (ipset + DOCKER-USER; ufw cannot govern docker
  published ports); it needs a one-time sudo run on 1.4 by the owner (`refresh` → `apply`, installs `guard-8443.service`). fail2ban is
  not yet installed on 1.4 (also needs sudo).
- UFW rules, fail2ban jail, new `netsec-monitor` checks and the audit baseline update can only be verified once the endpoint is live;
  tracked in progress, not as placeholder tickets.

Signal list and monthly cost estimate are on the [continuation page](tesla-telemetry-ops.md) §5. Bottom line: 5 fields at a 300-second
minimum interval, conservative upper bound ~43,200 signals/month ≈ USD 0.29, within 3% of the USD 10/month free credit.

## 4. One-time owner steps (listed together, one Bark)

1. Register a developer account on `developer.tesla.com`, create an app (Client ID/Secret), attach a payment method (without one the
   free cap is lower and service stops when exceeded; see the official billing docs).
2. A domain (or subdomain) the owner controls, with DNS pointing at the home public IP (or DDNS).
3. Publish the EC public key generated by this design at `/.well-known/appspecific/com.tesla.3p.public-key.pem` on that domain (normal HTTPS via NPM).
4. Grant the new app a "virtual key" in the Tesla app or on the car (owner confirmation; Gideon cannot click this).
5. Once the §3 NPM stream forward and router/DNS are live, tell Gideon "done"; gideon-dev then signs and pushes fleet_telemetry_config,
   starts the container, wires HA MQTT entities and runs live acceptance (see [continuation](tesla-telemetry-ops.md)).
