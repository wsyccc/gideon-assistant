# -*- coding: utf-8 -*-
"""NAS recording library (doc docs/design/voice-speak.md): synthesized, word-checked audio goes to [clips].dir on the NAS (700 / 600),
text / vector / path / voice version / engine version to NAS PG `gideon.voice_clip` (real[] + friday embedding, no separate vector service).

Key = voice + version + profile fingerprint + engine tag + per-segment tone; change any and old recordings are not found. Exact text first, then candidates by vector,
reused only if `samecontent` says the content is the same. Every failure here just means "none", ⛔ never blocks synthesis.
"""
from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
import secrets
import subprocess
import sys

from ..config import REPO_ROOT
from . import VoiceFail, profiles, samecontent

FLAG = "DISABLED"
TAG_FILE = "engine.tag"          # which engine the engine host uses now (written on engine change); others look up the library by it
MAX_WAV = 20 << 20
KEY_COLUMNS = ("voice_id", "voice_version", "voice_sha", "engine_tag", "moods")


def _flag(cfg: dict) -> str:
    """The disable flag sits at the top of the voice directory: other machines check it with the library; once disabled old recordings do not play."""
    return posixpath.join(posixpath.dirname(cfg["profiles"]["dir"]), FLAG)


def set_enabled(cfg: dict, on: bool, run=subprocess.run) -> None:
    f = _flag(cfg)
    # the whole voice directory is already deleted (after purge --nas) = nothing to disable, success
    script = f"rm -f -- {f} && test ! -e {f}" if on else \
        f"[ -d {posixpath.dirname(f)} ] || exit 0; umask 077; : > {f} && test -e {f}"
    r = profiles._ssh(cfg, script, run, 15)
    if r is None or r.returncode != 0:
        raise VoiceFail("nas_unavailable", "disable flag on the NAS not changed, recordings in the library keep their old state; run again when the NAS is fine", "clips")


def _tag_path(cfg: dict) -> str:
    return posixpath.join(posixpath.dirname(cfg["profiles"]["dir"]), TAG_FILE)


def engine_tag(cfg: dict, run=subprocess.run) -> str | None:
    """→ the recorded tag; "" = none recorded yet; None = NAS unreadable."""
    f = _tag_path(cfg)
    r = profiles._ssh(cfg, f"[ -f {f} ] && cat {f} || true", run, 15)
    return None if r is None or r.returncode != 0 else r.stdout.decode("utf-8", "replace").strip()


def set_engine_tag(cfg: dict, tag: str, run=subprocess.run) -> None:
    """Atomic write + readback; tag = "" deletes the mark. Raise if not written: on a mark/engine mismatch other machines would play the old engine's recordings."""
    f = _tag_path(cfg)
    if tag:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,60}", tag):
            raise VoiceFail("bad_request", "invalid engine tag", "clips")
        script = (f"umask 077; mkdir -p {posixpath.dirname(f)} && printf %s {tag} > {f}.part && "
                  f"mv -f {f}.part {f} && cat {f}")
    else:
        script = f"rm -f -- {f} && test ! -e {f}"
    r = profiles._ssh(cfg, script, run, 15)
    if r is None or r.returncode != 0 or r.stdout.decode("utf-8", "replace").strip() != tag:
        raise VoiceFail("nas_unavailable", "engine version mark on the NAS not written", "clips")


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else v


def _array(v: list[float]) -> str:
    return "{" + ",".join(f"{x:.6f}" for x in v) + "}"


