# -*- coding: utf-8 -*-
"""Family face recognition: thresholds / privacy (no classmate embeddings kept) / thread corrections / enrollment naming / engine calls / interpreter-exception gate. Fake worker and fake ssh throughout.
Correction phrases, names and positions in inputs/expected replies are Chinese by design (family-facing I/O)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.config import registry
from gideon.face import engine, enroll, feedback, gallery

ROOT = Path(__file__).resolve().parents[1]
E1, E2, E3 = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]


def mix(a, b, w):
    """Mix a and b by w: cosine to a decreases as w decreases."""
    return [x * w + y * (1 - w) for x, y in zip(a, b)]


@pytest.fixture
def reg():
    return registry()


@pytest.fixture
def gal(tmp_path):
    g = gallery.Gallery(tmp_path / "gallery.json")
    g.add("mia", E1, "enroll:t:1")
    g.add("sam", E2, "enroll:t:2")
    g.save()                       # in production the gallery is always read from disk (corrections re-read inside the lock)
    return g


def face(emb, side=100):
    return {"bbox": [0, 0, side, side], "emb": emb, "score": 0.9}


# ---------------------------------------------------------------- matching thresholds

def test_classify_levels(gal):
    # Fails if: thresholds changed / margin removed / small-face limit removed -> faces that should be "maybe" or unmentioned get named
    assert gallery.classify(gal, face(E1))[:2] == ("named", "mia")
    assert gallery.classify(gal, face(E1, side=20))[0] == "maybe"                 # too-small face is at most "maybe"
    assert gallery.classify(gal, face(mix(E1, E3, 0.3)))[0] == "maybe"            # cos~0.39: not enough to name
    assert gallery.classify(gal, face(E3))[0] == "none"
    assert gallery.classify(gal, face([1.0, 0.97, 0.0]))[0] == "maybe"           # two family members indistinguishable


def test_match_keeps_no_features_of_classmates(gal):
    # Fails if: classmate (none) embeddings are returned -> they would land in push records / gallery
    imgs = [{"w": 1000, "h": 1000, "faces": [{"bbox": [10, 10, 300, 300], "emb": E1}, {"bbox": [800, 10, 900, 110], "emb": E3}]}]
    out = gallery.match(gal, imgs, {"mia": "Mia"})
    assert out[0]["level"] == "named" and out[0]["pos"] == "左侧近景" and "emb" in out[0]
    assert out[1]["level"] == "none" and "emb" not in out[1] and out[1]["name"] == ""
    assert "同学" in gallery.family_hint(out) and "认出:Mia(图1 左侧近景)" == gallery.names_line(out)


def test_record_only_family_faces_and_expires(tmp_path):
    # Fails if: records keep classmate faces / expired records are not deleted
    p = tmp_path / "rec.json"
    fam = {"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia", "sim": 0.6, "emb": E1}
    gallery.save_record("old", [fam], path=p, now=1000)
    gallery.save_record("r1", [fam, {**fam, "level": "none", "member": ""}], path=p, now=1000 + gallery.RECORD_TTL + 5)
    recs = json.loads(p.read_text())
    assert list(recs) == ["r1"] and len(recs["r1"]["faces"]) == 1


def test_recognize_skips_worker_when_gallery_empty(tmp_path):
    # Fails if: worker starts even with an empty gallery (design: model not resident; don't start it when avoidable)
    called = []
    out = gallery.recognize([tmp_path / "a.jpg"], gal=gallery.Gallery(tmp_path / "g.json"), embed=lambda p: called.append(p))
    assert out is None and called == []


# ---------------------------------------------------------------- thread corrections

def test_parse_corrections(reg):
    # Fails if: common phrasings are not recognized / small talk is taken as a correction (would swallow the owner's normal questions)
    assert feedback.parse("这不是 Mia", reg) == {"img": None, "side": "", "not": "mia", "is": ""}
    assert feedback.parse("图2 左边那个不是Mia,是妈妈", reg) == {"img": 2, "side": "左", "not": "mia", "is": "sam"}
    assert feedback.parse("是 Mia", reg)["is"] == "mia"
    assert feedback.parse("不是很清楚这个活动几点", reg) is None
    assert feedback.parse("这个活动要带什么?是不是周五", reg) is None


def rec(tmp_path, level="named", sim=0.62, emb=None):
    p = tmp_path / "rec.json"
    gallery.save_record("klasso-x", [{"img": 1, "pos": "左侧近景", "level": level, "member": "mia", "name": "Mia",
                                     "sim": sim, "emb": emb or mix(E1, E3, 0.7)}], path=p)
    return p


def test_not_x_is_y_moves_face_to_y_and_drops_bad_fix_samples(reg, gal, tmp_path):
    # Fails if: after correction the face is not in Sam's gallery / similar wrong samples added by earlier corrections remain
    gal.add("mia", mix(E1, E3, 0.7), "fix:old:alex")
    p = rec(tmp_path)
    msg = feedback.apply("klasso-x", feedback.parse("这不是 Mia,是妈妈", reg), "alex", reg, gal=gal, rec_path=p)
    g2 = gallery.Gallery(gal.path)
    assert "Sam 进图库" in msg and len(g2.members["sam"]["embs"]) == 2
    assert all(not e["src"].startswith("fix:") for e in g2.members["mia"]["embs"])
    assert "corrections" in (tmp_path / "corrections.jsonl").name and (tmp_path / "corrections.jsonl").exists()


def test_not_x_raises_threshold_without_storing_classmate(reg, gal, tmp_path):
    # Fails if: "not Mia" stores that (classmate's) face in the gallery / threshold not raised
    p = rec(tmp_path, sim=0.5)
    feedback.apply("klasso-x", feedback.parse("不是Mia", reg), "sam", reg, gal=gal, rec_path=p)
    g2 = gallery.Gallery(gal.path)
    assert g2.threshold("mia") == pytest.approx(0.52)
    assert sum(len(m["embs"]) for m in g2.members.values()) == 2


def test_is_x_confirms_maybe_face(reg, gal, tmp_path):
    p = rec(tmp_path, level="maybe", sim=0.4)
    msg = feedback.apply("klasso-x", feedback.parse("是 Mia", reg), "alex", reg, gal=gal, rec_path=p)
    assert "已进图库" in msg and len(gallery.Gallery(gal.path).members["mia"]["embs"]) == 2


def ctx(tmp_path, evidence):
    d = tmp_path / "feishu"
    d.mkdir(exist_ok=True)
    (d / "notify_ctx.json").write_text(json.dumps({"om_root": {"evidence": evidence}}))
    return d


def test_handle_reply_routes_only_face_threads_and_family(reg, gal, tmp_path):
    # Fails if: "not X" in other notification threads is taken as a correction / Mia (the child) or a stranger can change the gallery
    p = rec(tmp_path)
    assert feedback.handle_reply(ctx(tmp_path, "netsec:1"), "om_root", "alex", "这不是 Mia", reg, gal=gal, rec_path=p) is None
    d = ctx(tmp_path, "face:klasso-x")
    assert feedback.handle_reply(d, "om_root", "mia", "这不是 Mia", reg, gal=gal, rec_path=p) is None
    assert feedback.handle_reply(d, "om_other", "alex", "这不是 Mia", reg, gal=gal, rec_path=p) is None
    assert feedback.handle_reply(d, "om_root", "alex", "这活动几点结束?", reg, gal=gal, rec_path=p) is None
    assert feedback.handle_reply(d, "om_root", "alex", "这不是 Mia", reg, gal=gal, rec_path=p).startswith("已纠正")


# ---------------------------------------------------------------- enrollment

def fake_ssh(photos, fail=()):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        cmd = argv[-1]
        if cmd.startswith("find "):
            return SimpleNamespace(returncode=0, stdout="\n".join(photos) + "\n", stderr="")
        name = cmd.split("--", 1)[1].strip().strip("'")
        if name in fail:
            return SimpleNamespace(returncode=1)
        kw["stdout"].write(b"\xff\xd8jpeg")
        return SimpleNamespace(returncode=0)
    return run, calls


def test_scan_fetches_read_only_filters_small_faces_and_resumes(tmp_path):
    # Fails if: a write command is used / small low-score faces get clustered / a rerun re-fetches processed photos
    photos = ["/v/a.jpg", "/v/b c.JPG"]
    run, calls = fake_ssh(photos)

    def embed(paths, crop_dir=None):
        return [{"path": p, "w": 1000, "h": 1000, "faces": [{"bbox": [0, 0, 80, 80], "score": 0.9, "emb": E1, "crop": "c"},
                                                            {"bbox": [0, 0, 20, 20], "score": 0.9, "emb": E2, "crop": "c"}]}
                for p in paths]
    r = enroll.scan(host="nas", src="/v", run=run, embed=embed, base=tmp_path, log=lambda *a: None)
    assert r == {"photos": 2, "done": 2, "faces": 2}
    assert all(re.match(r"^(find |cat -- )", c[-1]) for c in calls)
    st = json.loads((tmp_path / "faces.json").read_text())
    assert {f["src"] for f in st["faces"]} == set(photos)
    run2, calls2 = fake_ssh(photos)
    enroll.scan(host="nas", src="/v", run=run2, embed=embed, base=tmp_path, log=lambda *a: None)
    assert len(calls2) == 1                                         # only listed the directory, no further cat


def seeded(tmp_path, n=5):
    faces = [{"src": f"/v/{i}.jpg", "bbox": [0, 0, 80, 80], "score": 0.9 - i / 100, "emb": E1, "crop": f"c{i}"} for i in range(n)]
    faces += [{"src": "/v/x.jpg", "bbox": [0, 0, 80, 80], "score": 0.9, "emb": E3, "crop": "cx"}]
    (tmp_path / "faces.json").write_text(json.dumps({"done": [], "faces": faces}))
    labels = [0] * n + [1]
    return enroll.make_clusters(base=tmp_path, cluster=lambda e, s: labels,
                                montage=lambda crops, d: [str(tmp_path / f"m{i}.jpg") for i in range(len(crops))])


def test_clusters_drop_rare_faces_and_names_purge_everything(reg, tmp_path):
    # Fails if: one-off passers-by are asked about / intermediate embeddings (incl. others) not deleted after naming
    cl = seeded(tmp_path / "e") if (tmp_path / "e").mkdir() is None else None
    assert [c["size"] for c in cl] == [5]
    g = gallery.Gallery(tmp_path / "g.json")
    msg = enroll.name_reply("1 Mia,2 Sam", "alex", reg, gal=g, base=tmp_path / "e")
    assert "Mia 5 张" in msg and not (tmp_path / "e").exists()
    assert gallery.Gallery(tmp_path / "g.json").summary() == {"mia": 5}


def test_parse_names(reg):
    assert enroll.parse_names("1 Mia,3 妈妈;组4是爸爸 #5=mia 6 张三", reg) == {1: "mia", 3: "sam", 4: "alex", 5: "mia"}


def test_propose_dms_only_alex_with_enroll_evidence(reg, tmp_path):
    # Fails if: montages are sent to Sam / a group, or lack face-enroll evidence (thread replies can't route to naming)
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    got = {}

    def push(title, body, category, rid, **kw):
        got.update(kw, title=title, category=category)
        return "succeeded"
    assert enroll.propose(push=push, base=tmp_path / "e", reg=reg) == "succeeded"
    assert got["to"] == "alex" and got["evidence"].startswith("face-enroll:") and len(got["images"]) == 1
    assert got["category"] == enroll.ENROLL_CATEGORY


def test_propose_real_uses_distinct_request_id(reg, tmp_path):
    # Fails if: real send and dry-run share a request_id (after a dry-run the executor rejects the real send as "request_id used for another request"),
    # or the real-send id changes each time (reruns would re-send)
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    rids = []

    def push(title, body, category, rid, **kw):
        rids.append((rid, kw.get("real")))
        return "succeeded"
    for real in (False, True, True):
        enroll.propose(push=push, base=tmp_path / "e", reg=reg, real=real)
    (dry, _), (r1, f1), (r2, _) = rids
    assert dry != r1 and r1 == r2 and f1 is True


def test_propose_skips_batch_already_sent_under_any_request_id(reg, tmp_path):
    # Fails if: propose dedups only by request_id -- a batch already really sent under the old id scheme (face-enroll-<batch>)
    # gets sent again after the id scheme changed (added -real); a dry-run (failed receipt) or another batch must not block the real send
    from gideon.core.store import Store
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    batch = json.loads((tmp_path / "e" / "clusters.json").read_text())["batch"]
    st = Store(tmp_path / "r.db")

    def receipt(rid, evidence, status):
        st.begin(request_id=rid, capability="notify.owner_push", kind="write", params={"evidence": evidence, "real": True},
                 params_hash=rid, actor="alex", principal="cli:alex")
        st.finish(rid, status, result={"ok": status == "succeeded"})
    receipt("face-enroll-old-batch", "face-enroll:other", "succeeded")     # another batch
    receipt(f"face-enroll-{batch}", f"face-enroll:{batch}", "failed")      # dry-run / not sent
    sent = []

    def push(title, body, category, rid, **kw):
        sent.append(rid)
        receipt(rid, kw["evidence"], "succeeded")
        return "succeeded"
    assert enroll.propose(push=push, base=tmp_path / "e", reg=reg, real=True, store=st) == "succeeded"
    receipt(f"some-other-id-{batch}", f"face-enroll:{batch}", "succeeded")  # a different id format also really sent
    for real in (True, False):
        assert enroll.propose(push=push, base=tmp_path / "e", reg=reg, real=real, store=st).startswith("already-sent")
    assert len(sent) == 1


def test_enroll_thread_reply_goes_to_naming(reg, tmp_path):
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    g = gallery.Gallery(tmp_path / "g.json")
    batch = json.loads((tmp_path / "e" / "clusters.json").read_text())["batch"]
    out = feedback.handle_reply(ctx(tmp_path, f"face-enroll:{batch}"), "om_root", "alex", "1 Mia", reg, gal=g, enroll_base=tmp_path / "e")
    assert out.startswith("已进图库")


# ---------------------------------------------------------------- engine / interpreter exception

def test_engine_missing_venv_and_worker_failure(tmp_path, monkeypatch):
    # Fails if: missing venv / crashed worker raises some other exception -> the whole Klasso round dies
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    with pytest.raises(engine.FaceUnavailable):
        engine.embed(["a.jpg"])
    py = engine.face_python()
    py.parent.mkdir(parents=True)
    py.write_text("")
    with pytest.raises(engine.FaceUnavailable):
        engine.embed(["a.jpg"], run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    with pytest.raises(engine.FaceUnavailable):
        engine.embed(["a.jpg"], run=lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("x", 1)))
    seen = {}

    def ok(argv, input, **kw):
        seen["argv"], seen["req"] = argv, json.loads(input)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "images": [{"path": "a.jpg", "faces": []}]}), stderr="")
    assert engine.embed(["a.jpg"], run=ok) == [{"path": "a.jpg", "faces": []}]
    assert seen["argv"][1] == "-I" and seen["argv"][2].endswith("face/worker.py") and seen["req"]["op"] == "embed"


FACE_INTERP = re.compile(r"face_python\(|face/venv|\"venv\" / \"bin\"")
FACE_ALLOWED = {"src/gideon/face/engine.py", "bin/gideon-face-venv"}


def face_interp_violations(root: Path) -> list[str]:
    """Files elsewhere that reference the face venv interpreter; the worker importing gideon counts too."""
    hits = []
    files = [*(root / "src").rglob("*.py"), *(root / "services").rglob("*.py"),
             *((root / "bin").iterdir() if (root / "bin").exists() else ())]
    for p in files:
        rel = str(p.relative_to(root))
        if p.is_file() and rel not in FACE_ALLOWED and FACE_INTERP.search(p.read_text(errors="ignore")):
            hits.append(rel)
    worker = root / "src/gideon/face/worker.py"
    if worker.exists() and re.search(r"^\s*(from|import)\s+(gideon|\.)", worker.read_text(), re.M):
        hits.append("src/gideon/face/worker.py")
    return hits


def test_face_interpreter_only_used_here():
    # Fails if: other code also uses the face venv interpreter (the runtime.venv-only exception admits only face/engine.py),
    # or the worker imports gideon (it runs on 3.13 without gideon's dependencies)
    assert face_interp_violations(ROOT) == []


@pytest.mark.rule_fixture("runtime.venv-only")
def test_runtime_exception_gate_catches_other_interpreter_use(tmp_path):
    # Deliberate violation: a script under services uses the face venv interpreter directly, worker imports gideon -> gate must fail
    (tmp_path / "services" / "x").mkdir(parents=True)
    (tmp_path / "services" / "x" / "run.py").write_text("py = engine.face_python()\n")
    (tmp_path / "src" / "gideon" / "face").mkdir(parents=True)
    (tmp_path / "src" / "gideon" / "face" / "worker.py").write_text("from gideon import config\n")
    (tmp_path / "src" / "gideon" / "face" / "engine.py").write_text("def face_python(): ...\n")
    assert sorted(face_interp_violations(tmp_path)) == ["services/x/run.py", "src/gideon/face/worker.py"]


def test_cli_face_subcommands_parse(tmp_path, monkeypatch, capsys):
    # Fails if: the bin/gideon parser doesn't mount the face subcommand (documented propose --real etc. don't match) / forwarding drops args
    from gideon import cli
    a = cli.build_parser().parse_args(["face", "propose", "--real"])
    assert a.cmd == "face" and a.face_cmd == "propose" and a.real is True
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    assert cli.main(["face", "status"]) == 0 and '"gallery": {}' in capsys.readouterr().out


# ---------------------------------------------------------------- review regressions (round 1)

def test_scan_retries_photos_that_failed_to_download(tmp_path):
    # Fails if: photos whose ssh fetch failed are recorded as processed -> never retried, gallery misses samples
    run, _ = fake_ssh(["/v/a.jpg", "/v/b.jpg"], fail={"/v/b.jpg"})
    embed = lambda paths, crop_dir=None: [{"path": p, "w": 10, "h": 10, "faces": []} for p in paths]
    assert enroll.scan(host="nas", src="/v", run=run, embed=embed, base=tmp_path, log=lambda *a: None)["done"] == 1
    run2, calls2 = fake_ssh(["/v/a.jpg", "/v/b.jpg"])
    enroll.scan(host="nas", src="/v", run=run2, embed=embed, base=tmp_path, log=lambda *a: None)
    assert [c[-1] for c in calls2[1:]] == ["cat -- /v/b.jpg"]


def test_enroll_dir_is_private(tmp_path):
    # Fails if: enrollment dir created with default umask (other local users could read unidentified face crops)
    run, _ = fake_ssh([])
    enroll.scan(host="nas", src="/v", run=run, embed=lambda *a, **k: [], base=tmp_path / "e", log=lambda *a: None)
    assert (tmp_path / "e").stat().st_mode & 0o077 == 0


def test_stale_enroll_thread_cannot_name_new_batch(reg, tmp_path):
    # Fails if: a reply in an old montage thread names clusters by the new batch's numbers (wrong person) and deletes the new batch's data
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    g = gallery.Gallery(tmp_path / "g.json")
    out = feedback.handle_reply(ctx(tmp_path, "face-enroll:old-batch"), "om_root", "alex", "1 Mia", reg, gal=g, enroll_base=tmp_path / "e")
    assert "过期" in out and (tmp_path / "e" / "clusters.json").exists() and gallery.Gallery(tmp_path / "g.json").empty()


def test_negative_correction_with_two_candidates_asks_which(reg, gal, tmp_path):
    # Fails if: with two faces both named Mia, "这不是 Mia,是妈妈" (not Mia, it's Mom) puts both into Sam's gallery
    p = tmp_path / "rec.json"
    f = {"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia", "sim": 0.6, "emb": E1}
    gallery.save_record("r2", [f, {**f, "pos": "右侧"}], path=p)
    msg = feedback.apply("r2", feedback.parse("这不是 Mia,是妈妈", reg), "alex", reg, gal=gal, rec_path=p)
    assert "哪个" in msg and len(gallery.Gallery(gal.path).members["sam"]["embs"]) == 1
    msg = feedback.apply("r2", feedback.parse("右边不是 Mia,是妈妈", reg), "alex", reg, gal=gal, rec_path=p)
    assert msg.startswith("已纠正") and len(gallery.Gallery(gal.path).members["sam"]["embs"]) == 2


def test_expired_record_cannot_be_used(tmp_path):
    # Fails if: face records older than 30 days (never pruned if no new records are written) can still be used for corrections
    p = tmp_path / "rec.json"
    gallery.save_record("r", [{"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia", "sim": 0.6, "emb": E1}],
                        path=p, now=1000)
    assert gallery.load_record("r", path=p, now=1000 + 60) is not None
    assert gallery.load_record("r", path=p, now=1000 + gallery.RECORD_TTL + 1) is None


def test_save_json_uses_unique_temp_and_private_mode(tmp_path):
    # Fails if: fixed temp filename (concurrent writers move each other's file) / gallery file readable by others
    p = tmp_path / "x" / "g.json"
    gallery.save_json(p, {"a": 1})
    gallery.save_json(p, {"a": 2})
    assert json.loads(p.read_text()) == {"a": 2} and p.stat().st_mode & 0o077 == 0
    assert [q.name for q in p.parent.iterdir()] == ["g.json"]


def test_batch_ids_unique_and_checked_inside_lock(reg, tmp_path):
    # Fails if: re-clustering within the same second reuses the batch id / batch checked outside the lock -> old montage replies name by new numbers
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    b1 = json.loads((tmp_path / "e" / "clusters.json").read_text())["batch"]
    seeded(tmp_path / "e")
    b2 = json.loads((tmp_path / "e" / "clusters.json").read_text())["batch"]
    assert b1 != b2
    g = gallery.Gallery(tmp_path / "g.json")
    with pytest.raises(enroll.StaleBatch):
        enroll.apply_names({1: "mia"}, gal=g, base=tmp_path / "e", batch=b1)
    assert enroll.apply_names({1: "mia"}, gal=g, base=tmp_path / "e", batch=b2) == {"mia": 5}


# ---------------------------------------------------------------- review regressions (round 3)

class _Fs:
    def __init__(self):
        self.sent = []

    def upload_image(self, data, name):
        return "img_k"

    def _send(self, kind, rid, id_type):
        self.sent.append((kind, rid, id_type))
        return {"message_id": f"om_{len(self.sent)}"}

    def send_card(self, rid, card, key, id_type="open_id"):
        return self._send("card", rid, id_type)

    def send_post(self, rid, title, blocks, key, id_type="open_id"):
        return self._send("post", rid, id_type)

    def send_text(self, rid, text, key, id_type="open_id"):
        return self._send("text", rid, id_type)


def test_enroll_montage_route_is_alex_dm_only_even_with_group_configured(reg, tmp_path):
    # Fails if: montages (containing other children's faces) use a category like klasso that goes to a group / also to Sam;
    # or montages follow into a group once Elsa has a "Gideon" group chat_id configured
    import dataclasses

    from gideon import notifycat, notifyfeishu
    table = notifycat.load()
    cat = table.categories[enroll.ENROLL_CATEGORY]
    enroll.check_route(cat)
    elsa = dataclasses.replace(table.bots["elsa"], group_chat_id="oc_family_group")
    table = dataclasses.replace(table, bots={**table.bots, "elsa": elsa})
    fs = _Fs()
    img = tmp_path / "m.jpg"
    img.write_bytes(b"jpg")
    notifyfeishu.deliver(cat, table, title="t", body="b", rid="face-enroll-x", reg=reg, evidence="face-enroll:x",
                         images=[(img, "组1")], only=("alex",), fs_for=lambda b: fs, sdir=tmp_path)
    alex = next(p.id for p in reg.principals if p.kind == "feishu" and p.actor == "alex")
    assert fs.sent and all(r == alex and t == "open_id" for _, r, t in fs.sent)
    for bad in (dict(feishu_to="group", thread="x"), dict(notify_sam=True), dict(chat_id="oc_1"), dict(bot="system"),
                dict(bark_fallback=True), dict(also_bark=True), dict(channel="")):
        with pytest.raises(enroll.UnsafeRoute):
            enroll.check_route(dataclasses.replace(cat, **bad))


def test_propose_refuses_unsafe_category(reg, tmp_path):
    # Fails if: propose doesn't check the category route, so someone changing face.enroll to a group / also-Sam still sends
    import dataclasses

    from gideon import notifycat
    (tmp_path / "e").mkdir()
    seeded(tmp_path / "e")
    sent = []
    cat = dataclasses.replace(notifycat.get(enroll.ENROLL_CATEGORY), feishu_to="group", thread="gideon-calendar")
    with pytest.raises(enroll.UnsafeRoute):
        enroll.propose(push=lambda *a, **k: sent.append(a), base=tmp_path / "e", reg=reg, cat=cat)
    assert sent == []


WORKER_HARNESS = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("w", sys.argv[1])
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

def noisy(req):
    print("download_path: ~/.insightface/models/buffalo_s")       # print emitted by insightface when downloading a missing model
    os.write(1, b"onnxruntime native log\\n")                     # C layer writes fd 1 directly
    if req.get("boom"):
        raise RuntimeError("model file missing")
    return {"ok": True, "images": []}

w.OPS["embed"] = noisy
sys.exit(w.main())
"""


