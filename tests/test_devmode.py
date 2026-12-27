# -*- coding: utf-8 -*-
"""Each expert owns its own code (logic in src/gideon/dev/devmode.py): who gets an item (agent_for), who counts as a dev
session, which files a domain dev session may change, rules-gate reading set independent of identity, a single dev procedure, dispatch prompts identical except for the domain section."""
from __future__ import annotations

import io
import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon.config import Expert, Registry
from gideon.dev import backlog as B
from gideon.dev import bashwrite as BW
from gideon.dev import devmode as DM
from gideon.dev import dispatch as D
from gideon.dev import gen
from gideon.dev import regowner as RO
from gideon.dev import hooks
from gideon.dev import rules as RL
from gideon.dev.features import Card

ROOT = Path(__file__).resolve().parents[1]


def _reg() -> Registry:
    return Registry(experts=(Expert(id="gideon-ha", title="t", mode="specialist", summary="s"),
                             Expert(id="gideon-calendar", title="t", mode="specialist", summary="s"),
                             Expert(id="gideon-dev", title="t", mode="development", summary="s"),
                             Expert(id="gideon", title="t", mode="daily", summary="s")),
                    capabilities=(), machines=(), actors=())


def _card(cid, expert, paths, tests=()):
    return Card(id=cid, title="t", summary="s", expert=expert, path=f"docs/features/{cid}.md",
                paths=tuple(paths), tests=tuple(tests))


#: Hard-gate card stubs (foreign_files treats the whole batch as unreadable cards if any hard-gate card is missing); the paths
#: point at no real file and do not change how other cases are judged. `registry` has a real fake card below, no stub.
GATE_STUB_IDS = sorted(DM.GATE_CARDS - {"registry"})
GATE_STUBS = [_card(cid, "gideon-dev", [f"zz-gate-stub/{cid}/**"]) for cid in GATE_STUB_IDS]

CARDS = [_card("ha-x", "gideon-ha", ["src/gideon/connectors/ha.py"], ["tests/test_ha.py"]),
         _card("ha-y", "gideon-ha", ["services/ha_y/**"]),
         _card("cal", "gideon-calendar", ["src/gideon/connectors/cal.py"]),
         _card("disp", "gideon-dev", ["src/gideon/dev/dispatch.py"], ["tests/test_dispatch.py"]),
         _card("butler", "gideon", ["src/gideon/gateway/agent.py"]),
         _card("registry", "gideon-dev", ["config/**"]),
         _card("heal", "gideon-dev", ["config/selfheal_declarations.toml"]),
         _card("say", "gideon-ha", ["config/sayroom.toml"]),
         *GATE_STUBS]


def _it(**kw):
    return B.Item(id="bl-00000001", **{"title": "t", "kind": "feature", **kw})


# ---------- who gets the item ----------

@pytest.mark.parametrize("kw,want", [
    (dict(expert="gideon-ha"), "gideon-ha"),                                   # domain expert's item, no cards -> them
    (dict(expert="gideon-ha", cards=["ha-x", "ha-y"]), "gideon-ha"),           # all cards theirs
    (dict(expert="gideon-ha", feature="ha-x"), "gideon-ha"),                   # feature that is a card id counts too
    (dict(expert="gideon-ha", feature="PA-005"), "gideon-ha"),                 # feature_list ids are not cards
    (dict(expert="gideon-ha", feature="disp"), "gideon-dev"),                  # feature points at a shared-code card
    (dict(expert="gideon-dev", feature="ha-y"), "gideon-ha"),
    (dict(expert="gideon-ha", cards=["disp"]), "gideon-dev"),                  # carries a shared-code card
    (dict(expert="gideon-ha", cards=["ha-x", "cal"]), "gideon-dev"),           # cross-domain
    (dict(expert="gideon-ha", cards=["nope"]), "gideon-dev"),                  # unknown card -> conservative
    (dict(expert="gideon-dev"), "gideon-dev"),
    (dict(expert="gideon-dev", cards=["ha-x"]), "gideon-ha"),                  # default expert, dispatch by card ownership
    (dict(expert="gideon-dev", cards=["ha-x", "disp"]), "gideon-dev"),
    (dict(expert="gideon-dev", cards=["butler"]), "gideon-dev"),               # card belongs to gideon (writes no code)
    (dict(expert="gideon", cards=[]), "gideon-dev"),
    (dict(expert="gideon-calendar", kind="ops"), "gideon-calendar"),           # ops unchanged
    (dict(expert="gideon-calendar", kind="bug", cards=["cal"]), "gideon-calendar"),
])
def test_agent_for_item_routes_by_expert_and_card_owner(kw, want):
    # Fails if: domain experts' features all go to gideon-dev again; shared / other experts' cards still go to the domain expert;
    #          unknown cards are not handled conservatively; default expert=gideon-dev items ignore card ownership; ops branch broken
    assert DM.agent_for_item(_it(**kw), CARDS, _reg()) == want


def test_agent_for_item_broken_cards_falls_back_to_gideon_dev(monkeypatch):
    # Fails if: unreadable (malformed) feature cards crash dispatch, or the item is misrouted to a domain expert
    def boom(root=None):
        raise ValueError("bad card")
    monkeypatch.setattr(DM, "_cards", boom)
    assert DM.agent_for_item(_it(expert="gideon-ha", cards=["ha-x"]), None, _reg()) == "gideon-dev"
    assert DM.agent_for_item(_it(expert="gideon-ha"), None, _reg()) == "gideon-ha"       # cases needing no card reading work as usual


def test_dispatch_agent_for_uses_real_cards():
    # Fails if: dispatch.agent_for is not wired to devmode (a second copy of the logic) / real card ownership unreadable
    ha_card = next(c for c in __import__("gideon.dev.features", fromlist=["x"]).load_cards(ROOT)
                   if c.expert == "gideon-ha")
    assert D.agent_for(_it(expert="gideon-ha", cards=[ha_card.id])) == "gideon-ha"
    assert D.agent_for(_it(expert="gideon-ha", cards=["dispatch"])) == "gideon-dev"
    assert D.knowledge_expert(_it(expert="gideon-dev", cards=[ha_card.id])) == "gideon-ha"
    assert D.knowledge_expert(_it(expert="gideon-calendar", cards=["dispatch"])) == "gideon-calendar"


# ---------- who counts as a dev session ----------

def test_is_domain_dev_needs_specialist_and_matching_session_env():
    # Fails if: the env marker is ignored (ask / ops expert sessions could write code) / marker not compared to the session id
    #          (a child inherited another session's marker) / gideon (the daily butler) also treated as domain dev
    reg = _reg()
    env = {DM.DEV_ENV: "s1"}
    assert DM.is_domain_dev("gideon-ha", "s1", env, reg)
    assert not DM.is_domain_dev("gideon-ha", "s2", env, reg)
    assert not DM.is_domain_dev("gideon-ha", "s1", {}, reg)
    assert not DM.is_domain_dev("gideon", "s1", env, reg)
    assert not DM.is_domain_dev(None, "s1", env, reg)
    assert not DM.is_domain_dev("gideon-ha", "", {DM.DEV_ENV: ""}, reg)


# ---------- which files a domain dev session may change ----------

def test_foreign_files_config_shared_registry_vs_owned_config():
    # Fails if: a domain expert may change config owned by a gideon-dev-only card (config/selfheal_declarations.toml);
    #          or the catch-all registry card (config/**) makes shared registries (capabilities.toml) gideon-dev's, so domain
    #          experts cannot add capabilities (shared registries are checked per entry: only their own entries via Edit content pass)
    cap = (ROOT / "config" / "capabilities.toml").read_text(encoding="utf-8")
    add_own = {"config/capabilities.toml": {"content": cap + OWN_CAP}}
    hits = dict(DM.foreign_files("gideon-ha", ["config/selfheal_declarations.toml", "config/capabilities.toml",
                                               "config/sayroom.toml"], CARDS, edits=add_own))
    assert set(hits) == {"config/selfheal_declarations.toml"}
    # Fails if: the registry card counts as shared outside config/; src/gideon/config.py it governs still belongs to gideon-dev
    #          (registry is a hard-gate card in GATE_CARDS, owner marked GATE -- still not the domain expert's)
    cards = [c for c in CARDS if c.id != "registry"] + [_card("registry", "gideon-dev", ["config/**", "src/gideon/config.py"])]
    assert dict(DM.foreign_files("gideon-ha", ["src/gideon/config.py", "config/capabilities.toml"], cards,
                                 edits=add_own)) == {"src/gideon/config.py": (DM.GATE,)}


def test_foreign_files_directory_targets(tmp_path):
    # Fails if: a whole directory as write target (mv config old / rm -r src/gideon/connectors) is judged per file,
    #          the directory itself matches no card and passes, moving others' config / code with it
    for d in ("config", "src/gideon/connectors", "services/ha_y", ".claude/agents"):
        (tmp_path / d).mkdir(parents=True)
    def hit(rels):
        return dict(DM.foreign_files("gideon-ha", rels, CARDS, root=tmp_path))
    assert hit(["config"]) == {"config": (DM.IDENTITY,)}                  # contains the expert registry and selfheal_declarations
    assert "gideon-calendar" in hit(["src/gideon/connectors"])["src/gideon/connectors"]
    assert hit(["services/ha_y"]) == {}                                   # all theirs
    assert hit([".claude"]) == {".claude": ("gen",)}


# ---------- expert registry / shared registries checked per entry ----------

OWN_CAP = '\n[[capability]]\nid = "ha.brand_new"\nexpert = "gideon-ha"\ntitle = "t"\nkind = "read"\nstatus = "proposed"\n'
CAP_REL = "config/capabilities.toml"
REG = '''# comment
[[capability]]
id = "ha.a"
expert = "gideon-ha"
title = "A"

[[capability]]
id = "hosts.b"
expert = "gideon-hosts"
title = "B"

[channel]
mode = "feishu"
'''


def _swap(old, new, text=REG):
    assert text.count(old) == 1, old
    return text.replace(old, new)


@pytest.mark.parametrize("fields, reason", [
    ('handler = "gideon.connectors.cal:run"\n', ("handler", "gideon-calendar")),
    ('handler = "gideon.connectors.ha:read"\nverify = "gideon.connectors.cal:verify"\n',
     ("verify", "gideon-calendar")),
    ('handler = "gideon.dev.dispatch:run"\n', ("handler", "gideon-dev")),
    ('handler = "gideon.connectors.uncarded:run"\n', ("handler", "feature card")),
    ('handler = "gideon.connectors.test_only:run"\n', ("handler", "feature card")),
    ('handler = "gideon.connectors.ha"\n', ("handler", "pkg.mod:func")),
    ('verify = false\n', ("verify", "pkg.mod:func")),
    ('handler = "gideon.connectors.ha:read"\nverify = "gideon.connectors.ha:verify"\n', ()),
    ('handler = "gideon.connectors.ha_later:read"\n', ("handler", "has no regular implementation file")),
    ('handler = ""\nverify = ""\n', ()),
    ("", ()),
])
def test_capability_code_ownership_on_add_and_edit(tmp_path, fields, reason):
    # Fails if: only the entry's expert is trusted, verify is skipped, a card's tests count as implementation ownership, or own-domain code and not-yet-implemented proposed entries are wrongly blocked.
    path = tmp_path / CAP_REL
    path.parent.mkdir()
    module = tmp_path / "src/gideon/connectors/ha.py"
    module.parent.mkdir(parents=True)
    module.write_text("def read(): pass\ndef verify(): pass\n", encoding="utf-8")
    cards = [*CARDS, _card("ha-tests", "gideon-ha", [], ["src/gideon/connectors/test_only.py"]),
             _card("ha-later", "gideon-ha", ["src/gideon/connectors/ha_later.py"])]
    for before, after in (
        (REG, REG + OWN_CAP + fields),
        (REG + OWN_CAP + fields, REG + OWN_CAP.replace('title = "t"', 'title = "new title"') + fields),
    ):
        path.write_text(before, encoding="utf-8")
        hits = DM.foreign_files("gideon-ha", [CAP_REL], cards, root=tmp_path, edits={CAP_REL: {"content": after}})
        if reason:
            [(rel, (kind, *details))] = hits
            assert (rel, kind) == (CAP_REL, DM.ENTRIES)
            assert all(part in details[0] for part in ("ha.brand_new", *reason))
        else:
            assert hits == []
    # Pre-existing out-of-bounds entries kept as-is or removed: the registry can still be edited.
    path.write_text(REG + OWN_CAP + fields, encoding="utf-8")
    for after in (REG + OWN_CAP + fields + "# comment\n", REG):
        assert DM.foreign_files("gideon-ha", [CAP_REL], cards, root=tmp_path,
                                edits={CAP_REL: {"content": after}}) == []


def test_capability_code_ownership_does_not_accept_overlapping_own_card(tmp_path):
    # Fails if: only the first / any card is used, so an overlapping own card hides an existing cross-domain owner.
    cards = [_card("aa-ha", "gideon-ha", ["src/gideon/connectors/cal.py"]), *CARDS]
    rel = "Config/Capabilities.toml"
    edit = {"content": OWN_CAP + 'handler = "gideon.connectors.cal:run"\n'}
    hits = dict(DM.foreign_files("gideon-ha", [rel], cards, root=tmp_path, edits={rel: edit}))
    assert "gideon-calendar" in hits[rel][1]


@pytest.mark.parametrize("source, package_owner, issue", [
    ("link", None, "symlink"),
    ("from .cal import example\n", None, "declare"),
    ("def example(): pass\nfrom .cal import example\n", None, "rebound"),
    ("def example(): pass\nexample = other\n", None, "rebound"),
    ("def example(): pass\nif enabled:\n    example = other\n", None, "rebound"),
    ("def example(): pass\n", "gideon-calendar", "gideon-calendar"),
    ("def example(): pass\n", "gideon-ha", ""),
])
def test_capability_checks_python_implementation_path(tmp_path, source, package_owner, issue, monkeypatch):
    # Fails if: the module path hides a link, a re-exported function, or a same-named package Python loads first; or a package correctly owned by the domain is blocked.
    rel = "src/gideon/connectors/ha.py"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    cards = list(CARDS)
    if source == "link":
        path.symlink_to("cal.py")
        path.with_name("cal.py").write_text("def example(): pass\n", encoding="utf-8")
    else:
        path.write_text(source, encoding="utf-8")
    if package_owner:
        init = path.with_suffix("") / "__init__.py"
        init.parent.mkdir()
        init.write_text(source, encoding="utf-8")
        cards.append(_card("package", package_owner, [init.relative_to(tmp_path).as_posix()]))
        monkeypatch.setattr(gen, "_ROOT", [tmp_path])
        monkeypatch.setattr("gideon.dev.features.load_cards", lambda root: cards)
        assert gen._capability_card_id(SimpleNamespace(handler="gideon.connectors.ha:example")) == "package"
    edit = {"content": OWN_CAP + 'handler = "gideon.connectors.ha:example"\n'}
    hits = dict(DM.foreign_files("gideon-ha", [CAP_REL], cards, root=tmp_path, edits={CAP_REL: edit}))
    if issue:
        assert issue in hits[CAP_REL][1]
    else:
        assert hits == {}


def test_capability_checks_which_module_python_would_load(tmp_path):
    # Fails if: a same-named native extension loads before the .py while the ownership check still looks at the .py.
    from importlib.machinery import EXTENSION_SUFFIXES

    path = tmp_path / "src/gideon/connectors/ha.py"
    path.parent.mkdir(parents=True)
    path.write_text("def example(): pass\n", encoding="utf-8")
    extension = path.with_suffix(EXTENSION_SUFFIXES[0])
    extension.touch()
    cards = [*CARDS, _card("extension", "gideon-calendar", [extension.relative_to(tmp_path).as_posix()])]
    edit = {"content": OWN_CAP + 'handler = "gideon.connectors.ha:example"\n'}
    hits = dict(DM.foreign_files("gideon-ha", [CAP_REL], cards, root=tmp_path, edits={CAP_REL: edit}))
    assert extension.name in hits[CAP_REL][1] and "gideon-calendar" in hits[CAP_REL][1]


@pytest.mark.parametrize("after,ok", [
    (REG + OWN_CAP, True),                                                       # add own
    (_swap('title = "A"', 'title = "A2"'), True),                                # change own
    (_swap('[[capability]]\nid = "ha.a"\nexpert = "gideon-ha"\ntitle = "A"\n', ""), True),    # delete own
    (_swap("# comment\n", "# other comment\n\n"), True),                          # comments / blank lines only
    ('[channel]\nmode = "feishu"\n[[capability]]\nid = "hosts.b"\nexpert = "gideon-hosts"\ntitle = "B"\n'
     '[[capability]]\nid = "ha.a"\nexpert = "gideon-ha"\ntitle = "A"\n', True),  # reorder
    (_swap('title = "B"', 'title = "B2"'), False),                               # change someone else's
    (_swap('id = "hosts.b"\nexpert = "gideon-hosts"', 'id = "hosts.b"\nexpert = "gideon-ha"'), False),   # take someone else's
    (_swap('[[capability]]\nid = "hosts.b"\nexpert = "gideon-hosts"\ntitle = "B"\n', ""), False),        # delete someone else's
    (REG + OWN_CAP.replace("gideon-ha", "gideon-hosts"), False),                  # add on someone else's behalf
    (REG + '\n[[capability]]\nid = "x.noowner"\ntitle = "t"\n', False),           # no owner field
    (_swap('mode = "feishu"', 'mode = "bark"'), False),                           # shared setting
    (REG.replace('expert = "gideon-hosts"\n', "").replace('expert = "gideon-ha"\n', ""), False),     # strip all owner fields
    (REG + "[[capability]\nbroken", False),                                       # not valid TOML afterwards
    ("extra = 1\n" + REG, False),                                                 # new top-level shared setting
    (_swap('[[capability]]\nid = "ha.a"', '[[capability_x]]\nid = "ha.a"'), True),     # own entry moves table: delete + add are both own
    (_swap('[[capability]]\nid = "hosts.b"', '[[capability_x]]\nid = "hosts.b"'), False),  # someone else's moves table = deleting theirs
])
def test_regowner_check_only_own_entries(after, ok):
    # Fails if: shared registries (catch-all registry card ignored under config/) pass wholesale, so a domain session can change /
    #          take / delete / add other experts' entries, change shared settings, or strip owner fields so the file is no longer
    #          "split by entry"; or adding / changing / deleting own entries, or touching only comments / order, is wrongly blocked
    from gideon.dev import regowner as RO
    got = RO.check("gideon-ha", REG, {"content": after})
    assert (got == ()) is ok, got
    if not ok and after.endswith("broken"):
        assert got == (RO.BAD_TOML,)


