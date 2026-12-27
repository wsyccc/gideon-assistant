# -*- coding: utf-8 -*-
"""Thread investigation chain for the "Gideon System" bot: Qwen → Codex → Claude, escalating tier by tier.

Design decision: Qwen first, then the cloud chain (Codex, agy, Claude); every tier must use all its tools (including web search) and
may not answer "I don't know". A tier "fails" when it finds no answer or cannot pin the root cause. No order exceptions.

- Tier 1 Qwen = the Qwen tool loop in bot.py (Gideon capabilities + read-only evidence tools + network-scan data +
  web.search). Its reply passes the exit gate `qwen_escalates`: uncertain / cannot tell / asks the owner for material
  (`exhaust.is_unsure`), or a question answered without actually reading evidence (`has_evidence`: an evidence tool
  succeeded with content; gap reports / empty searches do not count) = no verifiable evidence → escalate.
  If it answered, the owner asked for a cause, and the reply says something needs fixing (`qwen_needs_fix`) → also
  escalate to the cloud to decide action=fix (a fix goes to the fixer).
- Later tiers `CLOUD` = runner.CLOUD_CHAIN (Codex → agy → Claude; Claude goes before agy until month end), a **read-only
  investigation agent** started by the runner (`tools="inspect"`):
  on the server it reads repo code / git, logs in the Gideon state dir, evidence dirs registered on the notification,
  network-scan data (`NETSEC_DIRS`) and pm2 logs, and opens screenshots directly; ⛔ never modifies files. Files whose
  names or contents look secret (`SECRET_RE` / `CONTENT_RES`) are denied one by one. For live data from Gideon read
  capabilities or **web search** (web.search) the model writes `reads` in its JSON; **code** runs them through the
  executor (enabled read capabilities only, at most `MAX_READS`) and asks again.
- Output is validated by code (`problems`): non-empty conclusion, at least one evidence item **code can verify**
  (`evcheck`: file + verbatim quote / screenshot path / quote from a proxied result; unverifiable items are dropped;
  action=fix also needs at least one file evidence item: a text quote, or the exact screenshot file registered on the
  notification with matching hash / push time and non-empty saw). Asking the owner for material = fail. If unsure it
  must list sources checked, the most likely answer and a one-step check for the owner, and this tier must have got
  real web.search results (unsure without searching → code searches once on its behalf from the port + allowlisted
  proper nouns: software / hosting-provider tables, hosting names from the ASN cache, minus device names, person names
  and token-like strings; ⛔ never the model's own words; `seed_searches`). Fail = rejected and escalated; the last
  tier gets one retry naming what is missing, then None.
- "Have the owner do it manually" is rewritten by code to `action = fix` (`MANUAL_RE`): hand to the fixer / dispatch
  a developer; ⛔ never push work onto the owner.
- Replies are assembled by code in three parts (`render`): conclusion → what happened (real evidence + most likely
  answer) → what you need to do (+ one-step check); the plainout exit gate still applies.
- No tier produced a passing result → `honest`: says what was checked and where it got stuck; ⛔ never "send me the
  original alert".

Chinese literals in this module (keyword regexes, PROMPT / RETRY / tried_text, `problems` reasons fed back into the
prompt, and reply templates such as `honest` / `render` / FIXING / OFFER) are the bot's natural-language I/O with a
Chinese-speaking family and stay Chinese by design.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from gideon.config import REPO_ROOT
from gideon.gateway import exhaust as EXH
from gideon.gateway.readtools import NETSEC_HOME
from feishu_bot.evcheck import PROOF_MARK, Checker, seen_values

#: the later tiers run by the runner; tier 1 is the Qwen tool loop in bot.py
from gideon.agents.runner import CLOUD_CHAIN as CLOUD   # the chain is defined only in runner
#: Network-scan data (read-only, server): ⛔ never the monitor dir itself (it holds the router private key)
NETSEC_DIRS = ("state", "reports", "cache")
#: Capabilities always given to the tier-1 Qwen loop (toolpick might not select them): web search for ports / ranges / software fingerprints
SEARCH_CAP = "web.search"
QWEN_TOOLS = (SEARCH_CAP,)
TIMEOUT_S = 600
MAX_READS = 4
#: State subdirs that are ⛔ never readable: agents = credential copies / throwaway CODEX_HOME; worktrees / tmp belong to other sessions
SKIP_STATE = frozenset({"agents", "worktrees", "tmp"})
#: "Do it manually / yourself" = pushing work onto the owner; code rewrites it to fix (MANUAL_RE below).
#: Secret-looking file names (PIN / token / password / cookie / private key / env): denied one by one in readable dirs, ⛔ never reach a cloud model (safety.secrets-stay-on-host)
SECRET_RE = re.compile(r"pin|token|secret|passw|cookie|cred|auth|apikey|api[_-]key|\.env|(^|[._-])env($|[._-])|envrc"
                       r"|\.(key|pem|p12|pfx|jks|keystore|ppk|gpg|asc|age|kdbx|ovpn)$|\.?(netrc|npmrc|pypirc|pgpass|htpasswd)$"
                       r"|id_(rsa|dsa|ecdsa|ed25519)|private", re.I)
#: Secret-looking file **contents** (logs / JSON have ordinary names but may carry tokens / passwords, and the agent reads raw files without scrub_for_cloud):
#: high-confidence shapes - private-key blocks, vendor API key prefixes, JWTs, Bearer headers, user:pass@ in URLs, long alphanumeric values after `password=`-style keys
#: (code like `token = os.environ[...]` does not match: no digit in the value). Matching files are denied one by one (err on the wide side).
#: Each entry = (anchor literals, regex, match on lowercased copy): no anchor in a chunk = regex skipped (a big dir is hundreds of MB; full-regex scans are too slow)
_NB = rb"(?<![A-Za-z0-9_\-])"
CONTENT_RES = (
    ((b"PRIVATE KEY-----",), re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"), False),
    ((b"sk-",), re.compile(_NB + rb"sk-[A-Za-z0-9_\-]{16,}"), False),
    ((b"gh", b"github_pat_"), re.compile(_NB + rb"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})"), False),
    ((b"xox",), re.compile(_NB + rb"xox[abprs]-[A-Za-z0-9\-]{10,}"), False),
    ((b"AKIA", b"AIza"), re.compile(_NB + rb"(?:AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{35})"), False),
    ((b"rt.",), re.compile(_NB + rb"rt\.[A-Za-z0-9_\-.]{16,}"), False),
    ((b"eyJ",), re.compile(rb"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\."), False),
    ((b"bearer",), re.compile(rb"bearer\s+[a-z0-9._\-~+/]{16,}"), True),
    ((b"://",), re.compile(rb"://[^/\s:@\"'<>]{1,64}:[^/\s@\"'<>]{6,}@"), False),
    ((b"pass", b"pwd", b"secret", b"token", b"key", b"authorization", b"cookie"),
     re.compile(rb"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization|cookie)[\"']?\s*[:=]\s*[\"']?"
                rb"(?=[^\s\"',;]{0,200}[0-9])(?=[^\s\"',;]{0,200}[a-z])[a-z0-9_\-./+=~]{12,}"), True),
    # Passwords need no digit (e.g. password=correcthorsebatterystaple): a quoted literal ≥6, or a tight `key=value` with the value up to whitespace / & / ; / EOL
    # (log / env file shape); code like `password = getpass()` or `f(password=pw)` does not match
    ((b"pass", b"pwd", b"secret"),
     re.compile(rb"(?:password|passwd|passphrase|pwd|secret)[\"']?\s*[:=]\s*[\"'][^\"'\s]{6,}[\"']"
                rb"|(?:password|passwd|passphrase|pwd|secret)=[^\s\"'&;,()\[\]{}]{8,}(?=[\s&;]|$)"), True),
)


def content_hit(buf: bytes) -> bool:
    """True if the bytes contain a secret-looking string (`CONTENT_RES`)."""
    low = buf.lower()
    for anchors, rx, lower in CONTENT_RES:
        hay = low if lower else buf
        if any(a in hay for a in anchors) and rx.search(hay):
            return True
    return False


CONTENT_MAX = 64 << 20                   # files larger than this are not scanned but denied (⛔ never bet that unscanned data has no secrets)
CONTENT_BUDGET = 2 << 30                 # total content-scan budget per readable root; over it the whole root is refused (like SCAN_CAP)
_CHUNK = 4 << 20
SCAN_CAP = 60000                         # max entries scanned per readable root; over it the whole root is refused
#: Large dirs the investigation does not need (dependencies / caches): not scanned, denied whole (⛔ unscanned but readable = credentials could leak)
SKIP_WALK = frozenset({".venv", "venv", "site-packages", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"})
#: Subdirs listed but not descended: .git/objects holds hash-named objects (names reveal nothing, large); git log needs them, so not denied.
#: Repo history is already on GitHub and secrets never enter the repo (guarded by credgate / test_no_secrets), so there is nothing to block there
NO_DESCEND = frozenset({"objects"})
#: Intent word lists below are Chinese by design (they parse the family's messages).
#: Auto-fix only when the owner asks for a cause / a fix (design decision: fix it yourself when you can); an ordinary query judged to need a fix only gets one offer line
WANTS_FIX_RE = re.compile(r"为啥|为什么|怎么回事|什么原因|咋回事|怎么又|咋又|看看|查查|查一下|怎么修|怎么办|修一下|处理")
MANUAL_RE = re.compile(r"手动|你自己|自己去|你去|你打开|你来(做|弄|发|处理)|亲自|手工")
#: Root cause not pinned and confirmation pushed back to the owner (observed Qwen replies like "probably a download / accelerator app, but you need to confirm which program");
#: system threads only (would collide with Elsa's write-confirmation questions); together with exhaust.is_unsure = `sys_unsure`
ROOT_UNSURE_RE = re.compile(r"(得|需要|要|请|麻烦)(你|您).{0,12}(确认|核实|看一眼|看一下|查一下|排查)|上机确认|没法.{0,6}(点名|确定)(是)?哪")
#: Tools that do not read evidence, so a successful call is not evidence: browsing the capability catalog (Qwen used to guess a root cause from it),
#: recording a capability gap, asking an expert (another model's opinion, not a record that was read)
META_TOOLS = frozenset({"gideon_list_all_capabilities", "gideon_catalog_detail", "report_capability_gap", "ask_expert"})
#: Qwen answered and says something is broken / needs fixing: if the owner asked for a cause → escalate to the cloud to decide action=fix (then hand to the fixer);
#: "already recovered / no fix needed" does not count
NEEDS_FIX_RE = re.compile(r"要修|需要修|得修|该修|修复|修一下|bug|故障|出错|报错|挂了|崩了|宕机|没跑|没起来|没启动|起不来|失败|坏了|停了|卡死|"
                          r"无法(连接|访问|使用|启动|打开|登录)|连不上|访问不了|打不开|不可用|用不了|不工作|超时|离线|掉线|断开|断了", re.I)
#: Contrast / new sentence / new topic: judge each segment separately, so "A recovered, but B failed to start" ⛔ does not let A's "recovered" mask B.
#: Prefer an extra cloud check over a missed fix ("failed once, retry succeeded" in one sentence still does not escalate)
_FIX_SPLIT_RE = re.compile(r"[。;；!！?？\n]|但是?|不过|可是|然而|另外|还有|同时")
NO_FIX_RE = re.compile(r"(不用|不需要|无需|没必要|不必)(你)?(修|处理|管)|已(经)?(修好|修复|恢复)|修好了|自己恢复|恢复正常|已重试成功")
#: Looks like a question (Qwen answering without any tool call = no verifiable evidence → escalate); "ok / thanks" does not escalate
ASKING_RE = re.compile(r"[吗?？]|为啥|为什么|怎么|咋|什么|啥|哪|是不是|有没有|看看|查查|查一下|分析|原因|根因|干的")
NO_TODO = "不用你做"
#: Investigation prompt for the cloud tiers; its JSON output is turned into a Chinese reply for the family (Chinese by design).

PROMPT = """你是 Gideon 系统机器人,正在 Lark 话题里跟 Alex(非技术人员)对话。像他的开发主会话一样**自己动手查**:
读日志、直接打开截图看(图片文件用看图工具打开)、读代码和 git 记录、读网络巡检数据,找到真根因再回答。
⛔ 不许只复述通知卡片上的话;⛔ 不许让 Alex 自己去手动做(需要动手修的,action 写 fix,系统会起修复会话 / 派开发);
⛔ 不许向 Alex 要材料(「请把告警原文 / 截图 / 时间发给我」):材料在下面这些目录里,自己去读。
你在 server 上,只读、不能改文件。可读目录:
{roots}
仓库在 {repo}(git log / git show / grep 读码;android 打卡代码在 services/android_checkin/)。
家庭网络巡检数据在 {netsec}(state/devices.json = 路由器设备名表(Alex 起的名字 + 租约 + ARP);state/triage-evidence/<批次>/ 取证;
state/asn-cache.json IP 归属;reports/<日期>.jsonl 每 5 分钟一轮巡检,router_connections.clients 是各设备的外连、threat_hits 是命中坏 IP 名单的连接)。
需要 Gideon 只读能力的实时数据(机器 / 网络 / HA / 日历 / 排期等)或**上网搜索**(web.search:查端口用途、IP / 网段 / 托管商、软件特征)时,
在 JSON 里写 reads(最多 {max_reads} 条),系统代你跑完把结果给你再问一次;只能用这些:
{caps}
推理要求:先用证据定「是哪台、在做什么」(设备名、端口、协议、目标数量和归属、时间规律),再推「是什么软件 / 什么原因」:
目标托管商组合、端口、周期与哪类软件(VPN 客户端测速、游戏、P2P、同步盘…)的服务器网络吻合,用 web.search 核实,说清把握有多大。

