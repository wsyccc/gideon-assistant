// APNs delivery over HTTP/2 with an ES256 JWT provider token.
//
// The official open-source bark-server (github.com/finb/bark-server) publishes the
// APNs key that the stock Bark iOS app (bundle id `me.fin.bark`) accepts. This public
// export does not embed any key: download that public key yourself (or use your own
// re-signed Bark build) and point BARK_APNS_KEY_FILE at the .p8/.pem file.

import http2 from 'node:http2';
import { createSign, createPrivateKey } from 'node:crypto';
import { readFileSync } from 'node:fs';

const DEFAULT_PRIVATE_KEY = null;  // see header: supply BARK_APNS_KEY_FILE

const TOPIC = process.env.BARK_APNS_TOPIC || 'me.fin.bark';
const KEY_ID = process.env.BARK_APNS_KEY_ID || 'LH4T9V5U4R';
const TEAM_ID = process.env.BARK_APNS_TEAM_ID || '5U8LBRXG3A';
const APNS_HOST = process.env.BARK_APNS_HOST || 'https://api.push.apple.com';

const PAYLOAD_MAXIMUM = 4096;

function loadPrivateKey() {
  const file = process.env.BARK_APNS_KEY_FILE;
  if (!file && !DEFAULT_PRIVATE_KEY) {
    throw new Error('BARK_APNS_KEY_FILE is not set (no APNs key is embedded in this export)');
  }
  const pem = file ? readFileSync(file, 'utf8') : DEFAULT_PRIVATE_KEY;
  return createPrivateKey(pem);
}

let privateKey = null;  // loaded lazily on first push, so the server still starts without a key

// ---- JWT provider token (cached, refreshed hourly per Apple's guidance) ----
let cachedToken = null;
let cachedAt = 0;

function b64url(input) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(input);
  return buf.toString('base64url');
}

function providerToken() {
  const now = Math.floor(Date.now() / 1000);
  // Apple accepts a token for up to 60 min; refresh well before that.
  if (cachedToken && now - cachedAt < 50 * 60) return cachedToken;

  const header = b64url(JSON.stringify({ alg: 'ES256', kid: KEY_ID }));
  const payload = b64url(JSON.stringify({ iss: TEAM_ID, iat: now }));
  const signingInput = `${header}.${payload}`;

  const signer = createSign('SHA256');
  signer.update(signingInput);
  // APNs requires the raw (r||s) JWS signature, not DER.
  const sig = signer.sign({ key: (privateKey ??= loadPrivateKey()), dsaEncoding: 'ieee-p1363' });

  cachedToken = `${signingInput}.${b64url(sig)}`;
  cachedAt = now;
  return cachedToken;
}

// ---- HTTP/2 connection (single long-lived, auto-reconnect) ----
let client = null;

function getClient() {
  if (client && !client.closed && !client.destroyed) return client;
  const c = http2.connect(APNS_HOST);
  client = c;
  // Any error/GOAWAY/close -> destroy and drop the reference so the next push
  // reconnects cleanly instead of reusing a half-broken session. (M3)
  const teardown = (err) => {
    if (err) console.error(`[apns] session ${err.message || 'closed'}`);
    try {
      c.destroy();
    } catch {
      /* already gone */
    }
    if (client === c) client = null;
  };
  c.on('error', teardown);
  c.on('goaway', () => teardown());
  c.on('close', () => {
    if (client === c) client = null;
  });
  c.setTimeout(60_000, () => {
    // idle timeout: recreate on next push
    teardown();
  });
  return client;
}

// Build the APNs JSON payload from a normalized push message, matching the
// behavior of the Go reference (bark-server/apns/apns.go).
function buildPayload(msg) {
  const aps = { 'mutable-content': 1 };

  if (msg.isDelete) {
    aps['content-available'] = 1;
  } else {
    const alert = {};
    if (msg.title) alert.title = msg.title;
    if (msg.subtitle) alert.subtitle = msg.subtitle;
    alert.body = msg.body || '';
    aps.alert = alert;
    aps.sound = msg.sound;
    aps.category = 'myNotificationCategory';
    if (msg.ext.group != null) aps['thread-id'] = String(msg.ext.group);
  }

  const payload = { aps };
  // All ext params become lowercase top-level custom keys (stringified),
  // exactly like the reference server.
  for (const [k, v] of Object.entries(msg.ext)) {
    payload[k.toLowerCase()] = String(v);
  }
  return payload;
}

/**
 * Push a message. Returns { code, error }.
 * @param {{deviceToken:string,id?:string,title?:string,subtitle?:string,
 *          body?:string,sound:string,isDelete:boolean,ext:Object}} msg
 */
export function push(msg) {
  return new Promise((resolve) => {
    const payload = buildPayload(msg);
    const body = Buffer.from(JSON.stringify(payload));

    if (body.length > PAYLOAD_MAXIMUM) {
      return resolve({ code: 400, error: new Error('payload too large') });
    }

    const headers = {
      ':method': 'POST',
      ':path': `/3/device/${msg.deviceToken}`,
      authorization: `bearer ${providerToken()}`,
      'apns-topic': TOPIC,
      'apns-push-type': msg.isDelete ? 'background' : 'alert',
      'apns-priority': msg.isDelete ? '5' : '10',
      'apns-expiration': String(Math.floor(Date.now() / 1000) + 24 * 3600),
      'content-type': 'application/json',
      'content-length': body.length,
    };
    if (msg.id) headers['apns-collapse-id'] = msg.id;

    // Wrap the whole request setup: session.request() throws synchronously on
    // an invalid pseudo-header (e.g. a malformed device token in :path), which
    // would otherwise reject this promise. Resolve {code:500} instead. (M-B)
    try {
      const session = getClient();
      const req = session.request(headers);
      let status = 0;
      let data = '';

      req.on('response', (h) => {
        status = h[':status'];
      });
      req.setEncoding('utf8');
      req.on('data', (chunk) => {
        data += chunk;
      });
      req.on('end', () => {
        if (status === 200) return resolve({ code: 200, error: null });
        let reason = data;
        try {
          reason = JSON.parse(data).reason || data;
        } catch {
          /* keep raw */
        }
        resolve({ code: status || 500, error: new Error(reason || `apns status ${status}`) });
      });
      req.on('error', (err) => {
        resolve({ code: 500, error: err });
      });

      req.end(body);
    } catch (err) {
      resolve({ code: 500, error: err });
    }
  });
}

export const apnsConfig = { TOPIC, KEY_ID, TEAM_ID, APNS_HOST };