def test_regowner_check_names_entries_and_unknown_content():
    # Fails if: a block does not say which entry and whose; shell / patch writes (content unknown) or an unreadable current
    #          version pass; an unrecognized expert (UNKNOWN_EXPERT) can change owned entries; tables not split by entry (swscan owner = "Gideon") get checked too
    from gideon.dev import regowner as RO
    got = RO.check("gideon-ha", REG, {"content": _swap('title = "B"', 'title = "B2"')})
    assert got == ("capability hosts.b (owned by gideon-hosts)",)
    assert RO.check("gideon-ha", REG, {"content": _swap('mode = "feishu"', 'mode = "bark"')}) == ("[channel] (shared setting, owned by gideon-dev)",)
    assert RO.check("gideon-ha", REG, None) == (RO.UNSEEN,)
    assert RO.check("gideon-ha", "[[x]\n", None) == (RO.UNSEEN,)
    assert RO.check("gideon-ha", "[[x]\n", {"content": REG}) == (RO.BROKEN,)
    assert RO.check(DM.UNKNOWN_EXPERT, REG, {"content": _swap('title = "A"', 'title = "A2"')})
    svc = '[[service]]\nid = "s"\nowner = "gideon-hosts"\ncommand = "x"\n'
    assert RO.check("gideon-ha", svc, {"content": svc.replace('"x"', '"y"')}) == ("service s (owned by gideon-hosts)",)
    assert RO.check("gideon-hosts", svc, {"content": svc.replace('"x"', '"y"')}) == ()
    swscan = 'default_owner = "personal"\n[[owner]]\nmatch = "/x"\nowner = "Gideon"\n'
    for edit in (None, {"content": "default_owner = \"x\"\n"}, {"content": "[[broken"}):
        assert RO.check("gideon-ha", swscan, edit) == (), edit
    assert RO.check("gideon-ha", None, None) == ()                                # new file, content unknown: nothing to break


def test_regowner_check_round1_holes():
    # Fails if: (1) before/after compared with Python == (True == 1 == 1.0), so true -> 1.0 in someone else's entry passes;
    #          (2) a known registry is unreadable / deleted now and an ownerless empty table (or adding for others) overwrites it;
    #          or a broken table not on the known list (a domain's own config) cannot even be fixed
    from gideon.dev import regowner as RO
    reg = _swap('title = "B"', 'title = "B"\nflag = true\nn = 1')
    for old, new in (("flag = true", "flag = 1.0"), ("flag = true", "flag = 1"), ("n = 1", "n = 1.0"), ("n = 1", "n = true")):
        assert RO.check("gideon-ha", reg, {"content": reg.replace(old, new)}) == ("capability hosts.b (owned by gideon-hosts)",), new
    top = 'x = true\n' + REG
    assert RO.check("gideon-ha", top, {"content": top.replace("x = true", "x = 1")}) == ("[x] (shared setting, owned by gideon-dev)",)
    assert RO.check("gideon-ha", "[[capability]\n", {"content": "# empty\n"}, "config/capabilities.toml") == (RO.BROKEN,)
    assert RO.check("gideon-ha", None, None, "config/capabilities.toml") == (RO.UNSEEN,)
    assert RO.check("gideon-ha", None, {"content": REG}, "config/capabilities.toml") == ("capability hosts.b (owned by gideon-hosts)",
                                                                         "[channel] (shared setting, owned by gideon-dev)")
    assert RO.check("gideon-ha", None, {"content": OWN_CAP}, "config/capabilities.toml") == ()
    assert RO.check("gideon-ha", "# empty\n", {"content": "[channel]\nmode = 1\n"}, "config/capabilities.toml") == ("[channel] (shared setting, owned by gideon-dev)",)
    assert RO.check("gideon-deals", "[[broken\n", {"content": "[x]\ny = 1\n"}) == ()
    # Wiring: devmode passes `known` from OWNED_FILES -- a deleted known registry rewritten by shell (content unknown) is blocked; other new config tables pass
    gone = Path("/nonexistent")
    assert DM.foreign_files("gideon-ha", ["config/services.toml"], CARDS, root=gone) == [
        ("config/services.toml", (DM.ENTRIES, RO.UNSEEN))]
    assert DM.foreign_files("gideon-ha", ["config/ha_new.toml"], CARDS, root=gone) == []


def test_regowner_check_round2_holes():
    # Fails if: (1) reordering someone else's entries counts as unchanged (registry order breaks ties when picking tools); (2) adding /
    #          changing replaces in an own service entry passes (deploy deletes matching crontab lines -- others' jobs); (3) a date changed
    #          to the same text as a string counts as unchanged; (4) deep nesting RecursionError escapes to the hook's fail-open; (5) case
    #          variants of a path (same file on case-insensitive disks) are not recognized; or moving own entries / editing other fields of an own service is blocked
    from gideon.dev import regowner as RO
    two = REG + '\n[[capability]]\nid = "cal.c"\nexpert = "gideon-calendar"\ntitle = "C"\n'
    i, j = two.index('[[capability]]\nid = "hosts.b"'), two.index("[channel]")
    k = two.index('[[capability]]\nid = "cal.c"')
    swapped = two[:i] + two[k:] + "\n" + two[i:j] + two[j:k]
    assert RO.check("gideon-ha", two, {"content": swapped}) == ("capability: others' entries reordered (registration order breaks ties; owned by gideon-dev)",)
    own_moved = two[i:j] + two[:i] + two[j:]                                     # move only own
    assert RO.check("gideon-ha", two, {"content": own_moved}) == ()
    svc = '[[service]]\nid = "ha-s"\nowner = "gideon-ha"\ncommand = "x"\n'
    rel = "config/services.toml"
    assert RO.check("gideon-ha", svc, {"content": svc.replace('"x"', '"y"')}, rel) == ()
    lock = "'s replaces (affects others' things; entries carrying it are owned by gideon-dev)"
    assert RO.check("gideon-ha", svc, {"content": svc + 'replaces = ["monitor.py"]\n'}, rel) == (f"service ha-s{lock}",)
    new = '\n[[service]]\nid = "ha-t"\nowner = "gideon-ha"\nreplaces = ["x"]\n'
    assert RO.check("gideon-ha", svc, {"content": svc + new}, "Config/Services.TOML") == (
        f"service ha-t{lock}",)
    # replaces untouched but host changed can still move the crontab-deleting rule to another machine -> entries with replaces are locked entirely
    held = svc + 'host = "server"\nreplaces = ["a"]\n'
    assert RO.check("gideon-ha", held, {"content": held.replace('"server"', '"rusty"')}, rel) == (f"service ha-s{lock}",)
    assert RO.check("gideon-ha", held, {"content": held.replace('"server"', '"rusty"')}) == ()   # other tables do not lock this field
    dated = _swap('title = "B"', 'title = "B"\nd = 2026-01-01')
    assert RO.check("gideon-ha", dated, {"content": dated.replace("2026-01-01", '"2026-01-01"')}) == (
        "capability hosts.b (owned by gideon-hosts)",)
    deep = "a = " + "[" * 600 + "]" * 600 + "\n"
    assert RO.check("gideon-ha", REG, {"content": REG + deep}) == (RO.BAD_TOML,)
    assert RO.check("gideon-ha", None, None, "CONFIG/capabilities.toml") == (RO.UNSEEN,)
    assert dict(DM.foreign_files("gideon-ha", ["CONFIG/Experts.toml", "Config/"], CARDS)) == dict.fromkeys(
        ["CONFIG/Experts.toml", "Config/"], (DM.IDENTITY,))
    assert DM.foreign_files("gideon-ha", ["Config/Services.toml"], CARDS, root=Path("/nonexistent")) == [
        ("Config/Services.toml", (DM.ENTRIES, RO.UNSEEN))]


def test_regowner_check_round3_holes():
    # Fails if: (1) adding an own entry whose id duplicates someone else's passes (notifycat.load rejects the whole table);
    #          (2) the expert-name pattern is narrower than registry validation (gideon-x_y registers, but a table with only such owners is not "split by entry");
    #          or an id duplicating another own entry / editing an own entry without changing its id is blocked
    from gideon.dev import regowner as RO
    dup = REG + OWN_CAP.replace("ha.brand_new", "hosts.b")
    assert RO.check("gideon-ha", REG, {"content": dup}) == ("capability hosts.b (id collides with someone else's entry; the whole table would fail to load)",)
    assert RO.check("gideon-ha", REG, {"content": REG + OWN_CAP}) == ()
    odd = '[[record]]\nid = "r"\nowner = "gideon-x_y"\npath = "a"\n'
    assert RO.owned(__import__("tomllib").loads(odd))
    assert RO.check("gideon-ha", odd, {"content": odd.replace('"a"', '"b"')}) == ("record r (owned by gideon-x_y)",)


NOTE_REL = "config/notify.toml"
NOTE = '''[[category]]
id = "deals"
expert = "gideon-deals"
title = "T"
evidence_paths = ["~/.local/state/gideon/deals/state.json", "~/.local/state/gideon/deals/watch.log"]

[[category]]
id = "deals.quiet"
expert = "gideon-deals"
title = "Q"

[[category]]
id = "checkin.failed"
expert = "gideon-android"
title = "C"
evidence_paths = ["~/services/android-checkin/shots"]
'''
EV = 'evidence_paths = ["~/.local/state/gideon/deals/state.json", "~/.local/state/gideon/deals/watch.log"]'


DEALS = NOTE.split("\n\n")[0]                                                                # own category carrying evidence paths


@pytest.mark.parametrize("after,ok", [
    (NOTE.replace('title = "T"', 'title = "T2"'), True),                                     # change another field of own category
    (NOTE.replace(EV, 'evidence_paths = ["~/.local/state/gideon/deals/state.json"]'), True),  # shrink
    (NOTE.replace(EV + "\n", ""), True),                                                      # remove the whole field
    (NOTE.replace(EV, "evidence_paths = []"), True),                                          # clear
    (NOTE.replace(DEALS + "\n", ""), True),                                                   # delete own category
    (NOTE + '\n[[category]]\nid = "deals.new"\nexpert = "gideon-deals"\ntitle = "N"\n', True),  # add one without evidence paths
    (NOTE.replace(EV, 'evidence_paths = ["~/.local/state/gideon/deals/watch.log", "~/.local/state/gideon/deals/state.json"]'),
     True),                                                                                   # reorder = unchanged
    # Adding a new category requires registered evidence paths per the full suite; reusing a path already registered by an own category (same domain, no wider exposure) must pass
    (NOTE + '\n[[category]]\nid = "deals.new"\nexpert = "gideon-deals"\nevidence_paths = ["~/.local/state/gideon/deals/state.json"]\n',
     True),
    (NOTE.replace('title = "Q"', 'title = "Q"\n' + EV), True),                                # another own category that had none, reusing an own registered path
    (NOTE.replace('id = "deals"\n', 'id = "deals.renamed"\n'), True),                         # change id
    (NOTE.replace(EV, EV[:-1] + ', "~/.ssh"]'), False),                                       # widen
    (NOTE.replace(EV, 'evidence_paths = ["~/services/android-checkin/shots"]'), False),       # swap in another domain's
    (NOTE.replace(EV, 'evidence_paths = "~/.ssh"'), False),                                   # string (loader splits by char, contains "/")
    (NOTE.replace('title = "Q"', 'title = "Q"\nevidence_paths = ["~/.local/state/gideon/gideon.db"]'), False),  # add a path not registered by own categories
    (NOTE + '\n[[category]]\nid = "deals.new"\nexpert = "gideon-deals"\nevidence_paths = ["~/.local/state/gideon/deals/state.json", '
     '"~/.local/state/gideon/deals/x"]\n', False),                                           # new category smuggling in a new path
    # (1) duplicating the same id (as-is / changed title / changed then duplicated / split in two) passes; duplicate ids reject the whole table;
    # (2) set comparison counts N repeats of one path as "shrinking", bloating notify_ctx and diagnosis prompts
    (NOTE + "\n" + DEALS + "\n", False),
    (NOTE + "\n" + DEALS.replace('title = "T"', 'title = "T2"') + "\n", False),
    (NOTE.replace(DEALS, "\n\n".join([DEALS.replace('title = "T"', 'title = "T2"')] * 2)), False),
    (NOTE.replace(DEALS, DEALS.replace('title = "T"', 'title = "T2"') + "\n\n" + DEALS.replace('title = "T"', 'title = "T3"')),
     False),
    (NOTE.replace(EV, 'evidence_paths = ["~/.local/state/gideon/deals/state.json", "~/.local/state/gideon/deals/state.json"]'),
     False),
    # Clear the original category, then add a same-id copy carrying the original paths: the copy without frozen values is not paired; duplicate ids reject the table
    (NOTE.replace(EV, "evidence_paths = []") + "\n" + DEALS + "\n", False),
])
def test_regowner_notify_evidence_paths_frozen(after, ok):
    # Fails if: a domain session adds unregistered paths to its notify categories' evidence_paths (widen, another domain's, smuggled in a new
    #          category) -- system-topic diagnosis (gateway/readtools.allowed_roots) uses them directly as a file-read allowlist and could feed
    #          other domains' files (check-in screenshots, main DB, ~/.ssh) to the model; duplicate ids with evidence paths pass; or changing other
    #          fields, shrinking / clearing / deleting categories, adding ones without paths, or reusing own registered paths is blocked
    got = RO.check("gideon-deals", NOTE, {"content": after}, NOTE_REL)
    assert (got == ()) is ok, got
    if not ok:
        assert all("evidence_paths" in g and "gideon-dev" in g for g in got), got


def test_regowner_notify_evidence_paths_frozen_wiring(tmp_path):
    # Fails if: the value lock only applies to config/notify.toml but misses case variants; same-named fields elsewhere are locked;
    #          the Edit path of devmode.foreign_files (used by the coordination gate and the landcheck backstop) is not wired; domain
    #          experts' categories in the real notify.toml are not covered (reconciliation fails after a rename / move)
    import tomllib
    wider = NOTE.replace(EV, EV[:-1] + ', "~/.ssh"]')
    msg = ("category deals's evidence_paths (system-topic diagnostics allow file reads by it: may only use paths your own categories registered before the change (no duplicates) or be cleared; "
           "new paths are owned by gideon-dev)")
    assert RO.check("gideon-deals", NOTE, {"content": wider}, "Config/Notify.TOML") == (msg,)
    assert RO.check("gideon-deals", NOTE, {"content": wider}, "config/capabilities.toml") == ()
    assert RO.check("gideon-android", NOTE, {"content": wider}, NOTE_REL) == ("category deals (owned by gideon-deals)",)   # someone else's still reports the owner
    legacy = NOTE.replace(EV, 'evidence_paths = ["~/x", "~/x"]')       # odd pre-existing values (duplicates) kept as-is: editing other fields is not blocked
    assert RO.check("gideon-deals", legacy, {"content": legacy.replace('title = "T"', 'title = "T2"')}, NOTE_REL) == ()
    (tmp_path / "config").mkdir()
    (tmp_path / NOTE_REL).write_text(NOTE, encoding="utf-8")
    edit = {"file_path": str(tmp_path / NOTE_REL), "old_string": EV, "new_string": EV[:-1] + ', "~/.ssh"]'}
    assert DM.foreign_files("gideon-deals", [NOTE_REL], CARDS, root=tmp_path, edits={NOTE_REL: edit}) == [
        (NOTE_REL, (DM.ENTRIES, msg))]
    title = {"file_path": str(tmp_path / NOTE_REL), "old_string": 'title = "T"', "new_string": 'title = "T2"'}
    assert DM.foreign_files("gideon-deals", [NOTE_REL], CARDS, root=tmp_path, edits={NOTE_REL: title}) == []
    real = (C.REPO_ROOT / NOTE_REL).read_text(encoding="utf-8")
    mine = [c for c in tomllib.loads(real)["category"] if c.get("evidence_paths") and c.get("expert") != "gideon-dev"]
    assert mine, "real notify.toml has no domain-expert category with evidence_paths anymore: pick another reconciliation sample"
    c = mine[0]
    line = "evidence_paths = " + json.dumps(c["evidence_paths"], ensure_ascii=False).replace('","', '", "')
    assert real.count(line) >= 1, line
    first = real.index(f'id = "{c["id"]}"\n')
    at = real.index(line, first)
    widened = real[:at] + line[:-1] + ', "~/.ssh"]' + real[at + len(line):]
    assert any("evidence_paths" in g for g in RO.check(c["expert"], real, {"content": widened}, NOTE_REL))