【这条话题的上下文】
{ctx}

【话题里到现在为止】
{thread}

【Alex 说】{question}
{extra}
查完只输出一个 JSON 对象,不要别的字:
{{"conclusion": "一句话白话结论(≤60 字,是什么原因 / 有没有问题;拿不准就写最可能的那个)",
  "what_happened": "白话说发生了什么,带上你真读到的证据(哪一步、截图里看到了什么、日志那句是什么意思),≤3 句,不写路径和命令",
  "evidence": [{{"file": "<真读过的文件完整路径>", "quote": "<从文件里逐字复制的一句原文>", "saw": "<白话:这句说明什么>"}},
               {{"file": "<截图完整路径>", "saw": "<图里看到什么>"}},
               {{"read": "web.search", "quote": "<系统代跑结果里逐字的一句>", "saw": "<说明什么>"}}],
  "checked": ["查过的源,一条一个(如:路由器设备表、11-13 巡检日报、web.search「UDP 8900 VPN」)"],
  "sure": true,
  "best_guess": "sure=false 时必填:最可能的答案和理由(⛔ 不许写不知道)",
  "verify": "sure=false 时必填:Alex 一步就能确认的方法(白话,如「在电脑右下角看 ExpressVPN 是不是开着」)",
  "done": "我已经做了什么(查了什么也算),一句",
  "todo_for_alex": "只有 Alex 本人能做的事(在手机上登录授权 / 花钱 / 拍板);没有就写「不用你做」",
  "action": "none 或 fix(要改配置 / 重跑 / 改代码才能好 = fix)",
  "fix_note": "action=fix 时:根因在哪、要修什么(给修复会话看,可以有路径)",
  "reads": []}}
