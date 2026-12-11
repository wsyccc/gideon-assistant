// Simple, dependency-free key -> deviceToken store persisted to a JSON file.
// A device "key" is an opaque handle the iOS app stores; it maps to the real
// APNs device token. Registration issues (or reuses) a key for a token.

import { randomBytes } from 'node:crypto';
import { readFileSync, writeFileSync, mkdirSync, renameSync } from 'node:fs';
import { dirname, join } from 'node:path';

export class Store {
  constructor(dataDir) {
    this.file = join(dataDir, 'devices.json');
    this.map = new Map(); // key -> token
    this._loaded = false;
    mkdirSync(dataDir, { recursive: true });
    this._load();
  }

  _load() {
    try {
      const raw = readFileSync(this.file, 'utf8');
      const obj = JSON.parse(raw);
      this.map = new Map(Object.entries(obj));
    } catch (err) {
      if (err.code !== 'ENOENT') {
        console.error(`[store] failed to load ${this.file}: ${err.message}`);
      }
      this.map = new Map();
    }
    this._loaded = true;
  }

  _persist() {
    const obj = Object.fromEntries(this.map);
    const tmp = this.file + '.tmp';
    mkdirSync(dirname(this.file), { recursive: true });
    writeFileSync(tmp, JSON.stringify(obj), 'utf8');
    renameSync(tmp, this.file); // atomic replace
  }

  // Generate a URL-safe 22-char random device key.
  static newKey() {
    return randomBytes(16).toString('base64url'); // 22 chars, [A-Za-z0-9_-]
  }

  // Returns the device token for a key, or undefined if unknown/unregistered.
  tokenByKey(key) {
    const t = this.map.get(key);
    return t && t.length > 0 ? t : undefined;
  }

  // Save token for the given key. If key is empty, a new key is generated.
  // Returns the (possibly newly created) key.
  saveTokenByKey(key, token) {
    if (!key) key = Store.newKey();
    this.map.set(key, token);
    this._persist();
    return key;
  }

  count() {
    return this.map.size;
  }
}