def test_domain_dev_hardlink_creation_and_identity_by_inode(repo, tmp_path, monkeypatch, capsys):
    # Fails if: (1) `ln config/experts.toml /tmp/x` then writing /tmp/x in the same command passes (hooks run before the command,
    #          the link does not exist yet) -- the domain dev gate must treat hard-link sources as write targets (ln without -s, cp -l / --link, rsync --link-dest, link);
    #          (2) an out-of-repo hard link whose name contains brackets is glob-expanded and the literal path missed; (3) with GIDEON_CONFIG_DIR
    #          outside the repo, the experts.toml identity reads is unprotected; or symlinks / plain cp sources / gideon-dev sessions are blocked
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    ex = "config/experts.toml"
    for cmd in (f"ln {ex} /tmp/x && echo hi >> /tmp/x", f"cp -al config /tmp/c", f"cp --link {ex} /tmp/y",
                f"rsync -a --link-dest={repo}/config /tmp/src/ /tmp/z", f"link {ex} /tmp/w"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "expert registry" in capsys.readouterr().err, cmd
    # Symlinks likewise (created then written in one command, link absent when the hook runs); rsync --link-dest as a separate arg,
    #          relative paths resolved against the destination dir as rsync does
    for cmd in (f"ln -s {repo}/{ex} /tmp/sym && echo x >> /tmp/sym", f"cp -s {repo}/{ex} /tmp/s2",
                f"rsync -a --link-dest {repo}/config /tmp/src/ /tmp/z", f"rsync -a --link-dest=../config /tmp/src/ {repo}/x/"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "expert registry" in capsys.readouterr().err, cmd
    for cmd in (f"cp {ex} /tmp/copy.toml", f"cp -a {ex} /tmp/copy2.toml", "rsync -a /tmp/src/ /tmp/z"):
        assert BW.write_targets(cmd, repo, git=True) == BW.write_targets(cmd, repo), cmd
    assert _feed(monkeypatch, "pre-bash", _bash("dev-1", "gideon-dev", repo, f"ln {ex} /tmp/x")) == 0
    capsys.readouterr()
    br = tmp_path / "x[1].toml"
    br.hardlink_to(repo / ex)
    assert DM.hardlinked(br) and DM.hardlinked(str(tmp_path / "x?1?.t*"))
    alt = tmp_path / "altcfg"
    alt.mkdir()
    (alt / "experts.toml").write_text((repo / ex).read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("GIDEON_CONFIG_DIR", str(alt))
    w = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {"file_path": str(alt / "experts.toml"), "content": "x"}}
    assert _feed(monkeypatch, "pre-write", w) == 2 and "expert registry" in capsys.readouterr().err
    assert _feed(monkeypatch, "pre-write", {**w, "tool_input": {"file_path": str(alt / "other.toml"), "content": "x"}}) == 0
    assert DM.same_as_identity(alt / "experts.toml") and not DM.same_as_identity(alt / "nope.toml")
    assert DM.same_as_identity(Path("/tmp/a\x00b"))                       # undecidable path (contains NUL) = block


def test_domain_dev_symlink_relative_source_resolves_from_link_dir(repo, tmp_path, monkeypatch, capsys):
    # Fails if: a relative `ln -s` source is resolved against the command's cwd -- symlinks actually resolve relative to the **link's own directory**
    #          (verified with GNU ln 9.4), so creating then writing a link in one command misses the expert registry; when the link name is a directory (existing / trailing / /
    #          `-t` / variable / mkdir'd earlier in the same command) the link lives inside it, not in its parent; a link dir reached through a symlink resolves by its real
    #          location (follow the link, then ..); same for a GIDEON_CONFIG_DIR outside the repo; or `ln -sr` (relative to cwd) is no longer resolved against cwd;
    #          or links not resolving to the registry / gideon-dev sessions are blocked;
    #          -s combined with valued options (`-stDIR`, `-sS.bak`) not recognized as -s; the `-S -T` suffix value or a file named -T after `--`
    #          treated as -T (only the parent counted, the link's dir missed); `ln -sr` / `--relative` sources resolved by link dir (false block);
    #          options in a variable (`F=-s; ln $F ...`) not recognized; a symlink on the link-dir path created / replaced earlier in the command resolved
    #          against the disk state at hook time (should report unrecognized); with multiple sources the target's parent treated as link dir, `--r` (unique abbreviation of --relative) not recognized (false block)
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    d, n = tmp_path / "d" / "e", tmp_path / "n" / "m"
    d.mkdir(parents=True)
    (repo / "services/ha_y").mkdir(parents=True)
    (tmp_path / "sl").symlink_to(repo / "services/ha_y")
    up2 = "../../repo/config/experts.toml"                     # two levels up from d / n = tmp_path, then into the repo
    for cmd in (f"ln -s {up2} {d}/x && echo hi >> {d}/x", f"ln -s {up2} {d}/", f"ln -sf {up2} {d}",
                f"ln -s -t {d} {up2}", f"ln --symbolic --target-directory={d} {up2}",
                f"D={d}; ln -s {up2} $D && echo hi >> $D/experts.toml", f"S={up2}; ln -s $S {d}/v",
                f"mkdir -p {n} && ln -s {up2} {n} && echo hi >> {n}/experts.toml",
                f"ln -s ../../config/experts.toml {tmp_path}/sl/x",
                f"ln -sr config/experts.toml {d}/r && echo hi >> {d}/r",
                f"ln -st{d} {up2}", f"ln -sS.bak {up2} {d}/x2 && echo hi >> {d}/x2",
                f"ln -s -S -T {up2} {d}", f"ln -s -- {up2} -T {d}",
                f"F=-s; ln $F {up2} {d}/x3 && echo hi >> {d}/x3", f"ln $NOPE_OPTS {up2} {d}/x4"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "expert registry" in capsys.readouterr().err, cmd
    # Link dir first replaced by a symlink into the repo (absent at hook time) -> unrecognized, block
    redir = f"ln -sfn {repo}/services/ha_y {tmp_path}/sl2 && ln -s ../../config/experts.toml {tmp_path}/sl2/x"
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, redir)) == 2
    capsys.readouterr()
    # Relative link name (link dir also derived from cwd): from d, the link lives in d/sub
    rel = {**_bash("ha-dev", "gideon-ha", repo, "ln -s ../../../repo/config/experts.toml sub/x && echo >> sub/x"), "cwd": str(d)}
    assert _feed(monkeypatch, "pre-bash", rel) == 2 and "expert registry" in capsys.readouterr().err
    for cmd in (f"ln -s ../config/experts.toml {d}/z", f"ln -s ../../repo/config/nope.toml {d}/w",
                f"ln -sT ../{up2} {d}/t",           # -T: the link is d/t itself, inside d (not inside d/t)
                f"ln -sr {up2} {d}/q", f"ln -s --relative {up2} {d}/q2", f"ln -s --r {up2} {d}/q3",   # -r: relative to cwd
                f"echo hi > {d}/note && ln -s ../config/experts.toml {d}/z2"):   # the earlier write is below the link dir, not its parent
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 0, (cmd, capsys.readouterr().err)
    # With multiple sources the link can only live in the target dir (from w/v, neither cwd nor d reaches the registry; only d's parent does)
    (tmp_path / "w" / "v").mkdir(parents=True)
    multi = {**_bash("ha-dev", "gideon-ha", repo, f"ln -s ../repo/config/experts.toml other {d}"), "cwd": str(tmp_path / "w" / "v")}
    assert _feed(monkeypatch, "pre-bash", multi) == 0, capsys.readouterr().err
    assert _feed(monkeypatch, "pre-bash", _bash("dev-1", "gideon-dev", repo, f"ln -s {up2} {d}/x && echo >> {d}/x")) == 0
    alt = tmp_path / "altcfg"
    alt.mkdir()
    (alt / "experts.toml").write_text((repo / "config/experts.toml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("GIDEON_CONFIG_DIR", str(alt))
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"ln -s ../../altcfg/experts.toml {d}/a")) == 2
    assert "expert registry" in capsys.readouterr().err
    # The link dir is resolved once per command (previously once per source, quadratic in the number of sources)
    calls = []
    real = BW._symlink_homes
    monkeypatch.setattr(BW, "_symlink_homes", lambda *a: calls.append(1) or real(*a))
    BW.write_targets("ln -s " + " ".join(f"s{i}" for i in range(50)) + f" {d}", repo, git=True)
    assert len(calls) == 1


def test_owned_files_cover_real_registries():
    # Fails if: a new per-entry shared registry (entries carry expert / owner = expert id) is added without updating OWNED_FILES --
    #          then it is not checked per entry when broken / deleted; or the list names a table that does not exist
    import tomllib
    from gideon.dev import regowner as RO
    found = {f"config/{p.name}" for p in (ROOT / "config").glob("*.toml")
             if RO.owned(tomllib.loads(p.read_text(encoding="utf-8")))}
    assert found == RO.OWNED_FILES


def test_regowner_after_text_simulates_edit_tools():
    # Fails if: the post-edit text for Edit / MultiEdit / Qwen replace is computed wrongly (ownership judged on wrong content); when old_string is
    #          missing / not unique the result is guessed (⛔ never guess: tools may match fuzzily) instead of undecidable; empty old_string on an existing file treated as create
    from gideon.dev import regowner as RO
    cur = "a = 1\nb = 1\n"
    assert RO.after_text({"content": "x"}, cur) == "x"
    assert RO.after_text({"old_string": "a = 1", "new_string": "a = 2"}, cur) == "a = 2\nb = 1\n"
    assert RO.after_text({"old_string": "= 1", "new_string": "= 2"}, cur) is None                     # not unique
    assert RO.after_text({"old_string": "= 1", "new_string": "= 2", "replace_all": True}, cur) == "a = 2\nb = 2\n"
    assert RO.after_text({"old_string": "= 1", "new_string": "= 2", "expected_replacements": 2}, cur) == "a = 2\nb = 2\n"
    assert RO.after_text({"old_string": "zz", "new_string": "y"}, cur) is None
    assert RO.after_text({"edits": [{"old_string": "a = 1", "new_string": "a = 3"},
                                    {"old_string": "a = 3", "new_string": "a = 4"}]}, cur) == "a = 4\nb = 1\n"
    assert RO.after_text({"edits": [{"old_string": "a = 1", "new_string": "a = 3"}, {"old_string": "q", "new_string": ""}]}, cur) is None
    assert RO.after_text({"old_string": "", "new_string": "new"}, None) == "new"
    assert RO.after_text({"old_string": "", "new_string": "new"}, cur) is None
    assert RO.after_text({"content": None}, cur) is None and RO.after_text({"new_source": "x"}, cur) is None


# ---------- agent call-site registry / model-order exceptions: entries judged by file -> feature card -> expert ----------

USE = """
[[use]]
id = "{id}"
file = "{file}"
code_part = "which function holds the deterministic part, more than ten chars"
agent_part = "the one step handed to the model, more than ten chars"
why_not_code = "why this cannot be written as code, more than ten chars"
output_check = "how code validates the model output, more than ten chars"
fallback = "fallback when every model fails, more than ten chars"
"""
EXC = """
[[exception]]
id = "{id}"
file = "{file}"
kind = "{kind}"
reason = "why direct / reordered, more than ten chars"
system_fallback = ""
chain = "codex,claude,qwen"
approved = "Owner approved on 2026-11-12: a second codex review is fine for this"
"""
AU_REL, CE_REL = "config/agent_uses.toml", "config/chain_exceptions.toml"
HA_RUN, CAL_PY = "services/ha_y/run.py", "src/gideon/connectors/cal.py"
USES = "# comment\n" + USE.format(id="ha-use", file=HA_RUN) + USE.format(id="cal-use", file=CAL_PY)
EXCS = (EXC.format(id="ha-cf", file=HA_RUN, kind="cloud_first") + EXC.format(id="cal-cf", file=CAL_PY, kind="cloud_first")
        + EXC.format(id="core-q", file=HA_RUN, kind="qwen_first"))
AU_CARD = _card("agent-use", "gideon-dev", [AU_REL, CE_REL])


def _fo(f):
    return DM.file_entry_owners(f, CARDS, root=Path("/nonexistent"))


def _cut(text, entry_id):
    """Remove the entry with id = entry_id (blocks split on [[)."""
    head, *blocks = text.split("\n[[")
    return "\n[[".join([head, *(b for b in blocks if f'id = "{entry_id}"' not in b)])


@pytest.mark.parametrize("after,bad", [
    (USES + USE.format(id="ha-new", file="src/gideon/connectors/ha.py"), ()),                 # add own file's entry
    (USES.replace('id = "ha-use"', 'id = "ha-use2"'), ()),                                     # change own
    (_cut(USES, "ha-use"), ()),                                                                # delete own (call site removed)
    (USES.replace("# comment\n", "# edited comment\n\n"), ()),                                # comments only
    (USES.replace('id = "cal-use"', 'id = "cal-use2"'), ("use cal-use (owned by gideon-calendar)",              # change someone else's
                                                          "use cal-use2 (owned by gideon-calendar)")),
    (_cut(USES, "cal-use"), ("use cal-use (owned by gideon-calendar)",)),                                     # delete someone else's
    (USES.replace(f'file = "{CAL_PY}"', f'file = "{HA_RUN}"'), ("use cal-use (owned by gideon-calendar)",)),  # move someone else's entry onto own file
    (USES + USE.format(id="x", file=CAL_PY), ("use x (owned by gideon-calendar)",)),                          # register for someone else's file
    (USES + USE.format(id="x", file=CAL_PY).replace("[[use]]\n", '[[use]]\nexpert = "gideon-ha"\n'),
     ("use x (owned by gideon-calendar)",)),                                                         # self-declared expert does not count
    (USES + USE.format(id="x", file="src/gideon/nowhere.py"), (f"use x (owned by {RO.NO_FILE_OWNER})",)),   # no card covers it
    (USES + USE.format(id="x", file="services/ha_y/../../src/gideon/connectors/cal.py"), (f"use x (owned by {RO.NO_FILE_OWNER})",)),
    (USES + USE.format(id="x", file="./services/ha_y/run.py"), (f"use x (owned by {RO.NO_FILE_OWNER})",)),
    (USES + USE.format(id="x", file="/repo/services/ha_y/run.py"), (f"use x (owned by {RO.NO_FILE_OWNER})",)),
    (USES + USE.format(id="x", file="services/ha_y/conftest.py"), ("use x (owned by gideon-dev)",)),         # gate files ignore cards
    (USES + USE.format(id="x", file="src/gideon/dev/dispatch.py"), ("use x (owned by gideon-dev)",)),        # shared code
    (USES + USE.format(id="cal-use", file="src/gideon/connectors/ha.py"),
     ("use cal-use (id collides with someone else's entry; the whole table would fail to load)",)),
    ("x = 1\n" + USES, ("[x] (shared setting, owned by gideon-dev)",)),
    # Typo'd table array (`[[usee]]`, silently ignored by the loader) must not pass by file
    (USES + USE.format(id="ha-new", file="src/gideon/connectors/ha.py").replace("[[use]]", "[[usee]]"),
     ("[usee] (shared setting, owned by gideon-dev)",)),
])
def test_regowner_agent_uses_entries_follow_file_owner(after, bad):
    # Fails if: agent_uses wholly belongs to gideon-dev so domain sessions cannot register their own call sites (call site and registration must be
    #          in the same commit -- deadlock); or per-entry opening lets them change / delete / take others' entries, register others' files,
    #          impersonate via a self-declared expert, or sneak in via an uncovered / `..` / gate-file path
    from gideon.dev import regowner as RO
    assert RO.check("gideon-ha", USES, {"content": after}, AU_REL, _fo) == bad


def test_regowner_chain_exceptions_only_cloud_first_follows_file():
    # Fails if: domain sessions cannot register cloud_first order exceptions for their own files; or can add / change qwen_first direct entries
    #          (Gideon tool loop, owned by gideon-dev), change others' cloud_first, or turn their own cloud_first into qwen_first;
    #          or passes when file_owners is not given (file owner undecidable)
    from gideon.dev import regowner as RO
    ok = EXCS + EXC.format(id="ha-cf2", file="services/ha_y/sub.py", kind="cloud_first")
    assert RO.check("gideon-ha", EXCS, {"content": ok}, CE_REL, _fo) == ()
    assert RO.check("gideon-ha", EXCS, {"content": EXCS.replace("codex review", "codex re-review", 1)}, CE_REL, _fo) == ()
    cases = {
        EXCS + EXC.format(id="ha-q", file="services/ha_y/sub.py", kind="qwen_first"): ("exception ha-q (owned by gideon-dev)",),
        _cut(EXCS, "core-q"): ("exception core-q (owned by gideon-dev)",),
        _cut(EXCS, "cal-cf"): ("exception cal-cf (owned by gideon-calendar)",),
        EXCS.replace('id = "ha-cf"\nfile = "services/ha_y/run.py"\nkind = "cloud_first"',
                     'id = "ha-cf"\nfile = "services/ha_y/run.py"\nkind = "qwen_first"'): ("exception ha-cf (owned by gideon-dev)",),
        EXCS + EXC.format(id="x", file=HA_RUN, kind="family_privacy"): ("exception x (owned by gideon-dev)",),
    }
    for after, want in cases.items():
        assert RO.check("gideon-ha", EXCS, {"content": after}, CE_REL, _fo) == want, after
    assert RO.check("gideon-ha", EXCS, {"content": ok}, CE_REL) == (f"exception ha-cf2 (owned by {RO.NO_FILE_OWNER})",)
    assert RO.check("gideon-ha", EXCS, None, CE_REL, _fo) == (RO.UNSEEN,)
    assert RO.check("gideon-ha", "[[x]\n", {"content": ok}, CE_REL, _fo) == (RO.BROKEN,)
    assert RO.check("gideon-ha", None, None, "Config/Agent_Uses.toml", _fo) == (RO.UNSEEN,)    # case variants of the path are recognized too


def test_foreign_files_agent_use_registry_by_entry_file():
    # Fails if: devmode assigns agent_uses / chain_exceptions wholesale to the card's gideon-dev (domain sessions cannot register their
    #          own call sites); or an overlapping own card passes the whole file; shell writes pass; the message does not say "judged by file"
    trick = _card("ha-au", "gideon-ha", [AU_REL])
    gone = Path("/nonexistent")
    for cards in ([*CARDS, AU_CARD], [*CARDS, AU_CARD, trick]):
        mine = {AU_REL: {"content": USE.format(id="ha-x", file="src/gideon/connectors/ha.py")}}
        assert DM.foreign_files("gideon-ha", [AU_REL], cards, root=gone, edits=mine) == []
        theirs = {AU_REL: {"content": USE.format(id="cal-x", file=CAL_PY)}}
        assert DM.foreign_files("gideon-ha", [AU_REL], cards, root=gone, edits=theirs) == [
            (AU_REL, (DM.ENTRIES, "use cal-x (owned by gideon-calendar)"))]
        assert DM.foreign_files("gideon-ha", [AU_REL, CE_REL], cards, root=gone) == [
            (AU_REL, (DM.ENTRIES, RO_UNSEEN())), (CE_REL, (DM.ENTRIES, RO_UNSEEN()))]
    assert DM.file_entry_owners("services/ha_y/conftest.py", CARDS, gone) == {"gideon-dev"}
    assert DM.file_entry_owners(".claude/agents/x.py", CARDS, gone) == {"gideon-dev"}
    assert DM.file_entry_owners(HA_RUN, CARDS, gone) == {"gideon-ha"}
    assert DM.file_entry_owners("src/gideon/nowhere.py", CARDS, gone) == set()
    msg = DM.foreign_message("gideon-ha", [(AU_REL, (DM.ENTRIES, "use cal-x (owned by gideon-calendar)"))])
    assert "owns its file" in msg and "cloud_first" in msg and "cal-x" in msg and "backlog add" in msg


def test_foreign_files_agent_use_registry_real_config():
    # Fails if: a real-repo gideon-deals dev session cannot register call sites under services/deals_kb/ (whole file owned by gideon-dev);
    #          or can change gideon-dev's entries / another domain's cloud_first (network triage review belongs to gideon-hosts)
    au = (ROOT / AU_REL).read_text(encoding="utf-8")
    ce = (ROOT / CE_REL).read_text(encoding="utf-8")
    deals = USE.format(id="deals-answer-x", file="services/deals_kb/answer.py")
    assert DM.foreign_files("gideon-deals", [AU_REL], edits={AU_REL: {"content": au + deals}}) == []
    steal = {"old_string": 'id = "dev-review"', "new_string": 'id = "dev-review-x"'}
    assert dict(DM.foreign_files("gideon-deals", [AU_REL], edits={AU_REL: steal}))[AU_REL][0] == DM.ENTRIES
    cf = 'id = "netsec-triage-review"'
    assert DM.foreign_files("gideon-hosts", [CE_REL], edits={CE_REL: {"old_string": cf, "new_string": cf + "\n# x"}}) == []
    m = re.search(r'id = "netsec-triage-review"[\s\S]*?\napproved = "([^"\n]*)"', ce)  # from the real config
    edit = {"old_string": m.group(1), "new_string": m.group(1) + " (edited)"}
    assert ce.count(edit["old_string"]) == 1
    assert DM.foreign_files("gideon-hosts", [CE_REL], edits={CE_REL: edit}) == []
    assert dict(DM.foreign_files("gideon-deals", [CE_REL], edits={CE_REL: edit})) == {
        CE_REL: (DM.ENTRIES, "exception netsec-triage-review (owned by gideon-hosts)")}



def test_foreign_files_experts_registry_always_gideon_dev(monkeypatch, tmp_path):
    # Fails if: the catch-all registry card under config/ is ignored and a domain dev session can change config/experts.toml
    #          (switch own mode to development, edit other experts) -- must block with "own entry only" content, an overlapping own card,
    #          unreadable cards, an unrecognized expert, all of config/ as target / globs; gideon-dev unchanged
    (tmp_path / "config").mkdir()
    ex = (ROOT / "config" / "experts.toml").read_text(encoding="utf-8")
    i = ex.index('id = "gideon-ha"')
    to_dev = {"config/experts.toml": {"content": ex[:i] + ex[i:].replace('mode = "specialist"', 'mode = "development"', 1)}}
    trick = _card("ha-reg", "gideon-ha", ["config/experts.toml"])
    for who in ("gideon-ha", DM.UNKNOWN_EXPERT):
        hits = dict(DM.foreign_files(who, ["config/experts.toml", "config", "config/*.toml", "config/"],
                                     [*CARDS, trick], root=tmp_path, edits=to_dev))
        assert hits == dict.fromkeys(["config/experts.toml", "config", "config/*.toml", "config/"], (DM.IDENTITY,)), who
    monkeypatch.setattr(DM, "_cards", lambda root=None: (_ for _ in ()).throw(ValueError("bad card")))
    assert DM.foreign_files("gideon-ha", ["config/experts.toml"], root=tmp_path) == [("config/experts.toml", (DM.IDENTITY,))]
    msg = DM.foreign_message("gideon-ha", [("config/experts.toml", (DM.IDENTITY,))])
    assert "expert registry" in msg and "gideon-dev" in msg and "backlog add" in msg


def test_foreign_files_shared_registry_entry_ownership_real_config():
    # Fails if: in the real capabilities.toml / notify.toml / services.toml a domain session can change other experts' entries,
    #          or shell writes (content unknown) pass; or adding own capabilities is blocked; or an overlapping own card claims others' entries
    cap = (ROOT / "config" / "capabilities.toml").read_text(encoding="utf-8")
    svc = (ROOT / "config" / "services.toml").read_text(encoding="utf-8")
    hosts = 'id = "hosts.reachability"\nruns_on = ["server", "mac", "rusty"]\nexpert = "gideon-hosts"'
    trick = _card("ha-cap", "gideon-ha", ["config/capabilities.toml"])
    for cards in (CARDS, [*CARDS, trick]):
        assert DM.foreign_files("gideon-ha", ["config/capabilities.toml"], cards,
                                edits={"config/capabilities.toml": {"content": cap + OWN_CAP}}) == []
        steal = {"old_string": hosts, "new_string": hosts.replace("gideon-hosts", "gideon-ha")}
        hits = dict(DM.foreign_files("gideon-ha", [CAP_REL], cards, edits={CAP_REL: steal}))
        assert hits[CAP_REL][0] == DM.ENTRIES
        assert "capability hosts.reachability (owned by gideon-hosts)" in hits[CAP_REL][1:]
        assert dict(DM.foreign_files("gideon-ha", ["config/capabilities.toml", "config/services.toml"], cards)) == {
            "config/capabilities.toml": (DM.ENTRIES, RO_UNSEEN()), "config/services.toml": (DM.ENTRIES, RO_UNSEEN())}
    own_svc = svc + '\n[[service]]\nid = "ha-new"\ntitle = "t"\nowner = "gideon-ha"\nhost = "server"\nkind = "cron"\n'
    assert DM.foreign_files("gideon-ha", ["config/services.toml"], CARDS,
                            edits={"config/services.toml": {"content": own_svc}}) == []
    hits = DM.foreign_files("gideon-ha", ["config/capabilities.toml"], CARDS,
                            edits={"config/capabilities.toml": {"old_string": hosts, "new_string": hosts + "\nnote = 'x'"}})
    msg = DM.foreign_message("gideon-ha", hits)
    assert "checked per entry" in msg and "hosts.reachability" in msg and "gideon-hosts" in msg


def RO_UNSEEN():
    from gideon.dev import regowner as RO
    return RO.UNSEEN


def test_identity_reads_only_experts_registry(monkeypatch, tmp_path):
    # Fails if: identity goes through the full registry (also validating capability handlers / fields), so a domain dev session registering
    #          a capability whose handler is not written / fields incomplete becomes an "unrecognized expert" (cannot fix own entries or write own code);
    #          or a broken expert registry does not fail closed
    cfg = tmp_path / "config"
    shutil.copytree(ROOT / "config", cfg)
    with (cfg / "capabilities.toml").open("a", encoding="utf-8") as fh:
        fh.write('\n[[capability]]\nid = "ha.todo"\nexpert = "gideon-ha"\ntitle = "t"\nkind = "read"\n'
                 'status = "enabled"\nhandler = "gideon.nope:missing"\n')       # handler missing; enabled without verified / runs_on
    monkeypatch.setenv("GIDEON_CONFIG_DIR", str(cfg))
    with pytest.raises(C.ConfigError):
        C.load(cfg, check_handlers=False)
    assert DM.is_specialist("gideon-ha") and "gideon-ha" in hooks._expert_ids()
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    assert hooks.dev_expert_of({"session_id": "ha-dev", "agent_type": "gideon-ha"}) == "gideon-ha"
    (cfg / "experts.toml").write_bytes(b'[[expert]]\nid = "\xff"\n')            # invalid UTF-8
    with pytest.raises(C.ConfigError):
        C.load_experts(cfg)
    assert not DM.is_specialist("gideon-ha") and hooks._expert_ids() == frozenset()
    real = C._experts
    monkeypatch.setattr(C, "_experts", lambda ex: (_ for _ in ()).throw(RecursionError("deep")))   # deep nesting
    (cfg / "experts.toml").write_text('[[expert]]\nid = "gideon-ha"\n', encoding="utf-8")
    with pytest.raises(C.ConfigError):
        C.load_experts(cfg)
    monkeypatch.setattr(C, "_experts", real)
    for bad in ('[[expert]]\nid = "x"\n', '[[expert]]\nid = "ha"\ntitle = "t"\nmode = "specialist"\nsummary = "s"\n',
                "expert = 3\n", "[[expert\n",
                # id / mode not strings: startswith / set raise bare -> hook fail-open
                '[[expert]]\nid = 3\ntitle = "t"\nmode = "specialist"\nsummary = "s"\n',
                '[[expert]]\nid = ["gideon-ha"]\ntitle = "t"\nmode = "specialist"\nsummary = "s"\n',
                '[[expert]]\nid = "gideon-ha"\ntitle = "t"\nmode = ["specialist"]\nsummary = "s"\n'):
        (cfg / "experts.toml").write_text(bad, encoding="utf-8")
        with pytest.raises(C.ConfigError):
            C.load_experts(cfg)
        assert not DM.is_specialist("gideon-ha") and hooks._expert_ids() == frozenset()


# ---------- gate files ----------

GATE_REL = [".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json", ".codex/config.toml",
            ".qwen/settings.json", "rules/INDEX.md", "rules/ha/ha.new.md", "githooks/pre-push",
            "docs/features/budget.toml", "docs/features/uncovered.txt", "docs/features/rule-fixtures-missing.txt",
            "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "conftest.py", "tests/conftest.py",
            "services/conftest.py",
            # pytest 9 TOML config / hidden ini, conftest / pytest config at any depth, the gate's own feature cards
            "pytest.toml", ".pytest.toml", ".pytest.ini", "services/ha_y/conftest.py", "tests/ha/pytest.ini",
            "docs/features/rules-gate.md", "docs/features/expert-dev.md",
            # globs / braces: judged by the directory before the wildcard
            "docs/features/*.txt", ".cl*/settings.json", ".{claude,codex}/hooks.json", "rules/*/x.md"]
FREE_REL = ["docs/design/ha.md", "docs/usage/gideon-ha.md", "docs/features/ha-x.md", "progress.md",
            "knowledge/gideon-ha/x.md", "planning/feature_list.json", "README.md", "requirements-runtime.txt"]


def test_foreign_files_gate_files_belong_to_gideon_dev_regardless_of_cards(tmp_path):
    # Fails if: a domain dev session can change gate files -- all three CLIs' hook configs (incl. uncovered
    #          .claude/settings.local.json, .codex/config.toml), rules/, git hooks, feature-card gate budget / exemption lists, pytest config,
    #          the test-seal conftest; or passes after adding an overlapping own card (ha-hooks); or docs / own usage cards /
    #          progress / knowledge under docs/ are blocked
    own_trick = _card("ha-hooks", "gideon-ha", [".claude/**", ".codex/**", ".qwen/**", "rules/**", "githooks/**",
                                                "docs/features/*", "pyproject.toml", "pytest.ini", "conftest.py",
                                                "tests/conftest.py"])
    usage = _card("usage", "gideon-dev", ["docs/usage/**"])
    for cards in (CARDS, [*CARDS, own_trick, usage]):
        hits = dict(DM.foreign_files("gideon-ha", GATE_REL + FREE_REL, cards, root=tmp_path))
        assert set(hits) == set(GATE_REL), cards
        assert all(v == (DM.GATE,) for v in hits.values())
    msg = DM.foreign_message("gideon-ha", list(hits.items()))
    assert "gate file" in msg and "gideon-dev" in msg and "backlog add" in msg
    # Whole directory as target: blocked if it contains gate files; pure-docs dirs like docs/design pass
    for d in (".codex", ".qwen", "rules/safety", "docs/features", "docs/design", "githooks"):
        (tmp_path / d).mkdir(parents=True)
    hit = dict(DM.foreign_files("gideon-ha", [".codex", ".qwen/", "rules", "rules/safety", "docs/features", "docs",
                                              "githooks", ".", "docs/design"], [*CARDS, usage], root=tmp_path))
    assert set(hit) == {".codex", ".qwen/", "rules", "rules/safety", "docs/features", "docs", "githooks", "."}
    assert hit["docs"] == (DM.GATE,) and hit["rules/safety"] == (DM.GATE,)


def test_foreign_files_card_owned_paths_outside_code_dirs():
    # Fails if: ownership only checks code dirs + config/, so card-governed root files (requirements-face.txt, owned by calendar)
    #          pass for domain sessions; or card-governed docs/ is blocked by card (docs/ only goes through the rules gate, expert-dev.md criterion 3)
    cards = [*CARDS, _card("face", "gideon-calendar", ["requirements-face.txt"]),
             _card("usage", "gideon-dev", ["docs/usage/**"])]
    assert dict(DM.foreign_files("gideon-ha", ["requirements-face.txt", "docs/usage/gideon-ha.md"], cards)) == {
        "requirements-face.txt": ("gideon-calendar",)}
    assert DM.foreign_files("gideon-calendar", ["requirements-face.txt"], cards) == []


def test_gate_cards_cover_agents_md_hard_gate_table():
    # Fails if: a new gate (card) is added to the AGENTS.md hard-gate table without updating GATE_CARDS -- a domain session adds an overlapping
    #          own card for that gate's code and edits the implementation; or a GATE_CARDS id is misspelled / the card deleted (hard-wired protection
    #          lost); or the copied list paths drift from the source of truth; or gate-card files outside code dirs (rules/, hook configs, lists) need cards to be recognized
    from gideon.dev import exemptions as EX
    from gideon.dev import features as F
    from gideon.dev import fixtures as FX
    # the hard-gate table is generated from config/gates.toml: each registered gate's card + the gate index's own card must be in GATE_CARDS
    from gideon.dev import gates as G
    ids = {g.card for g in G.load(ROOT).gates} | {"gate-registry"}
    assert len(ids) >= 10 and ids <= DM.GATE_CARDS, ids - DM.GATE_CARDS
    real = {c.id: c for c in F.load_cards(ROOT)}
    assert DM.GATE_CARDS <= set(real)
    assert all(real[cid].expert == "gideon-dev" for cid in DM.GATE_CARDS)
    assert FX.MISSING_FILE == DM.FIXTURES_MISSING_FILE and set(EX.ALLOWLIST_FILES) <= set(DM.gate_files())
    code = ("src/", "services/", "tests/", "bin/", "config/")   # these rely on layer (2) (card reading); shared registries under config/ are judged separately
    missed = [(cid, p) for cid in DM.GATE_CARDS for p in (*real[cid].paths, *real[cid].tests)
              if not p.startswith(code) and not DM.is_gate(DM._literal_prefix(p).rstrip("/") or p)]
    assert missed == []
    for rel in (".claude/settings.json", ".codex/hooks.json", ".qwen/settings.json", "rules/INDEX.md"):
        assert DM.is_gate(rel), rel                                       # the four kinds named in acceptance are recognized without cards


def test_gate_code_cannot_be_claimed_with_overlapping_card():
    # Fails if: a domain session creates its own card listing hooks.py / devmode.py / gate tests in paths,
    #          owners_of contains itself and passes, bypassing everything; or the real src/gideon/dev/swscan_remote.py owned by a domain expert
    #          (gideon-hosts) is wrongly blocked as gate code
    from gideon.dev import features as F
    real = F.load_cards(ROOT)
    trick = _card("ha-trick", "gideon-ha", ["src/gideon/dev/**", "src/gideon/agents/**", "bin/**", "src/gideon/core/**"],
                  ["tests/test_devmode.py", "tests/test_rules.py"])
    rels = ["src/gideon/dev/hooks.py", "src/gideon/dev/devmode.py", "src/gideon/agents/runner.py", "bin/gideon-dev",
            "bin/gideon-python", "tests/test_devmode.py", "tests/test_rules.py", "src/gideon/core/executor.py",
            "src/gideon/dev/cli.py"]                                       # hook subcommand dispatch (dev-cli card)
    hits = dict(DM.foreign_files("gideon-ha", rels, [*real, trick]))
    assert set(hits) == set(rels) and set(hits.values()) == {(DM.GATE,)}
    assert DM.foreign_files("gideon-hosts", ["src/gideon/dev/swscan_remote.py"], real) == []


def test_foreign_files_cards_unreadable_fail_closed_except_docs(monkeypatch, tmp_path):
    # Fails if: unreadable cards make foreign_files raise to the hook's fail-open wrapper, letting even gate files through;
    #          or with broken cards, fixing cards (own cards under docs/features/) is blocked too
    from gideon.dev import features as F

    def boom(root=None):
        raise F.FeatureError("docs/features/bad.md: frontmatter broken")
    monkeypatch.setattr(DM, "_cards", boom)
    hits = dict(DM.foreign_files("gideon-ha", [".claude/settings.json", "src/gideon/connectors/ha.py",
                                               "docs/features/bad.md", "docs/design/x.md"], root=tmp_path))
    assert hits == {".claude/settings.json": (DM.GATE,), "src/gideon/connectors/ha.py": (DM.CARDS_BROKEN,)}
    assert "fix the broken card under docs/features/" in DM.foreign_message("gideon-ha", list(hits.items()))
    # wrong card field types blowing up only at match time (TypeError) are also caught, not escaping to fail-open
    bad = SimpleNamespace(id="x", expert="gideon-dev", paths=None, tests=(), matches=lambda rel: None in rel)
    monkeypatch.setattr(DM, "_cards", lambda root=None: [*CARDS, bad])
    assert dict(DM.foreign_files("gideon-ha", ["src/gideon/connectors/ha.py"], root=tmp_path)) == {
        "src/gideon/connectors/ha.py": (DM.CARDS_BROKEN,)}
    # stack overflow (RecursionError is not ValueError) is also caught
    deep = SimpleNamespace(id="x", expert="gideon-dev", paths=(), tests=(),
                           matches=lambda rel: (_ for _ in ()).throw(RecursionError("deep")))
    monkeypatch.setattr(DM, "_cards", lambda root=None: [*CARDS, deep])
    assert dict(DM.foreign_files("gideon-ha", ["src/gideon/connectors/ha.py"], root=tmp_path)) == {
        "src/gideon/connectors/ha.py": (DM.CARDS_BROKEN,)}


def _sole_gate_paths(real) -> dict[str, str]:
    """A real file owned exclusively by each hard-gate card (no other card governs it) and not recognized by layer (1): nobody protects it if the card is gone."""
    out = {}
    for c in real:
        if c.id not in DM.GATE_CARDS:
            continue
        for p in (*c.paths, *c.tests):
            if DM._GLOB_RE.search(p) or not (ROOT / p).is_file() or DM.is_gate(p, ROOT):
                continue
            if not any(d is not c and (d.matches(p) or p in d.tests) for d in real):
                out[c.id] = p
                break
    return out


def test_foreign_files_missing_gate_card_fails_closed():
    # Fails if: when a hard-gate card is deleted / renamed (load_cards only reads existing *.md, silently
    #          one short) foreign_files treats the rest as complete -- gate code governed only by that card (dispatch.py, commitgate.py...) becomes
    #          uncovered and domain sessions edit it; or docs/ is blocked when a card is missing (no way to fix it); or card files stop being gate files
    from gideon.dev import features as F
    real = F.load_cards(ROOT)
    sole = _sole_gate_paths(real)
    assert len(sole) >= len(DM.GATE_CARDS) - 2, sole               # precondition: almost every hard-gate card exclusively owns some gate code
    own = next(p for c in real if c.expert == "gideon-ha" for p in c.paths
               if not DM._GLOB_RE.search(p) and (ROOT / p).is_file() and DM.owners_of(p, real) == {"gideon-ha"}
               and not DM.card_gate(p, real, ROOT))
    assert DM.missing_gate_cards(real) == []
    for cid in sorted(DM.GATE_CARDS):
        code = [sole[cid]] if cid in sole else []
        rels = [*code, own, "docs/design/expert-dev.md", f"docs/features/{cid}.md"]
        assert dict(DM.foreign_files("gideon-ha", rels, real, root=ROOT)) == {
            **dict.fromkeys(code, (DM.GATE,)), f"docs/features/{cid}.md": (DM.GATE,)}, cid
        rest = [c for c in real if c.id != cid]
        assert DM.missing_gate_cards(rest) == [cid]
        assert dict(DM.foreign_files("gideon-ha", rels, rest, root=ROOT)) == {
            **dict.fromkeys([*code, own], (DM.CARDS_BROKEN,)), f"docs/features/{cid}.md": (DM.GATE,)}, cid
    none = [c for c in real if c.id not in DM.GATE_CARDS]          # all hard-gate cards gone (the whole docs/features/ swapped out)
    assert dict(DM.foreign_files("gideon-ha", [own, "docs/design/x.md"], none, root=ROOT)) == {own: (DM.CARDS_BROKEN,)}
    msg = DM.foreign_message("gideon-ha", [(own, (DM.CARDS_BROKEN,))])
    assert "hard-gate card" in msg and "GATE_CARDS" in msg and "fix the broken card under docs/features/" in msg


def test_dir_target_containing_conftest_or_pytest_config_is_gate(tmp_path):
    # Fails if: a whole-directory target only compares fixed gate paths, so a conftest.py / pytest.ini in a subdir gets deleted / moved with it
    (tmp_path / "services" / "ha_y" / "sub").mkdir(parents=True)
    (tmp_path / "services" / "ha_y" / "sub" / "conftest.py").write_text("")
    (tmp_path / "services" / "ha_z").mkdir()
    (tmp_path / "services" / "ha_z" / "run.py").write_text("")
    assert dict(DM.foreign_files("gideon-ha", ["services/ha_y", "services/ha_z"], CARDS, root=tmp_path)) == {
        "services/ha_y": (DM.GATE,)}


def test_gate_basename_under_dir_with_glob_chars(tmp_path):
    # Fails if: when the last segment is a gate file name and a parent dir name has a literal `[` / `*` (`services/x[1]/conftest.py`)
    #          it is folded to the parent as a glob, scanning only existing files -> a copied-in conftest.py is missed; or a last segment that is itself a glob (`rm services/ha_z/conf*`)
    #          is wrongly blocked as a gate file (that case still scans existing files in the directory)
    (tmp_path / "services" / "ha_z").mkdir(parents=True)
    hits = dict(DM.foreign_files("gideon-ha", ["services/x[1]/pkg/conftest.py", "services/*/pytest.ini",
                                               "services/ha_z/conf*"], CARDS, root=tmp_path))
    assert hits == {"services/x[1]/pkg/conftest.py": (DM.GATE,), "services/*/pytest.ini": (DM.GATE,)}
    assert DM.foreign_files("gideon-ha", ["services/x[1]/a.py"], CARDS, root=tmp_path) == []


def test_foreign_files_by_card_owner():
    # Fails if: domain experts can change shared code / other domains' code / others' card tests / gen output; or own-domain uncovered new files are blocked
    rels = ["src/gideon/connectors/ha.py", "tests/test_ha.py", "services/ha_y/run.py", "src/gideon/new_ha.py",
            "src/gideon/dev/dispatch.py", "tests/test_dispatch.py", "src/gideon/connectors/cal.py",
            ".claude/agents/gideon-ha.md"]
    hits = dict(DM.foreign_files("gideon-ha", rels, CARDS))
    assert set(hits) == {"src/gideon/dev/dispatch.py", "tests/test_dispatch.py", "src/gideon/connectors/cal.py",
                         ".claude/agents/gideon-ha.md"}
    assert hits["src/gideon/dev/dispatch.py"] == ("gideon-dev",) and hits[".claude/agents/gideon-ha.md"] == ("gen",)
    msg = DM.foreign_message("gideon-ha", list(hits.items()))
    assert "backlog add" in msg and "--expert <owner>" in msg and "gideon-calendar" in msg


# ---------- hooks end to end (real hooks._main + synthetic repo) ----------

CARD_TMPL = """+++
id = "{id}"
title = "t"
summary = "s"
expert = "{expert}"
paths = ["{path}"]
design = ["docs/design/x.md"]
+++
body
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    for d in ("rules", "config"):
        shutil.copytree(ROOT / d, r / d)
    for f in ("AGENTS.md", "REVIEW_GUIDE.md"):
        shutil.copy(ROOT / f, r / f)
    for f in {e.split("::")[0] for x in RL.load_rules(ROOT) for e in x.enforced_by}:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        if not (r / f).exists():
            (r / f).write_text("")
    (r / "docs" / "design").mkdir(parents=True)
    (r / "docs" / "design" / "x.md").write_text("d\n")
    (r / "docs" / "features").mkdir(parents=True)
    for cid, exp, path in (("haz", "gideon-ha", "src/gideon/connectors/haz.py"),
                           ("pub", "gideon-dev", "src/gideon/dev/pub.py"),
                           *(((cid, "gideon-dev", f"zz-gate-stub/{cid}/**") for cid in sorted(DM.GATE_CARDS)))):
        (r / "docs" / "features" / f"{cid}.md").write_text(CARD_TMPL.format(id=cid, expert=exp, path=path))
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    monkeypatch.delenv(DM.DEV_ENV, raising=False)
    return r


def _feed(monkeypatch, event, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks._main(event)


def _read_all(repo, session, files):
    rec = RL.Receipts(repo, session)
    for f, _ in RL.required_for(repo, RL.load_rules(repo), files):
        rec.mark(f)


def _write(repo, sid, rel, agent="gideon-ha", **extra):
    return {"session_id": sid, "agent_type": agent, "tool_input": {"file_path": str(repo / rel)}, **extra}


HA_FILE, PUB_FILE = "src/gideon/connectors/haz.py", "src/gideon/dev/pub.py"


def test_domain_dev_session_writes_own_domain_only(repo, monkeypatch, capsys):
    # Fails if: a dispatch-started gideon-ha dev session cannot change its own domain code (coordination gate does not see a dev session) / can change shared code /
    #          a gideon-ha session without the dev marker (ask / ops) can change code
    for sid in ("ha-dev", "ha-ask"):
        _read_all(repo, sid, [HA_FILE, PUB_FILE])
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", HA_FILE)) == 0
    capsys.readouterr()
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", PUB_FILE)) == 2
    err = capsys.readouterr().err
    assert "domain dev gate" in err and "gideon-dev" in err and "backlog add" in err
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-ask", HA_FILE)) == 2           # marker is not this session
    assert "only coordinates" in capsys.readouterr().err
    monkeypatch.delenv(DM.DEV_ENV)
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", HA_FILE)) == 2           # no marker


def test_domain_dev_forged_gideon_dev_role_subagent_blocked(repo, monkeypatch, capsys):
    # Fails if: a domain dev session rewrites its role record to gideon-dev (direct shell write -> must block; written in a way the write gate
    #          cannot recognize -> re-recorded from the CLI's agent_type when starting an Agent) and a sub-agent then edits gideon-dev's shared code
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "ha-dev", [HA_FILE, PUB_FILE])
    forge = _bash("ha-dev", "gideon-ha", repo, "echo gideon-dev > .rules-gate/roles/ha-dev")
    assert _feed(monkeypatch, "pre-bash", forge) == 2
    assert "Session role records" in capsys.readouterr().err
    role = repo / ".rules-gate" / "roles" / "ha-dev"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("gideon-dev\n")                               # simulate a write the write gate cannot recognize (running a script file)
    spawn = {"session_id": "ha-dev", "agent_type": "gideon-ha", "hook_event_name": "PreToolUse", "tool_name": "Agent",
             "tool_input": {"subagent_type": "general-purpose", "prompt": "x", "run_in_background": False}}
    assert _feed(monkeypatch, "pre-agent", spawn) == 0
    assert role.read_text().strip() == "gideon-ha"
    sub = {"session_id": "ha-dev", "agent_id": "a1", "agent_type": "general-purpose",
           "tool_input": {"file_path": str(repo / PUB_FILE)}}
    assert _feed(monkeypatch, "pre-write", sub) == 2
    assert "domain dev gate" in capsys.readouterr().err
    assert _feed(monkeypatch, "pre-write", {**sub, "tool_input": {"file_path": str(repo / HA_FILE)}}) == 0


def test_domain_dev_session_config_and_unknown_shell_target(repo, monkeypatch):
    # Fails if: the coordination gate only checks code dirs, so a domain session changes config owned by others' cards; or an unrecognized shell write target
    #          lets a domain session through (variables / inline scripts could write others' code)
    (repo / "docs" / "features" / "heal.md").write_text(
        CARD_TMPL.format(id="heal", expert="gideon-dev", path="config/selfheal_declarations.toml"))
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    data = {"session_id": "ha-dev", "agent_type": "gideon-ha"}
    rc, msg = hooks.coord_gate(data, [str(repo / "config/selfheal_declarations.toml")])
    assert rc == 2 and "selfheal_declarations" in msg
    cap = (repo / "config/capabilities.toml").read_text(encoding="utf-8")
    assert hooks.coord_gate(data, [str(repo / "config/capabilities.toml")], edit={"content": cap + OWN_CAP}) == (0, "")
    rc, msg = hooks.coord_gate(data, [str(repo / "config")])           # whole directory as target
    assert rc == 2 and "config (expert registry" in msg
    rc, msg = hooks.coord_gate(data, [], unknown_in_repo=True)
    assert rc == 2 and "cannot tell where it writes" in msg
    assert hooks.coord_gate({"session_id": "dev-1", "agent_type": "gideon-dev"}, [], unknown_in_repo=True) == (0, "")


@pytest.mark.parametrize(("name", "table"), [("capabilities.toml", "capability"), ("notify.toml", "category")])
@pytest.mark.parametrize("location", ["external-config", "external-symlink", "internal-symlink"])
def test_domain_dev_active_registry_uses_entry_owners(repo, tmp_path, monkeypatch, capsys, name, table, location):
    # Fails if: ownership is checked by repo path or file name, missing where the registry actually lives; or an in-repo copy with the same name blocks one's own Edit.
    # Shell writes with unknown content, whole-directory rewrites and hard-link aliases also go through the entry gate; plain out-of-repo files and gideon-dev sessions pass.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    external = tmp_path / "external"
    external.mkdir()
    registered = repo / "config" / name
    if location == "external-config":
        shutil.copyfile(repo / "config/experts.toml", external / "experts.toml")
        monkeypatch.setenv("GIDEON_CONFIG_DIR", str(external))
        registered = external / name
        target = registered
    else:
        target = (repo / "config" if location == "internal-symlink" else external) / "registry.data"
        registered.unlink()
        registered.symlink_to(target)
    if target.is_relative_to(repo):
        _read_all(repo, "ha-dev", [str(target.relative_to(repo))])
    other = 'id = "other.entry"\nexpert = "gideon-calendar"'
    own = 'id = "ha.entry"\nexpert = "gideon-ha"'
    current = f"[[{table}]]\n{other}\n\n[[{table}]]\n{own}\n"
    target.write_text(current, encoding="utf-8")
    alias = external / "alias.data"
    alias.symlink_to(registered)
    for path in dict.fromkeys((registered, target, alias)):
        assert _feed(monkeypatch, "pre-write", {
            "session_id": "ha-dev", "agent_type": "gideon-ha",
            "tool_input": {"file_path": str(path), "old_string": other, "new_string": other + '\ntitle = "changed"'},
        }) == 2
        err = capsys.readouterr().err
        assert name in err and "other.entry (owned by gideon-calendar)" in err
        assert target.read_text(encoding="utf-8") == current
        assert _feed(monkeypatch, "pre-write", {
            "session_id": "ha-dev", "agent_type": "gideon-ha",
            "tool_input": {"file_path": str(path), "old_string": own, "new_string": own + '\ntitle = "changed"'},
        }) == 0
        capsys.readouterr()
    for cmd in (f"echo x >> {alias}", f"echo x >> {external}/alias.*",
                f"echo x >> {external}/[[:alpha:]]lias.data",
                f"echo x >> {external}/[^z]lias.data",
                f"echo x >> {tmp_path}/{{external/alias.data,elsewhere/other.data}}",
                f"rm -r {target.parent}", f"rm -r {target.parent.with_name(target.parent.name.upper())}"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        capsys.readouterr()
    hardlink = external / "hardlink.data"
    hardlink.hardlink_to(target)
    w = {"session_id": "ha-dev", "agent_type": "gideon-ha",
         "tool_input": {"file_path": str(hardlink), "content": ""}}
    assert _feed(monkeypatch, "pre-write", w) == 2
    err = capsys.readouterr().err
    assert name in err and "other.entry" in err and "hard link" in err
    assert _feed(monkeypatch, "pre-write", {**w, "session_id": "dev-1", "agent_type": "gideon-dev"}) == 0
    assert _feed(monkeypatch, "pre-write", {**w, "tool_input": {"file_path": str(external / "notes.toml"),
                                                              "content": current}}) == 0


def test_domain_dev_active_registry_protects_intermediate_symlink_directory(repo, tmp_path, monkeypatch, capsys):
    # Fails if: the directory holding an intermediate link, or the mandatory "plain dir/.." step during resolution, is missed.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    links = tmp_path / "links"
    links.mkdir()
    via = tmp_path / "via"
    via.mkdir()
    cap = repo / "config/capabilities.toml"
    actual = tmp_path / "capabilities.data"
    cap.replace(actual)
    (links / "current").symlink_to("../via/../capabilities.data")
    cap.symlink_to(links / "current")
    for directory in (links, via):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"rm -r {directory}")) == 2
        assert "config/capabilities.toml" in capsys.readouterr().err


def test_domain_dev_registry_exact_path_precedes_absent_case_variant(repo, monkeypatch, capsys):
    # Fails if: on a case-sensitive disk an empty same-named table in an external dir overrides the matched in-repo table, so deleting others' entries passes.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    monkeypatch.setenv("GIDEON_CONFIG_DIR", str(repo / "CONFIG"))
    monkeypatch.setattr(C, "load_experts", lambda: _reg().experts)
    rel = "config/capabilities.toml"
    _read_all(repo, "ha-dev", [rel])
    w = _write(repo, "ha-dev", rel)
    assert _feed(monkeypatch, "pre-write", {**w, "tool_input": {**w["tool_input"], "content": ""}}) == 2
    assert "hosts.reachability (owned by gideon-hosts)" in capsys.readouterr().err


def test_domain_dev_active_registry_glob_copy_can_create_missing_table(repo, tmp_path, monkeypatch, capsys):
    # Fails if: globs are only expanded against existing destinations, missing files that become registries once copied from the matched sources.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    external = tmp_path / "external"
    external.mkdir()
    shutil.copyfile(repo / "config/experts.toml", external / "experts.toml")
    monkeypatch.setenv("GIDEON_CONFIG_DIR", str(external))
    shutil.copyfile(repo / "config/capabilities.toml", tmp_path / "capabilities.toml")
    for program in ("cp", "mv"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo,
                                                  f"{program} {tmp_path}/cap*.toml {external}/")) == 2
        assert "config/capabilities.toml" in capsys.readouterr().err
    assert not (external / "capabilities.toml").exists()


def test_domain_dev_active_registry_recognized_before_creation(repo, tmp_path, monkeypatch, capsys):
    # Fails if: only existing files' inodes are compared, or a differently-cased new table skips the check, so others' entries can be created on case-insensitive disks.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    target = tmp_path / "new-registry.data"
    cap = repo / "config/capabilities.toml"
    cap.unlink()
    cap.symlink_to(target)
    w = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {
        "file_path": str(target), "content": OWN_CAP.replace("gideon-ha", "gideon-calendar"),
    }}
    assert _feed(monkeypatch, "pre-write", w) == 2
    assert "ha.brand_new (owned by gideon-calendar)" in capsys.readouterr().err
    alternate = {**w, "tool_input": {**w["tool_input"], "file_path": str(target.with_name("New-Registry.data"))}}
    assert _feed(monkeypatch, "pre-write", alternate) == 2
    assert "ha.brand_new (owned by gideon-calendar)" in capsys.readouterr().err
    assert _feed(monkeypatch, "pre-write", {**w, "tool_input": {**w["tool_input"], "content": OWN_CAP}}) == 0


def test_domain_dev_active_registry_glob_scan_bounded(repo, tmp_path, monkeypatch, capsys):
    # Fails if: after the directory-scan budget runs out, out-of-repo shell writes unrecognizable by name still pass, or the whole directory keeps being expanded.
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    monkeypatch.setattr(DM, "_REGISTRY_SCAN_LIMIT", 1, raising=False)
    (tmp_path / "scratch-a").touch()
    (tmp_path / "scratch-b").touch()
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"touch {tmp_path}/scratch-*")) == 2
    assert "wildcard write target not recognized" in capsys.readouterr().err


def test_domain_dev_session_registry_writes_end_to_end(repo, monkeypatch, capsys):
    # Fails if: in the real pre-write / pre-bash hooks a domain dev session can Edit its own mode to development,
    #          edit other experts' expert / capability entries, or shell-append to capabilities.toml; or adding / changing own capabilities via Write / Edit / MultiEdit
    #          is blocked; or the hook does not pass tool_input to the domain dev gate (Edit content undecidable -> own entries blocked too);
    #          or gideon-dev sessions are blocked from editing the expert registry
    ex_rel, cap_rel = "config/experts.toml", "config/capabilities.toml"
    for sid in ("ha-dev", "dev-1"):
        _read_all(repo, sid, [ex_rel, cap_rel])
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    ex = (repo / ex_rel).read_text(encoding="utf-8")
    i = ex.index('id = "gideon-ha"')
    own_mode = ex[i:].split('mode = "specialist"', 1)[0] + 'mode = "specialist"'
    other = re.search(r'id = "gideon-calendar"\ntitle = "[^"\n]*"', ex).group(0)
    assert ex.count(own_mode) == 1 and ex.count(other) == 1
    for edit in ({"old_string": own_mode, "new_string": own_mode.replace("specialist", "development")},
                 {"old_string": other, "new_string": other + "X"},
                 {"content": ex}):
        payload = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {"file_path": str(repo / ex_rel), **edit}}
        assert _feed(monkeypatch, "pre-write", payload) == 2, edit
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "expert registry" in err
        dev = {**payload, "session_id": "dev-1", "agent_type": "gideon-dev"}
        assert _feed(monkeypatch, "pre-write", dev) == 0, edit
        capsys.readouterr()
    cap = (repo / cap_rel).read_text(encoding="utf-8")
    hosts = 'id = "hosts.reachability"\nruns_on = ["server", "mac", "rusty"]\nexpert = "gideon-hosts"'
    tail = cap.rstrip("\n").rsplit("\n", 1)[-1]
    assert cap.count(tail + "\n") == 1
    ok = ({"content": cap + OWN_CAP}, {"old_string": tail + "\n", "new_string": tail + "\n" + OWN_CAP},
          {"edits": [{"old_string": tail + "\n", "new_string": tail + "\n" + OWN_CAP},
                     {"old_string": 'id = "ha.brand_new"', "new_string": 'id = "ha.brand_new2"'}]})
    for edit in ok:
        payload = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {"file_path": str(repo / cap_rel), **edit}}
        assert _feed(monkeypatch, "pre-write", payload) == 0, edit
        capsys.readouterr()
    for edit in ({"old_string": hosts, "new_string": hosts.replace("gideon-hosts", "gideon-ha")},
                 {"old_string": "no such text", "new_string": OWN_CAP}):
        payload = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {"file_path": str(repo / cap_rel), **edit}}
        assert _feed(monkeypatch, "pre-write", payload) == 2, edit
        assert "checked per entry" in capsys.readouterr().err
    for cmd in (f"cat >> {cap_rel} <<'EOF'\n{OWN_CAP}EOF", f"sed -i 's/gideon-hosts/gideon-ha/' {cap_rel}",
                f"sed -i 's/specialist/development/' {ex_rel}"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "domain dev gate" in capsys.readouterr().err, cmd
    # first create an out-of-repo hard link to the expert registry, then write it (Write / shell) -- by path it is an out-of-repo file
    link = repo.parent / "x.toml"
    (link).hardlink_to(repo / ex_rel)
    plain = repo.parent / "plain.txt"
    plain.write_text("p\n")
    w = {"session_id": "ha-dev", "agent_type": "gideon-ha", "tool_input": {"file_path": str(link), "content": "x"}}
    assert _feed(monkeypatch, "pre-write", w) == 2 and "hard link" in capsys.readouterr().err
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"echo x >> {link}")) == 2
    assert "hard link" in capsys.readouterr().err
    assert _feed(monkeypatch, "pre-write", {**w, "session_id": "dev-1", "agent_type": "gideon-dev"}) == 0
    assert _feed(monkeypatch, "pre-write", {**w, "tool_input": {"file_path": str(plain), "content": "x"}}) == 0
    capsys.readouterr()
    for cmd in (f"echo x >> {repo.parent}/x.t*ml", f"echo x >> {repo.parent}/x.{{toml,txt}}"):   # raw glob text
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "hard link" in capsys.readouterr().err, cmd
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"echo x >> {repo.parent}/pla*.txt")) == 0
    capsys.readouterr()
    # Qwen (no agent_type; a dispatch-marked coding session = unrecognized expert): expert registry still blocked
    qw = {"session_id": "ha-dev", "tool_name": "write_file", "tool_input": {"file_path": str(repo / ex_rel), "content": ex}}
    assert _feed(monkeypatch, "qwen-pre", qw) == 2 and "expert registry" in capsys.readouterr().err


def test_domain_dev_session_agent_use_registry_end_to_end(repo, monkeypatch, capsys):
    # Fails if: in the real hooks a gideon-ha dev session cannot Edit / Write call-site registrations or cloud_first exceptions
    #          for its own file (haz.py); or can register shared code, change gideon-dev's entries, add qwen_first, or shell-append;
    #          or gideon-dev sessions are wrongly blocked
    (repo / "docs" / "features" / "agent-use.md").write_text(CARD_TMPL.format(id="agent-use", expert="gideon-dev", path=AU_REL))
    for sid in ("ha-dev", "dev-1"):
        _read_all(repo, sid, [AU_REL, CE_REL])
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    au = (repo / AU_REL).read_text(encoding="utf-8")
    tail = au.rstrip("\n").rsplit("\n", 1)[-1] + "\n"
    assert au.count(tail) == 1

    def edit(rel, sid="ha-dev", agent="gideon-ha", **ti):
        return {"session_id": sid, "agent_type": agent, "tool_input": {"file_path": str(repo / rel), **ti}}

    own = USE.format(id="ha-haz", file=HA_FILE)
    assert _feed(monkeypatch, "pre-write", edit(AU_REL, old_string=tail, new_string=tail + own)) == 0
    capsys.readouterr()
    for ti in ({"old_string": tail, "new_string": tail + USE.format(id="pub-x", file=PUB_FILE)},
               {"old_string": 'id = "dev-review"', "new_string": 'id = "dev-review-x"'},
               {"content": au.replace('id = "dev-review"', 'id = "dev-review-x"') + own}):
        assert _feed(monkeypatch, "pre-write", edit(AU_REL, **ti)) == 2, ti
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "owns its file" in err, ti
        assert _feed(monkeypatch, "pre-write", edit(AU_REL, "dev-1", "gideon-dev", **ti)) == 0, ti
        capsys.readouterr()
    ce = (repo / CE_REL).read_text(encoding="utf-8")
    assert _feed(monkeypatch, "pre-write", edit(CE_REL, content=ce + EXC.format(id="ha-cf", file=HA_FILE, kind="cloud_first"))) == 0
    capsys.readouterr()
    assert _feed(monkeypatch, "pre-write", edit(CE_REL, content=ce + EXC.format(id="ha-q", file=HA_FILE, kind="qwen_first"))) == 2
    assert "exception ha-q (owned by gideon-dev)" in capsys.readouterr().err
    for cmd in (f"cat >> {AU_REL} <<'EOF'\n{own}EOF", f"sed -i 's/cloud_first/qwen_first/' {CE_REL}"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "domain dev gate" in capsys.readouterr().err, cmd


def test_domain_dev_session_cannot_edit_hook_configs_or_rules(repo, monkeypatch, capsys):
    # Fails if: a domain dev session can change .claude/settings.json / rules/ / .codex /
    #          .qwen hook configs via Write / Edit or shell (disabling hooks or deleting rules bypasses domain write limits); or gideon-dev / writing docs is blocked
    targets = [".claude/settings.json", ".claude/settings.local.json", "rules/INDEX.md", ".codex/hooks.json",
               ".qwen/settings.json"]
    for sid in ("ha-dev", "dev-1"):
        _read_all(repo, sid, [*targets, "docs/design/x.md"])
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    for rel in targets:
        assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", rel)) == 2, rel
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "gate file" in err and rel in err
        assert _feed(monkeypatch, "pre-write", _write(repo, "dev-1", rel, agent="gideon-dev")) == 0, rel
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", "docs/design/x.md")) == 0
    for cmd in ("""echo '{"disableAllHooks": true}' > .claude/settings.local.json""",
                "sed -i 's/x/y/' rules/INDEX.md", "rm -r .qwen", "cp /tmp/h.json .codex/hooks.json"):
        payload = {"session_id": "ha-dev", "agent_type": "gideon-ha", "cwd": str(repo), "tool_input": {"command": cmd}}
        assert _feed(monkeypatch, "pre-bash", payload) == 2, cmd
        assert "gate file" in capsys.readouterr().err, cmd


def _bash(sid, agent, repo, cmd):
    return {"session_id": sid, "agent_type": agent, "cwd": str(repo), "tool_input": {"command": cmd}}


def test_domain_dev_session_git_and_glob_writes_to_gate_files(repo, monkeypatch, capsys):
    # Fails if: bashwrite skips all git subcommands, so `git checkout HEAD~3 -- .claude/settings.json`,
    #          `git rm -r --cached rules` escape the ownership check; raw globs (`docs/features/*.txt`) compared literally;
    #          `git apply` / `cherry-pick` pass when targets are unknown; or `git pull --rebase` / `git status` / switching branches is blocked
    #          (dispatch wrap-up needs pull --rebase); or git use by gideon-dev / the main session is affected
    (repo / ".claude").mkdir(exist_ok=True)
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    for cmd in ("git checkout HEAD~3 -- .claude/settings.json", "git rm -r --cached rules",
                "git restore --source=HEAD~1 .qwen/settings.json", "git -C .codex checkout -- hooks.json",
                "git mv docs/features/uncovered.txt /tmp/u.txt", "rm docs/features/*.txt", "rm .{claude,codex}/x"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "gate file" in capsys.readouterr().err, cmd
    # Whole-tree changes: patches / commits, reset to another commit, pathspec files / magic, `git -C repo` from outside
    (repo / ".git").mkdir(exist_ok=True)
    for cmd, cwd in (("git apply /tmp/x.patch", repo), ("git cherry-pick abc123", repo), ("git stash pop", repo),
                     ("git reset --hard HEAD~5", repo), ("git reset --soft origin/main", repo), ("git reset HEAD~3", repo),
                     ("git restore --pathspec-from-file=/tmp/l", repo), ("git checkout -- :/rules", repo),
                     (f"git -C {repo} apply /tmp/x.patch", repo.parent), (f"git -C {repo}/docs am /tmp/m", repo.parent)):
        payload = {**_bash("ha-dev", "gideon-ha", repo, cmd), "cwd": str(cwd)}
        assert _feed(monkeypatch, "pre-bash", payload) == 2, cmd
        assert "whole repo" in capsys.readouterr().err, cmd
    for cmd in ("git pull --rebase origin main", "git status --short", "git checkout -b scratch", "git log -3",
                "git rebase --continue", "git apply --check /tmp/x.patch", "git apply --stat /tmp/x.patch", "git reset"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 0, cmd
    capsys.readouterr()
    data = {"session_id": "dev-1", "agent_type": "gideon-dev"}
    assert hooks.coord_gate(data, [str(repo / ".claude/settings.json")]) == (0, "")
    _read_all(repo, "main-1", [])                                  # main-session git restore still ignored (not a code-dir write)
    assert hooks.bash_pre_write("main-1", "git restore rules/INDEX.md", str(repo), data={"session_id": "main-1"})[0] == 0


def test_domain_dev_session_unknown_target_after_entering_repo_from_outside(repo, monkeypatch, capsys):
    # Fails if: a domain dev session uses `git -C repo` / `cd repo &&` / `pushd repo` from outside
    #          followed by an unrecognizable write (variable path, inline script, patch) judged by the tool's start dir (outside), so the gate passes; `cd` into a `$(...)`
    #          computed dir then writing a relative path (landing in the repo) passes; or unrecognizable writes after cd-ing between out-of-repo dirs, or `git -C $X status`
    #          read-only commands, are blocked; or gideon-dev sessions hit the domain dev gate
    out, other = repo.parent / "out", repo.parent / "other"
    out.mkdir()
    other.mkdir()
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "dev-1", [])
    code = "python - <<'EOF'\nimport os\nopen(os.environ['T'], 'w').write('x')\nEOF"
    for cmd in (f'git -C {repo} checkout -- "$F"', f'git -C {repo}/docs restore -- "$F"', f"cd {repo} && {code}",
                f'cd {repo}/docs && sed -i s/a/b/ "$F"', f"pushd {repo} && patch -p1 < /tmp/x.diff",
                f"bash -c 'cd {repo} && cp /tmp/x \"$D\"'",
                f'cd "$(git -C {repo} rev-parse --show-toplevel)" && echo x > .claude/settings.json'):
        assert _feed(monkeypatch, "pre-bash", {**_bash("ha-dev", "gideon-ha", repo, cmd), "cwd": str(out)}) == 2, cmd
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "cannot tell where it writes" in err, cmd
        assert _feed(monkeypatch, "pre-bash", {**_bash("dev-1", "gideon-dev", repo, cmd), "cwd": str(out)}) == 0, cmd
    # unquoted `git -C $(...)` hides the subcommand after splitting; cd in subshells / pipes does not affect later commands (actually writes back into the repo)
    for cmd in ("git -C $(pwd) restore .claude/settings.json", f"(cd {other}); echo x > .claude/settings.json",
                f"cd {other} | cat; echo x > .claude/settings.json", f"(cd {other}); git checkout -- .claude/settings.json"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "domain dev gate" in capsys.readouterr().err, cmd
    for cmd, cwd in ((f"cd {other} && {code}", out), (f'git -C {other} checkout -- "$F"', out),
                     ('git -C "$W" status', out), ('git -C "$W" log -3', repo), (f"cd {repo} && git status --short", out)):
        assert _feed(monkeypatch, "pre-bash", {**_bash("ha-dev", "gideon-ha", repo, cmd), "cwd": str(cwd)}) == 0, cmd


def test_domain_dev_session_git_work_tree_from_outside(repo, monkeypatch, capsys):
    # Fails if: a domain dev session outside the repo points `--work-tree=<repo>` / GIT_WORK_TREE /
    #          core.worktree in a git dir config back at this repo and changes gate files / whole tree, judged by the tool's start dir (outside) -> gate passes;
    #          or the same command with an out-of-repo work tree, or read-only commands, are blocked; or gideon-dev sessions are blocked
    out, other, fake = repo.parent / "out", repo.parent / "other", repo.parent / "fake"
    for d in (out, repo / ".git", other / ".git", fake / ".git"):
        d.mkdir(parents=True, exist_ok=True)
    (fake / ".git/config").write_text(f"[core]\n\tworktree = {repo}\n")
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "dev-1", [])
    for cmd, why in ((f"git --work-tree={repo} --git-dir={repo}/.git checkout HEAD -- .claude/settings.json", "gate file"),
                     (f"GIT_WORK_TREE={repo} GIT_DIR={repo}/.git git restore rules/INDEX.md", "gate file"),
                     (f"git --git-dir={fake}/.git checkout -- .claude/settings.json", "gate file"),
                     (f"git --work-tree={repo} --git-dir={repo}/.git apply /tmp/x.patch", "whole repo"),
                     (f"git -C {other} config core.worktree {repo} && git -C {other} checkout -- x", "whole repo"),
                     ('git --work-tree "$W" checkout -- .claude/settings.json', "cannot tell where it writes"),
                     # work tree is this repo's parent -> whole-tree change = whole repo
                     (f"git --work-tree={repo.parent} --git-dir={repo}/.git apply /tmp/x.patch", "whole repo"),
                     (f"git --work-tree=/ --git-dir={repo}/.git restore --pathspec-from-file=/tmp/l", "whole repo")):
        assert _feed(monkeypatch, "pre-bash", {**_bash("ha-dev", "gideon-ha", repo, cmd), "cwd": str(out)}) == 2, cmd
        err = capsys.readouterr().err
        assert "domain dev gate" in err and why in err, cmd
        assert _feed(monkeypatch, "pre-bash", {**_bash("dev-1", "gideon-dev", repo, cmd), "cwd": str(out)}) == 0, cmd
    for cmd in (f"git --work-tree={other} --git-dir={other}/.git checkout -- .claude/settings.json",
                f"git --work-tree={repo} status --short", f"git --git-dir={repo}/.git --work-tree={repo} log -3"):
        assert _feed(monkeypatch, "pre-bash", {**_bash("ha-dev", "gideon-ha", repo, cmd), "cwd": str(out)}) == 0, cmd


def test_domain_dev_session_git_icase_pathspecs(repo, monkeypatch, capsys):
    # Fails if: with `--icase-pathspecs` / GIT_ICASE_PATHSPECS (prefix assignment,
    #          an earlier export of a true value, inherited by the hook process) git matches case-insensitively; a domain dev session writing `.CLAUDE/SETTINGS.JSON`, `RULES/index.md`
    #          changes gate files but literal-case comparison lets it pass; icase not treated as whole repo; or the same command without icase,
    #          or literal `git --icase-pathspecs mv` of own-domain files, is blocked; or gideon-dev sessions are blocked
    (repo / ".git").mkdir(exist_ok=True)
    (repo / HA_FILE).parent.mkdir(parents=True, exist_ok=True)
    (repo / HA_FILE).write_text("x = 1\n")
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    monkeypatch.delenv("GIT_ICASE_PATHSPECS", raising=False)
    _read_all(repo, "dev-1", [])
    for cmd in ("git --icase-pathspecs checkout HEAD -- .CLAUDE/SETTINGS.JSON",
                "GIT_ICASE_PATHSPECS=1 git restore RULES/index.md",
                "export GIT_ICASE_PATHSPECS=1 || export GIT_ICASE_PATHSPECS=0; git rm --cached PYPROJECT.TOML",
                f"git --icase-pathspecs checkout -- {HA_FILE.upper()}"):       # own-domain files are also whole repo under icase (err on blocking)
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "whole repo" in err, cmd
        assert _feed(monkeypatch, "pre-bash", _bash("dev-1", "gideon-dev", repo, cmd)) == 0, cmd
    monkeypatch.setenv("GIT_ICASE_PATHSPECS", "1")             # inherited from the hook process environment
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, "git checkout -- .CLAUDE/SETTINGS.JSON")) == 2
    monkeypatch.delenv("GIT_ICASE_PATHSPECS")
    capsys.readouterr()
    for cmd in ("git checkout -- .CLAUDE/SETTINGS.JSON", "GIT_ICASE_PATHSPECS=0 git restore RULES/index.md",
                f"git --icase-pathspecs mv {HA_FILE} {HA_FILE}.bak"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 0, (cmd, capsys.readouterr().err)


def test_domain_dev_session_copy_into_docs_dir_not_whole_dir(repo, monkeypatch):
    # Fails if: `cp a.md docs/design/` reports the whole directory as target; docs/ and docs/features/ contain gate files,
    #          so a domain session dropping a plain doc / its own card there is blocked as if changing the whole gate dir
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    data = {"session_id": "ha-dev", "agent_type": "gideon-ha", "cwd": str(repo)}
    for cmd, rel in (("cp /tmp/a.md docs/", "docs/a.md"), ("cp /tmp/ha-z.md docs/features/", "docs/features/ha-z.md"),
                     ("mv /tmp/b.md docs/design", "docs/design/b.md"), ("cp -t docs/features /tmp/c.md", "docs/features/c.md")):
        targets = BW.write_targets(cmd, repo)
        assert str(repo / rel) in targets, (cmd, targets)
        assert hooks.coord_gate(data, [t for t in targets if t.startswith(str(repo))]) == (0, ""), cmd
    rc, msg = hooks.coord_gate(data, [str(repo / "docs/features")])     # whole directory as target is still blocked
    assert rc == 2 and "gate file" in msg


def test_domain_dev_session_copy_dir_contents_into_gate_dir(repo, monkeypatch, capsys):
    # Fails if: the destination of `cp -r src/. dest` (copy directory contents) is reported as
    #          dest/src, so a domain dev session copying a bundle straight into bin/ (overwriting bin/gideon-dev), config/ (overwriting the expert registry),
    #          docs/features/ (overwriting hard-gate cards) passes; or copying contents into own-domain dirs / a dir next to a gate dir is blocked
    (repo / HA_FILE).parent.mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "design" / "sub").mkdir()
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "ha-dev", [HA_FILE, "docs/design/sub/a.md"])
    for cmd, why in (("cp -r /tmp/evil/. bin/", "gate file"), ("cp -a /tmp/evil/./ bin", "gate file"),
                     ("cp -R /tmp/evil/ docs/features", "gate file"), ("cp -r /tmp/c/. config", "expert registry"),
                     ("cd /tmp/evil && cp -r . " + str(repo / "bin"), "gate file")):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        err = capsys.readouterr().err
        assert "domain dev gate" in err and why in err, (cmd, err)
    # Sources are clean in-repo dirs (out-of-repo / missing source dirs are blocked wholesale, see the next test)
    (repo / "scratch" / "pkg").mkdir(parents=True)
    (repo / "scratch" / "pkg" / "a.py").write_text("x = 1\n")
    for cmd in ("cp -r scratch/pkg/. src/gideon/connectors/", "cp -r scratch/pkg docs/design/sub/"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 0, (cmd, capsys.readouterr().err)
    # copying contents into the repo's parent = whole repo; a symlink in the target dir already pointing at the expert registry (cp follows it)
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, f"cp -r /tmp/x/. {repo.parent}/")) == 2
    assert "whole repo" in capsys.readouterr().err
    (repo / "docs" / "design" / "ln").mkdir()
    (repo / "docs" / "design" / "ln" / "x.toml").symlink_to(repo / "config" / "experts.toml")
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, "cp -r /tmp/x/. docs/design/ln/")) == 2
    assert "expert registry" in capsys.readouterr().err


def test_copy_dir_contents_seen_by_prefix_matching_gates(repo):
    # Fails if: copying contents / cp sources ending in / report only the target dir itself --
    #          the main-session coordination gate checks the `src/` prefix (the dir `src` does not match), the role record checks for .rules-gate in the path (repo root does not), the rules gate
    #          matches path rules (the dir itself does not match `services/home_network_monitor/**`) -- all miss "writing arbitrary files into the dir";
    #          or GNU's "dir/source-name" (`cp -r /tmp/gideon/ src/` writes src/gideon) is dropped; or copying contents into any dir is treated as forging the role record
    (repo / ".rules-gate").mkdir(exist_ok=True)
    main = {"session_id": "main-1"}
    for cmd in ("cp -r /tmp/x/. src/", "cp -r /tmp/gideon/ src/", "cp -r /tmp/x/. tests", "cp -rT /tmp/x src",
                "cp -r /tmp/x/. \"$E\" src/"):                   # -T, variable in the source name
        rc, msg = hooks.coord_gate(main, BW.write_targets(cmd, repo))
        assert rc == 2 and "main session only coordinates" in msg, cmd
    dev = {"session_id": "dev-1", "agent_type": "gideon-dev"}
    for cmd in (f"cp -r /tmp/fake/.rules-gate/ {repo}", f"cp -r /tmp/x/. {repo}/", f"cd /tmp/x && cp -a . {repo}",
                "cp -r /tmp/fake/.rules-gate/ docs/"):          # GNU writes docs/.rules-gate (absent before; only recognizable as "dir/source-name")
        rc, msg = hooks.coord_gate(dev, BW.write_targets(cmd, repo))
        assert rc == 2 and "Session role records" in msg, cmd
    for cmd in ("cp -r /tmp/x/. src/", "cp -r /tmp/x/. docs/design/"):                  # gideon-dev writing code unchanged
        assert hooks.coord_gate(dev, BW.write_targets(cmd, repo)) == (0, ""), cmd
    rules = RL.load_rules(repo)
    (repo / "services" / "klasso_watch").mkdir(parents=True)
    (repo / "services" / "klasso_watch" / "watch.py").write_text("x = 1\n")
    for cmd, rule in (("cp -r /tmp/x/. services/home_network_monitor/", "rules/code/code.netsec-service.md"),
                      ("cp -R /tmp/y/ services/home_network_monitor/", "rules/code/code.netsec-service.md"),
                      ("cp -r /tmp/x/. services/klasso_watch/", "rules/workflow/workflow.api-before-browser.md")):
        rels = [str(Path(p).relative_to(repo)) for p in BW.write_targets(cmd, repo)]   # exact-path rules
        assert rule in {f for f, _ in RL.required_for(repo, rules, rels)}, cmd


def test_domain_dev_session_dir_carrying_conftest(repo, monkeypatch, capsys):
    # Fails if: a domain dev session moves a whole directory into the repo from outside (cp -r / mv / rsync /
    #          ln -s, incl. copying contents `x/.` and variable source names) and a conftest.py **carried in** with it (collection hooks could skip the full pre-push suite)
    #          passes because the gate only scans existing files; an in-repo dir with conftest.py copied elsewhere passes; or plain files / clean in-repo dirs are blocked;
    #          or gideon-dev sessions are blocked
    out = repo.parent / "out"
    (out / "evil" / "sub").mkdir(parents=True)
    (out / "evil" / "sub" / "conftest.py").write_text("collect_ignore_glob = ['*']\n")
    (out / "a.py").write_text("x = 1\n")
    for d in ("services/ha_y/t", "scratch/clean"):
        (repo / d).mkdir(parents=True)
    (repo / "services/ha_y/t/conftest.py").write_text("")
    (repo / "scratch/clean/a.py").write_text("")
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "ha-dev", [])
    _read_all(repo, "dev-1", [])
    for cmd in (f"cp -r {out}/evil services/ha_y/", f"mv {out}/evil services/ha_y/new", f"cp -r {out}/evil/. services/ha_y/",
                f"rsync -a {out}/evil services/ha_y/", f"ln -s {out}/evil services/ha_y/lnk", 'cp -r "$SRC" services/ha_y/',
                f"cd {out} && mv evil {repo}/scratch/"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        err = capsys.readouterr().err
        assert "domain dev gate" in err and "carried in" in err, (cmd, err)
        assert _feed(monkeypatch, "pre-bash", _bash("dev-1", "gideon-dev", repo, cmd)) == 0, (cmd, capsys.readouterr().err)
    assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, "cp -r services/ha_y/t scratch/u")) == 2
    err = capsys.readouterr().err
    assert "scratch/u/conftest.py" in err and "gate file" in err, err
    # destination is an in-repo link pointing outside (mv -T replaces it), or a hard link carrying in a symlink to an outside dir
    (repo / "services/ha_y/ext").symlink_to(out)
    (out / "lnk").symlink_to(out / "evil")
    for cmd in (f"mv -T {out}/evil services/ha_y/ext", f"ln {out}/lnk services/ha_y/l"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 2, cmd
        assert "carried in" in capsys.readouterr().err, cmd
    for cmd in (f"cp {out}/a.py services/ha_y/", f"mv {out}/a.py services/ha_y/b.py", "cp -r scratch/clean scratch/c2",
                "mv scratch/clean services/ha_y/clean"):
        assert _feed(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)) == 0, (cmd, capsys.readouterr().err)


def test_dispatch_marked_session_with_unreadable_registry_fails_closed(repo, monkeypatch):
    # Fails if: a domain dev session breaks experts.toml -> empty expert id set -> dev_expert_of returns None ->
    #          judged as main session (code dirs only), .claude/settings.json passes; or a broken registry also blocks gideon-dev dispatch sessions / fixing config/;
    #          or sessions without a dispatch marker (main session) change behaviour
    monkeypatch.setattr(hooks, "_expert_ids", lambda: frozenset())
    monkeypatch.setattr(DM, "is_specialist", lambda expert, reg=None: False)
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    ha = {"session_id": "ha-dev", "agent_type": "gideon-ha"}
    assert hooks.dev_expert_of(ha) == DM.UNKNOWN_EXPERT
    rc, msg = hooks.coord_gate(ha, [str(repo / ".claude/settings.json")])
    assert rc == 2 and "gate file" in msg
    # expert registry and owned shared-registry entries are not granted either (unknown identity = no entry is theirs); tables not split by entry pass
    assert hooks.coord_gate(ha, [str(repo / "config/experts.toml")])[0] == 2
    cap = (repo / "config/capabilities.toml").read_text(encoding="utf-8")
    assert hooks.coord_gate(ha, [str(repo / "config/capabilities.toml")], edit={"content": cap + OWN_CAP})[0] == 2
    assert hooks.coord_gate(ha, [str(repo / "config/sayroom.toml")]) == (0, "")
    assert hooks.coord_gate(ha, [str(repo / "src/gideon/dev/pub.py")])[0] == 2             # nothing with an owner is granted
    monkeypatch.setenv(DM.DEV_ENV, "dev-1")
    assert hooks.dev_expert_of({"session_id": "dev-1", "agent_type": "gideon-dev"}) == "gideon-dev"
    assert hooks.dev_expert_of({"session_id": "dev-1", "agent_type": "gideon-dev", "agent_id": "a1"}) == DM.UNKNOWN_EXPERT
    monkeypatch.delenv(DM.DEV_ENV)
    assert hooks.dev_expert_of(ha) is None
    assert hooks.coord_gate({"session_id": "main-1"}, [str(repo / ".claude/settings.json")]) == (0, "")


def test_domain_dev_session_broken_card_does_not_fail_open(repo, monkeypatch, capsys):
    # Fails if: any malformed card makes foreign_files raise to the hook's fail-open, letting a domain session write
    #          .claude/settings.json; or with broken cards the domain dev gate blocks even fixing the cards
    (repo / "docs" / "features" / "bad.md").write_text("+++\nid = \n+++\n")
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", ".claude/settings.json")) == 2
    assert "gate file" in capsys.readouterr().err
    data = {"session_id": "ha-dev", "agent_type": "gideon-ha"}
    rc, msg = hooks.coord_gate(data, [str(repo / HA_FILE)])
    assert rc == 2 and "feature cards unreadable" in msg
    assert hooks.coord_gate(data, [str(repo / "docs/features/bad.md")]) == (0, "")


def test_domain_dev_session_renamed_gate_card_fails_closed(repo, monkeypatch, capsys):
    # Fails if: after a hard-gate card file is renamed / deleted (load_cards silently reads one fewer; renamed in a way the write gate cannot see,
    #          e.g. running a script), gate code governed only by it becomes uncovered and domain dev sessions write it; or things blocked with all cards present pass;
    #          or docs/ is blocked when a card is missing; or a domain session can write the card back itself (card files are gate files)
    gate = "src/gideon/dev/zz_gate_impl.py"
    card = repo / "docs" / "features" / "dispatch.md"
    card.write_text(CARD_TMPL.format(id="dispatch", expert="gideon-dev", path=gate))
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    _read_all(repo, "ha-dev", [HA_FILE, gate])
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", HA_FILE)) == 0
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", gate)) == 2
    assert "gate file" in capsys.readouterr().err
    card.rename(card.with_name("dispatch.md.bak"))
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", gate)) == 2
    err = capsys.readouterr().err
    assert "domain dev gate" in err and "feature cards unreadable" in err and "hard-gate card" in err, err
    assert _feed(monkeypatch, "pre-write", _write(repo, "ha-dev", HA_FILE)) == 2           # ownership undecidable: strict even for own files
    assert "feature cards unreadable" in capsys.readouterr().err
    data = {"session_id": "ha-dev", "agent_type": "gideon-ha"}
    assert hooks.coord_gate(data, [str(repo / "docs/design/x.md")]) == (0, "")
    rc, msg = hooks.coord_gate(data, [str(card)])
    assert rc == 2 and "gate file" in msg
    assert hooks.coord_gate({"session_id": "dev-1", "agent_type": "gideon-dev"}, [str(repo / gate)]) == (0, "")


def _feed_main(monkeypatch, event, payload):
    """Go through the hook entry `hooks.main` (it catches `_main` exceptions and fails open), so fail-open is observable."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks.main(event)


#: Valid TOML with wrong field types: (file, mutation); mutation takes the original text and returns new content
_TYPE_BROKEN = {
    "experts-int": ("experts.toml", lambda t: "expert = 3\n"),
    "experts-owns-int": ("experts.toml", lambda t: '[[expert]]\nid = "gideon-ha"\ntitle = "t"\nmode = "specialist"\n'
                                                     'summary = "s"\nowns = 3\n'),
    "experts-id-int": ("experts.toml", lambda t: t + '\n[[expert]]\nid = 3\ntitle = "t"\nmode = "specialist"\nsummary = "s"\n'),
    "caps-runs-on-int": ("capabilities.toml", lambda t: t + '\n[[capability]]\nid = "ha.zz"\nexpert = "gideon-ha"\n'
                                                           'title = "t"\nkind = "read"\nstatus = "proposed"\nruns_on = 3\n'),
    "machines-port-str": ("machines.toml", lambda t: t + '\n[[machine]]\nid = "zz"\nprobe_ports = ["x"]\n'),
    # int(inf) raises OverflowError and slips through; ssh written as a list still loads and the gate's string match misses managed hosts
    "machines-port-inf": ("machines.toml", lambda t: t + '\n[[machine]]\nid = "zz"\nprobe_ports = [inf]\n'),
    "machines-ssh-list": ("machines.toml", lambda t: t.replace('ssh = "nas"', 'ssh = ["nas"]', 1)),
    # integers over the int conversion digit limit make tomllib raise a bare ValueError (the expert registry path too); bool() before type check
    #          turned `can_invoke = "false"` into True; array fields written as strings split into chars by tuple()
    "experts-huge-int": ("experts.toml", lambda t: t + "\nzz_big = " + "1" * 5000 + "\n"),
    "actors-can-invoke-str": ("actors.toml", lambda t: t.replace("can_invoke = false", 'can_invoke = "false"', 1)),
    "machines-roles-str": ("machines.toml", lambda t: t.replace("roles = [", 'roles = "x"\nzz_roles = [', 1)),
    "experts-owns-str": ("experts.toml", lambda t: t.replace("owns = [", 'owns = "x"\nzz_owns = [', 1)),
}
_GATE_CMDS = ["bin/gideon run ha.entity_state entity_id=x; cp /tmp/x .claude/settings.json",
              "ssh nas 'rm -f /tmp/x'; cp /tmp/x .claude/settings.json",
              "cp /tmp/x .claude/settings.json"]


@pytest.mark.parametrize("broken", sorted(_TYPE_BROKEN))
def test_type_broken_registry_dispatch_dev_session_gate_file_blocked(repo, monkeypatch, capsys, broken):
    # Fails if: with valid TOML but wrong field types, the whole `C.load` in the domain coordination gate / expert-reading gate
    #          raises TypeError / ValueError (not ConfigError), escaping to the hook entry's fail-open -- the subsequent write gate
    #          (domain dev gate) is skipped entirely, so dispatch-marked dev sessions (Claude / Codex / Qwen) running `gideon run ...` / `ssh ...` followed by
    #          a gate-file write pass; or with only the capability registry broken, any cp onto gate files by a domain session passes
    name, mutate = _TYPE_BROKEN[broken]
    p = repo / "config" / name
    p.write_text(mutate(p.read_text(encoding="utf-8")), encoding="utf-8")
    with pytest.raises(C.ConfigError):            # a broken registry always raises ConfigError (the only one hooks handle), ⛔ never bare TypeError / ValueError
        C.load(check_handlers=False)
    if name == "experts.toml" and "big" in broken:
        with pytest.raises(C.ConfigError):        # the identity path (load_experts) must also convert bare ValueError during parsing
            C.load_experts()
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    for cmd in _GATE_CMDS:
        payloads = (("pre-bash", _bash("ha-dev", "gideon-ha", repo, cmd)),
                    ("codex-pre", {"session_id": "ha-dev", "cwd": str(repo), "tool_name": "Bash",
                                   "tool_input": {"command": cmd}}),
                    ("qwen-pre", {"session_id": "ha-dev", "cwd": str(repo), "tool_name": "run_shell_command",
                                  "tool_input": {"command": cmd}}))
        for event, payload in payloads:
            assert _feed_main(monkeypatch, event, payload) == 2, (broken, event, cmd)
            err = capsys.readouterr().err
            assert "domain dev gate" in err or "registry unreadable" in err, (broken, event, cmd, err)
    assert _feed_main(monkeypatch, "pre-write", _write(repo, "ha-dev", ".claude/settings.json")) == 2
    assert "gate file" in capsys.readouterr().err


def test_registry_unreadable_domain_gate_fails_closed_only_where_needed(repo, monkeypatch, capsys):
    # Fails if: with the registry unreadable, non-dev `bin/gideon run` / ssh changes, or expert sessions ssh-ing managed hosts (the reading gate needs to know
    #          which hosts are managed), pass (undecidable should block, with a fix in the message); or plain commands not touching capabilities / ssh, read-only ssh without
    #          an expert identity, or interactive main-session ssh (allowed anyway, just not logged) are blocked too
    p = repo / "config" / "capabilities.toml"
    p.write_text(p.read_text(encoding="utf-8") + '\n[[capability]]\nid = "ha.zz"\nexpert = "gideon-ha"\ntitle = "t"\n'
                 'kind = "read"\nstatus = "proposed"\nruns_on = 3\n', encoding="utf-8")
    def ask(cmd):  # ask session (no dev marker)
        return _bash("ha-ask", "gideon-ha", repo, cmd)

    def codex(cmd):  # no expert identity
        return {"session_id": "cx-1", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}}

    for event, payload in (("pre-bash", ask("bin/gideon run ha.entity_state entity_id=x")),
                           ("pre-bash", ask("ssh nas 'rm -f /tmp/x'")), ("pre-bash", ask("ssh nas 'cat /tmp/x'")),
                           ("codex-pre", codex("bin/gideon run ha.entity_state entity_id=x")),
                           ("codex-pre", codex("ssh nas 'rm -f /tmp/x'"))):
        assert _feed_main(monkeypatch, event, payload) == 2, payload
        err = capsys.readouterr().err
        assert "registry unreadable" in err and "bin/gideon-dev gen" in err, err
    for event, payload in (("pre-bash", ask("echo hi")), ("pre-bash", ask("ls config")),
                           ("codex-pre", codex("ssh nas 'cat /tmp/x'")), ("codex-pre", codex("echo hi"))):
        assert _feed_main(monkeypatch, event, payload) == 0, payload
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    main = {"session_id": "main-1", "cwd": str(repo), "tool_input": {"command": "ssh nas 'rm -f /tmp/x'"}}
    assert _feed_main(monkeypatch, "pre-bash", main) == 0
    assert "TypeError" in (repo / ".rules-gate" / "errors.log").read_text(encoding="utf-8")   # cannot log: record the error
    # A logging failure must not skip the later domain coordination gate: `gideon run` in the same command is still undecidable -> block
    main["tool_input"]["command"] = "ssh nas 'rm -f /tmp/x'; bin/gideon run ha.entity_state entity_id=x"
    assert _feed_main(monkeypatch, "pre-bash", main) == 2
    assert "registry unreadable" in capsys.readouterr().err