evidence 必须是你真读到的,系统会**逐条核对**:文件要在上面的可读目录里、quote 要逐字出现在文件里(至少 6 个字,别改写、别拼接),
核不上的不算证据;要修(action=fix)至少一条文件原句 —— 截图只有是这条通知登记的那张图文件(不是目录)、内容和推送时记下的一致、推送前后拍的且写了 saw 才算;git 命令输出不能直接核,要引用就引用仓库里对应文件的原句;⛔ 不许回「无法判断 / 还没查清楚」了事:查到哪算哪,给出最可能的答案、依据和确认方法。"""
#: Rejection line appended to the prompt (code names what is missing)
RETRY = "\n【上一次的回答不合格,打回】{why}。换思路再查(读上面的数据、用 web.search 核实),按格式重答。"


@dataclass
class Answer:
    conclusion: str
    what_happened: str
    evidence: list[str] = field(default_factory=list)
    done: str = ""
    todo: str = NO_TODO
    action: str = "none"
    fix_note: str = ""
    backend: str = ""
    checked: list[str] = field(default_factory=list)
    best_guess: str = ""
    verify: str = ""
    #: Extra keys requested by the caller (`investigate(extra_keys=…)`, e.g. backlog_title / acceptance / existing for Elsa investigations), returned as is
    extra: dict = field(default_factory=dict)


def _s(v, n: int = 600) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def roots(ctx: dict | None, *, state: Path | None = None, home: Path | None = None) -> tuple[str, ...]:
    """Dirs the read-only investigation may read (dirs only, missing ones skipped): repo, state subdirs (minus SKIP_STATE), pm2 logs, network-scan data, notification evidence dirs."""
    from gideon.agents.base import state_dir
    home = home or Path.home()
    st = state or state_dir()
    out: list[str] = [str(REPO_ROOT)]
    try:
        out += sorted(str(p) for p in st.iterdir() if p.is_dir() and not p.is_symlink() and p.name not in SKIP_STATE)
    except OSError:
        pass
    pm2 = home / ".pm2" / "logs"
    if pm2.is_dir():
        out.append(str(pm2))
    nh = Path(NETSEC_HOME.replace("~", str(home), 1))
    out += [str(nh / d) for d in NETSEC_DIRS if (nh / d).is_dir() and not (nh / d).is_symlink()]
    guard = [home.resolve(), Path("/"), st.resolve()]
    for raw in _evidence(ctx):           # dirs only: a file evidence path (e.g. gideon.db) ⛔ does not open its parent (that would expose the whole state dir including agents)
        p = Path(str(raw).replace("~", str(home), 1)) if str(raw).startswith("~") else Path(str(raw))
        if not p.is_dir() or p.is_symlink():
            continue
        rp = p.resolve()
        if any(rp == g or rp in g.parents for g in guard):      # home / root / the state dir itself or their ancestors: too broad, refused
            continue
        out.append(str(p))
    seen: list[str] = []
    for r in out:
        if r not in seen:
            seen.append(r)
    return tuple(seen)


def checker(ctx: dict | None, dirs, deny) -> Checker:
    """Evidence checker for this investigation: readable dirs / denies + the notification's recorded evidence paths and push time (a screenshot counts as fix evidence only if it matches)."""
    ts = _ts((ctx or {}).get("ts"))
    own = (ctx or {}).get("evidence_paths") or ()      # ⛔ do not merge the category's current registration: an old notification never registered later screenshot files
    sha = (ctx or {}).get("evidence_sha")
    return Checker(tuple(dirs), tuple(deny), anchors=tuple(str(x) for x in own), event_ts=ts,
                   hashes={str(k): str(v) for k, v in sha.items()} if isinstance(sha, dict) else {})


