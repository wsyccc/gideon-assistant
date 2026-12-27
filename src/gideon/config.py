# -*- coding: utf-8 -*-
"""Read config/*.toml and validate consistency. Experts / capabilities / machines / identities come only from here; never copy them elsewhere."""
from __future__ import annotations

import importlib
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
STATUSES = ("proposed", "disabled", "enabled")
KINDS = ("read", "write")
PARAM_TYPES = ("str", "int", "bool", "date", "time", "datetime", "enum")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Param:
    name: str
    type: str
    required: bool = False
    default: object = None
    values: tuple[str, ...] = ()
    pattern: str = ""
    min: int | None = None
    max: int | None = None
    help: str = ""


@dataclass(frozen=True)
class Capability:
    id: str
    expert: str
    title: str
    kind: str
    status: str
    handler: str = ""
    verify: str = ""
    verified: str = ""
    note: str = ""
    runs_on: tuple[str, ...] = ()       # machines allowed to execute it (hard-enforced by the executor using the local identity)
    params: tuple[Param, ...] = ()
    # write-graph read-back (core/writeflow.py): max minutes to wait, from execution, when read-back itself fails before judging unknown (default 60;
    # 0 = no wait, for capabilities like ha.say_room where a late read-back is meaningless); done_phrase / check_hint = the "sent" wording / "how to check yourself" for the delayed message to the owner
    readback_window_min: int | None = None
    done_phrase: str = ""
    check_hint: str = ""

    @property
    def enabled(self) -> bool:
        return self.status == "enabled"

    def param(self, name: str) -> Param | None:
        return next((p for p in self.params if p.name == name), None)


#: read-back window cap (minutes): longer is no longer "slow read-back" but needs a manual check
MAX_READBACK_WINDOW_MIN = 24 * 60


@dataclass(frozen=True)
class Expert:
    id: str
    title: str
    mode: str
    summary: str
    owns: tuple[str, ...] = ()
    not_owns: tuple[str, ...] = ()
    knowledge: tuple[str, ...] = ()
    tools: str = "Bash, Read"
    # closing discipline / required reading are no longer written per expert: the single source is docs/dev/dev-discipline.md, pointed to by gen.DEV_SECTION


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    ip: str
    status: str
    roles: tuple[str, ...] = ()
    ssh: str = ""
    probe_ports: tuple[int, ...] = ()
    usage_metrics: bool = False    # the usage exporter collects this host's metrics over ssh (hosts.<id>)
    dev_clone: bool = False        # this machine has a Gideon dev clone (~/Personal/Gideon) -- fleet.py probes by this
    dispatcher: bool = False       # the gideon-dev dispatcher runs here (exactly one machine; dispatch.server_gate / managed accounts / tick all use it)
    scratch_root: str = ""         # external-disk root (absolute path, dev/scratch.py) on "main disk is for software only" machines: worktrees / TMPDIR / caches derive from it, empty = unrestricted


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    role: str
    aliases: tuple[str, ...] = ()
    can_invoke: bool = False
    profile: str = ""          # read-only family member profile id; someone with it must have can_invoke false


@dataclass(frozen=True)
class Profile:
    """Read-only family member profile: such a person may only call kind=read capabilities listed in capabilities, and may @Elsa in groups;
    the family calendar gives only titles of events related to child. Rules in `readonly.py`."""
    id: str
    child: str = ""
    capabilities: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    event_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class Principal:
    kind: str
    id: str
    actor: str


#: account kinds: email / wechat (the WeChat account logged in on a device) / klasso (parent account) / klasso_person (a person id in Klasso) /
#: lark_bot (Gideon's Feishu bot conversation).
#: a non-email account id is a stable name for "which login on which machine" (real ids stay out of the repo); the unified message table identifies owners by it
ACCOUNT_KINDS = ("email", "wechat", "klasso", "klasso_person", "lark_bot")


@dataclass(frozen=True)
class Account:
    """Who owns an external account (email…): people are identified by account. names = names this account has used externally
    (forms of address / signatures in mail), hints only -- mail signed "Sam Lee" on the owner's mailbox is still Alex. Logic in `core/identity.py`."""
    kind: str
    id: str
    actor: str
    names: tuple[str, ...] = ()


# Expert-name aliases include Chinese words the family / owner types (Chinese by design).
EXPERT_ALIASES = {
    "home assistant": "ha", "homeassistant": "ha", "hass": "ha", "家居": "ha",
    "群晖": "nas", "synology": "nas", "dsm": "nas",
    "路由": "hosts", "路由器": "hosts", "网络": "hosts", "机器": "hosts", "主机": "hosts", "host": "hosts",
    "日历": "calendar", "学校": "calendar", "手机": "android", "健康": "health",
    "开发": "dev", "管家": "gideon",
}