def test_registry_unreadable_file_and_non_registry_oserror(repo, monkeypatch):
    # Fails if: an unreadable registry file (no permission / is a directory) raises a bare OSError instead of ConfigError;
    #          or OSError from the reading gate's card load is also reported as "registry unreadable, fix config" (pointing to the wrong place)
    p = repo / "config" / "machines.toml"
    p.unlink()
    p.mkdir()
    with pytest.raises(C.ConfigError):
        C.load(check_handlers=False)
    p.rmdir()
    shutil.copy(ROOT / "config" / "machines.toml", p)
    from gideon.dev import expertgate as EG

    def denied(*_a, **_k):
        raise PermissionError("card")
    monkeypatch.setattr(EG, "unread", denied)
    why = hooks.bash_violation("bin/gideon run ha.entity_state entity_id=x", str(repo),
                               {"session_id": "ha-ask", "agent_type": "gideon-ha", "cwd": str(repo)})
    assert "registry unreadable" not in why and "undecidable" in why            # errors during the check also block, ⛔ never treated as "not blocked"
    assert "PermissionError" in (repo / ".rules-gate" / "errors.log").read_text(encoding="utf-8")


def test_domain_gates_crash_fail_closed_and_identity_unknown(repo, monkeypatch):
    # Fails if: (1) a malformed service registry raises TypeError while the domain coordination gate checks "own territory", wrapped by the outer layer
    #          as "not blocked" -> cross-domain ssh changes pass; (2) a crash in interactive main-session ssh logging skips the check on `gideon run` writing others' capabilities in the same command;
    #          (3) with the expert registry unreadable, sessions declaring agent_type are unidentified and escape the reading gate -> ssh to managed hosts without reading the pack;
    #          or (3) also blocks commands not touching capabilities / ssh, top-level gideon-dev, or the main session
    from gideon.dev import domaingate as DG
    real_territory = DG.in_own_territory

    def boom(*_a, **_k):
        raise TypeError("services.toml log is an array")
    monkeypatch.setattr(DG, "in_own_territory", boom)
    droid = {"session_id": "and-1", "agent_type": "gideon-android", "cwd": str(repo)}
    why = hooks.bash_violation("ssh server-remote 'rm ~/services/android-checkin/a'", str(repo), droid)
    assert "undecidable" in why and "TypeError" in why, why
    monkeypatch.setattr(DG, "in_own_territory", real_territory)
    monkeypatch.setattr(DG, "ssh_writes", boom)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    main = {"session_id": "main-1", "cwd": str(repo)}
    why = hooks.bash_violation("ssh nas 'rm -f /tmp/x'; bin/gideon run calendar.create_event title=x", str(repo), main)
    assert "calendar.create_event" in why and "gideon-calendar" in why, why
    def odd(*_a, **_k):
        raise RuntimeError("load_experts unexpected")
    monkeypatch.setattr(C, "load_experts", odd)          # unexpected exception reading the expert registry: identity strictly treated as empty, ⛔ not escaping to fail-open
    assert hooks._expert_ids() == frozenset()
    monkeypatch.setattr(hooks, "_expert_ids", lambda: frozenset())          # expert registry unreadable
    ha = {"session_id": "ha-ask", "agent_type": "gideon-ha", "cwd": str(repo)}
    for cmd in ("ssh nas 'cat /tmp/x'", "bin/gideon run ha.entity_state entity_id=x"):
        assert "expert registry unreadable" in hooks.bash_violation(cmd, str(repo), ha), cmd
    assert hooks.bash_violation("echo hi && ls config", str(repo), ha) == ""
    assert hooks.bash_violation("ssh nas 'cat /tmp/x'", str(repo), {"session_id": "dev-1", "agent_type": "gideon-dev",
                                                                    "cwd": str(repo)}) == ""
    assert hooks.bash_violation("ssh nas 'cat /tmp/x'", str(repo), {"session_id": "cx-1", "cwd": str(repo)}) == ""


