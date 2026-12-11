# -*- coding: utf-8 -*-
"""Per-entry ownership of shared registries (called by the domain dev gate `devmode.foreign_files`; gideon-dev sessions don't go through here).

The registries under `config/` (capabilities / notify / services / records…) are shared by all experts: domain experts
add their own capabilities, notification categories and scheduled jobs, but others' entries aren't theirs — changing
them changes another domain's capabilities / pushes / jobs. The catch-all `registry` card doesn't count under config/
(`devmode.SHARED_CARDS`); previously the whole file passed. Rules:

- **Which tables are owned per entry** (`owned`): some entry in a top-level array-of-tables has `expert` / `owner` whose
  value is an expert id (gideon / gideon-*). Either the current or the changed version qualifying is enough (deleting all
  ownership fields doesn't escape); known ones are also hard-coded in `OWNED_FILES` (judged even when the current copy is
  unreadable / missing — otherwise a broken capabilities.toml could be wholesale overwritten by an empty table;
  reconciled by `test_owned_files_cover_real_registries`). swscan.toml's owner = "Gideon" / "personal" isn't an expert id and doesn't count.
- **What changed** (`check`): multiset difference of entries between before and after (each entry normalized to JSON;
  reordering isn't a change): removed / added / changed entries (= remove old + add new) must have every ownership field
  equal to itself; an entry without any ownership field isn't its own either; other top-level keys (shared settings like
  notify.toml [channel] / [bot.*] / [tier.*]) changing -> owned by gideon-dev. Comments, blank lines, reordering don't count.
- **Also locked**: reordering others' entries counts as a change (registration order breaks ties when picking tools);
  fields in its own entries that affect others (`LOCKED_FIELDS`: services.toml `replaces` makes deploy delete matching
  old crontab lines) are owned by gideon-dev; comparison is type-aware (true != 1 != 1.0, dates != same-text strings);
  paths compared casefolded (Config/Experts.toml on a case-insensitive disk is the same file); nesting too deep
  (tomllib hits RecursionError at 500 levels) counts as unreadable.
- **Capability implementation ownership**: the non-empty handler / verify of a new or changed capability must point to
  a module covered by this domain's feature cards, so another domain's write entry can't be registered as one's own read
  capability. Judged by the same module path as the usage pointer, without importing the implementation.
- **Value-frozen fields** (`FROZEN_FIELDS`): notify.toml's `evidence_paths` is the allow-list of files system-topic
  diagnostics may read; in its own categories a domain may only use paths its own categories registered before the
  change (no duplicates) or clear them; new paths are owned by gideon-dev; entries carrying it need unique ids; other fields change freely.
- **What it looks like after** (`after_text`): Write gives the full text; Edit / MultiEdit / Qwen replace are applied as
  old_string -> new_string on the current file; not computable (old_string missing / not unique) = undecidable -> blocked
  (never guess how a tool fuzzy-matches). Shell / patch writes can't show which entries changed -> blocked, message points
  to Edit / Write; the result not valid TOML, or the current copy unreadable -> blocked. Tables not owned per entry (deals.toml etc.) are ignored.
- **Tables whose entries carry no ownership but derive it from file** (`FILE_OWNED`): agent call-site registry
  (agent_uses) and model-order exceptions (chain_exceptions). Entry ownership = the entry's `file` -> feature card ->
  expert (`file_owners` passed in by devmode; gate files belong to gideon-dev); expert / owner written in the entry don't
  count; a `file` that isn't a normalized in-repo relative path (`..`, `./`, absolute) or isn't covered by a card =
  unrecognized -> blocked; in chain_exceptions only `kind = "cloud_first"` entries derive from file; qwen_first (direct Qwen tool loop) belongs to gideon-dev.
"""
from __future__ import annotations

import posixpath
import tomllib
from collections import Counter
from typing import Callable, Mapping