@dataclass(frozen=True)
class Registry:
    experts: tuple[Expert, ...]
    capabilities: tuple[Capability, ...]
    machines: tuple[Machine, ...]
    actors: tuple[Actor, ...]
    principals: tuple[Principal, ...] = field(default=())
    accounts: tuple[Account, ...] = field(default=())
    profiles: tuple[Profile, ...] = field(default=())

    def profile(self, profile_id: str) -> Profile | None:
        return next((p for p in self.profiles if p.id == profile_id), None)

    def capability(self, cap_id: str) -> Capability | None:
        return next((c for c in self.capabilities if c.id == cap_id), None)

    def expert(self, expert_id: str) -> Expert | None:
        return next((e for e in self.experts if e.id == expert_id), None)

    def resolve_expert(self, name: str) -> tuple[Expert | None, str]:
        """Normalize expert-name aliases: ha / HA / home assistant / 群晖 -> gideon-ha / gideon-nas.
        -> (expert, "") or (None, registry hint) -- callers give the hint to the model to pick from, ⛔ not an immediate failure."""
        raw = (name or "").strip().lower().replace("_", "-")
        key = raw[len("gideon-"):] if raw.startswith("gideon-") else raw
        key = EXPERT_ALIASES.get(raw) or EXPERT_ALIASES.get(key) or key
        for e in self.experts:
            if key in (e.id.lower(), e.id.lower().removeprefix("gideon-")) or (e.id.lower() == "gideon" and key == "gideon"):
                return e, ""
        hint = ", ".join(f"{e.id} ({e.title})" for e in self.experts)
        return None, f"expert name {name!r} not in the registry; pick one of: {hint}"

    def machine(self, machine_id: str) -> Machine | None:
        return next((m for m in self.machines if m.id == machine_id), None)

    def actor(self, actor_id: str) -> Actor | None:
        return next((a for a in self.actors if a.id == actor_id), None)


def config_dir() -> Path:
    return Path(os.environ.get("GIDEON_CONFIG_DIR") or REPO_ROOT / "config")


def _read(d: Path, name: str) -> dict:
    p = d / name
    try:
        return tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"missing config file {p}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{p} is not valid TOML: {e}") from e
    # invalid UTF-8 / nesting too deep / no permission, a directory / integers beyond the int conversion digit limit (tomllib raises a
    # bare ValueError): all mean the registry is unreadable; hooks only understand ConfigError
    except (ValueError, RecursionError, OSError) as e:
        raise ConfigError(f"{p} unreadable: {type(e).__name__}") from e


def _tup(v) -> tuple:
    """Array fields: must be TOML arrays; ⛔ strings / numbers would be split into characters by tuple() or raise bare errors."""
    if not isinstance(v, (list, tuple)):
        raise TypeError(f"expected an array, got {type(v).__name__}")
    return tuple(v)


def check_required(kind: str, rows: list[dict], keys: tuple[str, ...]) -> None:
    """Missing required fields in registries (capability / service etc.) would raise a bare, unrecognizable KeyError; pick them out first
    and give a clear ConfigError (the owning-expert hard gate relies on this so missing expert / owner doesn't raise a bare KeyError).
    Other modules (deploy.py for services.toml) reuse this; don't write another."""
    errs = [f"{r.get('id', '?')}: missing field {k}" for r in rows for k in keys if k not in r]
    if errs:
        raise ConfigError(f"{kind} missing fields:\n  - " + "\n  - ".join(errs))


def _params(cap_id: str, raw: dict, machines: tuple[Machine, ...]) -> tuple[Param, ...]:
    out = []
    for name, spec in (raw or {}).items():
        t = spec.get("type")
        if t not in PARAM_TYPES:
            raise ConfigError(f"{cap_id}.{name}: unknown param type {t!r} (only {PARAM_TYPES})")
        values = _tup(spec.get("values") or ())
        if spec.get("values_from") == "machines":
            values = tuple(m.id for m in machines)
        elif spec.get("values_from"):
            raise ConfigError(f"{cap_id}.{name}: unknown values_from {spec['values_from']!r}")
        if t == "enum" and not values:
            raise ConfigError(f"{cap_id}.{name}: enum requires values")
        if spec.get("pattern"):
            re.compile(spec["pattern"])
        out.append(Param(name=name, type=t, required=spec.get("required", False),
                         default=spec.get("default"), values=values, pattern=spec.get("pattern", ""),
                         min=spec.get("min"), max=spec.get("max"), help=spec.get("help", "")))
    return tuple(out)


