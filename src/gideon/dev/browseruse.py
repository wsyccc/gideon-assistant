# -*- coding: utf-8 -*-
"""Browser call-site registry gate. Design decision: use an API when one exists; ego / CDP only as a last resort.

Scans `src/` and `services/` (excluding tests and the cdp.py implementation) for files that scrape or click pages via
CDP: calls to `owned_tab(`, `pg.evaluate(` / `page.evaluate(`, `pg.click(` / `page.click(`. Each such file must be
registered in `config/browser_uses.toml` with `api_checked` (which APIs were checked) and `why_no_api` (why they don't
work); empty / too-short fields, stale entries and entries pointing at missing files are all red. Logic `problems()`,
tests `tests/test_browser_uses.py`, docs `docs/design/browser-use-registry.md`.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

RUNTIME_ROOTS = ("src", "services")
USES_FILE = "config/browser_uses.toml"
REQUIRED_FIELDS = ("api_checked", "why_no_api")
MIN_FIELD_CHARS = 10
#: cdp.py implements tabs / clicks and is not a call site; this module's own comments contain the keywords
DEFINITION_FILES = {"services/klasso_watch/cdp.py", "src/gideon/dev/browseruse.py"}

SITE = re.compile(r"(?<!def )\bowned_tab\(|\b(?:pg|page)\.(?:evaluate|click)\(")


@dataclass(frozen=True)
class Use:
    id: str
    file: str
    api_checked: str
    why_no_api: str
    followup: str = ""


def sites_in_text(text: str) -> bool:
    return any(SITE.search(ln) for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def call_sites(root: Path) -> set[str]:
    found = set()
    for d in RUNTIME_ROOTS:
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            rel = p.relative_to(root).as_posix()
            if rel in DEFINITION_FILES or "__pycache__" in rel or p.name.startswith("test_") or p.name == "conftest.py" \
                    or "/tests/" in f"/{rel}":
                continue
            try:
                if sites_in_text(p.read_text(encoding="utf-8")):
                    found.add(rel)
            except (OSError, UnicodeDecodeError):
                continue
    return found


def load_uses(root: Path) -> list[Use]:
    path = root / USES_FILE
    if not path.is_file():
        return []
    rows = tomllib.loads(path.read_text(encoding="utf-8")).get("use", [])
    return [Use(*(str(r.get(k, "")) for k in ("id", "file", "api_checked", "why_no_api", "followup"))) for r in rows]


def problems(root: Path) -> list[str]:
    out: list[str] = []
    seen: dict[str, str] = {}
    for u in load_uses(root):
        if not u.id:
            out.append(f"{USES_FILE} has an entry without id (file={u.file!r})")
            continue
        if u.file in seen:
            out.append(f"{u.file} is registered twice ({seen[u.file]} and {u.id}); register each file once")
        seen[u.file] = u.id
        if not u.file or not (root / u.file).is_file():
            out.append(f"{u.id} registers file={u.file!r}, which does not exist; delete or fix it")
        for f in REQUIRED_FIELDS:
            v = getattr(u, f).strip()
            if len(v) < MIN_FIELD_CHARS:
                out.append(f"{u.id}.{f} is empty or too short (<{MIN_FIELD_CHARS} chars, looks like boilerplate): {v!r}")
    found = call_sites(root)
    miss = sorted(found - set(seen))
    if miss:
        out.append("These files scrape or click pages via CDP / a browser but are not registered (add an entry to "
                   "config/browser_uses.toml with api_checked = APIs you checked and why_no_api = why they don't work; switch to the API if one works): " + ", ".join(miss))
    stale = sorted(f for f in seen if f not in found)
    if stale:
        out.append("These entries no longer use a browser; remove them from config/browser_uses.toml: " + ", ".join(stale))
    return out