def test_worker_stdout_only_carries_the_json_result(tmp_path):
    # Fails if: the worker doesn't redirect stdout (incl. fd 1) to stderr while running -> load / download prints pollute the protocol,
    # engine reports "output is not JSON"; or stdout is empty when an op raises (no JSON error returned)
    import sys as _sys
    h = tmp_path / "harness.py"
    h.write_text(WORKER_HARNESS)
    for req, ok in (({"op": "embed"}, True), ({"op": "embed", "boom": 1}, False)):
        p = subprocess.run([_sys.executable, "-I", str(h), str(ROOT / "src/gideon/face/worker.py")],
                           input=json.dumps(req), capture_output=True, text=True, timeout=60)
        data = json.loads(p.stdout)
        assert data["ok"] is ok and "download_path" in p.stderr and "native log" in p.stderr
        assert (p.returncode == 0) is ok
        if not ok:
            assert "model file missing" in data["error"]


def test_engine_reports_worker_json_error_as_unavailable(tmp_path, monkeypatch):
    # Fails if: when worker returns {"ok": false} with non-zero exit, engine only says "exit code 1" and loses the reason, or treats it as success
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    py = engine.face_python()
    py.parent.mkdir(parents=True)
    py.write_text("")
    bad = lambda *a, **k: SimpleNamespace(returncode=1, stdout=json.dumps({"ok": False, "error": "model file missing"}), stderr="")
    with pytest.raises(engine.FaceUnavailable, match="model file missing"):
        engine.embed(["a.jpg"], run=bad)
    odd = lambda *a, **k: SimpleNamespace(returncode=1, stdout=json.dumps({"ok": True, "images": []}), stderr="")
    with pytest.raises(engine.FaceUnavailable):
        engine.embed(["a.jpg"], run=odd)