def resolve_handler(path: str):
    """'pkg.mod:func' -> callable."""
    mod, _, func = path.partition(":")
    if not mod or not func:
        raise ConfigError(f"handler must look like 'pkg.mod:func', got {path!r}")
    try:
        return getattr(importlib.import_module(mod), func)
    except (ImportError, AttributeError) as e:
        raise ConfigError(f"handler {path!r} failed to load: {e}") from e


def _experts(ex: list[dict]) -> tuple[Expert, ...]:
    check_required("experts.toml", ex, ("id", "title", "mode", "summary"))
    return tuple(Expert(id=e["id"], title=e["title"], mode=e["mode"], summary=e["summary"],
                        owns=_tup(e.get("owns", ())), not_owns=_tup(e.get("not_owns", ())),
                        knowledge=_tup(e.get("knowledge", ())), tools=e.get("tools", "Bash, Read"))
                 for e in ex)


def load_experts(d: Path | None = None) -> tuple[Expert, ...]:
    """Read only `experts.toml` (for session identity: `hooks._expert_ids`, `devmode.is_specialist`).
    Broken other registries (capabilities / machines / actors) or a new capability whose handler isn't written yet must not change "which expert
    is this session" -- loading everything used to turn a domain dev session registering such a capability into an "unknown expert" that couldn't
    even revert its own entry. The expert registry is locked for domain sessions (`devmode.IDENTITY_FILES`), so identity reads only it.
    Validation matches the two expert checks in `validate`."""
    d = d or config_dir()
    try:
        experts = _experts(_read(d, "experts.toml").get("expert", []))
    except (TypeError, KeyError, AttributeError, RecursionError) as e:   # `expert = 3`, entries that aren't tables, `owns = "x"`: wrong shape
        raise ConfigError(f"experts.toml has the wrong shape: {type(e).__name__}") from e
    odd = [type(e.id).__name__ for e in experts if not (isinstance(e.id, str) and isinstance(e.mode, str))]
    if odd:     # id = 3 / ["x"]: startswith / set below would raise bare errors; ⛔ no repr of values (deep nesting would overflow the stack)
        raise ConfigError(f"experts.toml id / mode must be strings, got {', '.join(odd)}")
    ids = [e.id for e in experts]
    errs = [f"duplicate expert ids: {sorted({i for i in ids if ids.count(i) > 1})}"] if len(set(ids)) != len(ids) else []
    errs += [f"expert {i}: name must be gideon or gideon-*" for i in ids if i != "gideon" and not i.startswith("gideon-")]
    if errs:
        raise ConfigError("config validation failed:\n  - " + "\n  - ".join(errs))
    return experts


#: Errors raised during construction / validation when the registry is valid TOML with the wrong shape / field types (`expert = 3`,
#: `runs_on = 3`, `probe_ports = ["x"]` / `[inf]`, `id = 3`, broken param patterns, nesting too deep). `load` always converts them to
#: ConfigError: hooks only understand ConfigError, and a bare TypeError used to bubble up to the hook entry and fail open, skipping the write gates.
SHAPE_ERRORS = (TypeError, LookupError, AttributeError, ValueError, ArithmeticError, RecursionError, re.error)


def _type_ok(annotation: str, v: object) -> bool | None:
    """Check value types against dataclass field annotations; unchecked annotations -> None. bool doesn't count as int."""
    def is_int(x):
        return isinstance(x, int) and not isinstance(x, bool)
    return {"str": lambda: isinstance(v, str), "bool": lambda: isinstance(v, bool),
            "tuple[str, ...]": lambda: all(isinstance(x, str) for x in v),
            "tuple[int, ...]": lambda: all(is_int(x) for x in v),
            "int | None": lambda: v is None or is_int(v)}.get(annotation, lambda: None)()


def type_problems(kind: str, items) -> list[str]:
    """Field type check: valid TOML with type errors like `ssh = ["nas"]` doesn't necessarily fail at construction, but downstream string
    matching silently misses it (the domain gate would treat a managed host as unknown and allow it). ⛔ No repr of values (deep nesting overflows)."""
    errs = []
    for it in items:
        name = it.id if isinstance(getattr(it, "id", None), str) else "?"
        for f in fields(it):
            if _type_ok(str(f.type), getattr(it, f.name)) is False:
                errs.append(f"{kind} {name}.{f.name}: expected {f.type}, got {type(getattr(it, f.name)).__name__}")
    return errs


