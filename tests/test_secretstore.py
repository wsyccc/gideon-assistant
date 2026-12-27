# -*- coding: utf-8 -*-
"""Gideon secret table: put/get read back, 0600 files, values never in argv / logs / exception strings. The DB is a throwaway PG from pgdb."""
from __future__ import annotations

import stat
import subprocess

import pytest

from gideon import secretstore as SS
from gideon.dev import backlogdb as BD

KEY = "sk-" "test-SECRETVALUE-0123456789abcdef"


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return SS.SecretStore(c.pg("gideon_rw", name), "gideon", "mac"), c, name


def kf(tmp_path, mode=0o600, text=KEY + "\n"):
    p = tmp_path / "k"
    p.write_text(text)
    p.chmod(mode)
    return p


def test_put_get_roundtrip_600(store, tmp_path):
    # Red when: put doesn't persist / get-to-file doesn't write 0600 / read-back sha256 doesn't match
    st, _, _ = store
    h = st.put("qwen.key", SS.read_value(kf(tmp_path)))
    out = tmp_path / "out" / "qwen.key"
    assert st.get_to_file("qwen.key", out) == h == SS.sha(KEY)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and out.read_text().strip() == KEY
    assert st.digest("qwen.key") == h


def test_put_same_value_keeps_rev_changed_value_bumps(store):
    # Red when: replaying the same value bumps rev / changing the value doesn't
    st, c, name = store
    st.put("qwen.key", KEY)
    st.put("qwen.key", KEY)
    assert c.sql("gideon_admin", name, "SELECT rev FROM gideon.secret;").strip() == "1"
    st.put("qwen.key", KEY + "2")
    assert c.sql("gideon_admin", name, "SELECT rev FROM gideon.secret;").strip() == "2"


def test_ro_cannot_read_secret(store):
    # Red when: grants.sql also grants secret to gideon_ro
    st, c, name = store
    st.put("qwen.key", KEY)
    with pytest.raises(BD.DbError):
        c.sql("gideon_ro", name, "SELECT value FROM gideon.secret;")


def test_read_value_refuses_loose_perms(tmp_path):
    # Red when: a 0644 key file is read into the DB
    with pytest.raises(SS.SecretError):
        SS.read_value(kf(tmp_path, 0o644))


def test_refresh_rebuilds_cache_600(store, tmp_path, monkeypatch):
    # Red when: refresh doesn't rebuild / permissions aren't 0600 / missing in the DB isn't reported
    st, _, _ = store
    monkeypatch.setitem(SS.KNOWN, "qwen.key", str(tmp_path / "cache" / "qwen.key"))
    assert st.refresh()["qwen.key"].startswith("failed")
    st.put("qwen.key", KEY)
    assert st.refresh()["qwen.key"] == SS.sha(KEY)[:12]
    p = tmp_path / "cache" / "qwen.key"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and SS.sha(p.read_text().strip()) == SS.sha(KEY)


def test_value_never_in_argv_or_error_string():
    # Red when: the value lands in psql argv, or DB error exception strings leak the value / statement context
    calls = []

    def runner(argv, **kw):
        calls.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, 1, "", f"ERROR: bad value {KEY} here\nLINE 1: {KEY}")

    st = SS.SecretStore(BD.Pg(["psql", "-X"], runner=runner), "gideon", "mac")
    with pytest.raises(SS.SecretError) as ei:
        st.put("qwen.key", KEY)
    assert KEY not in str(ei.value) and KEY not in repr(ei.value) and "LINE" not in str(ei.value)
    assert all(KEY not in " ".join(a) for a, _ in calls)
    assert KEY in calls[0][1]["input"]          # the value only goes via stdin


def test_cli_prints_no_value(store, tmp_path, monkeypatch, capsys):
    # Red when: any CLI output leaks the value
    from gideon import cli
    st, _, _ = store
    monkeypatch.setattr(SS, "load_store", lambda root=None: st)
    assert cli.main(["secret", "put", "qwen.key", "--from-file", str(kf(tmp_path))]) == 0
    assert cli.main(["secret", "get-to-file", "qwen.key", "--out", str(tmp_path / "o")]) == 0
    assert cli.main(["secret", "digest", "qwen.key"]) == 0
    cap = capsys.readouterr()
    assert KEY not in cap.out + cap.err


def test_scattered_credential_inventory_has_no_pending_rows():
    # Red when: the "scattered credentials inventory" table in secret-store.md still has "pending" rows (migrate / don't-migrate verdict not filled in), or the table was deleted
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs" / "design" / "secret-store.md").read_text(encoding="utf-8")
    rows = [ln for ln in doc.split("**Inventory", 1)[1].split("\n## ", 1)[0].splitlines() if ln.startswith("| ") and "---" not in ln][1:]
    assert len(rows) >= 8
    assert [r.split("|")[1].strip() for r in rows if "Pending" in r] == []
    assert all("Migrated" in r or "Not migrated" in r or "In the secret table" in r or "inventoried" in r for r in rows), rows


def test_value_rotated_while_writing_the_cache_is_fetched_again(tmp_path):
    # Red if: the store's value changes while writing the cache and the old value stays on disk (a rotated key works again)
    values = ["old-value", "new-value"]

    class Racing(SS.SecretStore):
        def get_value(self, name):
            return values.pop(0) if len(values) > 1 else values[0]

        def digest(self, name):
            return SS.sha("new-value")

    dest = tmp_path / "k"
    Racing(None).get_to_file("model-panel.token", dest)
    assert dest.read_text().strip() == "new-value"