OWNER_KEYS = ("expert", "owner")
CAPABILITIES = "config/capabilities.toml"
#: Known shared registries owned per entry (hard-coded: judged "owned per entry" even if the current copy is unreadable / deleted); every one recognized by content in the real repo must be here
OWNED_FILES = frozenset({CAPABILITIES, "config/notify.toml", "config/services.toml", "config/records.toml"})
#: Fields domain sessions may not set / change even in their own entries (they affect others; values owned by gideon-dev)
LOCKED_FIELDS: Mapping[str, tuple[str, ...]] = {"config/services.toml": ("replaces",)}
#: Fields whose values a domain session may only set to values its own entries registered before the change (string
#: list, no duplicates) or clear; new values are owned by gideon-dev; entries carrying it need unique ids; other fields of
#: the entry change freely. Value = field -> why it's locked. notify.toml's evidence_paths is the allow-list of files
#: system-topic diagnostics may read (`gateway/readtools.allowed_roots`); adding other paths would let the model read other
#: domains' files (check-in screenshots, the main DB, ~/.ssh); reusing its own registered (same-domain) paths doesn't
#: widen exposure and still works for new categories (the full suite requires registering evidence paths).
FROZEN_FIELDS: Mapping[str, Mapping[str, str]] = {"config/notify.toml": {"evidence_paths": "system-topic diagnostics allow file reads by it"}}
SHARED_OWNER = "gideon-dev"            # who owns shared settings in a registry that aren't entries
#: Registries whose entries carry no expert / owner; ownership derives from the entry's own `file` -> feature card ->
#: expert. A domain session adding a run_agent call site must register it in the same commit (unregistered / stale
#: registrations fail tests; the commit gate requires `Agent-Use:`); previously the whole file belonged to the
#: agent-use-registry card (gideon-dev), so domain sessions couldn't register their own call sites. Value: (table name,
#: condition); only entries of this table (`[[use]]` / `[[exception]]`) derive from file, other top-level tables (a
#: misspelt `[[usee]]` the loader silently ignores) belong to gideon-dev; condition None = every entry derives from file,
#: (key, value) = only entries with that key equal to that value derive from file, the rest belong to gideon-dev (chain_exceptions opens only cloud_first; qwen_first belongs to gideon-dev).
FILE_OWNED: Mapping[str, tuple[str, tuple[str, str] | None]] = {
    "config/agent_uses.toml": ("use", None),
    "config/chain_exceptions.toml": ("exception", ("kind", "cloud_first")),
}
NO_OWNER = "unrecognized: no expert / owner"
NO_FILE_OWNER = "unrecognized: file not covered by a feature card, or not a normalized in-repo relative path"
UNSEEN = "can't see what it looks like after the change (shell / patch write, or Edit's old_string missing / not unique in the file): use the Edit / Write tool"
BAD_TOML = "the result isn't valid TOML; can't tell which entries changed"
BROKEN = "the current copy is unreadable (not valid TOML); can't tell whose entries were deleted: have gideon-dev fix it first"
TOO_DEEP = "nested too deep; can't tell which entries changed"


def _parse(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, TypeError, ValueError, RecursionError):   # tomllib overflows the stack at 500 levels of nesting
        return None


def _is_entries(v) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(e, dict) for e in v))


def owned(doc: Mapping) -> bool:
    """This registry is owned per entry: some entry in a top-level array-of-tables has an expert / owner that is an expert id."""
    return any(isinstance(e.get(k), str) and _expert_id(e[k])
               for v in doc.values() if isinstance(v, list) for e in v if isinstance(e, dict) for k in OWNER_KEYS)


def _expert_id(v: str) -> bool:
    """Same expert-name rule as `config.validate` (the regex used to be narrower: names like gideon-x_y could be registered but not recognized)."""
    return v == "gideon" or v.startswith("gideon-")


def _owners(entry: Mapping) -> set[str]:
    return {str(entry[k]) for k in OWNER_KEYS if k in entry}


def plain_rel(f) -> bool:
    """A normalized in-repo relative path (what the scanner produces): non-empty, not starting with /, no backslash / NUL,
    unchanged by normalization, no `..` / `.` segments (`services/mine/../../src/x.py` could be claimed by one's own `services/mine/**` card)."""
    return (isinstance(f, str) and f != "" and not f.startswith("/") and "\\" not in f and "\0" not in f
            and posixpath.normpath(f) == f and not ({"..", "."} & set(f.split("/"))))


def file_owner_fn(rel: str, file_owners: Callable[[str], set[str]] | None) -> Callable[[Mapping], set[str]] | None:
    """Tables in `FILE_OWNED`: entry -> owner (by the entry's file); other tables None (use the expert / owner fields).
    No file_owners = can't tell who owns the file -> every entry unrecognized (fail closed)."""
    if rel not in FILE_OWNED:
        return None
    only = FILE_OWNED[rel][1]

    def owners(entry: Mapping) -> set[str]:
        if only is not None and entry.get(only[0]) != only[1]:
            return {SHARED_OWNER}
        f = entry.get("file")
        if file_owners is None or not plain_rel(f):
            return set()
        return set(file_owners(f))
    return owners