def load(d: Path | None = None, *, check_handlers: bool = True) -> Registry:
    """The whole registry (experts / capabilities / machines / identities) + validation; unreadable, wrong shape or failed validation are always ConfigError (except missing files / OSError reading files)."""
    d = d or config_dir()
    try:
        return _load(d, check_handlers)
    except ConfigError:
        raise
    except SHAPE_ERRORS as e:   # ⛔ no repr of values (deep nesting would overflow, as in load_experts)
        raise ConfigError(f"{d} registry has the wrong shape: {type(e).__name__}") from e


def _people(act: dict) -> tuple[tuple[Actor, ...], tuple[Principal, ...], tuple[Account, ...]]:
    actors = tuple(Actor(id=a["id"], name=a.get("name", a["id"]), role=a.get("role", ""),
                         aliases=_tup(a.get("aliases", ())), can_invoke=a.get("can_invoke", False),
                         profile=a.get("profile", ""))
                   for a in act.get("actor", []))
    principals = tuple(Principal(kind=p["kind"], id=str(p["id"]), actor=p["actor"]) for p in act.get("principal", []))
    accounts = tuple(Account(kind=a["kind"], id=a["id"].strip().lower() if isinstance(a["id"], str) else a["id"],
                             actor=a["actor"], names=_tup(a.get("names", ()))) for a in act.get("account", []))
    return actors, principals, accounts


def _profiles(act: dict) -> tuple[Profile, ...]:
    return tuple(Profile(id=p["id"], child=p.get("child", ""), capabilities=_tup(p.get("capabilities", ())),
                         groups=_tup(p.get("groups", ())), event_keywords=_tup(p.get("event_keywords", ())))
                 for p in act.get("profile", []))


def load_people(d: Path | None = None) -> Registry:
    """Read only actors.toml (people / principals / accounts) + the same validation, with empty experts / capabilities / machines (deciding
    "whose mailbox is this" must not degrade because an unrelated capability entry is broken). Unreadable / invalid -> ConfigError."""
    d = d or config_dir()
    try:
        act = _read(d, "actors.toml")
        actors, principals, accounts = _people(act)
        reg = Registry(experts=(), capabilities=(), machines=(), actors=actors, principals=principals, accounts=accounts,
                       profiles=_profiles(act))
        validate(reg, check_handlers=False)
        return reg
    except ConfigError:
        raise
    except SHAPE_ERRORS as e:
        raise ConfigError(f"{d}/actors.toml registry has the wrong shape: {type(e).__name__}") from e


def _load(d: Path, check_handlers: bool) -> Registry:
    ex = _read(d, "experts.toml").get("expert", [])
    caps = _read(d, "capabilities.toml").get("capability", [])
    mach = _read(d, "machines.toml").get("machine", [])
    act = _read(d, "actors.toml")

    machines = tuple(Machine(id=m["id"], name=m.get("name", m["id"]), ip=m.get("ip", ""), status=m.get("status", ""),
                             roles=_tup(m.get("roles", ())), ssh=m.get("ssh", ""),
                             probe_ports=_tup(m.get("probe_ports", ())),
                             dev_clone=m.get("dev_clone", False), dispatcher=m.get("dispatcher", False),
                             scratch_root=str(m.get("scratch_root", "")),
                             usage_metrics=m.get("usage_metrics", False)) for m in mach)
    experts = _experts(ex)
    actors, principals, accounts = _people(act)
    check_required("capabilities.toml", caps, ("id", "expert", "title", "kind", "status"))
    capabilities = tuple(Capability(id=c["id"], expert=c["expert"], title=c["title"], kind=c["kind"],
                                    status=c["status"], handler=c.get("handler", ""), verify=c.get("verify", ""),
                                    verified=c.get("verified", ""), note=c.get("note", ""),
                                    runs_on=_tup(c.get("runs_on", ())),
                                    params=_params(c["id"], c.get("params", {}), machines),
                                    readback_window_min=c.get("readback_window_min"),
                                    done_phrase=c.get("done_phrase", ""), check_hint=c.get("check_hint", "")) for c in caps)
    reg = Registry(experts=experts, capabilities=capabilities, machines=machines, actors=actors, principals=principals,
                   accounts=accounts, profiles=_profiles(act))
    validate(reg, check_handlers=check_handlers)
    return reg


