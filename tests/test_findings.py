# -*- coding: utf-8 -*-
"""Pitfall findings: DB read-back / file -> feature -> top-k injection / hook injects but never blocks / write-side
checks / migration / export. DB = pgdb throwaway PG."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import backlogdb as BD
from gideon.dev import findings as FD
from gideon.dev import hooks


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "docs/features").mkdir(parents=True)
    (tmp_path / "services/klasso_watch").mkdir(parents=True)
    (tmp_path / "services/klasso_watch/watch.py").write_text("x=1\n")
    (tmp_path / "docs/d.md").write_text("d\n")
    (tmp_path / "services/klasso_watch/test_watch.py").write_text("t\n")
    (tmp_path / "docs/features/klasso-watch.md").write_text(
        '+++\nid = "klasso-watch"\ntitle = "t"\nsummary = "s"\nexpert = "gideon-dev"\n'
        'paths = ["services/klasso_watch/**"]\ndesign = [\"docs/d.md\"]\ntests = ["services/klasso_watch/test_watch.py"]\n+++\nbody\n')
    return tmp_path


def mk(**kw):
    return FD.Finding(**{"title": "list signature re-push", "feature": "klasso-watch", "root_cause": "signature includes volatile fields", **kw})


def test_note_only_hits_feature_of_file_and_topk(repo):
    # Fails if: the note dumps other features' findings (whole DB), or ignores top-k
    rows = [mk(id=f"gf-0000000{i}", title=f"pit{i}") for i in range(7)] + [mk(id="gf-aaaaaaaa", feature="elsa", title="other")]
    note = FD.note_for(repo, ["services/klasso_watch/watch.py"], rows, knowledge={})
    assert "pit0" in note and "other" not in note and "pit6" not in note and "7 past findings (showing first 5)" in note
    assert FD.note_for(repo, ["README.md"], rows, knowledge={}) == ""          # no feature card hit -> quiet


def test_verified_first_and_hypothesis_marked(repo):
    # Fails if: hypotheses and verified findings are not ordered / not marked
    rows = [mk(id="gf-00000001", title="guessed", status="hypothesis"), mk(id="gf-00000002", title="confirmed", status="verified")]
    note = FD.note_for(repo, ["services/klasso_watch/watch.py"], rows, knowledge={})
    assert note.index("confirmed") < note.index("guessed") and "(hypothesis)" in note


def test_store_add_readback_and_cache(repo, pgdb):
    # Fails if: no read-back after write / cache not refreshed from the DB
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    st = FD.Store(repo, pg=c.pg("gideon_rw", name))
    f = st.add(mk(category="watch pushes only new content"))
    assert st.get(f.id).title == "list signature re-push"
    assert [x.id for x in FD.Store(repo, use_db=False).cached()] == [f.id]
    st.set_status(f.id, "verified")
    assert st.get(f.id).status == "verified"
    with pytest.raises(FD.FindingError):
        st.set_status("gf-ffffffff", "verified")


def test_second_occurrence_requires_invariant_test(repo):
    # Fails if: a second finding of the same category in the same feature does not require a whole-invariant test
    st = FD.Store(repo, use_db=False)
    st.add(mk(category="watch pushes only new content"))
    with pytest.raises(FD.FindingError, match="second occurrence"):
        st.add(mk(title="message header drift", category="watch pushes only new content", guardrail="added an if"))
    ok = st.add(mk(title="message header drift", category="watch pushes only new content", invariant="multi-round drift replay pushes 0",
                   guardrail="tests/test_klasso_replay.py"))
    assert ok.id
    st.add(mk(title="other category", category="images"))      # a different category is not restricted


def test_done_receipt_for_bug(repo):
    # Fails if: a bug item can be done without registering / any made-up id counts
    st = FD.Store(repo, use_db=False)
    f = st.add(mk())
    assert FD.receipt_problem("x; verified: y", "feature", st) == ""
    assert "missing the finding receipt" in FD.receipt_problem("commit abc; verified: ran it, result correct", "bug", st)
    # Receipt markers 坑:<id> / 坑: 无新坑 (pitfall / no new pitfall) are a Chinese evidence protocol parsed by findings.RECEIPT_RE.
    assert FD.receipt_problem(f"坑:{f.id}", "bug", st) == ""
    assert "not registered" in FD.receipt_problem("坑:gf-deadbeef", "bug", st)
    assert FD.receipt_problem("坑: 无新坑 — just a typo in the config file", "bug", st) == ""
    assert "reason" in FD.receipt_problem("坑: 无新坑", "bug", st)


def test_migrate_maps_pitfall_and_indexes_other_kinds(repo):
    # Fails if: unmapped cards skip _unclassified / non-pitfalls become findings / re-runs migrate twice
    from gideon.dev.knowledge import Card
    cs = [Card("a", "gideon-dev", "pitfall", "re-push pitfall", "summary", "2026-10-01", Path("x"), (), "when editing test_watch.py\n\nroot cause is the signature"),
          Card("b", "gideon-dev", "pitfall", "nowhere to attach", "summary", "", Path("x"), (), "mentions no file"),
          Card("c", "gideon-dev", "howto", "how to", "s", "", Path("x"), (), "see services/klasso_watch/watch.py")]
    st = FD.Store(repo, use_db=False)
    plan = FD.migrate_knowledge(repo, cs, st)
    assert plan["migrated"] == 2 and st.cached() == []                        # no execute -> no write
    res = FD.migrate_knowledge(repo, cs, st, execute=True)
    by = {f.source_card: f for f in st.cached()}
    assert by["gideon-dev/a"].feature == "klasso-watch" and by["gideon-dev/b"].feature == FD.UNCLASSIFIED
    assert by["gideon-dev/a"].status == "verified" and by["gideon-dev/b"].status == "hypothesis"
    assert res["index"] == {"klasso-watch": [{"id": "gideon-dev/c", "kind": "howto", "title": "how to"}]}
    assert FD.migrate_knowledge(repo, cs, st, execute=True)["skipped"] == 2 and len(st.cached()) == 2
    note = FD.note_for(repo, ["services/klasso_watch/watch.py"], st.cached())
    assert "gideon-dev/c[howto]" in note


def test_hook_injects_and_never_blocks(repo, monkeypatch):
    # Fails if: the hook blocks on findings, or an error breaks the file write
    FD.Store(repo, use_db=False).add(mk())
    monkeypatch.setattr(C, "REPO_ROOT", repo)
    monkeypatch.setattr(hooks, "_repo_rel", lambda p: p.removeprefix(str(repo) + "/") if p.startswith(str(repo)) else None)
    note = hooks.findings_context([str(repo / "services/klasso_watch/watch.py")])
    assert "list signature re-push" in note
    monkeypatch.setattr(FD, "note_for", lambda *a, **k: (_ for _ in ()).throw(ValueError('boom')))
    assert hooks.findings_context([str(repo / "services/klasso_watch/watch.py")]) == ""


def test_export_snapshot_readback(repo):
    # Fails if: export does not compare on read-back / a corrupted page goes unnoticed
    files: dict[str, bytes] = {}

    def run(cmd, data):
        if cmd.startswith("cat >"):
            files[cmd.split("/")[-1]] = data
        elif cmd.startswith("cat "):
            return 0, files[cmd.split("/")[-1]].decode(), ""
        return 0, "", ""
    rows = [mk(), mk(feature="elsa", title="deleted too much")]
    assert FD.export_snapshot(rows, run) == ["README.md", "elsa.md", "klasso-watch.md"]
    assert "list signature re-push" in files["klasso-watch.md"].decode()

    def bad(cmd, data):
        return (0, "corrupted", "") if cmd.startswith("cat ") and not cmd.startswith("cat >") else (0, "", "")
    with pytest.raises(FD.FindingError, match="read-back does not match"):
        FD.export_snapshot(rows, bad)


def test_findings_export_service_registered():
    # Fails if: the findings-export job is removed from config/services.toml / its command breaks, silently stopping the nightly export
    from gideon.dev import deploy as D
    sv = {s.id: s for s in D.load_services(Path(__file__).resolve().parents[1])}["findings-export"]
    assert sv.host == "server" and sv.command == "bin/gideon-dev findings export"