def test_recluster_keeps_old_batch_montages_intact(reg, tmp_path):
    # Fails if: re-clustering writes montages back into the same montage/ dir -> images referenced by older clusters get overwritten,
    # and the owner's numbers from the old montage point at new images
    base = tmp_path / "e"
    base.mkdir()
    (base / "faces.json").write_text(json.dumps({"done": [], "faces": [
        {"src": f"/v/{i}.jpg", "bbox": [0, 0, 80, 80], "score": 0.9, "emb": E1, "crop": f"c{i}"} for i in range(5)]}))
    dirs = []

    def montage(crops, d):
        dirs.append(Path(d))
        out = []
        for i, _ in enumerate(crops):
            f = Path(d) / f"cluster-{i + 1}.jpg"
            f.write_text(f"batch{len(dirs)}")
            out.append(str(f))
        return out
    enroll.make_clusters(base=base, cluster=lambda e, s: [0] * 5, montage=montage)
    old = json.loads((base / "clusters.json").read_text())
    enroll.make_clusters(base=base, cluster=lambda e, s: [0] * 5, montage=montage)
    new = json.loads((base / "clusters.json").read_text())
    assert dirs[0] != dirs[1] and dirs[0].name == old["batch"] and dirs[1].name == new["batch"]
    assert Path(old["clusters"][0]["montage"]).read_text() == "batch1"
    assert Path(new["clusters"][0]["montage"]).read_text() == "batch2"
    assert dirs[1].stat().st_mode & 0o077 == 0


