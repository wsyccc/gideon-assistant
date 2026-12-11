# For agents: how to push an iPhone notification through this Bark service

This is the **calling contract** for automation agents and scripts. Copy it as-is; do not guess other endpoints.

---

## 0. The only things to confirm first

```
BASE_URL = https://<your-domain>/<BARK_PATH_PREFIX>
DEVICE_KEY = <BARK_KEY>
```

- `BASE_URL` = public domain + **private path prefix** (replace `<your-domain>` with the real domain, e.g. `https://bark.example.com/<BARK_PATH_PREFIX>`).
- **The prefix is mandatory**: requests without it always return `404` — that is how this service stays private.
- `DEVICE_KEY` identifies the target iPhone (the owner's phone). Use another key to push to another device.
- For local testing use `http://127.0.0.1:8080/<BARK_PATH_PREFIX>` (no public domain needed).

---

## 1. Quickest call (recommended: POST JSON)

```
POST {BASE_URL}/push
Content-Type: application/json

{"device_key": "<BARK_KEY>", "title": "Title", "body": "Body"}
```

Success: `{"code":200,"message":"success","timestamp":...}`. `code==200` means APNs accepted it.

curl:
```bash
curl -X POST "https://<your-domain>/<BARK_PATH_PREFIX>/push" \
  -H 'Content-Type: application/json' \
  -d '{"device_key":"<BARK_KEY>","title":"Title","body":"Body","group":"scripts","sound":"minuet"}'
```

---

## 2. Alternative: GET path style (no body)

```
GET {BASE_URL}/{DEVICE_KEY}/{title}/{body}?group=xxx&sound=minuet
```
- Path forms: `/{key}/{body}`, `/{key}/{title}/{body}`, or `/{key}/{title}/{subtitle}/{body}`.
- Non-ASCII text, spaces and special characters must be **URL-encoded**. Parameters may go in the query string.
- JSON is easier (no encoding); use POST JSON for batches and complex parameters.

---

## 3. All parameters (all supported)

Everything except `device_key` (required) and `body` is optional. **Parameter names are case-insensitive** (lowercased server-side); parameter **values** (e.g. `level=timeSensitive`) are kept as-is.

| Parameter | Description |
|------|------|
| `title` | Title (larger font than body) |
| `subtitle` | Subtitle |
| `body` | Body (may be empty, but recommended) |
| `level` | Interruption level: `critical` (rings even when muted) / `active` (default, wakes screen) / `timeSensitive` (breaks through Focus) / `passive` (list only, no screen wake) |
| `volume` | Volume for `critical`, `0`–`10` |
| `sound` | Ringtone name, e.g. `minuet`/`alarm`/`bell` (**no `.caf`**; added server-side) |
| `call` | `1` = repeat the ringtone for 30 s |
| `badge` | App badge number |
| `group` | Group name; same-group notifications collapse in Notification Center |
| `icon` | Custom icon image URL (iOS 15+) |
| `url` | Link opened on tap (URL Scheme / Universal Link) |
| `copy` | Text to copy from the notification; defaults to the whole body |
| `autoCopy` | `1` = copy automatically (automatic below iOS 14.5; above it requires long-press/pull-down) |
| `isArchive` | `1` = save to history |
| `ttl` | History retention in seconds |
| `action` | `none` = tapping does nothing |
| `id` | Same `id` **replaces** the existing notification (good for progress updates) instead of adding one |
| `device_key` | Target device (single push) |
| `device_keys` | Array for batch push, e.g. `["k1","k2"]` (max 1000 per request) |

**Silent/background push**: pass `delete=1` → background push, no banner (e.g. to clear the badge).

---

## 4. Snippets

**Plain completion notice**
```json
{"device_key":"<BARK_KEY>","title":"Job done ✅","body":"Processed 1234 rows","group":"ETL"}
```

**Urgent alert (breaks through Focus + rings)**
```json
{"device_key":"<BARK_KEY>","title":"⚠️ Disk alert","body":"Root partition at 3% free","level":"timeSensitive","sound":"alarm","url":"https://grafana.example.com"}
```

**Progress update (same notification refreshed, no spam)**
```json
{"device_key":"<BARK_KEY>","id":"deploy-42","title":"Deploying","body":"Step 3/5"}
```

**Batch push to several devices**
```json
{"device_keys":["<BARK_KEY>","another-key"],"title":"Broadcast","body":"hi"}
```
Batch responses look like `{"code":200,...,"data":[{"code":200,"device_key":"..."}, ...]}` with a per-device result.

---

## 5. Python (zero dependencies, stdlib)

```python
import json, urllib.request

BASE = "https://<your-domain>/<BARK_PATH_PREFIX>"
KEY  = "<BARK_KEY>"

def bark(body, title=None, **params):
    p = {"device_key": KEY, "body": str(body)}
    if title: p["title"] = title
    p.update(params)
    req = urllib.request.Request(f"{BASE}/push", data=json.dumps(p).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())

bark("Script finished ✅", title="Job notice", group="scripts", sound="minuet")
```
> `examples/notify.py` in the repo is a ready-to-use version of the same helper.

## 6. Node.js (zero dependencies)

```js
const BASE = "https://<your-domain>/<BARK_PATH_PREFIX>";
const KEY  = "<BARK_KEY>";

await fetch(`${BASE}/push`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ device_key: KEY, title: "Job notice", body: "Finished", group: "scripts" }),
}).then(r => r.json());
```

---

## 7. Response codes & troubleshooting

| code | Meaning / what to check |
|------|-------------|
| `200` | Success, handed to APNs |
| `400` `device key is empty` | `device_key` missing |
| `400` `failed to get device token: key not found` | Wrong `device_key`, or the device is not registered |
| `400` `device token is invalid` | (on register) invalid token |
| `401` | Basic Auth is enabled; send `-u user:password` (registration unaffected; only pushes are gated) |
| `404` | **Wrong prefix or domain** (most common: the `/<BARK_PATH_PREFIX>` segment is missing) |
| `429` `too many requests` | Rate limited (default 300/min per IP) |
| `429` `too many device_keys` | Batch larger than 1000 |
| `429` `device capacity reached` | (on register) device cap reached |

**Notes**
- 300 requests/min per IP; don't hammer it in a tight loop — use `device_keys` for batches.
- `code:200` only means APNs accepted it. If no banner appears, it is usually iOS notification settings / Focus / deliver-quietly, not this service. Use `level=timeSensitive` for important notices.
- Callers only need `device_key`; the app's "Device Token" is the underlying APNs address and is not used by callers.

---
References: [Bark](https://github.com/finb/bark) · [bark-server API_V2](https://github.com/Finb/bark-server/blob/master/docs/API_V2.md) · [Bark tutorial](https://github.com/Finb/Bark/blob/master/docs/en-us/tutorial.md)