def _norm(v):
    if isinstance(v, dict):
        return ("table", tuple(sorted((str(k), _norm(x)) for k, x in v.items())))
    if isinstance(v, list):
        return ("array", tuple(_norm(x) for x in v))
    return (type(v).__name__, repr(v))


def _canon(v) -> str:
    """Normalize TOML values including their type: true != 1 != 1.0, datetimes != same-text strings (never use == / json)."""
    return repr(_norm(v))


def _replace(text: str | None, e: Mapping) -> str | None:
    old, new = e.get("old_string"), e.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str):
        return None
    if old == "":
        return new if not text else None          # an empty old_string is only for creating a new file
    if not text:
        return None
    n = text.count(old)
    if e.get("replace_all") is True:
        return text.replace(old, new) if n else None
    want = e.get("expected_replacements", 1)      # Qwen replace: replace all only if the count matches
    if isinstance(want, bool) or not isinstance(want, int) or n == 0 or n != want:
        return None
    return text.replace(old, new)


def after_text(edit: Mapping, current: str | None) -> str | None:
    """tool_input of a single-file write tool -> the full text after the change; not computable -> None."""
    if "content" in edit:
        c = edit.get("content")
        return c if isinstance(c, str) else None
    if "edits" in edit:
        text = current
        for e in edit.get("edits") if isinstance(edit.get("edits"), list) else [None]:
            text = _replace(text, e) if isinstance(e, Mapping) else None
            if text is None:
                return None
        return text
    if "old_string" in edit:
        return _replace(current, edit)
    return None


def check(expert: str, current: str | None, edit: Mapping | None, rel: str = "",
          file_owners: Callable[[str], set[str]] | None = None,
          *, code_issue: Callable[[str], str] | None = None) -> tuple[str, ...]:
    """Why domain expert `expert`'s write can't be allowed (empty = allow). current: current file content (missing file =
    None); edit: tool_input of a single-file write tool (None = shell / patch write, content unknown); rel: repo-relative
    path (recognizes `OWNED_FILES` / `FILE_OWNED` / `LOCKED_FIELDS`); file_owners: repo file -> owning expert (`FILE_OWNED` tables use it per entry's file).
    code_issue checks capability implementations."""
    try:
        return _check(expert, current, edit, rel.casefold(), file_owners, code_issue)
    except RecursionError:
        return (TOO_DEEP,)


def _check(expert: str, current: str | None, edit: Mapping | None, rel: str,
           file_owners: Callable[[str], set[str]] | None,
           code_issue: Callable[[str], str] | None) -> tuple[str, ...]:
    by_file = file_owner_fn(rel, file_owners)
    known = rel in OWNED_FILES or by_file is not None
    before = _parse(current or "")
    base = known or (before is not None and owned(before))
    risky = before is None or base                # owned per entry / current copy unreadable
    text = after_text(edit, current) if edit is not None else None
    if text is None:
        return (UNSEEN,) if risky else ()
    after = _parse(text)
    if after is None:
        return (BAD_TOML,) if risky else ()
    if before is None:
        return (BROKEN,) if (known or owned(after)) else ()
    if not (base or owned(after)):
        return ()

    def check_capability(entry: Mapping) -> list[str]:
        return _capability_hits(entry, code_issue)

    out: list[str] = []
    for key in sorted(set(before) | set(after)):
        b, a = before.get(key), after.get(key)
        if _canon(b) == _canon(a):                 # never use ==: in Python True == 1 == 1.0
            continue
        if not (_is_entries(b) and _is_entries(a)) or (by_file and key != FILE_OWNED[rel][0]):
            out.append(f"[{key}] (shared setting, owned by {SHARED_OWNER})")
            continue
        out += _entry_diff(expert, key, b or [], a or [], LOCKED_FIELDS.get(rel, ()), by_file or _owners,
                           NO_FILE_OWNER if by_file else NO_OWNER, FROZEN_FIELDS.get(rel, {}),
                           check_capability if rel == CAPABILITIES and key == "capability" else None)
    return tuple(dict.fromkeys(out))


def _capability_hits(entry: Mapping, code_issue: Callable[[str], str] | None) -> list[str]:
    out = []
    for field in ("handler", "verify"):
        ref = entry.get(field, "")
        if ref == "":
            continue
        label = f"capability {entry.get('id', '?')}'s {field}"
        module, _, name = ref.partition(":") if isinstance(ref, str) else ("", "", "")
        if not name.isidentifier() or not all(p.isidentifier() for p in module.split(".")):
            out.append(f"{label} (should be pkg.mod:func; can't tell code ownership)")
            continue
        reason = code_issue(ref) if code_issue else "can't tell code ownership"
        if reason:
            out.append(f"{label}({reason})")
    return out