def test_recluster_switch_and_propose_read_wait_for_the_naming_lock(reg, tmp_path):
    # Fails if: make_clusters switches clusters.json or propose reads batch / montages without the gallery lock ->
    # while naming (apply_names checks the batch under the lock, then adds embeddings) the batch gets swapped / propose reads a half-written batch
    import threading
    base = engine.base_dir() / "enroll"
    base.mkdir(parents=True)
    seeded(base)
    old = json.loads((base / "clusters.json").read_text())["batch"]
    done = {}

    def recluster():
        done["new"] = seeded(base)

    def propose():
        done["sent"] = enroll.propose(push=lambda t, b, c, rid, **kw: kw["evidence"], base=base, reg=reg, store=_NoReceipts())
    for fn, check in ((recluster, lambda: json.loads((base / "clusters.json").read_text())["batch"] == old),
                      (propose, lambda: "sent" not in done)):
        with gallery.locked():                     # naming holds the lock
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            t.join(timeout=1.5)
            assert t.is_alive() and check()        # waiting for the lock: no switch / no send
        t.join(timeout=10)
        assert not t.is_alive()
    new = json.loads((base / "clusters.json").read_text())["batch"]
    assert new != old and done["sent"] == f"face-enroll:{new}"


class _NoReceipts:
    def recent_for_capability(self, cap, since_iso=""):
        return []