def _ts(v) -> float | None:
    """Notification push time → epoch seconds (number or numeric string, in case serialization changes); unparseable / ≤0 → None."""
    try:
        t = float(v)
    except (TypeError, ValueError):
        return None
    return t if t > 0 else None


def _evidence(ctx: dict | None) -> list[str]:
    """Evidence dirs recorded on the notification ∪ those currently registered for its category (dirs added later to config/notify.toml also apply to old notifications)."""
    out = list((ctx or {}).get("evidence_paths") or ())
    try:
        from gideon import notifycat
        cat = notifycat.load().categories.get((ctx or {}).get("category") or "")
        out += [p for p in (cat.evidence_paths if cat else ()) if p not in out]
    except Exception:  # noqa: BLE001 - registry unreadable: use only what the notification recorded
        pass
    return out


#: Content-scan results cached in process as (path → size / mtime / ctime / inode, result) (ctime cannot be set by users, so a same-size overwrite with preserved mtime is still rescanned); the bot is resident, so later investigations rescan only changed files (first full scan on the server ≈30 s)
_SCANNED: dict[str, tuple[tuple[int, int, int, int], bool | None]] = {}


def content_secret(path: Path) -> bool | None:
    """File content has a secret-looking string (`CONTENT_RES`) → True; unreadable → None (caller denies). Read in overlapping chunks so nothing is missed across boundaries."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    got = _SCANNED.get(key)
    sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
    if got and got[0] == sig:
        return got[1]
    hit: bool | None = False
    tail = b""
    try:
        with open(path, "rb") as fh:
            while buf := fh.read(_CHUNK):
                if content_hit(tail + buf):
                    hit = True
                    break
                tail = buf[-512:]
    except OSError:
        hit = None
    if hit is not None:
        _SCANNED[key] = (sig, hit)
    return hit


def secret_files(dirs) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """→ (dirs that may be given, paths to deny one by one). Each dir is walked fully: secret-looking names (SECRET_RE), secret-looking
    **contents** (`CONTENT_RES`), unreadable / over-CONTENT_MAX files, symlinks and SKIP_WALK dependency dirs are denied;
    a dir with more than SCAN_CAP entries or more than CONTENT_BUDGET of content cannot be fully judged and is refused whole (⛔ never bet that unscanned data has no secrets)."""
    keep: list[str] = []
    deny: list[str] = []
    for d in dirs:
        found: list[str] = []
        stack, seen, size, ok = [Path(d)], 0, 0, True
        while stack and ok:
            cur = stack.pop()
            try:
                kids = list(cur.iterdir())
            except OSError:
                continue
            seen += len(kids)
            if seen > SCAN_CAP:
                ok = False
                break
            for k in kids:
                if k.is_symlink() or (k.is_dir() and (k.name in SKIP_WALK or SECRET_RE.search(k.name))):
                    found.append(str(k))         # links may point outside readable dirs; dependency dirs are not scanned; secret-named dirs (secrets/, creds/) whole → all denied
                elif k.is_dir():
                    if not (k.name in NO_DESCEND and cur.name == ".git"):
                        stack.append(k)
                elif SECRET_RE.search(k.name):
                    found.append(str(k))
                elif k.is_file():
                    try:
                        n = k.stat().st_size
                    except OSError:
                        n = -1
                    if n < 0 or n > CONTENT_MAX:
                        found.append(str(k))
                        continue
                    size += n
                    if size > CONTENT_BUDGET:
                        ok = False
                        break
                    if content_secret(k) is not False:
                        found.append(str(k))
        if ok:
            keep.append(d)
            deny += [f for f in found if f not in deny]
    return tuple(keep), tuple(deny)


def read_caps(reg) -> dict:
    """Read capabilities that may be proxied: enabled and kind=read. → {id: title}"""
    return {c.id: c.title for c in getattr(reg, "capabilities", ()) if c.enabled and c.kind == "read"}


def caps_text(caps: dict) -> str:
    """Proxiable capability list + each capability's usage card (escalated tiers get the cards too; ⛔ do not rely on the model to look them up)."""
    if not caps:
        return "(无)"
    from gideon import usagecards as UC
    cards = UC.block(sorted(caps))
    return "\n".join(f"- {k}:{v}" for k, v in sorted(caps.items())) + (f"\n\n{cards}" if cards else "")


def valid_reads(raw, caps: dict) -> list[tuple[str, dict]]:
    """Filter the capabilities the model asks to run: only those in caps, params must be a dict, at most MAX_READS, deduplicated."""
    out: list[tuple[str, dict]] = []
    for r in raw if isinstance(raw, list) else ():
        if not isinstance(r, dict):
            continue
        cap, params = str(r.get("cap") or ""), r.get("params") or {}
        if cap in caps and isinstance(params, dict) and (cap, params) not in out:
            out.append((cap, params))
    return out[:MAX_READS]


def _list(v, n: int = 300) -> list[str]:
    return [_s(e, n) for e in v if _s(e)] if isinstance(v, list) else []


def _ev_text(v) -> list[str]:
    """Text of an evidence item (structured items use saw + quote, not the path)."""
    return [_s(" ".join(str(e.get(k) or "") for k in ("saw", "quote")) if isinstance(e, dict) else e, 300)
            for e in (v if isinstance(v, list) else [])]


def sys_unsure(text: str) -> bool:
    """"Did not answer" for system threads: exhaust's uncertain / asks for material, or root cause not pinned and pushed back to the owner."""
    return EXH.is_unsure(text) or bool(ROOT_UNSURE_RE.search(text or ""))


def problems(data, searched: bool | None = None, check: Checker | None = None) -> list[str]:
    """Exit gate (code): → reasons for failing; empty = pass.
    searched: whether this tier actually got web.search results (None = not checked; False while unsure = tools not exhausted, reject).
    check: this investigation's evidence checker (readable dirs / denies / proxied results); None = nothing verifiable, no item counts."""
    return _gate(data, searched, check)[0]