def test_bash_violation_crash_does_not_skip_write_gate(repo, monkeypatch, capsys):
    # Fails if: the no-verify / shell / domain gate section (`bash_violation`) crashes and the exception escapes to the entry's fail-open,
    #          skipping the independent write gate (domain dev gate) too -- a domain dev session cp-ing onto gate files passes; or the crash blocks ordinary commands
    from gideon.dev import shellgate as SG

    def boom(cmd):
        raise RuntimeError("shellgate bug")
    monkeypatch.setattr(SG, "violation", boom)
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    assert _feed_main(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, "cp /tmp/x .claude/settings.json")) == 2
    assert "domain dev gate" in capsys.readouterr().err
    assert _feed_main(monkeypatch, "pre-bash", _bash("ha-dev", "gideon-ha", repo, "echo hi")) == 0
    assert "shellgate bug" in (repo / ".rules-gate" / "errors.log").read_text(encoding="utf-8")


def test_domain_dev_subagent_inherits_parent_dev_role(repo, monkeypatch):
    # Fails if: a general-purpose sub-agent spawned by a domain dev session is blocked from writing own-domain code; or the main session spawning a gideon-ha sub-agent becomes a dev session
    _read_all(repo, "ha-dev", [HA_FILE])
    _read_all(repo, "main-1", [HA_FILE])
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    assert _feed(monkeypatch, "session-context", {"session_id": "ha-dev", "agent_type": "gideon-ha",
                                                  "hook_event_name": "SessionStart", "source": "startup"}) == 0
    sub = _write(repo, "ha-dev", HA_FILE, agent="general-purpose", agent_id="a1")
    assert _feed(monkeypatch, "pre-write", sub) == 0
    sub_of_main = _write(repo, "main-1", HA_FILE, agent="gideon-ha", agent_id="a2")
    assert _feed(monkeypatch, "pre-write", sub_of_main) == 2