def test_expired_records_physically_deleted_by_periodic_prune_and_on_correction(reg, gal, tmp_path):
    # Fails if: records older than 30 days (incl. family-candidate embeddings) are deleted only on the next record write -> they stay on disk without new pushes
    p = tmp_path / "rec.json"
    f = {"img": 1, "pos": "左侧", "level": "named", "member": "mia", "name": "Mia", "sim": 0.6, "emb": E1}
    gallery.save_record("old", [f], path=p, now=1000)
    gallery.save_record("new", [f], path=p, now=1000 + gallery.RECORD_TTL - 10)
    assert gallery.prune_records(p, now=1000 + gallery.RECORD_TTL + 5) == 1
    assert set(json.loads(p.read_text())) == {"new"}
    gallery.save_record("old2", [f], path=p, now=2000 + gallery.RECORD_TTL)
    later = 2000 + 2 * gallery.RECORD_TTL + 1
    msg = feedback.apply("new", feedback.parse("这不是 Mia", reg), "alex", reg, gal=gal, rec_path=p, now=later)
    assert "过期" in msg and json.loads(p.read_text()) == {}


def test_klasso_round_prunes_face_records(monkeypatch):
    # Fails if: klasso-watch doesn't call periodic cleanup every round
    src = (ROOT / "services/klasso_watch/watch.py").read_text()
    assert "FG.prune_records()" in src[src.index("def main("):]