def _gate(data, searched: bool | None, check: Checker | None) -> tuple[list[str], list[str]]:
    """→ (failure reasons, verified evidence). Evidence is verified **once** and shared by the gate and the Answer (⛔ log rotation between two checks → fix without evidence).
    The reason strings below are fed back into the Chinese prompt (RETRY), so they stay Chinese."""
    if not isinstance(data, dict):
        return ["没按格式输出 JSON"], []
    concl, what, todo = _s(data.get("conclusion"), 120), _s(data.get("what_happened")), _s(data.get("todo_for_alex"), 200)
    out = []
    if not concl:
        out.append("没有结论")
    ok, files, bad = (check or Checker(())).check(data.get("evidence"))
    if not ok:
        out.append("没有一条核得上的证据(每条写 file = 真读过的文件完整路径 + quote = 文件里逐字的原句;截图写图片路径)"
                   + (f":{';'.join(bad[:3])}" if bad else ""))
    elif (_s(data.get("action")).lower() == "fix" or MANUAL_RE.search(todo)) and not files:   # also when it will be rewritten to fix
        out.append("要修却没有一条核得上的文件证据(文件 + 逐字原句;截图要是这条通知登记的那张图、时间对得上并写 saw;只靠搜索结果 / 别处截图不能自动修)")
    if any(EXH.asks_material(x) for x in (concl, what, todo)):
        out.append("向 Alex 要材料(告警原文 / 截图 / 时间都在可读目录里,自己去读)")
    guess, verify = _s(data.get("best_guess")), _s(data.get("verify"), 300)
    unsure = data.get("sure") is False or sys_unsure(concl) or sys_unsure(what)
    if unsure:
        if not guess or EXH.is_unsure(guess):
            out.append("说拿不准却没给最可能的答案和理由")
        if not _list(data.get("checked")):
            out.append("没列查过哪些源")
        if not verify:
            out.append("没给 Alex 一步就能确认的方法")
        if searched is False:
            out.append("说拿不准却没上网查过(在 reads 里写 web.search 核实端口 / 托管商 / 软件特征)")
    return out, ok


def parse(data, backend: str = "", check: Checker | None = None) -> Answer | None:
    """Code validation (`problems` exit gate; each evidence item verified via `check`, only verified ones kept); action normalized to the enum; "owner does it manually" rewritten to fix. Fail = None."""
    why, ev = _gate(data, None, check)
    return None if why else _answer(data, backend, ev)


def _answer(data: dict, backend: str, ev: list[str], extra_keys: tuple[str, ...] = ()) -> Answer:
    """Answer that passed the exit gate → Answer (ev = the evidence verified in `_gate`; ⛔ never verified twice)."""
    concl, what = _s(data.get("conclusion"), 120), _s(data.get("what_happened"))
    todo = _s(data.get("todo_for_alex"), 200) or NO_TODO
    action = _s(data.get("action")).lower()
    action = "fix" if action == "fix" else "none"
    note = _s(data.get("fix_note"), 1500)
    if MANUAL_RE.search(todo):           # pushed onto the owner → rewritten in code: hand to the fixer / dispatch
        action, note, todo = "fix", (note or what or concl) + f"(原本想让 Alex 做:{todo})", NO_TODO
    if action == "fix" and not note:
        note = what or concl
    if action == "fix":                  # the fixer starts from code-verified quotes, not only the model's interpretation
        # PROOF_MARK ("verified evidence") is matched by elsainv / tests; Chinese by design.
        note += f"\n{PROOF_MARK}(原句代码核过在文件 / 结果里):" + ";".join(ev[:6])
    unsure = data.get("sure") is False or sys_unsure(concl) or sys_unsure(what)
    return Answer(concl, what or concl, ev, _s(data.get("done"), 200), todo, action, note, backend,
                  _list(data.get("checked"), 80), _s(data.get("best_guess"), 300) if unsure else "",
                  _s(data.get("verify"), 200) if unsure else "", {k: data[k] for k in extra_keys if data.get(k)})


def qwen_escalates(question: str, reply: str, calls: list[dict], *, unsure: bool = False) -> bool:
    """Tier-1 (Qwen tool loop) exit gate: no conclusion / unsure / asks the owner for material / question answered without a successful tool call → escalate to Codex → Claude."""
    if not (reply or "").strip() or unsure or sys_unsure(reply):
        return True
    return bool(ASKING_RE.search(question or "")) and not has_evidence(calls)


def qwen_needs_fix(question: str, reply: str) -> bool:
    """Qwen's reply passed the gate, but the owner asked for a cause / a fix and the reply says something is broken → escalate to the cloud to decide on a fix."""
    return wants_fix(question) and any(NEEDS_FIX_RE.search(seg) and not NO_FIX_RE.search(seg)
                                       for seg in _FIX_SPLIT_RE.split(reply or ""))


#: Search terms code issues on the model's behalf (allowlist): ⛔ never the model's own words, ⛔ never "any capitalized English word" (device names / person names / token
#: fragments are indistinguishable and would go to a public search engine). Only port numbers + allowlisted proper nouns: built-in software table `SOFTWARE` ∪ built-in hosting table
#: `HOSTING` ∪ hosting names from the scan ASN cache (`asn_hosting`); minus router device names, actor names / nicknames and token-like strings (`seed_vocab`). Queries are built only from these + digits + fixed words.
_PORT_RE = re.compile(r"(?:端口|port|UDP|TCP)\s*(\d{2,5})", re.I)
SOFTWARE = ("ExpressVPN", "NordVPN", "Surfshark", "ProtonVPN", "Mullvad", "WireGuard", "OpenVPN", "Tailscale", "ZeroTier",
            "Private Internet Access", "CyberGhost", "Astrill", "Steam", "Battle.net", "Blizzard", "Discord", "Zoom",
            "Microsoft Teams", "Skype", "WeChat", "Tencent", "UU", "Xunlei", "BitTorrent", "qBittorrent",
            "uTorrent", "Plex", "Jellyfin", "Spotify", "Netflix", "Dropbox", "OneDrive", "iCloud",
            "Synology", "Roblox", "Minecraft", "Fortnite", "Epic Games", "Valorant", "Riot Games", "Xbox", "PlayStation",
            "Nintendo", "Telegram", "WhatsApp", "AnyDesk", "TeamViewer", "Parsec", "RustDesk", "Speedtest", "Ookla",
            "Firewalla", "Kaspersky", "Avast", "Norton", "McAfee", "Bitdefender", "Malwarebytes", "Sonos",
            "Chromecast", "Home Assistant", "Docker", "Windows Update", "FaceTime")