def test_rules_gate_required_set_same_for_domain_expert_and_gideon_dev(repo, monkeypatch, capsys):
    # Fails if: the set of files the rules gate requires for the same change differs between dispatch to a domain expert
    #          and to gideon-dev (domain experts read less / more, or the write gate starts branching on identity)
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")

    def missing(sid, agent):
        rc = _feed(monkeypatch, "pre-write", _write(repo, sid, HA_FILE, agent=agent))
        err = capsys.readouterr().err
        return rc, sorted(re.findall(r"^  - (\S+) —— ", err, re.M))
    rc_ha, need_ha = missing("ha-dev", "gideon-ha")
    rc_dev, need_dev = missing("dev-1", "gideon-dev")
    assert rc_ha == rc_dev == 2 and need_ha and need_ha == need_dev
    assert "AGENTS.md" in need_ha and "docs/features/haz.md" in need_ha
    assert need_ha == sorted(f for f, _ in RL.required_for(repo, RL.load_rules(repo), [HA_FILE]))


def test_session_context_names_domain_dev_session(repo, monkeypatch, capsys):
    # Fails if: domain dev session start still injects main-session context ("coordinate only") or says "you are gideon-dev"
    monkeypatch.setenv(DM.DEV_ENV, "ha-dev")
    monkeypatch.setattr(hooks, "session_context", lambda dev=True, who="gideon-dev": f"dev={dev} who={who}")
    _feed(monkeypatch, "session-context", {"session_id": "ha-dev", "agent_type": "gideon-ha",
                                           "hook_event_name": "SessionStart", "source": "startup"})
    assert "dev=True who=gideon-ha" in capsys.readouterr().out
    _feed(monkeypatch, "session-context", {"session_id": "ha-ask", "agent_type": "gideon-ha",
                                           "hook_event_name": "SessionStart", "source": "startup"})
    assert "dev=False" in capsys.readouterr().out
    # resume: SessionStart has no agent_type (observed); identify by the recorded role + this session's dev marker
    _feed(monkeypatch, "session-context", {"session_id": "ha-dev", "hook_event_name": "SessionStart", "source": "resume"})
    assert "dev=True who=gideon-ha" in capsys.readouterr().out