def test_cli_name_only_accepts_registered_family(reg, tmp_path, monkeypatch, capsys):
    # Fails if: `face name 1=stela` / `2=张三` (a stranger's name) still writes that cluster into the gallery (misspelled / non-family member) and then deletes intermediate data
    from gideon.face import __main__ as M
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    base = enroll.edir()
    base.mkdir(parents=True)
    seeded(base)
    assert M.main(["name", "1=stela"]) == 2 and "unrecognized" in capsys.readouterr().err
    assert M.main(["name", "1=mia", "2=张三"]) == 2
    assert gallery.Gallery().empty() and (base / "clusters.json").exists()
    assert enroll.resolve_pairs(["1=Mia", "2=妈妈"], reg) == {1: "mia", 2: "sam"}
    with pytest.raises(ValueError, match="unrecognized"):
        enroll.resolve_pairs(["²=mia"], reg)            # chars isdigit() accepts but int() rejects still get a readable error
    assert M.main(["name", "1=妈妈"]) == 0 and gallery.Gallery().summary() == {"sam": 5}


def test_same_correction_message_applies_once(reg, gal, tmp_path):
    # Fails if: a redelivered "不是 Mia,是妈妈" (not Mia, it's Mom) with the same message_id adds the same face to Sam's gallery twice
    p = rec(tmp_path)
    op = feedback.parse("这不是 Mia,是妈妈", reg)
    assert feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_9").startswith("已纠正")
    assert "处理过" in feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_9")
    assert len(gallery.Gallery(gal.path).members["sam"]["embs"]) == 2