HOSTING = ("GSL Networks", "M247", "Hetzner", "OVH", "DigitalOcean", "Linode", "Akamai", "Vultr", "Choopa", "Leaseweb",
           "Amazon", "AWS", "Google Cloud", "Google", "Microsoft", "Azure", "Cloudflare", "Fastly", "Zenlayer", "Datacamp",
           "CDN77", "Clouvider", "G-Core Labs", "Gcore", "NetActuate", "Latitude.sh", "Alibaba", "Aliyun", "Oracle Cloud",
           "Contabo", "Psychz", "QuadraNet", "Tencent Cloud", "Huawei Cloud", "TELUS", "Rogers", "Bell Canada")
#: Company suffixes: ASN name "GSL Networks Pty LTD, AU" → "GSL Networks"
_CORP_RE = re.compile(r"(?:[\s,]+(?:pty|ltd|limited|inc|llc|gmbh|corp|corporation|co|s\.?a|srl|bv|b\.v|ou|ag|plc|pbc|"
                      r"sas|sarl|ab|oy|kg|s\.r\.l|pte|kk)\.?)+\s*$", re.I)
_TERM_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .&-]{0,38}[A-Za-z0-9]")
#: Token / key / serial-like: long mixed alphanumeric strings, or very long strings without spaces
_TOKENISH = re.compile(r"^(?=[^ ]*\d)(?=[^ ]*[A-Za-z])[A-Za-z0-9_-]{12,}$|^[A-Za-z0-9_-]{25,}$")


def _norm(t: str) -> str:
    return re.sub(r"[^0-9a-z]", "", str(t or "").lower())


def asn_hosting(cache) -> list[str]:
    """ASN cache (written by netowner as `{ip: {"owner": "AS137409 GSLNETWORKS-AS-AP - GSL Networks Pty LTD, AU"}}`) → hosting names."""
    out: list[str] = []
    for v in cache.values() if isinstance(cache, dict) else ():
        own = str(v.get("owner") or "") if isinstance(v, dict) else ""
        if " - " not in own:
            continue
        handle, raw = own.split(" - ", 1)
        raw = re.sub(r",\s*[A-Z]{2}$", "", raw.strip())
        org = _CORP_RE.sub("", raw).strip(" ,.")
        corp = org != raw.strip(" ,.")
        if "," in org:                   # for "IDC, China Telecommunications" style names take the second half
            org = _CORP_RE.sub("", org.rsplit(",", 1)[1]).strip(" ,.")
        words = [w for w in re.split(r"[\s.&'\-]+", org) if w]
        tags = {_norm(w) for w in re.split(r"[\s\-]+", handle.split(" ", 1)[-1]) if w}
        # skip ASes registered by individuals ("John Smith, US"): require a company suffix, or a name word that is the AS handle itself
        if not (corp or any(_norm(w) in tags for w in words)) or any(_TOKENISH.match(w) for w in words):
            continue
        if _TERM_OK.fullmatch(org) and org not in out:
            out.append(org)
    return out


def _netsec_json(home: Path | None, name: str):
    try:
        return json.loads((Path(NETSEC_HOME.replace("~", str(home or Path.home()), 1)) / "state" / name).read_text())
    except (OSError, ValueError):
        return None


def deny_names(home: Path | None = None, reg=None) -> set[str] | None:
    """Names that must never enter a query (normalized): router device-table name / dhcp_name and each ≥3-char word in them, actor id / name / aliases.
    Device table or actors unreadable = None (cannot strip device / person names; caller fails closed)."""
    deny: set[str] = set()

    def add(name) -> None:
        n = str(name or "")
        deny.add(_norm(n))
        deny.update(_norm(w) for w in re.split(r"[\s_.'\-]+", n) if len(_norm(w)) >= 3)
    table = _netsec_json(home, "devices.json")
    by_ip = table.get("by_ip") if isinstance(table, dict) else None
    if not isinstance(by_ip, dict):
        return None
    for d in by_ip.values():
        if isinstance(d, dict):
            add(d.get("name"))
            add(d.get("dhcp_name"))
    if reg is None:
        from gideon import config as C
        try:
            reg = C.load(check_handlers=False)
        except (OSError, ValueError, KeyError):     # ConfigError / TOML parse errors are ValueError; registry unreadable = cannot strip person names, fail closed
            return None
    for a in getattr(reg, "actors", ()) or ():
        for n in (a.id, a.name, *a.aliases):
            add(n)
    deny.discard("")
    return deny


def seed_vocab(home: Path | None = None, reg=None) -> tuple[str, ...]:
    """Search allowlist: SOFTWARE ∪ HOSTING ∪ ASN-cache hosting names, minus device names / person names / token-like strings (a hit on the whole name or any word drops it); device table / actors unreadable = empty. Longest first ("Google Cloud" before "Google")."""
    deny = deny_names(home, reg)
    if deny is None:                     # device table / actors unreadable: cannot strip device / person names → no proper nouns, search the port only
        return ()
    out: list[str] = []
    for t in (*SOFTWARE, *HOSTING, *asn_hosting(_netsec_json(home, "asn-cache.json"))):
        parts = [w for w in re.split(r"[\s_.&'\-]+", t) if w]
        words = {_norm(w) for w in parts} | {_norm(t)}
        if not _TERM_OK.fullmatch(t) or any(_TOKENISH.match(w) for w in (t, *parts)) or words & deny:     # drop a multi-word name if any word is a device / person name
            continue
        if _norm(t) not in {_norm(o) for o in out}:
            out.append(t)
    return tuple(sorted(out, key=len, reverse=True))