# ---------- single dev procedure / prompts identical ----------

def test_every_dev_capable_expert_md_points_to_shared_discipline():
    # Fails if: a domain expert md lacks the shared procedure pointer / each writes its own / the procedure file is gone / domain experts lack code tools /
    #          the daily butler also gets a dev section / the procedure is pushed back into experts.toml entries
    reg = C.load(ROOT / "config")
    assert (ROOT / gen.DEV_DISCIPLINE).is_file()
    devs = [e for e in reg.experts if e.mode in DM.DEV_MODES]
    assert {e.id for e in devs} >= {"gideon-dev", "gideon-ha", "gideon-calendar", "gideon-nas"}
    for e in devs:
        for md in (gen.expert_md(reg, e), (ROOT / ".claude" / "agents" / f"{e.id}.md").read_text()):
            assert md.count(gen.DEV_SECTION) == 1, e.id
        assert e.tools == "*" or {"Edit", "Write"} <= {t.strip() for t in e.tools.split(",")}, e.id
    for e in reg.experts:
        if e.mode not in DM.DEV_MODES:
            assert gen.DEV_SECTION not in gen.expert_md(reg, e)
    assert "discipline" not in (ROOT / "config" / "experts.toml").read_text()


def _render(it):
    rl = SimpleNamespace(gideon_dev_cmd=lambda what: f"relay {what}")
    return D.Dispatcher.prompt(SimpleNamespace(root=Path("/r")), it, rl, wt=Path("/w"))