def validate(reg: Registry, *, check_handlers: bool = True) -> None:
    errs: list[str] = []
    for kind, items in (("expert", reg.experts), ("capability", reg.capabilities), ("machine", reg.machines),
                        ("actor", reg.actors), ("principal", reg.principals), ("account", reg.accounts),
                        ("profile", reg.profiles), ("param", [p for c in reg.capabilities for p in c.params])):
        errs += type_problems(kind, items)
    if errs:                    # with wrong types the comparisons / sorting below may raise bare errors, so report first
        raise ConfigError("config validation failed:\n  - " + "\n  - ".join(errs))
    for kind, items in (("expert", reg.experts), ("capability", reg.capabilities),
                        ("machine", reg.machines), ("actor", reg.actors), ("profile", reg.profiles)):
        ids = [i.id for i in items]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            errs.append(f"duplicate {kind} ids: {sorted(dup)}")
    expert_ids = {e.id for e in reg.experts}
    for e in reg.experts:
        if e.id != "gideon" and not e.id.startswith("gideon-"):
            errs.append(f"expert {e.id}: name must be gideon or gideon-*")
    for c in reg.capabilities:
        if c.expert not in expert_ids:
            errs.append(f"{c.id}: expert {c.expert} is not registered")
        if c.status not in STATUSES:
            errs.append(f"{c.id}: status must be one of {STATUSES}")
        if c.kind not in KINDS:
            errs.append(f"{c.id}: kind must be one of {KINDS}")
        if c.status in ("disabled", "enabled") and not c.handler:
            errs.append(f"{c.id}: {c.status} capabilities must have a handler")
        if c.status in ("disabled", "enabled") and not c.runs_on:
            errs.append(f"{c.id}: runs_on is required (which machine runs it)")
        for m in c.runs_on:
            if reg.machine(m) is None:
                errs.append(f"{c.id}: {m} in runs_on is not in machines.toml")
        if c.status == "enabled" and not c.verified:
            errs.append(f"{c.id}: enabled requires verified (on-device acceptance evidence)")
        if c.kind == "write" and c.status != "proposed" and not c.verify:
            errs.append(f"{c.id}: write capabilities must have verify (read-back)")
        if c.readback_window_min is not None and (c.kind != "write" or not 0 <= c.readback_window_min <= MAX_READBACK_WINDOW_MIN):
            errs.append(f"{c.id}: readback_window_min is for write capabilities only, 0..{MAX_READBACK_WINDOW_MIN} minutes")
        if (c.done_phrase or c.check_hint) and c.kind != "write":
            errs.append(f"{c.id}: done_phrase / check_hint are for write capabilities only")
        if check_handlers:
            for h in (c.handler, c.verify):
                if h:
                    try:
                        resolve_handler(h)
                    except ConfigError as e:
                        errs.append(f"{c.id}: {e}")
    actor_ids = {a.id for a in reg.actors}
    for p in reg.principals:
        if p.actor not in actor_ids:
            errs.append(f"principal {p.kind}:{p.id} points to an unregistered actor {p.actor}")
    for a in reg.actors:                     # read-only profiles: only for people who cannot give orders, ⛔ never point to a missing profile
        if a.profile and reg.profile(a.profile) is None:
            errs.append(f"actor {a.id}: profile {a.profile} is not registered")
        if a.profile and a.can_invoke:
            errs.append(f"actor {a.id}: someone with a read-only profile must have can_invoke false")
    for p in reg.profiles:
        if p.child and p.child not in actor_ids:
            errs.append(f"profile {p.id}: child {p.child} is not registered")
        for cid in p.capabilities:           # write capabilities cannot enter a read-only profile; a misspelled name = not granted (checked by tests on the real repo)
            c = reg.capability(cid)
            if c is not None and c.kind != "read":
                errs.append(f"profile {p.id}: {cid} is a {c.kind} capability, read-only profiles may only hold kind=read")
    seen_acc: set[tuple[str, str]] = set()
    for a in reg.accounts:                   # one owner per account: two entries pointing to different people would silently resolve to the first
        if a.actor not in actor_ids:
            errs.append(f"account {a.kind}:{a.id} points to an unregistered actor {a.actor}")
        if a.kind not in ACCOUNT_KINDS:
            errs.append(f"account {a.id}: kind must be one of {ACCOUNT_KINDS}")
        if (a.kind, a.id) in seen_acc:
            errs.append(f"account {a.kind}:{a.id} registered twice")
        seen_acc.add((a.kind, a.id))
        if a.kind == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", a.id):
            errs.append(f"account {a.id}: not an email address")
        if any(not n.strip() for n in a.names):
            errs.append(f"account {a.kind}:{a.id}: empty name in names")
    if errs:
        raise ConfigError("config validation failed:\n  - " + "\n  - ".join(errs))


@lru_cache(maxsize=1)
def registry() -> Registry:
    """The repository's registry plus the owner of this installation (`site.toml`, see site.py)."""
    from . import demo, site
    try:
        return demo.owner(load(), site.load())
    except site.SiteError as e:
        raise ConfigError(str(e)) from None