# ---------------------------------------------------------------- review regressions (round 4, self-heal)

def test_deliver_rechecks_enroll_route_on_the_config_it_sends_with(reg, tmp_path):
    # Fails if: only propose checks the route before sending, so the executor sends with reloaded config (changed to a group / also-Sam in between);
    # (face-enroll evidence sent under other categories such as klasso is blocked too)
    import dataclasses

    from gideon import notifycat, notifyfeishu
    table = notifycat.load()
    good = table.categories[enroll.ENROLL_CATEGORY]
    elsa = dataclasses.replace(table.bots["elsa"], group_chat_id="oc_family_group")
    table = dataclasses.replace(table, bots={**table.bots, "elsa": elsa})
    img = tmp_path / "m.jpg"
    img.write_bytes(b"jpg")
    for cat, only in ((dataclasses.replace(good, feishu_to="group", thread="x"), ("alex",)),
                      (dataclasses.replace(good, notify_sam=True), ()),
                      (dataclasses.replace(good, id="klasso", feishu_to="group", thread="x", notify_sam=True), ()),
                      (dataclasses.replace(good, notify_sam=True), ("alex", "sam"))):
        fs = _Fs()
        with pytest.raises(notifyfeishu.NotifyBefore):
            notifyfeishu.deliver(cat, table, title="t", body="b", rid="face-enroll-x", reg=reg, evidence="face-enroll:x",
                                 images=[(img, "组1")], only=only, fs_for=lambda b: fs, sdir=tmp_path)
        assert fs.sent == []