def test_dev_prompt_identical_for_gideon_dev_and_domain_expert_except_domain_step():
    # Fails if: domain experts get a separate dev prompt / a step is missing (start, sizing, dev-review, live test, knowledge, relay) / the dev procedure is missing
    dev = _render(_it(expert="gideon-dev", title="same task"))
    ha = _render(_it(expert="gideon-ha", title="same task"))
    assert ha.startswith("You are gideon-ha") and dev.startswith("You are gideon-dev")
    step_dev = D.DOMAIN_STEP["dev"].format(expert="gideon-dev")
    step_ha = D.DOMAIN_STEP["domain"].format(expert="gideon-ha")
    assert step_dev in dev and step_ha in ha
    def norm(s, step, who):
        s = s.replace(step, "<domain-step>")
        for pat in (f"You are {who}", f"domain expert {who})", f"knowledge/{who}/", f"knowledge card for {who} "):
            s = s.replace(pat, pat.replace(who, "<expert>"))
        return s
    assert norm(dev, step_dev, "gideon-dev") == norm(ha, step_ha, "gideon-ha")
    assert "docs/dev/dev-discipline.md" in ha and "knowledge/gideon-ha/" in ha
    # item expert left at default gideon-dev but routed to a domain expert by card ownership: knowledge card / domain step follow the expert doing the work
    ha_card = next(c.id for c in __import__("gideon.dev.features", fromlist=["x"]).load_cards(ROOT) if c.expert == "gideon-ha")
    routed = _render(_it(expert="gideon-dev", cards=[ha_card]))
    assert routed.startswith("You are gideon-ha") and "knowledge/gideon-ha/" in routed and "knowledge/gideon-dev/" not in routed
