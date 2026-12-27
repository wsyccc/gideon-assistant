# -*- coding: utf-8 -*-
"""Fetch the one registered cookie via friday's ego browser (runs only on friday).

How (ego lite): `ego-browser nodejs` reads a script from stdin -> opens its own TaskSpace -> opens the source page ->
`page.cdp("Network.getCookies")` -> the script **keeps only the registered name + registered domain** cookie -> prints one marked JSON line -> closes the space with `task.finish`.
- ⛔ Precondition: the owner enabled `ego://flags/#allow-ego-node-cdp-cookie-reads` in ego (by default scripts may not read cookies).
- ⛔ The ego script never touches external disks (ego lite lacks the "removable volumes" permission, macOS shows a prompt and, unanswered, other programs accessing the disk queue up and hang):
  the script only prints the value to stdout, this process receives it through a pipe **in memory**, the value is **never written to disk** (stricter than a "600 temp file").
- ⛔ Without a TTY ego's stdout content actually lands on stderr: read stdout / stderr merged and find the marked line.
- The value exists only in `Found.value` (memory); not in `repr` / exceptions / logs.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .sources import Source, domain_ok, value_ok

MARK = "GIDEON-LOGIN:"
EGO_BIN = "~/.local/bin/ego-browser"
TIMEOUT_S = 90
NAME_PREFIX = "gideon-login-"


class EgoError(RuntimeError):
    """The cookie fetch step failed; plain message, ⛔ never the value. stage: ego (won't run / no output) / cookie (not found) / shape (wrong shape)."""

    def __init__(self, msg: str, stage: str = "ego"):
        super().__init__(msg)
        self.stage = stage


@dataclass
class Found:
    value: str = field(repr=False)
    domain: str = ""
    expires: float | None = None       # the cookie's own expiry (epoch seconds); session cookie = None


def build_script(src: Source) -> str:
    """Build the ego script. Names / pages / domains from the registry are json.dumps'ed as literals, ⛔ never spliced into code. The script filters by name + domain, so other cookie values never leave that process."""
    return (
        f"const NAME = {json.dumps(src.cookie)}, DOMAINS = {json.dumps([d.lower().lstrip('.') for d in src.domains])};\n"
        f"const task = await createTaskSpace({json.dumps(NAME_PREFIX + src.id)});\n"
        "let out = {found: false};\n"
        "try {\n"
        "  const page = task.page('p1');\n"
        f"  await page.goto({json.dumps(src.page)});\n"
        f"  const r = await page.cdp('Network.getCookies', {{urls: [{json.dumps(src.cookie_url)}]}});\n"
        "  const hit = (r.cookies || []).filter(c => c.name === NAME && DOMAINS.includes(String(c.domain || '').toLowerCase().replace(/^\\./, '')));\n"
        "  if (hit.length && new Set(hit.map(c => c.value)).size > 1) { out = {found: false, ambiguous: hit.length}; }\n"
        "  else if (hit.length) { const c = hit[0]; out = {found: true, n: hit.length, domain: c.domain, expires: c.expires > 0 ? c.expires : null, value: c.value}; }\n"
        "} catch (e) { out = {found: false, error: String((e && e.message) || e).slice(0, 200)}; }\n"
        "finally { await task.finish({keep: []}); }\n"
        f"console.log({json.dumps(MARK)} + JSON.stringify(out));\n")


def parse(text: str, src: Source) -> Found:
    """Whole ego output -> `Found`; not found / wrong shape raises EgoError. Checked against the registry (name already filtered in the script, domain and value shape re-checked here)."""
    line = next((ln for ln in reversed((text or "").splitlines()) if ln.startswith(MARK)), "")
    if not line:      # no marked line = the script never reached the print, so the output holds no value (values are only on the marked line); keep the first line for troubleshooting
        head = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")[:120]
        raise EgoError("ego 没有给出结果(没起来 / 没开读 cookie 的开关 / 被别的任务占着)" + (f":{head}" if head else ""), "ego")
    try:
        d = json.loads(line[len(MARK):])
    except ValueError:
        raise EgoError("ego 给的结果读不懂", "ego") from None
    if not isinstance(d, dict):
        raise EgoError("ego 给的结果读不懂", "ego")
    if d.get("error"):
        raise EgoError("ego 里读 cookie 出错:" + str(d["error"])[:100].replace(str(d.get("value") or "\0"), ""), "ego")
    if d.get("ambiguous"):
        raise EgoError(f"friday 的 ego 里有 {d['ambiguous']} 个值不同的{src.name}登录 cookie(父域和子域各一个),认不准用哪个,没取", "cookie")
    if not d.get("found"):
        raise EgoError(f"friday 的 ego 里没有 {src.name} 的登录 cookie(没登录,或登到了别的号 / 别的站)", "cookie")
    value, domain = d.get("value"), str(d.get("domain") or "")
    if not isinstance(value, str) or not domain_ok(src, domain) or not value_ok(src, value):
        raise EgoError(f"找到的 {src.name} cookie 域或形状不对,没取", "shape")
    exp = d.get("expires")
    return Found(value, domain, float(exp) if isinstance(exp, (int, float)) and exp > 0 else None)


def run_real(src: Source, *, timeout: float = TIMEOUT_S) -> str:
    """Real run: the `ego-browser nodejs` script goes in via stdin, output (stdout + stderr merged) is read into memory. -> all output text (contains the value; callers only pass it to `parse`)."""
    exe = str(Path(EGO_BIN).expanduser())
    try:
        p = subprocess.run([exe, "nodejs"], input=build_script(src), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise EgoError("这台机器上没有 ego-browser", "ego") from None
    except subprocess.TimeoutExpired:
        raise EgoError(f"ego 超过 {int(timeout)} 秒没回(可能卡在授权框)", "ego") from None
    except OSError as e:
        raise EgoError(f"起不了 ego:{type(e).__name__}", "ego") from None
    return (p.stdout or "") + "\n" + (p.stderr or "")