def find_terms(text: str, vocab) -> list[str]:
    """Allowlisted proper nouns found in text (word boundaries, case-insensitive), in order of appearance, using the allowlist spelling; spans taken by longer terms are not matched again by shorter ones."""
    hits: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for t in sorted(vocab, key=len, reverse=True):
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", text or "", re.I):
            if any(m.start() < b and a < m.end() for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            hits.append((m.start(), t))
    return list(dict.fromkeys(t for _, t in sorted(hits)))


def seed_searches(data, vocab=None) -> list[tuple[str, dict]]:
    """web.search queries code builds for the model (at most 2): (1) allowlisted proper nouns (software) in the best guess + port; (2) port in the evidence + allowlisted proper nouns (hosting).
    `vocab` omitted = `seed_vocab()` (reads the local device table / ASN cache / actors)."""
    if not isinstance(data, dict):
        return []
    guess = " ".join([_s(data.get("best_guess")), _s(data.get("conclusion"))])
    text = " ".join([_s(data.get("what_happened")), " ".join(_ev_text(data.get("evidence"))), guess])
    ports = list(dict.fromkeys(_PORT_RE.findall(text)))[:2]
    if not ports:
        return []
    vocab = seed_vocab() if vocab is None else vocab
    out: list[tuple[str, dict]] = []
    g = find_terms(guess, vocab)[:4]
    if g:
        out.append((SEARCH_CAP, {"query": f"{' '.join(g)} UDP port {' '.join(ports)}"[:300]}))
    out.append((SEARCH_CAP, {"query": f"UDP port {' '.join(ports)} {' '.join(find_terms(text, vocab)[:4])} software"[:300]}))
    return out[:MAX_READS]


FIX_VERDICT = "像是要修:核实根因,确实要修就 action=fix 并写 fix_note"


def tried_text(reply: str, calls: list[dict], verdict: str = "不合格,要升级") -> str:
    """Prompt section for the cloud tiers: what the previous tier checked and answered; verdict = why it escalated (Qwen says a fix is needed → `FIX_VERDICT`). Chinese by design (part of the prompt)."""
    used = []
    for c in calls or ():
        item = f"{c.get('capability')}({c.get('status')})"
        if item not in used:
            used.append(item)
    return (f"\n【前一档(本地模型)已查过】{'、'.join(used[:20]) or '一个工具都没调'}\n"
            f"【前一档的回答({verdict})】{_s(reply, 1200)}\n")


#: User-facing reply fragments below are Chinese by design.
UNVERIFIED = "(这条没读到可核对的记录,是按话题内容推断的)"


def _filled(v) -> bool:
    """Whether returned data has content: empty str / list / dict / None = no; for results-keyed data (web.search etc.) only results counts."""
    if isinstance(v, dict):
        return _filled(v["results"]) if "results" in v else any(_filled(x) for x in v.values())
    if isinstance(v, (list, tuple)):
        return any(_filled(x) for x in v)
    if isinstance(v, str):
        return bool(v.strip())
    return v is not None


def evidence_call(c: dict) -> bool:
    """Whether this call actually read evidence: an evidence tool succeeded and returned content.
    Read-only evidence tools (file read / read-only command, status=ok) use the agent's has_content; executor capabilities (status=succeeded) use the receipt result;
    catalog browsing / gap reports / ask-expert (`META_TOOLS`), empty search results, and failed / denied / pending-confirmation calls do not count."""
    if c.get("capability") in META_TOOLS:
        return False
    if c.get("status") == "ok":
        return c.get("has_content") is True
    if c.get("status") == "succeeded":
        res = c.get("result")
        return isinstance(res, dict) and _filled((res.get("receipt") or {}).get("result"))
    return False


def has_evidence(calls: list[dict]) -> bool:
    """Actually read evidence (`evidence_call`): catalog browsing / gap reports / empty searches do not count."""
    return any(evidence_call(c) for c in calls or ())


def honest(reply: str, calls: list[dict]) -> str:
    """No tier passed: say honestly what was checked and where it got stuck; ⛔ never ask the owner for material. (User-facing text, Chinese by design.)"""
    n = sum(1 for c in calls or () if c.get("status") in ("ok", "succeeded"))
    return ("结论:这次三个模型轮流查了,还是没定下根因,我不编结论。\n"
            f"发生了什么:读了 {n} 份记录 / 数据,没找到能说明原因的证据;已有的线索都在上面这个话题里。\n"
            "要你做什么:不用你做,过几分钟再问我一次我会换个思路重查。")


FIXING = "我自己起一个修复程序去修,不用你管,修完在这里回你。"     # ⛔ never say "fix session": the owner reads it as the main session
OFFER = "要我动手修就点下面卡上的「确认」。"


def wants_action(question: str) -> bool:
    """The owner asks the system to **do** something (restart / set / delete…) rather than asking for a cause: skip the read-only
    investigation and use the Qwen tool loop + write-confirmation flow (the investigation tier has no write access and would swallow the action)."""
    from feishu_bot import sysbot
    return sysbot.is_plan_question(question) and not wants_fix(question)


def wants_fix(question: str) -> bool:
    """The owner asks for a cause / a fix (→ fix directly when judged necessary); ordinary queries never act automatically."""
    return bool(WANTS_FIX_RE.search(question or ""))


def render(a: Answer, auto_fix: bool = True) -> str:
    """Three parts: conclusion → what happened (evidence + best guess) + what I did → what you need to do (+ one-step check).
    action=fix: say "fixing now" only when auto_fix will really run, otherwise just offer "reply 'fix'". (User-facing text, Chinese by design.)"""
    lines = [f"结论:{a.conclusion}", f"发生了什么:{a.what_happened}"]
    if a.best_guess:
        lines.append(f"最可能:{a.best_guess}")
    if a.done:
        lines.append(f"我已做的:{a.done}")
    todo = a.todo
    if a.verify:
        todo = f"{todo};想确认的话:{a.verify}" if todo != NO_TODO else f"不用你做;想确认的话:{a.verify}"
    if a.action == "fix":
        lines.append(f"要你做什么:{todo},{FIXING if auto_fix else OFFER}")
    else:
        lines.append(f"要你做什么:{todo}")
    from feishu_bot.fixsession import wording
    return wording("\n".join(lines))


def investigate(ctx: dict | None, ctx_text: str, thread_text: str, question: str, *, reg, read_fn=None,
                run=None, root_dirs: tuple[str, ...] | None = None, tried: str = "", vocab=None,
                persona: str = "", extra_keys: tuple[str, ...] = ()) -> Answer | None:
    """Later tiers: the cloud chain's read-only investigation (tier 1 Qwen lives in bot.py; `tried` = what it checked and answered). Runs as graph `read-loop` (`readflow`).
    Requested capabilities are proxied once and the model is asked again; a tier failing the exit gate (`problems`) is rejected and escalated (with its reasons);
    the last tier gets one retry naming what is missing; all fail = None (caller uses `honest`).
    persona: replaces the first prompt line ("You are the Gideon system bot…", used by Elsa investigations); extra_keys: extra answer keys returned as is."""
    from gideon.agents.runner import AgentTask, run_agent
    run = run or run_agent
    caps = read_caps(reg)
    dirs, deny = secret_files(root_dirs if root_dirs is not None else roots(ctx))
    base = PROMPT.format(roots="\n".join(f"- {d}" for d in dirs), repo=REPO_ROOT, max_reads=MAX_READS, netsec=NETSEC_HOME,
                         caps=caps_text(caps),
                         ctx=ctx_text[:8000], thread=thread_text[:8000], question=question[:600], extra=tried[:3000])
    if persona:
        base = persona.rstrip("\n") + "\n" + base.split("\n", 1)[1]
    task = AgentTask(name="sysbot-agent", prompt=scrubbed(base), expect="json", required_keys=("conclusion", "evidence"),
                     tools="inspect", add_dirs=dirs, deny_paths=deny, timeout_sec=TIMEOUT_S, tier="review", max_claude_attempts=3)
    chk = checker(ctx, dirs, deny)       # evidence check: only the readable dirs / proxied results actually given this time; screenshots must match the notification's evidence / time
    hits: list[int] = []
    rf = None
    if read_fn is not None:
        def rf(cap, params):             # record whether web.search really returned results (failed / empty runs do not count as searched)
            out = read_fn(cap, params)
            if cap == SEARCH_CAP and isinstance(out, dict) and out.get("results"):
                hits.append(1)
            return out
    from gideon.agents.runner import active_chain

    from feishu_bot import readflow
    # the order as of now (claude before agy until month end): escalate by it
    return readflow.run(SysReading(task, base, active_chain(CLOUD), run, caps=caps, reg=reg, rf=rf, hits=hits, chk=chk, vocab=vocab,
                                   extra_keys=extra_keys))


@dataclass
class SysReading:
    """Hooks of the system-thread investigation on the "read + escalate" subgraph (`readflow`): each tier proxies one round as the model asks; unsure without searching = code searches once;
    failing the exit gate is rejected and escalated (with reasons), the last tier is rejected once more."""
    task: object
    base: str
    chain: tuple
    run: object
    caps: dict
    reg: object
    rf: object                  # proxy runner with bookkeeping; None = cannot proxy
    hits: list                  # times web.search really returned results in this tier
    chk: Checker
    vocab: object = None        # seeded-search allowlist; read once per investigation
    extra_keys: tuple = ()
    retry_last = True

    @property
    def rounds(self) -> int:
        return 0 if self.rf is None else 1

    def prepare(self, why: list):
        return self.task if not why else replace(self.task, prompt=scrubbed(self.base + RETRY.format(why=";".join(why))))

    def fresh(self) -> None:
        self.hits.clear()
        self.chk.reads.clear()      # escalation / rejection rebuilds the prompt from base: earlier proxied results are not shown, so they cannot be evidence

    def wants(self, data: dict, rnd: int, done: list) -> list:
        return valid_reads(data.get("reads"), self.caps)

    def attach(self, task, reads: list, rnd: int):
        return _with_reads(task, task.prompt, reads, self.rf, self.chk.reads), []   # the seeded-search round continues this prompt: earlier proxied results are kept

    def judge(self, s: dict) -> dict:
        data = s["data"]
        searched = bool(self.hits) if SEARCH_CAP in self.caps else None
        why, ev = _gate(data, searched, self.chk)
        if not s["seeded"] and searched is False and why and self.rf is not None:
            if self.vocab is None:
                self.vocab = seed_vocab(reg=self.reg)   # search allowlist (device table / ASN cache / actors)
            # unsure without searching (models say "needs online verification" but write no reads) → code searches for it and feeds results back to the same tier
            if seeds := seed_searches(data, self.vocab):
                return {"verdict": "seed", "reads": seeds}
        if why:
            return {"verdict": "rejected", "why": why}
        return {"verdict": "accepted", "out": _answer(data, self.chain[s["here"]], ev, self.extra_keys)}


def scrubbed(prompt: str) -> str:
    """Redact (tokens / passwords / keys) before sending to Codex / Claude; same scrubber as the cloud fallback."""
    from gideon.agents.high import scrub_for_cloud
    return scrub_for_cloud(prompt)


#: Max chars of proxied results placed into the prompt
READS_MAX = 12000


def _seen_results(got: list[dict], raw: str) -> list[tuple[str, str]]:
    """For each **successful** proxied result, the part visible to the model within `raw[:READS_MAX]` (what was actually put in the prompt) → [(capability, redacted slice)].
    Cut by serialized position (⛔ never search the whole blob: the same text may appear in another capability's result / params); params / errors / failed receipts do not count."""
    out, pos = [], 1                     # json.dumps(list) = "[" + ", ".join(items) + "]"
    for g in got:
        ij = json.dumps(g, ensure_ascii=False, default=str)
        r = g.get("result")
        ok = "error" not in g and not (isinstance(r, dict) and ("error" in r or r.get("status") in ("failed", "error", "unknown")))
        if ok:
            rj = json.dumps(r, ensure_ascii=False, default=str)
            at = pos + len(ij) - 1 - len(rj)          # "result" is the last key of each item: …"result": <rj>}
            if raw[at:at + len(rj)] == rj and at < READS_MAX:
                from gideon.agents.high import scrub_for_cloud
                vals = seen_values(r, raw, at, READS_MAX)  # only visible **values** count (cut by position, truncated ones keep their prefix): keys / structure do not
                out.append((g["cap"], "\x00".join(scrub_for_cloud(v) for v in vals)))      # \x00-separated: a quote cannot span two values
        pos += len(ij) + 2
    return out


def _with_reads(task, prompt: str, reads, read_fn, sink: list | None = None):
    got = []
    for cap, params in reads:
        try:
            got.append({"cap": cap, "params": params, "result": read_fn(cap, params)})
        except Exception as e:  # noqa: BLE001 - report proxy failures to the model as is, never invent
            got.append({"cap": cap, "params": params, "error": f"{type(e).__name__}: {str(e)[:200]}"})
    from gideon.agents.high import scrub_for_cloud
    raw = json.dumps(got, ensure_ascii=False, default=str)
    blob = scrub_for_cloud(raw[:READS_MAX])
    if sink is not None:                 # for the evidence checker: a "read" quote must be in this capability's **successful**, model-visible result
        sink += _seen_results(got, raw)
    return replace(task, prompt=prompt.replace(
        "\n查完只输出", f"\n【系统已代跑的只读能力结果】\n{blob}\n(不要再写 reads)\n\n查完只输出", 1))
