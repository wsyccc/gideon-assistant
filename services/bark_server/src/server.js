// Zero-dependency Bark server, compatible with the official Bark iOS app.
// Reimplements github.com/finb/bark-server's HTTP API in Node.js.

import http from 'node:http';
import { createHash, timingSafeEqual } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { Store } from './store.js';
import { push as apnsPush, apnsConfig } from './apns.js';

const PORT = parseInt(process.env.PORT || '8080', 10);
const HOST = process.env.HOST || '0.0.0.0';
// fileURLToPath (not .pathname) so install paths with spaces/unicode work. (L1)
const DATA_DIR = process.env.BARK_DATA_DIR || fileURLToPath(new URL('../data/', import.meta.url));
const BASIC_USER = process.env.BARK_USER || '';
const BASIC_PASSWORD = process.env.BARK_PASSWORD || '';
// Secret path prefix that gates the ENTIRE server (register + push). Requests
// not carrying it get a bare 404, so strangers can't even register. This is
// how you make the server private: put the secret in the URL the iOS app uses
// as its "server address" (the app carries it on every request automatically).
// e.g. BARK_PATH_PREFIX=j8Kx2mQ9wF3nZp  ->  app server = https://host/j8Kx2mQ9wF3nZp
const PATH_PREFIX = normalizePrefix(process.env.BARK_PATH_PREFIX || '');
function normalizePrefix(p) {
  p = p.trim().replace(/^\/+|\/+$/g, ''); // strip surrounding slashes
  return p ? '/' + p : '';
}
// Per-IP fixed-window rate limit (requests/min). 0 disables.
const RATE_LIMIT = parseInt(process.env.BARK_RATE_LIMIT || '300', 10);
// Trust X-Forwarded-For (enable only behind your own reverse proxy).
const TRUST_PROXY = process.env.BARK_TRUST_PROXY === '1' || process.env.BARK_TRUST_PROXY === 'true';
// Max keys allowed in one batch push. (H2)
const MAX_BATCH = parseInt(process.env.BARK_MAX_BATCH || '1000', 10);
// Max concurrent APNs requests fired from one batch. (H2)
const BATCH_CONCURRENCY = parseInt(process.env.BARK_BATCH_CONCURRENCY || '16', 10);
// Cap on total registered devices (0 = unlimited). Guards disk-fill via open
// registration. (H3)
const MAX_DEVICES = parseInt(process.env.BARK_MAX_DEVICES || '0', 10);
// Hard cap on the rate-limiter map so spoofed IPs can't exhaust memory. (M1)
const RL_MAX_BUCKETS = 100_000;

const VERSION = '1.0.0-node';
const BUILD_DATE = process.env.BARK_BUILD_DATE || 'source';

const store = new Store(DATA_DIR);

// ---- per-IP rate limiter (in-memory, fixed 60s window) ----
const rlBuckets = new Map(); // ip -> { count, resetAt }
function rateLimited(ip) {
  if (!RATE_LIMIT) return false;
  const t = Date.now();
  let b = rlBuckets.get(ip);
  if (!b || t >= b.resetAt) {
    // Bound map size: if we're at the cap and this is a new IP, fail closed
    // (treat as limited) rather than let spoofed IPs exhaust memory. (M1)
    if (!b && rlBuckets.size >= RL_MAX_BUCKETS) return true;
    b = { count: 0, resetAt: t + 60_000 };
    rlBuckets.set(ip, b);
  }
  b.count++;
  return b.count > RATE_LIMIT;
}
// prune expired buckets so the map can't grow unbounded
setInterval(() => {
  const t = Date.now();
  for (const [ip, b] of rlBuckets) if (t >= b.resetAt) rlBuckets.delete(ip);
}, 5 * 60_000).unref();

function clientIP(req) {
  if (TRUST_PROXY) {
    const xff = req.headers['x-forwarded-for'];
    if (xff) {
      // Take the LAST hop (appended by your own trusted proxy), not the first
      // (fully client-controlled and spoofable). (M1)
      const parts = xff.split(',');
      const last = parts[parts.length - 1].trim();
      if (last) return last;
    }
  }
  return req.socket.remoteAddress || 'unknown';
}

// Constant-time credential check to avoid a timing side channel. (H1)
function authOk(header) {
  const expected = 'Basic ' + Buffer.from(`${BASIC_USER}:${BASIC_PASSWORD}`).toString('base64');
  // Hash both to fixed length so timingSafeEqual never early-returns on length.
  const a = createHash('sha256').update(header || '').digest();
  const b = createHash('sha256').update(expected).digest();
  return timingSafeEqual(a, b);
}

