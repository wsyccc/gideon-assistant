# -*- coding: utf-8 -*-
"""Master copy of Gideon's own secrets: `gideon.secret` in the gideon DB on the Synology; each machine's local cache = 600 files.

- put: value from a 600 file -> DB; get-to-file / refresh: DB -> 600 file (atomic write). ⛔ Values never pass through argv / logs / exception
  strings (SQL via psql stdin; failures report only the first line, masked).
- Separate from the dev harness's dev_harness_secret (read-only there, see agents/creds.py).
- Read-back after writes: success only when the sha256 computed in the DB == local; after get, the local file's sha256 == the DB's.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .agents.base import write_private
from .dev import backlogdb as BD

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,60}$")
#: Known secrets -> default local cache path (rebuilt by refresh)
KNOWN = {"qwen.key": "~/.config/gideon/qwen.key", "mcp-gateway.pw": "~/.config/gideon/mcp-gateway.pw",
         "bark.env": "~/.config/gideon/bark.env", "ai-usage.env": "~/.config/gideon/ai-usage.env",
         "model-panel.token": "~/.config/gideon/model-panel.token"}


class SecretError(RuntimeError):
    """⛔ Messages never carry values: only names, stages and the masked first line."""


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def read_value(path: Path) -> str:
    """Read a 600 file (looser than 600 -> refused); strip surrounding whitespace."""
    try:
        st = path.stat()
        if st.st_mode & 0o077:
            raise SecretError(f"{path} permissions looser than 600, refusing to read (chmod 600)")
        v = path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise SecretError(f"cannot read {path}: {type(e).__name__}") from None
    if not v:
        raise SecretError(f"{path} is empty")
    return v


@dataclass
class SecretStore:
    pg: BD.Pg
    schema: str = "gideon"
    host: str = ""

    def _run(self, sql: str, value: str = "") -> str:
        try:
            return self.pg.run(sql)
        except BD.DbError as e:
            head = (str(e).splitlines() or [""])[0][:160]
            if value:
                head = head.replace(value, "<打码>")  # shared redaction marker (asserted across modules)
            raise SecretError(f"{type(e).__name__}:{head}") from None

    def put(self, name: str, value: str) -> str:
        """Write + read back; -> sha256."""
        if not NAME_RE.match(name):
            raise SecretError(f"invalid secret name: {name!r}")
        if not value:
            raise SecretError("value is empty")
        h = sha(value)
        t = f"{self.schema}.secret"
        self._run(
            f"INSERT INTO {t} (name, value, sha256, changed_by) VALUES "
            f"({BD.lit(name)}, {BD.lit(value)}, {BD.lit(h)}, {BD.lit(self.host)}) "
            f"ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, sha256 = EXCLUDED.sha256, "
            f"rev = {t}.rev + CASE WHEN {t}.sha256 = EXCLUDED.sha256 THEN 0 ELSE 1 END, "
            f"changed_by = EXCLUDED.changed_by, changed_at = now();", value)
        back = self.digest(name)
        if back != h:
            raise SecretError(f"{name} read-back sha256 mismatch (DB {back[:12]} != local {h[:12]})")
        return h

    def create(self, name: str, value: str) -> bool:
        """Write only if not in the DB yet (two concurrent inits must not overwrite each other) → whether this call wrote it. The DB value wins; read it back separately."""
        if not NAME_RE.match(name) or not value:
            raise SecretError(f"invalid secret name or empty value: {name!r}")
        self._run(f"INSERT INTO {self.schema}.secret (name, value, sha256, changed_by) VALUES ({BD.lit(name)}, "
                  f"{BD.lit(value)}, {BD.lit(sha(value))}, {BD.lit(self.host)}) ON CONFLICT (name) DO NOTHING;", value)
        got = self.digest(name)
        if not got:
            raise SecretError(f"{name}: row missing on read-back after write")
        return got == sha(value)

    def digest(self, name: str) -> str:
        """The sha256 in the DB (computed by the DB from the stored value, not a trusted column); absent -> ''."""
        return self._run(f"SELECT encode(sha256(convert_to(value, 'UTF8')), 'hex') FROM {self.schema}.secret "
                         f"WHERE name = {BD.lit(name)};").strip()

    def names(self) -> list[str]:
        """**Names** of all secrets in the DB (⛔ no values), for the capability catalog."""
        out = self._run(f"SELECT name FROM {self.schema}.secret ORDER BY name;")
        return [x.strip() for x in out.splitlines() if x.strip()]

    def get_value(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise SecretError(f"invalid secret name: {name!r}")
        v = self._run(f"SELECT value FROM {self.schema}.secret WHERE name = {BD.lit(name)};").rstrip("\n")
        if not v:
            raise SecretError(f"not in the DB: {name}")
        return v

    def get_to_file(self, name: str, dest: Path) -> str:
        """DB -> 600 file; read the file back and compare its sha256 with the DB. -> sha256."""
        for _ in range(3):                  # value changed in the DB mid-write (rotation vs refresh) → fetch and rewrite, never leave the old one on disk
            v = self.get_value(name)
            write_private(dest, v + "\n")
            mode = dest.stat().st_mode & 0o777
            got = sha(read_value(dest))
            if mode == 0o600 and got == self.digest(name):
                return got
        raise SecretError(f"{name} file read-back mismatch (mode={oct(mode)})")

    def refresh(self) -> dict[str, str]:
        """Rebuild local caches of all known secrets; -> {name: first 12 hex of sha256 | failed: reason}."""
        out = {}
        for name, path in KNOWN.items():
            try:
                out[name] = self.get_to_file(name, Path(os.path.expanduser(path)))[:12]
            except SecretError as e:
                out[name] = f"failed: {e}"
        return out


def load_store(root: Path | None = None) -> SecretStore:
    from .config import REPO_ROOT
    from .hostid import host_id
    conf = BD.load_conf(root or REPO_ROOT)
    if conf is None:
        raise SecretError("no config/backlog.toml (store=db): the secret table shares the gideon DB with the backlog")
    host = host_id()
    return SecretStore(BD.pg_for(conf, host, appname="gideon-secret"), conf.schema, host)


def get(name: str) -> str:
    """For services: fetch a secret value (keep it in memory, ⛔ never print / persist it)."""
    return load_store().get_value(name)


def put(name: str, value: str) -> str:
    """For services: write a secret back (e.g. a rotated token); returns only after a matching sha256 read-back."""
    return load_store().put(name, value)