def test_notify_config_rejects_unsafe_enroll_category(tmp_path):
    # Fails if: someone changes face.enroll in config/notify.toml to a group / also-Sam and loading still passes (the executor would send with it)
    from gideon import notifycat
    src = (ROOT / "config/notify.toml").read_text()
    i = src.index('id = "face.enroll"')
    for old, new in (('feishu_to = "dm"', 'feishu_to = "group"\nthread = "x"'), ('bot = "elsa"', 'bot = "elsa"\nnotify_sam = true')):
        j = src.index(old, i)
        (tmp_path / "notify.toml").write_text(src[:j] + new + src[j + len(old):])
        with pytest.raises(notifycat.NotifyConfigError, match="face.enroll"):
            notifycat.load(tmp_path)


def test_dedupe_survives_crash_between_gallery_save_and_log(reg, gal, tmp_path):
    # Fails if: dedup only looks at corrections.jsonl -> gallery already saved, log write failed (crash), then a redelivered message adds embeddings again
    p = rec(tmp_path)
    op = feedback.parse("这不是 Mia,是妈妈", reg)
    with pytest.raises(OSError):
        feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_c", log_path=tmp_path / "no" / "c.jsonl")
    assert "处理过" in feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_c")
    assert len(gallery.Gallery(gal.path).members["sam"]["embs"]) == 2


def test_dedupe_not_count_capped_while_record_still_valid(reg, gal, tmp_path):
    # Fails if: applied message_ids are truncated by count (only the last N kept) -> after many more corrections, a redelivery of a still-valid record applies again
    p = rec(tmp_path)
    op = feedback.parse("这不是 Mia,是妈妈", reg)
    assert feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_first").startswith("已纠正")
    g = gallery.Gallery(gal.path)
    g.data["applied_msgs"].update({f"om_{i}": int(__import__("time").time()) for i in range(2000)})
    g.save()
    assert feedback.apply("klasso-x", op, "sam", reg, gal=gal, rec_path=p, msg_id="om_later").startswith("已纠正")   # triggers pruning on write
    assert "处理过" in feedback.apply("klasso-x", op, "alex", reg, gal=gal, rec_path=p, msg_id="om_first")
    assert len(gallery.Gallery(gal.path).members["sam"]["embs"]) == 3