def _frozen_ok(new, approved: set[str], same: list) -> bool:
    """The new value of a frozen field stays in bounds: empty (the loader's `or ()` treats it as absent), the same as its
    own same-id entry before the change (compared by type, so odd old values don't block changes to other fields), or a
    string list whose items were all registered by its own entries before the change, no duplicates (repeating them N times
    would bloat notify_ctx and the diagnosis prompt). A string isn't a list: notifycat's `tuple(x or ())` splits it into characters, and "/" is the whole disk."""
    if not new or any(_canon(new) == _canon(x) for x in same):
        return True
    return (isinstance(new, list) and all(isinstance(x, str) for x in new) and len(set(new)) == len(new)
            and set(new) <= approved)


def _frozen_hits(key: str, b: list[dict], a: list[dict], added: list[dict], mine: Callable[[Mapping], bool],
                 frozen: Mapping[str, str]) -> list[str]:
    """Frozen fields: in entries it adds / changes, a frozen field may only use values its own entries registered before
    the change (same-domain reuse doesn't widen exposure; new categories must register evidence paths per the full suite,
    so "unchanged only" would deadlock domain sessions); entries with frozen values need unique ids (copying a same-id
    entry, clearing the original and adding the copy makes it undecidable which one wins; notifycat.load rejects the whole table)."""
    own = [x for x in b if mine(x)]
    out = []
    for e in added:
        if not mine(e):
            continue
        twins = [x for x in a if "id" in e and "id" in x and _canon(x["id"]) == _canon(e["id"])]
        if len(twins) > 1:               # the other same-id entry may be untouched (not in added), or this one may lack the frozen value
            out += [f"{key} {e['id']}'s {f} (duplicate id, can't tell which one wins; the whole table would fail to load; owned by {SHARED_OWNER})"
                    for f in frozen if any(x.get(f) for x in twins)]
            continue
        for f, why in frozen.items():
            same = [x.get(f) for x in own if "id" in e and "id" in x and _canon(x["id"]) == _canon(e["id"])]
            approved = {p for x in own if isinstance(x.get(f), list) for p in x[f] if isinstance(p, str)}
            if e.get(f) and not _frozen_ok(e[f], approved, same):
                out.append(f"{key} {e.get('id', '?')}'s {f} ({why}: may only use paths your own categories registered before the change (no duplicates) or be cleared; "
                           f"new paths are owned by {SHARED_OWNER})")
    return out


def _entry_diff(expert: str, key: str, b: list[dict], a: list[dict], locked: tuple[str, ...],
                owner_of: Callable[[Mapping], set[str]] = _owners, unknown: str = NO_OWNER,
                frozen: Mapping[str, str] | None = None,
                check_added: Callable[[Mapping], list[str]] | None = None) -> list[str]:
    obj = {_canon(e): e for e in (*b, *a)}
    bc, ac = Counter(_canon(e) for e in b), Counter(_canon(e) for e in a)
    removed, added = list(bc - ac), list(ac - bc)        # change = remove old + add new
    out = []
    for c in (*removed, *added):
        who = owner_of(obj[c])
        if who != {expert}:
            out.append(f"{key} {obj[c].get('id', '?')} (owned by {', '.join(sorted(who)) or unknown})")
    mine = {expert}
    for c in (*removed, *added):         # entries carrying locked fields belong wholly to gideon-dev (keeping replaces while changing host
        e = obj[c]                       # would also move the crontab-deletion rule to another machine)
        out += [f"{key} {e.get('id', '?')}'s {f} (affects others' things; entries carrying it are owned by {SHARED_OWNER})" for f in locked
                if owner_of(e) == mine and e.get(f)]
    if frozen:
        out += _frozen_hits(key, b, a, [obj[c] for c in added], lambda e: owner_of(e) == mine, frozen)
    if check_added is not None:
        for c in added:
            if owner_of(obj[c]) == mine:
                out += check_added(obj[c])
    others = {str(e.get("id")) for e in a if owner_of(e) != mine}
    out += [f"{key} {obj[c].get('id')} (id collides with someone else's entry; the whole table would fail to load)" for c in added
            if owner_of(obj[c]) == mine and "id" in obj[c] and str(obj[c]["id"]) in others]
    if not out and [_canon(e) for e in b if owner_of(e) != mine] != [_canon(e) for e in a if owner_of(e) != mine]:
        out.append(f"{key}: others' entries reordered (registration order breaks ties; owned by {SHARED_OWNER})")
    return out