// ---- response helpers (match bark-server CommonResp shape) ----
const now = () => Math.floor(Date.now() / 1000);
const commonResp = (code, message, extra = {}) => ({ code, message, timestamp: now(), ...extra });
const success = () => commonResp(200, 'success');
const failed = (code, message) => commonResp(code, message);
const dataResp = (v) => commonResp(200, 'success', { data: v });

function sendJSON(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8' });
  res.end(body);
}
function sendText(res, status, text) {
  res.writeHead(status, { 'content-type': 'text/plain; charset=utf-8' });
  res.end(text);
}

// ---- request body reader ----
function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (c) => {
      size += c.length;
      if (size > 5 * 1024 * 1024) {
        // 5 MB cap; APNs payloads are tiny, this only guards abuse.
        reject(new Error('request body too large'));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function parseUrlEncoded(str, into) {
  const sp = new URLSearchParams(str);
  for (const [k, v] of sp) into[k.toLowerCase()] = v;
}

// ---- core push logic (mirrors bark-server push()) ----
async function doPushWithParams(params) {
  const msg = { id: '', deviceKey: '', title: '', subtitle: '', body: '', sound: '1107', isDelete: false, ext: {} };

  for (const [rawKey, val] of Object.entries(params)) {
    const key = rawKey.toLowerCase();
    if (val !== null && typeof val === 'object' && !Array.isArray(val)) {
      // nested object (e.g. ext_params) -> merge into ext
      for (const [k, v] of Object.entries(val)) msg.ext[k] = v;
      continue;
    }
    switch (key) {
      case 'id':
        msg.id = String(val);
        msg.ext.id = String(val);
        break;
      case 'device_key':
        msg.deviceKey = String(val);
        break;
      case 'subtitle':
        msg.subtitle = String(val);
        break;
      case 'title':
        msg.title = String(val);
        break;
      case 'body':
        msg.body = String(val);
        break;
      case 'sound': {
        const s = String(val);
        msg.sound = s.endsWith('.caf') ? s : s + '.caf';
        break;
      }
      case 'ext_params':
        break; // handled by object branch above
      default:
        msg.ext[key] = val;
    }
  }

  msg.isDelete = msg.ext.delete === '1' || msg.ext.delete === 1 || msg.ext.delete === 1.0;

  if (!msg.deviceKey) return { code: 400, error: 'device key is empty' };

  const emptyAlert = !msg.title && !msg.body && !msg.subtitle;
  if (emptyAlert) msg.body = 'Empty Message';

  const token = store.tokenByKey(msg.deviceKey);
  if (!token) return { code: 400, error: 'failed to get device token: key not found' };
  msg.deviceToken = token;

  const { code, error } = await apnsPush(msg);

  // Invalid token -> forget it so the app re-registers.
  if (code === 410 || (code === 400 && error && /BadDeviceToken/.test(error.message))) {
    store.saveTokenByKey(msg.deviceKey, '');
  }
  if (error) return { code: 500, error: `push failed: ${error.message}` };
  return { code: 200, error: null };
}

// Merge params for a push request following bark-server priority rules.
async function collectPushParams(req, url, pathParams) {
  const params = {};
  const ct = (req.headers['content-type'] || '').toLowerCase();
  const isJSON = ct.startsWith('application/json');

  const query = {};
  for (const [k, v] of url.searchParams) query[k.toLowerCase()] = v;

  let bodyParams = {};
  if (req.method === 'POST') {
    const raw = (await readBody(req)).toString('utf8');
    if (isJSON) {
      if (raw.trim()) {
        try {
          const parsed = JSON.parse(raw);
          if (parsed && typeof parsed === 'object') bodyParams = parsed;
        } catch {
          throw Object.assign(new Error('invalid json body'), { httpCode: 400 });
        }
      }
    } else {
      parseUrlEncoded(raw, bodyParams);
    }
  }

  if (isJSON) {
    // V2: body (low) < query (medium) < path (high)
    Object.assign(params, bodyParams, query, pathParams);
  } else {
    // V1: query (low) < body/post (medium) < path (high)
    Object.assign(params, query, bodyParams, pathParams);
  }
  return params;
}

// ---- routing ----
async function handle(req, res) {
  const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  const method = req.method;

  // rate limit ALL requests (incl. would-be 404s) so the server can't be
  // probed or hammered for free.
  if (rateLimited(clientIP(req))) {
    res.writeHead(429, { 'content-type': 'application/json; charset=utf-8', 'retry-after': '60' });
    res.end(JSON.stringify(failed(429, 'too many requests')));
    return;
  }

  // Secret path prefix gate: if configured, every request must carry it or it
  // gets a bare 404 (no hint the server even exists). Strip it before routing.
  let pathname = url.pathname;
  if (PATH_PREFIX) {
    if (pathname === PATH_PREFIX) {
      pathname = '/';
    } else if (pathname.startsWith(PATH_PREFIX + '/')) {
      pathname = pathname.slice(PATH_PREFIX.length);
    } else {
      res.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' });
      res.end('404 page not found');
      return;
    }
  }

  const rawSegments = pathname.split('/').filter((s) => s.length > 0);
  const path0 = rawSegments[0] || '';

  // basic auth (optional). Exempt health + register so the iOS app can still
  // register a device without credentials; only push (+ /info) require the
  // password. The app has no field to send basic-auth on registration.
  const skipAuth = path0 === '' || path0 === 'healthz' || path0 === 'ping' || path0 === 'register';
  if (BASIC_USER && !skipAuth) {
    if (!authOk(req.headers.authorization)) {
      res.writeHead(401, { 'www-authenticate': 'Basic realm="bark"' });
      res.end('unauthorized');
      return;
    }
  }

  // ---- misc endpoints ----
  if (rawSegments.length === 0) return sendText(res, 200, 'ok');
  if (rawSegments.length === 1) {
    if (path0 === 'healthz') return sendText(res, 200, 'ok');
    if (path0 === 'ping') return sendJSON(res, 200, commonResp(200, 'pong'));
    if (path0 === 'info') {
      return sendJSON(res, 200, {
        version: VERSION,
        build: BUILD_DATE,
        arch: `${process.platform}/${process.arch}`,
        commit: 'node',
        devices: store.count(),
        topic: apnsConfig.TOPIC,
      });
    }
  }

  // ---- register ----
  if (path0 === 'register') {
    // GET /register/:device_key -> existence check
    if (method === 'GET' && rawSegments.length === 2) {
      const deviceKey = decodeURIComponent(rawSegments[1]);
      if (!deviceKey) return sendJSON(res, 400, failed(400, 'device key is empty'));
      return store.tokenByKey(deviceKey)
        ? sendJSON(res, 200, success())
        : sendJSON(res, 400, failed(400, 'device key not found'));
    }
    // GET /register?... (compat, query) or POST /register (json/form)
    if (rawSegments.length === 1 && (method === 'GET' || method === 'POST')) {
      let info = {};
      if (method === 'GET') {
        for (const [k, v] of url.searchParams) info[k.toLowerCase()] = v;
      } else {
        const ct = (req.headers['content-type'] || '').toLowerCase();
        const raw = (await readBody(req)).toString('utf8');
        if (ct.startsWith('application/json')) {
          try {
            info = raw.trim() ? JSON.parse(raw) : {};
          } catch {
            return sendJSON(res, 400, failed(400, 'request bind failed: invalid json'));
          }
        } else {
          parseUrlEncoded(raw, info);
        }
      }
      let deviceKey = info.device_key || info.key || '';
      const deviceToken = info.device_token || info.devicetoken || '';
      if (!deviceToken) return sendJSON(res, 400, failed(400, 'device token is empty'));
      // APNs device tokens are hex. Enforcing charset (not just length) also
      // guarantees the token can't inject into the APNs :path pseudo-header. (M-B)
      if (typeof deviceToken !== 'string' || !/^[0-9a-fA-F]{64,160}$/.test(deviceToken)) {
        return sendJSON(res, 400, failed(400, 'device token is invalid'));
      }
      // Cap total devices so open registration can't fill the disk. A brand-new
      // key (not re-registering an existing one) is rejected once at capacity. (H3)
      if (MAX_DEVICES > 0 && !store.tokenByKey(deviceKey) && store.count() >= MAX_DEVICES) {
        return sendJSON(res, 429, failed(429, 'device capacity reached'));
      }
      const newKey = store.saveTokenByKey(typeof deviceKey === 'string' ? deviceKey : '', deviceToken);
      return sendJSON(res, 200, dataResp({ key: newKey, device_key: newKey, device_token: deviceToken }));
    }
    return sendJSON(res, 404, failed(404, 'not found'));
  }

  // ---- push (v2 explicit) ----
  if (path0 === 'push' && rawSegments.length === 1 && method === 'POST') {
    try {
      return await handlePush(req, res, url, {});
    } catch (err) {
      return sendJSON(res, err.httpCode || 500, failed(err.httpCode || 500, err.message));
    }
  }

  // ---- push (compat path patterns) ----
  // /:device_key | /:device_key/:body | /:device_key/:title/:body | /:device_key/:title/:subtitle/:body
  if ((method === 'GET' || method === 'POST') && rawSegments.length >= 1 && rawSegments.length <= 4) {
    const seg = rawSegments.map((s) => safeDecode(s));
    const pathParams = {};
    pathParams.device_key = seg[0];
    if (seg.length === 2) {
      pathParams.body = seg[1];
    } else if (seg.length === 3) {
      pathParams.title = seg[1];
      pathParams.body = seg[2];
    } else if (seg.length === 4) {
      pathParams.title = seg[1];
      pathParams.subtitle = seg[2];
      pathParams.body = seg[3];
    }
    try {
      return await handlePush(req, res, url, pathParams);
    } catch (err) {
      return sendJSON(res, err.httpCode || 500, failed(err.httpCode || 500, err.message));
    }
  }

  return sendJSON(res, 404, failed(404, 'not found'));
}

function safeDecode(s) {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

async function handlePush(req, res, url, pathParams) {
  const params = await collectPushParams(req, url, pathParams);

  // Batch push: device_keys (string csv or array). Only meaningful for v2.
  let deviceKeys = null;
  if (params.device_keys != null) {
    const dk = params.device_keys;
    if (typeof dk === 'string') deviceKeys = dk.split(',').map((s) => s.trim()).filter(Boolean);
    else if (Array.isArray(dk)) deviceKeys = dk.map((x) => String(x));
    delete params.device_keys;
  }

  if (!deviceKeys || deviceKeys.length === 0) {
    const { code, error } = await doPushWithParams(params);
    if (error) return sendJSON(res, code, failed(code, error));
    return sendJSON(res, 200, success());
  }

  // Reject oversized batches instead of fanning out unbounded work. (H2)
  if (deviceKeys.length > MAX_BATCH) {
    return sendJSON(res, 400, failed(400, `too many device_keys (max ${MAX_BATCH})`));
  }

  // Batch with bounded concurrency so we don't spawn N in-flight APNs streams
  // or hold N concurrent promises at once. (H2)
  const results = new Array(deviceKeys.length);
  let next = 0;
  const worker = async () => {
    while (next < deviceKeys.length) {
      const i = next++;
      const key = deviceKeys[i];
      // Per-key try/catch so one throwing push (e.g. a disk error in the
      // invalid-token cleanup) can't reject Promise.all and lose the batch. (M-A)
      try {
        const { code, error } = await doPushWithParams({ ...params, device_key: key });
        results[i] = error ? { code, device_key: key, message: error } : { code, device_key: key };
      } catch (e) {
        results[i] = { code: 500, device_key: key, message: String(e && e.message ? e.message : e) };
      }
    }
  };
  const pool = Array.from({ length: Math.min(BATCH_CONCURRENCY, deviceKeys.length) }, worker);
  await Promise.all(pool);
  return sendJSON(res, 200, dataResp(results));
}

// ---- server ----
const server = http.createServer((req, res) => {
  handle(req, res).catch((err) => {
    console.error(`[server] unhandled: ${err.stack || err.message}`);
    if (!res.headersSent) sendJSON(res, 500, failed(500, 'internal error'));
    else res.end();
  });
});

server.listen(PORT, HOST, () => {
  console.log(`bark-server (node) listening on http://${HOST}:${PORT}`);
  console.log(`  apns topic : ${apnsConfig.TOPIC}`);
  console.log(`  data dir   : ${DATA_DIR}`);
  console.log(`  devices    : ${store.count()}`);
  console.log(`  path prefix: ${PATH_PREFIX ? PATH_PREFIX + ' (server is PRIVATE)' : 'none (server is OPEN — anyone can register/push!)'}`);
  console.log(`  rate limit : ${RATE_LIMIT ? RATE_LIMIT + '/min per IP' : 'disabled'}`);
  console.log(`  basic auth : ${BASIC_USER ? `enabled on push+info (user "${BASIC_USER}")` : 'disabled'}`);
  console.log(`  trust proxy: ${TRUST_PROXY ? 'yes (X-Forwarded-For last hop)' : 'no'}`);
  console.log(`  max batch  : ${MAX_BATCH} keys (concurrency ${BATCH_CONCURRENCY})`);
  console.log(`  max devices: ${MAX_DEVICES > 0 ? MAX_DEVICES : 'unlimited'}`);
});

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => {
    console.log(`\n${sig} received, shutting down.`);
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 3000).unref();
  });
}
