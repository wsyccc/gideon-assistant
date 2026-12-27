# -*- coding: utf-8 -*-
"""Your own installation: who you are and where your Home Assistant is, without editing the repository.

The configuration in `config/` describes the author's home (several machines, reached over ssh). Anybody else keeps one file,
`~/.config/gideon/site.toml`, written by `bin/gideon setup`:

    [owner]
    login = "jo"                            # operating system user that may give commands
    name = "Jo"

    [home_assistant]
    url = "http://homeassistant.local:8123"
    token_file = "~/.config/gideon/ha.token"  # a long-lived access token, file mode 600
    climate = "climate.living_room"         # thermostat used by ha.climate_set
    cover = "cover.living_room"             # curtain used by ha.cover_set

With `[home_assistant]` set, the Home Assistant capabilities run on this machine against that address instead of over ssh on the
Home Assistant host. All other rules (identity, parameters, idempotency, read-back) are unchanged. Without the file nothing changes.
`GIDEON_SITE` points to another file; an empty value means "no site file" (tests).
"""
from __future__ import annotations

import os
import re
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

ENV = "GIDEON_SITE"
#: Handlers that only talk to Home Assistant through the fixed scripts in `node/`, so they work against a plain address.
DIRECT_HANDLERS = ("gideon.connectors.ha:", "gideon.connectors.haset:")
_ENTITY = {"climate": re.compile(r"climate\.[a-z0-9_]+"), "cover": re.compile(r"cover\.[a-z0-9_]+")}


class SiteError(ValueError):
    pass


@dataclass(frozen=True)
class Site:
    login: str = ""
    name: str = ""
    ha_url: str = ""
    ha_token_file: str = ""
    climate: str = ""
    cover: str = ""


def path() -> Path | None:
    v = os.environ.get(ENV)
    if v is not None:
        return Path(v).expanduser() if v.strip() else None
    return Path(os.path.expanduser("~/.config/gideon/site.toml"))


def check_url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise SiteError(f"home_assistant.url must look like http://host:8123, got {url!r}")
    return url.rstrip("/")


def parse(d: dict) -> Site:
    owner, ha = d.get("owner") or {}, d.get("home_assistant") or {}
    bad = [f"[{t}] {k}" for t, sec, known in (("owner", owner, {"login", "name"}),
                                              ("home_assistant", ha, {"url", "token_file", "climate", "cover"}))
           for k, v in sec.items() if k not in known or not isinstance(v, str)]
    if bad:
        raise SiteError("unknown or non-text entries: " + ", ".join(bad))
    url = check_url(ha["url"]) if ha.get("url") else ""
    if url and not ha.get("token_file"):
        raise SiteError("home_assistant.token_file is missing")
    for k, rx in _ENTITY.items():
        if ha.get(k) and not rx.fullmatch(ha[k]):
            raise SiteError(f"home_assistant.{k} must be an entity id like {k}.living_room, got {ha[k]!r}")
    return Site(login=owner.get("login", ""), name=owner.get("name", ""), ha_url=url,
                ha_token_file=os.path.expanduser(ha.get("token_file", "")), climate=ha.get("climate", ""), cover=ha.get("cover", ""))


def load() -> Site:
    """The site file, or an empty Site. A broken file is an error, never silently ignored."""
    p = path()
    if p is None or not p.exists():
        return Site()
    try:
        return parse(tomllib.loads(p.read_text(encoding="utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError, SiteError) as e:
        raise SiteError(f"{p}: {e}") from None


def runs_here(handler: str, site: Site | None = None) -> bool:
    """May this capability run on this machine regardless of `runs_on`? Only the Home Assistant ones, only with an address."""
    if not handler.startswith(DIRECT_HANDLERS):
        return False
    return bool((site or load()).ha_url)


def token_problem(token_file: str) -> str:
    """Why the token file cannot be used ("" = fine). The token itself is never read or shown here."""
    try:
        mode = os.stat(token_file).st_mode & 0o777
    except OSError as e:
        return f"token file {token_file} not readable ({type(e).__name__})"
    return f"token file {token_file} has mode {oct(mode)}, must be 0o600" if mode & 0o077 else ""


def localize(src: str, site: Site) -> str:
    """Point a Home Assistant node script at the site's address, token file and entities. A constant that is not there exactly
    once is an error: running with the author's defaults would act on the wrong thing."""
    new = {"TOKEN_FILE": site.ha_token_file, "BASE": site.ha_url + "/api"}
    optional = {"CLIMATE": site.climate, "COVER": site.cover}
    for k, v in {**new, **{k: v for k, v in optional.items() if v and re.search(rf"^{k} = ", src, re.M)}}.items():
        src, n = re.subn(rf'^{k} = "[^"\n]*"', lambda _m, k=k, v=v: f"{k} = {v!r}", src, flags=re.M)
        if n != 1:
            raise SiteError(f"the script has {n} lines setting {k}, expected 1")
    return src