class Library:
    def __init__(self, cfg: dict, pg, *, schema: str = "gideon", embedder=None, run=subprocess.run):
        from ..dev import backlogdb as BD
        self.cfg, self.pg, self.embedder, self.run, self.lit = cfg, pg, embedder, run, BD.lit
        self.table = f"{schema}.voice_clip"

    # ---------- voice version ----------

    def identify(self, voice: str) -> dict | None:
        return profiles.fingerprint(self.cfg, voice, self.run, flag=_flag(self.cfg), tag_file=_tag_path(self.cfg))

    # ---------- lookup ----------

    def _where(self, key: dict) -> str:
        return " AND ".join([f"library = {self.lit(self.cfg['clips']['dir'])}",
                             *(f"{c} = {self.lit(key[c])}" for c in KEY_COLUMNS)])

    def _rows(self, sql: str) -> list[dict]:
        return json.loads(self.pg.run(f"SELECT coalesce(jsonb_agg(to_jsonb(t)), '[]'::jsonb) FROM ({sql}) t;") or "[]")

    def exact(self, key: dict, spoken: str) -> dict | None:
        rows = self._rows(f"SELECT spoken, path, audio_sha256 FROM {self.table} WHERE {self._where(key)} "
                          f"AND spoken = {self.lit(spoken)} LIMIT 1")
        return rows[0] if rows else None

    def _embed(self, text: str) -> list[float] | None:
        if not self.embedder:
            return None
        try:
            return _unit(self.embedder([text])[0])
        except Exception:      # embedding unavailable: exact text match only
            return None

    def similar(self, key: dict, spoken: str) -> dict | None:
        """Vectors only pick candidates ("3 o'clock" and "4 o'clock" are close too); usability is decided by `samecontent` alone."""
        qv = self._embed(spoken)
        if qv is None:
            return None
        cos = f"(SELECT sum(a * b) FROM unnest(embedding, {self.lit(_array(qv))}::real[]) AS u(a, b))"
        rows = self._rows(
            f"SELECT * FROM (SELECT spoken, path, audio_sha256, {cos} AS cos FROM {self.table} "
            f"WHERE {self._where(key)} AND embedding IS NOT NULL) q WHERE cos >= {float(self.cfg['speak']['min_cos'])} "
            f"ORDER BY cos DESC LIMIT {int(self.cfg['speak']['candidates'])}")
        return next((r for r in rows if samecontent.same(r["spoken"], spoken)), None)

    def _ours(self, path: str) -> bool:
        root = re.escape(self.cfg["clips"]["dir"])
        return bool(re.fullmatch(rf"{root}/[a-z][a-z0-9_-]{{0,31}}/[0-9a-f]{{32}}\.wav", path))

    def fetch(self, row: dict) -> bytes | None:
        """Read the recording and verify the checksum; path accepted only in the library's file-name shape. Check the disable flag again in the same command (may have been disabled since lookup)."""
        if not self._ours(row.get("path", "")):
            return None
        r = profiles._ssh(self.cfg, f"[ ! -e {_flag(self.cfg)} ] && head -c {MAX_WAV + 1} {row['path']}", self.run, 15)
        if r is None or r.returncode != 0 or hashlib.sha256(r.stdout).hexdigest() != row.get("audio_sha256"):
            return None
        return r.stdout

    # ---------- write ----------

    def _write(self, voice: str, wav: bytes, sha: str) -> str:
        d = f"{self.cfg['clips']['dir']}/{voice}"
        path = f"{d}/{sha[:16]}{secrets.token_hex(8)}.wav"    # a new name every time: deleting old files never hits one another record points to
        # disabled, or this voice deleted (purge --nas) → do not write, or it reappears after cleanup
        script = (f"umask 077; [ ! -e {_flag(self.cfg)} ] && [ -d {self.cfg['profiles']['dir']}/{voice} ] && "
                  f"mkdir -p {d} && cat > {path}.$$.part && "
                  f"[ \"$(sha256sum < {path}.$$.part | cut -c1-64)\" = {sha} ] && chmod 600 {path}.$$.part && "
                  f"mv -f {path}.$$.part {path} && sha256sum < {path}; rc=$?; rm -f {path}.$$.part; exit $rc")
        try:
            r = self.run([*profiles.SSH, self.cfg["profiles"]["host"], script], input=wav, capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            r = None
        if r is None or r.returncode != 0 or not r.stdout.decode("utf-8", "replace").startswith(sha):
            raise VoiceFail("nas_unavailable", "recording not written to the NAS (readback wrong)", "clips")
        return path

    def _drop_if_unused(self, path: str) -> None:
        """Delete recording files no record points to (best effort; left if DB or NAS is down, only takes space)."""
        try:
            if self._ours(path) and not self._rows(f"SELECT 1 FROM {self.table} WHERE path = {self.lit(path)} LIMIT 1"):
                profiles._ssh(self.cfg, f"rm -f -- {path}", self.run, 15)
        except Exception as e:
            print(f"voice-clips: extra recording not removed {type(e).__name__}", file=sys.stderr)

    def _revoked(self, voice: str) -> bool:
        """Only an explicit "disabled" / voice deleted from the NAS counts; unreachable does not."""
        r = profiles._ssh(self.cfg, f"if [ -e {_flag(self.cfg)} ] || [ ! -d {self.cfg['profiles']['dir']}/{voice} ]; "
                                    "then echo revoked; fi", self.run, 8)
        return r is not None and r.returncode == 0 and r.stdout.strip() == b"revoked"

    def store(self, key: dict, spoken: str, wav: bytes, meta: dict) -> str:
        """File first, then the row (rows always point at existing files); same key again = replaced. Read back after writing, raise on mismatch."""
        if not profiles.VOICE_ID.fullmatch(key["voice_id"]) or len(wav) > MAX_WAV:
            raise VoiceFail("bad_request", "this recording is not stored", "clips")
        sha = hashlib.sha256(wav).hexdigest()
        path = self._write(key["voice_id"], wav, sha)
        try:
            old = self._upsert(key, spoken, path, sha, meta)
            row = self.exact(key, spoken)
        except Exception:
            self._drop_if_unused(path)
            raise
        if not row or row["audio_sha256"] != sha:
            raise VoiceFail("engine_error", "recording library readback mismatch", "clips")
        # Look again after recording: if disabled / purged between writing the file and the row, withdraw the row (purge sets the flag before deleting rows)
        if self._revoked(key["voice_id"]):
            self.pg.run(f"DELETE FROM {self.table} WHERE path = {self.lit(path)};")
            self._drop_if_unused(path)
            raise VoiceFail("disabled", "voice disabled or deleted while storing; entry withdrawn", "clips")
        if old and old != path:
            self._drop_if_unused(old)
        return path

    def _upsert(self, key: dict, spoken: str, path: str, sha: str, meta: dict) -> str:
        """→ path of the replaced old recording (empty = none). Concurrent writes of one key queue on a transaction lock; each old file is handed to one cleaner."""
        vec = self._embed(spoken)
        columns = ("library", *KEY_COLUMNS)
        values = [self.lit(self.cfg["clips"]["dir"])] + [self.lit(key[c]) for c in KEY_COLUMNS] + [
            self.lit(spoken), self.lit(path), self.lit(sha), f"{float(meta.get('audio_s') or 0):.3f}",
            self.lit(meta.get("mlx_audio") or ""), self.lit(meta.get("model_revision") or ""),
            f"{self.lit(_array(vec))}::real[]" if vec else "NULL::real[]"]
        lock = "|".join([*(str(key[c]) for c in KEY_COLUMNS), spoken])
        out = self.pg.run(
            f"BEGIN; SELECT pg_advisory_xact_lock(hashtext({self.lit(lock)}));\n"
            f"SELECT path FROM {self.table} WHERE {self._where(key)} AND spoken = {self.lit(spoken)};\n"
            f"INSERT INTO {self.table} AS c ({', '.join(columns)}, spoken, path, audio_sha256, audio_s, mlx_audio, "
            f"model_revision, embedding) VALUES ({', '.join(values)}) "
            f"ON CONFLICT ({', '.join(columns)}, spoken) DO UPDATE SET path = EXCLUDED.path, "
            f"audio_sha256 = EXCLUDED.audio_sha256, audio_s = EXCLUDED.audio_s, "
            f"embedding = coalesce(EXCLUDED.embedding, c.embedding);\nCOMMIT;")
        return next((x for x in out.splitlines() if x.strip()), "")

    def check(self) -> None:
        """Delete further only if the DB really connects."""
        try:
            self.pg.run("SELECT 1;")
        except Exception as e:
            raise VoiceFail("nas_unavailable", f"cannot reach the NAS DB ({type(e).__name__}), nothing deleted", "clips") from None

    def forget_all(self) -> None:
        """Delete records under this recording directory (with vectors); other directories (acceptance config) untouched. Table not created = no records."""
        if self.pg.run(f"SELECT to_regclass({self.lit(self.table)}) IS NOT NULL;").strip() != "t":
            return
        mine = f"library = {self.lit(self.cfg['clips']['dir'])}"
        self.pg.run(f"DELETE FROM {self.table} WHERE {mine};")
        if self.pg.run(f"SELECT count(*) FROM {self.table} WHERE {mine};").strip() != "0":
            raise VoiceFail("engine_error", "recording records not fully deleted", "clips")


def default_library(cfg: dict) -> Library | None:
    """This machine's DB connection; no DB configured (file mode) / in tests → None (synthesis as usual, just no reuse or storing)."""
    if "pytest" in sys.modules:        # ⛔ tests never touch the real NAS
        return None
    from ..dev import backlogdb as BD
    from ..dev.embed import http_embedder
    from ..hostid import host_id
    try:
        conf = BD.load_conf(REPO_ROOT)
        if conf is None:
            return None
        pg = BD.pg_for(conf, host_id(), appname="gideon-voice-clips")
    except Exception as e:      # the library is a bonus
        print(f"voice-clips: cannot reach the recording library {type(e).__name__}", file=sys.stderr)
        return None
    return Library(cfg, pg, schema=conf.schema, embedder=http_embedder(timeout=cfg["speak"]["embed_timeout_s"]))
