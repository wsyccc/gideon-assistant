# -*- coding: utf-8 -*-
"""Elsa notification thread: root cause + backlog filing.
Replays a real case: Elsa pushed "empty email (no sender/subject/body)" (gmail-watch, root om_x100b0000000000000000000000008a2f);
the owner said in the thread "research the root cause and file a backlog item", and Elsa answered that the cause was
unclear -- the real cause was in watch.log ("UID 28512:pushed -- empty email") + imapfetch._fetch_raw returning b"" when
FETCH returned [None] (the mail was archived before fetching). Fixtures: temp repo / state dir (old _fetch_raw + real
log lines), fake runner / executor / Feishu; no network, no real model. User messages and replies are Chinese by design."""
from __future__ import annotations

import dataclasses
import functools
import importlib
import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from feishu_bot import bot as B
from feishu_bot import elsainv as EI
from feishu_bot import sysagent as SA
from gideon.agents.base import AgentResult
from gideon.config import Principal
from gideon.core.executor import Outcome
from gideon.core.store import Receipt

_tb = importlib.import_module("feishu_bot.test_bot")
FakeFs, ev = _tb.FakeFs, _tb.ev
SAM = "ou_sam"
ROOT = "om_root"
Q = "研究一下根因然后写排期"
# Fake clock: candidates only include items done within RECENT_DONE_DAYS; hard-coded fixture dates compared with the
# real clock would be a time bomb. Everything going through EI.handle injects now=NOW; item `updated` defaults relative to NOW.
NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)

OLD_FETCH = '''def _fetch_raw(c, uid: int, part: str) -> bytes:
    typ, data = c.uid("FETCH", str(uid), f"(BODY.PEEK[{part}])")
    if typ != "OK":
        raise MailError(f"FETCH {uid} 失败")
    for d in data:
        if isinstance(d, tuple) and len(d) > 1:
            return d[1]
    return b""
'''
LOG = ("上一轮还在跑,本轮跳过\nUID 28510:pushed —— ExampleBroker 入金通知(→ alex;info)\nUID 28511:skipped_ad —— Elementor 黑五促销\n"
       "UID 28512:pushed —— 空邮件（无发件人/主题/正文）(→ alex;info)\nUID 28521:pushed —— McDonald's 手机订单收据 10.52 加元(→ alex;info)\n")
CTX = {"category": "gmail", "expert": "gideon-dev", "bot": "elsa", "to": "alex", "title": "空邮件（无发件人/主题/正文）",
       "service": "gmail-watch", "evidence": "", "ts": 1794936749, "evidence_paths": [],
       "body": "结论:收到一封空邮件,发件人、主题、正文全是空的,判断不了是谁发的、想干嘛。\n发生了什么:邮箱里进来一封邮件,但里面什么内容都没有。\n要你做什么:不用你做。"}
SECRET = "hunter2Secret99xyz"


@pytest.fixture
def reg():
    from gideon.config import registry
    r = registry()
    base = tuple(x for x in r.principals if x.kind != "feishu")
    return dataclasses.replace(r, principals=base + (Principal("feishu", _tb.ALEX, "alex"), Principal("feishu", SAM, "sam")))


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Temp repo (old imapfetch) + state dir (real log lines + two secret files) + service registry."""
    repo, gm = tmp_path / "repo", tmp_path / "state" / "gmail"
    (repo / "services" / "gmail_watch").mkdir(parents=True)
    gm.mkdir(parents=True)
    (repo / "services" / "gmail_watch" / "imapfetch.py").write_text("# imapfetch (old version)\n\n" + OLD_FETCH)
    (repo / "services" / "gmail_watch" / "watch.py").write_text("from imapfetch import fetch_headers\n\ndef run():\n    pass\n")
    (repo / "services" / "gmail_watch" / "test_watch.py").write_text("def test_x():\n    pass\n")
    (gm / "watch.log").write_text(LOG)
    (gm / "token.json").write_text(json.dumps({"refresh": SECRET}))                     # secret-like name
    (gm / "debug.log").write_text(f"空邮件（无发件人/主题/正文）\nlogin password={SECRET}\n")   # secret-like content (ordinary name, also matches the title)
    monkeypatch.setattr(EI, "REPO_ROOT", repo)
    svc = SimpleNamespace(id="gmail-watch", log=str(gm / "watch.log"), command="bin/gideon-python services/gmail_watch/watch.py", script="")
    ctx = dict(CTX, evidence_paths=[str(gm / "debug.log")])
    st = tmp_path / "bot"
    st.mkdir()
    (st / "notify_ctx.json").write_text(json.dumps({ROOT: ctx}))
    return SimpleNamespace(repo=repo, gm=gm, svc=svc, ctx=ctx, st=st, dirs=(str(repo), str(gm)),
                           imap=repo / "services" / "gmail_watch" / "imapfetch.py", log=gm / "watch.log")


def good(w, **kw):
    return {"conclusion": "信在拉取前已被归档,FETCH 空被当空信推了", "what_happened": "这封信 SEARCH 到之后被归档,拉信时拿到空的,代码把空当成一封空信去推。",
            "evidence": [{"file": str(w.log), "quote": "UID 28512:pushed —— 空邮件（无发件人/主题/正文）", "saw": "这封被当空信推了"},
                         {"file": str(w.imap), "quote": "if isinstance(d, tuple) and len(d) > 1:", "saw": "FETCH 回 [None] 时没有 tuple"},
                         {"file": str(w.imap), "quote": 'return b""', "saw": "拿不到就返回空串"}],
            "checked": ["watch.log", "imapfetch.py"], "sure": True, "action": "fix",
            "fix_note": "imapfetch._fetch_raw 遇 FETCH 回 [None] 返回 b\"\",下游当空信推送;要区分信已不在",
            "backlog_title": "gmail-watch 把拉取前已归档的信当空邮件推送", "acceptance": "FETCH 回 [None] 不推;server 回放 UID 28512 不推",
            "existing": "", "todo_for_alex": "不用你做", **kw}


class BlEx:
    """Fake executor: backlog.add / note / queue.add record receipts; same request id replays the receipt (idempotency)."""

    def __init__(self, status=None):
        self.calls, self.rec, self.status, self.n = [], {}, status or {}, 0

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, dict(args), principal_kind, principal_id, request_id))
        if request_id and request_id in self.rec:
            return self.rec[request_id]
        if cid == "backlog.add":
            self.n += 1
            res = {"id": f"bl-{self.n:08x}", "title": args["title"], "auto": args.get("auto")}
        elif cid == "backlog.note":
            res = {"id": args["id"], "status": "open", "verb": "note"}
        else:
            res = {"ok": True}
        st = self.status.get(cid, "succeeded")
        if isinstance(st, list):                       # n-th new request id gets the n-th status; when exhausted = succeeded
            st = st.pop(0) if st else "succeeded"
        out = Outcome(st, cid, "", receipt=Receipt(request_id or "", cid, "write", args, principal_kind, principal_id, st, "", "", result=res))
        if request_id:
            self.rec[request_id] = out
        return out

    def caps(self):
        return [c[0] for c in self.calls]


class Bl:
    def __init__(self, *items):
        self.list = list(items)

    def items(self):
        return self.list


def item(i, title, status="open", notes="", updated=NOW.isoformat()):
    return SimpleNamespace(id=i, title=title, status=status, notes=notes, updated=updated)


def runner(qwen, seen):
    def run(task, chain=None):
        seen.append((task, chain))
        if qwen is None:
            return AgentResult(ok=False)
        return AgentResult(ok=True, backend=chain[0], data=qwen)
    return run


def go(w, reg, *, qwen=None, inv=None, bl=None, ex=None, text=Q, sender=_tb.ALEX, seen=None, mid="om_1", fs=None):
    """Go through bot.handle_event -> elsainv.handle (fake runner / investigate / registry / readable roots injected)."""
    seen = [] if seen is None else seen
    ex, bl, fs = ex or BlEx(), bl or Bl(), fs or FakeFs()
    called = []

    def inv_fn(*a, **k):
        called.append(1)
        return EI.handle(*a, **k, run=runner(qwen, seen), investigate=inv or (lambda *a, **k: None), root_dirs=w.dirs,
                         services=[w.svc], now=NOW)
    B.ELSA_INV = inv_fn
    tag = B.handle_event(ev(text, mid=mid, sender=sender), fs=fs, reg=reg, executor=ex, llm_factory=lambda: _tb.FakeLlm({"content": "好的"}),
                         state=w.st, backlog_factory=lambda: bl)
    return tag, fs, ex, seen, called


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    monkeypatch.setattr(B, "ELSA_INV", B.ELSA_INV)


# ---------------------------------------------------------------- trigger


@pytest.mark.parametrize("text", [Q, "为啥推了个空邮件", "查一下原因", "这个写个排期", "怎么又推空的", "研究下"])
def test_trigger_words_for_alex_in_notify_thread(text):
    # Removing trigger words / only accepting "fix" -> red: a root-cause request would fall through to normal chat
    assert EI.wants(text, CTX, "alex")


@pytest.mark.parametrize("text,ctx,actor", [(Q, CTX, "sam"), (Q, None, "alex"), ("为什么这么贵", CTX, "alex"),
                                            ("不用查了,别建排期", CTX, "alex"), ("好的谢谢", CTX, "alex")])
def test_no_trigger(text, ctx, actor):
    # Removing owner-only / notification-thread-only / negation / "why needs a problem word" -> red
    assert not EI.wants(text, ctx, actor)


# ---------------------------------------------------------------- replay: gmail empty-email thread


def test_replay_gmail_empty_mail_qwen_finds_root_cause_and_files_backlog(world, reg):
    # Real-case replay: the Qwen tier reads the pre-fetched watch.log excerpt + imapfetch code and finds "archived before
    # fetch, empty FETCH pushed as empty mail"; evidence verified -> backlog.add (auto) + queue.add, reply has id + file:line.
    # Removing filing / queueing / file:line in the detail line -> red
    tag, fs, ex, seen, called = go(world, reg, qwen=good(world))
    assert tag == "elsa-investigate" and called
    assert ex.caps() == ["backlog.add", "queue.add"]
    add = ex.calls[0][1]
    assert add["auto"] is True and add["kind"] == "bug" and "拉取前已归档" in add["title"]
    assert f"{EI.TAG} {ROOT}" in add["notes"] and "UID 28512:pushed" in add["notes"] and "研究一下根因" in add["notes"]
    assert ex.calls[0][2:4] == ("feishu", _tb.ALEX) and ex.calls[0][4].startswith("ei-")
    ack, reply = fs.replies[-2][1], fs.replies[-1][1]
    assert ack == B.INV_ACK
    assert "bl-00000001" in reply and "派活器" in reply and "拉取前已被归档" in reply
    assert re.search(r"watch\.log:4「UID 28512:pushed", reply), reply
    assert re.search(r"imapfetch\.py:\d+「", reply), reply
    task, chain = seen[0]
    assert chain == ("qwen",) and "4| UID 28512:pushed" in task.prompt and "7|     for d in data:" in task.prompt


def test_qwen_material_skips_secret_files_and_tests(world, reg):
    # Secrets never leave the host (the local-model machine counts as another host): secret-like names / contents and
    # test files are excluded from pre-read material. Removing readable()'s secret check -> red (debug.log matches the title)
    _, _, _, seen, _ = go(world, reg, qwen=good(world))
    p = seen[0][0].prompt
    assert SECRET not in p and "debug.log =====" not in p and "token.json" not in p and "test_watch" not in p
    assert "watch.log =====" in p and "imapfetch.py =====" in p


def test_unverifiable_qwen_escalates_to_cloud_with_persona(world, reg):
    # Qwen evidence fails verification -> escalate to Codex -> Claude (sysagent.investigate with Elsa persona + extra keys +
    # pre-selected sources + candidates). Removing the Qwen tier's _gate (invented evidence passes) -> red
    bad = good(world, evidence=[{"file": str(world.log), "quote": "IMAP 连接被拒绝了很多次", "saw": "编的"}])
    got = []

    def inv(ctx, ctx_text, thread, q, **kw):
        got.append((ctx_text, kw))
        return SA.Answer("信在拉取前已被归档", "拉信时信已不在", [f"{world.log}「UID 28512:pushed —— 空邮件」:被推了"], action="fix",
                         fix_note="改 _fetch_raw", backend="codex", extra={"backlog_title": "gmail 空信"})
    tag, fs, ex, _, _ = go(world, reg, qwen=bad, inv=inv)
    ctx_text, kw = got[0]
    assert kw["persona"] == EI.PERSONA and kw["extra_keys"] == EI.EXTRA_KEYS and kw["root_dirs"] == world.dirs
    assert "【预选来源】" in ctx_text and str(world.log) in ctx_text and "imapfetch.py" in ctx_text and "existing" in ctx_text
    assert "核得上的证据" in kw["tried"]
    assert ex.caps() == ["backlog.add", "queue.add"] and ex.calls[0][1]["title"] == "gmail 空信"


def test_unsure_qwen_escalates(world, reg):
    # Unsure root cause escalates in model order: Qwen sure=false escalates even with evidence. Removing the unsure check -> red
    got = []
    tag, *_ = go(world, reg, qwen=good(world, sure=False, best_guess="可能是归档", verify="看看收件箱"),
                 inv=lambda *a, **k: got.append(1))
    assert got and tag == "elsa-investigate"


def test_cloud_tier_denies_secrets_and_scrubs_prompt(world, reg):
    # Cloud tier via real sysagent.investigate (fake runner): secret files denied one by one, no secret text in the prompt,
    # Elsa persona replaces the system-bot one. Removing secret_files / deny -> red
    tasks = []

    def cloud(task, chain=None):
        tasks.append(task)
        return AgentResult(ok=True, backend=chain[0], data=good(world))
    inv = functools.partial(SA.investigate, run=cloud)
    tag, fs, ex, _, _ = go(world, reg, qwen=None, inv=inv)
    t = tasks[0]
    assert str(world.gm / "token.json") in t.deny_paths and str(world.gm / "debug.log") in t.deny_paths
    assert SECRET not in t.prompt and t.prompt.startswith("你是 Elsa") and "你是 Gideon 系统机器人" not in t.prompt
    assert t.tools == "inspect" and "backlog_title" in t.prompt
    assert ex.caps() == ["backlog.add", "queue.add"] and "bl-00000001" in fs.replies[-1][1]


# ---------------------------------------------------------------- dedupe / replay / unknown


def test_existing_item_gets_note_not_new(world, reg):
    # Model names an item for the same issue among candidates -> backlog.note, no new item. Removing the existing branch -> red
    bl = Bl(item("bl-db6a6120", "gmail-watch 把「拉信时信已不在」当成空邮件推送", status="done"))
    tag, fs, ex, seen, _ = go(world, reg, qwen=good(world, action="none", existing="bl-db6a6120"), bl=bl)
    assert ex.caps() == ["backlog.note"] and ex.calls[0][1]["id"] == "bl-db6a6120"
    assert "bl-db6a6120" in fs.replies[-1][1] and "已完成" in fs.replies[-1][1]
    assert "bl-db6a6120(done)" in seen[0][0].prompt          # candidates are in the prompt


def test_fixture_clock_is_pinned_not_real_time(world, reg, monkeypatch):
    # Time-bomb guard: move elsainv's real clock to 2099; done items via go() must still be candidates (note, no new item).
    # Dropping now=NOW from go() / fixtures -> red immediately instead of after RECENT_DONE_DAYS of real time
    class FarFuture(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 1, 1, tzinfo=tz or timezone.utc)
    monkeypatch.setattr(EI, "datetime", FarFuture)
    bl = Bl(item("bl-db6a6120", "gmail-watch 把「拉信时信已不在」当成空邮件推送", status="done"))
    _, _, ex, seen, _ = go(world, reg, qwen=good(world, action="none", existing="bl-db6a6120"), bl=bl)
    assert ex.caps() == ["backlog.note"] and "bl-db6a6120(done)" in seen[0][0].prompt


def test_existing_outside_candidates_is_ignored(world, reg):
    # Model invents an id not among candidates -> ignored, file new. Noting whenever existing is set -> red
    tag, fs, ex, _, _ = go(world, reg, qwen=good(world, existing="bl-deadbeef"))
    assert ex.caps() == ["backlog.add", "queue.add"]


def test_done_item_but_still_broken_creates_new_with_link(world, reg):
    # Same issue's item is done but needs fixing again (recurrence) -> file new and point to it; noting the done item -> red
    bl = Bl(item("bl-db6a6120", "gmail-watch 空邮件", status="done"))
    _, _, ex, _, _ = go(world, reg, qwen=good(world, existing="bl-db6a6120"), bl=bl)
    assert ex.caps() == ["backlog.add", "queue.add"] and "Related done backlog item: bl-db6a6120" in ex.calls[0][1]["notes"]


def test_same_thread_twice_does_not_create_second(world, reg):
    # Asking to file again in the same thread -> return the original id, no executor write. Removing the thread record -> red
    ex = BlEx()
    go(world, reg, qwen=good(world), ex=ex)
    _, fs, ex2, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_2")
    assert ex.caps() == ["backlog.add", "queue.add"] and "bl-00000001" in fs.replies[-1][1] and "不重复" in fs.replies[-1][1]


def test_unknown_add_is_reported_and_not_retried(world, reg):
    # backlog.add unknown -> say so, do not queue, do not retry with a new id; no filing on the next message either. Treating unknown as success -> red
    ex = BlEx(status={"backlog.add": "unknown"})
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex)
    assert ex.caps() == ["backlog.add"] and "结果不明" in fs.replies[-1][1]
    go(world, reg, qwen=good(world), ex=ex, mid="om_2")
    assert ex.caps() == ["backlog.add"]


def test_risky_is_filed_without_queue(world, reg):
    # Authorization / spending (ops.risky_text) -> filed, not queued, auto=False. Removing the risky check -> red
    _, fs, ex, _, _ = go(world, reg, qwen=good(world, backlog_title="gmail-watch 要重新 OAuth 登录授权"))
    assert ex.caps() == ["backlog.add"] and ex.calls[0][1]["auto"] is False and "授权" in fs.replies[-1][1]


def test_no_fix_no_existing_files_nothing(world, reg):
    # No fix needed and no related item -> do not file, reply says so. Filing unconditionally -> red
    _, fs, ex, _, _ = go(world, reg, qwen=good(world, action="none", existing=""))
    assert ex.caps() == [] and "没建排期" in fs.replies[-1][1]


def test_all_tiers_fail_is_honest_and_files_nothing(world, reg):
    # No tier acceptable -> report what was read, never "not figured out", never ask for material, no filing. Forwarding Qwen's text -> red
    _, fs, ex, _, _ = go(world, reg, qwen=None, inv=lambda *a, **k: None)
    r = fs.replies[-1][1]
    assert ex.caps() == [] and "还没查清" not in r and "不编根因" in r and "发给我" not in r


# ---------------------------------------------------------------- owner only


def test_sam_same_question_never_opens_investigation(world, reg):
    # Spouse asks the same in the same thread -> no investigation (normal chat), no backlog writes. Removing the actor check -> red
    tag, fs, ex, seen, called = go(world, reg, qwen=good(world), sender=SAM)
    assert not called and not seen and tag != "elsa-investigate"
    assert not any(c in ("backlog.add", "backlog.note", "queue.add") for c in ex.caps())


def test_group_message_without_at_is_not_investigated(world, reg):
    # In a group without @Elsa the message may be for someone else: no investigation. Removing the unaddressed check -> red
    w = world
    B.ELSA_INV = lambda *a, **k: pytest.fail("should not investigate")
    e = ev(Q, chat_type="group", chat_id="oc_x", mention_ids=())
    B.handle_event(e, fs=FakeFs(), reg=reg, executor=BlEx(), llm_factory=lambda: _tb.FakeLlm({"content": "好"}), state=w.st,
                   backlog_factory=lambda: Bl())


# ---------------------------------------------------------------- reply format


def test_refs_give_file_line_and_quote(world):
    # Evidence shown as file:line「quote」 (line computed by code); dropping the line number -> red
    r = EI.refs([f"{world.imap}「return b\"\"」:空串", "gmail.read_thread「Hello there friend」:读回"])
    assert r[0].endswith('imapfetch.py:10「return b""」') and r[1] == "gmail.read_thread「Hello there friend」"


def test_render_passes_plain_gate_shape():
    # Reply = three sections + detail line; paths only in the detail line, otherwise the plain-language gate rewrites and loses evidence
    from gideon.plainout import problem
    a = SA.Answer("信在拉取前已被归档,被当成空信推了", "拉信那一刻信已经不在收件箱,程序把拿到的空内容当成一封信。", action="fix", fix_note="改 x")
    t = EI.render(a, "建了排期 bl-00000001,已交派活器自动修", ["imapfetch.py:10「return b\"\"」"])
    assert problem(t) is None, problem(t)


def test_readable_rechecks_secret_even_when_not_in_deny(world):
    # Credentials appended to a log after the scan (not in deny) are re-checked by name / content before reading; denied,
    # out-of-root and symlinked files are never read. Removing the pre-read re-check (trusting deny only) or the deny check -> red
    dirs = world.dirs
    log = world.log
    assert EI.readable(log, dirs, ())
    assert not EI.readable(log, dirs, (str(log),))
    assert not EI.readable(world.gm / "debug.log", dirs, ())        # secret-like content
    assert not EI.readable(world.gm / "token.json", dirs, ())       # secret-like name
    with log.open("a") as fh:                                       # credentials appended after the scan
        fh.write(f"auth ok password={SECRET}\n")
    assert not EI.readable(log, dirs, ())
    outside = world.repo.parent / "other.log"
    outside.write_text("UID 1:pushed\n")
    assert not EI.readable(outside, dirs, ())
    link = world.gm / "link.log"
    link.symlink_to(world.repo / "services" / "gmail_watch" / "watch.py")
    assert not EI.readable(link, dirs, ())


def test_gmail_watch_code_not_mistaken_for_secret():
    # Regression: `SECRET = "gmail.app_password"` (a secrets-table key name) in imapfetch.py was flagged by the content scan,
    # denying the whole file so _fetch_raw was unreadable. Reverting to that form -> red
    from gideon.config import REPO_ROOT
    for name in ("imapfetch.py", "watch.py"):
        assert SA.content_secret(REPO_ROOT / "services" / "gmail_watch" / name) is False, name


def test_candidates_keep_recent_done_same_service_even_when_many_open():
    # Regression: many active gmail items filled the quota and pushed out a just-fixed item, so the model's pick could not
    # be noted. Reverting to "active items fill the whole quota first" -> red
    bl = Bl(*[item(f"bl-0000{i:04x}", f"Elsa 原邮件追问遗留 {i}", notes="gmail.read_thread") for i in range(14)],
            item("bl-db6a6120", "gmail-watch 把「拉信时信已不在」当成空邮件推送", status="done", updated="2026-11-18T01:49:35+00:00"),
            item("bl-old00000", "gmail-watch 老问题", status="done", updated="2026-09-01T00:00:00+00:00"),
            item("bl-other000", "派活器卡住", status="open"))
    ids = [it.id for it in EI.candidates(bl, CTX, ROOT, NOW)]
    assert "bl-db6a6120" in ids and "bl-old00000" not in ids and "bl-other000" not in ids
    assert len([i for i in ids if i.startswith("bl-0000")]) == EI.MAX_ACTIVE



# ---------------------------------------------------------------- retries


def test_failed_add_retries_with_new_request_id(world, reg):
    # add failed (nothing done before side effects) -> reply "say it again and I'll retry"; again -> new request id succeeds.
    # Request id pinned to the thread without the failure count -> red: the executor replays failed forever
    ex = BlEx(status={"backlog.add": ["failed"]})
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex)
    assert ex.caps() == ["backlog.add"] and "重试" in fs.replies[-1][1]
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_2")
    assert ex.caps() == ["backlog.add", "backlog.add", "queue.add"] and ex.calls[0][4] != ex.calls[1][4]
    assert "建了排期 bl-" in fs.replies[-1][1]


def test_queue_failed_is_requeued_next_time_but_unknown_is_not(world, reg):
    # Filed but queue failed -> re-queue next time (new id); queue unknown -> never re-queue. Removing re-queue / re-queueing unknown -> red
    ex = BlEx(status={"queue.add": ["failed"]})
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex)
    assert "补上" in fs.replies[-1][1]
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_2", bl=Bl(item("bl-00000001", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}")))
    assert ex.caps() == ["backlog.add", "queue.add", "queue.add"] and "已交派活器" in fs.replies[-1][1]
    ex2 = BlEx(status={"queue.add": ["unknown"]})
    (world.st / EI.FILE).unlink()
    go(world, reg, qwen=good(world), ex=ex2, mid="om_3")
    go(world, reg, qwen=good(world), ex=ex2, mid="om_4")
    assert ex2.caps() == ["backlog.add", "queue.add"]


def test_superseded_during_investigation_writes_nothing(world, reg):
    # A new message arrives in the thread mid-investigation (batch cancelled) -> no filing / queueing, no fallback to chat. Removing the cancelled check -> red
    flag = []
    seen = []

    def run(task, chain=None):
        flag.append(1)                                  # new message arrives right as the model answers
        return AgentResult(ok=True, backend="qwen", data=good(world))
    ex = BlEx()
    B.ELSA_INV = lambda *a, **k: EI.handle(*a, **k, run=run, root_dirs=world.dirs, services=[world.svc], now=NOW)
    e = dict(ev(Q), cancelled=lambda: bool(flag))
    tag = B.handle_event(e, fs=FakeFs(), reg=reg, executor=ex, llm_factory=lambda: _tb.FakeLlm({"content": "x"}), state=world.st,
                         backlog_factory=lambda: Bl())
    assert tag == "superseded" and ex.caps() == [] and not seen


def test_answer_without_notification_log_evidence_files_nothing(world, reg):
    # Evidence cites only code, no source-log quote: Qwen tier rejected and escalated; cloud tier -> reply but no filing / note. Removing the log-evidence check -> red
    only_code = good(world, evidence=good(world)["evidence"][1:])
    got = []

    def inv(*a, **k):
        got.append(k["tried"])
        return SA.Answer("x 坏了", "代码有问题", [f"{world.imap}「return b\"\"」:空串"], action="fix", fix_note="改", backend="claude")
    _, fs, ex, _, _ = go(world, reg, qwen=only_code, inv=inv)
    assert got and EI.NO_LOG in got[0]
    assert ex.caps() == [] and "先不建排期" in fs.replies[-1][1]


def test_same_thread_recurrence_after_done_files_new(world, reg):
    # Item filed by this thread is done and the owner says it is broken again -> file new (new generation), notes point back; returning the old id -> red
    ex = BlEx()
    go(world, reg, qwen=good(world), ex=ex)
    done = item("bl-00000001", "gmail-watch 把拉取前已归档的信当空邮件推送", status="done", notes=f"{EI.TAG} {ROOT}")
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_2", bl=Bl(done), text="怎么又推空邮件了,研究一下根因")
    assert ex.caps() == ["backlog.add", "queue.add", "backlog.add", "queue.add"]
    assert "Related done backlog item: bl-00000001" in ex.calls[2][1]["notes"] and "bl-00000002" in fs.replies[-1][1]
    # not broken again (action=none) -> return the original id, no new item
    go(world, reg, qwen=good(world, action="none"), ex=ex, mid="om_3", bl=Bl(done))
    assert ex.caps().count("backlog.add") == 2



# ---------------------------------------------------------------- risk scan / crash recovery


def test_risky_word_deep_in_fix_note_still_blocks_queue(world, reg):
    # Risk words beyond the first 600 chars of long notes (end of fix_note) are still detected -> filed, not queued. Scanning only 600 chars -> red
    _, _, ex, _, _ = go(world, reg, qwen=good(world, what_happened="很长的经过。" * 120, fix_note="改 imapfetch,另外要重新 OAuth 授权登录"))
    assert ex.caps() == ["backlog.add"] and ex.calls[0][1]["auto"] is False


def test_crash_after_add_recovers_by_tag_and_queues(world, reg):
    # Process died after add but before recording the thread: the DB has an item with this thread's marker, the record
    # does not -> next time note it and re-queue, never add again. Removing the re-queue -> red (never queued)
    mine = item("bl-0000aaaa", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}(Elsa 调查档)")
    _, fs, ex, _, _ = go(world, reg, qwen=good(world), bl=Bl(mine))
    assert ex.caps() == ["backlog.note", "queue.add"] and ex.calls[1][1] == {"ids": "bl-0000aaaa"}


def test_unreadable_log_not_required_as_evidence(world, reg):
    # Source log blocked by the secret check (unreadable): log evidence not required, code evidence suffices. Requiring it regardless -> red
    with world.log.open("a") as fh:
        fh.write("token=abcd1234efgh5678ijkl\n")
    _, _, ex, _, _ = go(world, reg, qwen=good(world, evidence=good(world)["evidence"][1:]))
    assert ex.caps() == ["backlog.add", "queue.add"]


def test_unknown_note_not_claimed_as_recorded(world, reg):
    # note unknown: reply says the result is unknown; next time never claim "already filed" nor resubmit with a new id. Removing the unknown branch -> red
    ex = BlEx(status={"backlog.note": "unknown"})
    bl = Bl(item("bl-db6a6120", "gmail-watch 空邮件", status="open"))
    _, fs, _, _, _ = go(world, reg, qwen=good(world, existing="bl-db6a6120"), ex=ex, bl=bl)
    assert "结果不明" in fs.replies[-1][1]
    _, fs, _, _, _ = go(world, reg, qwen=good(world, existing="bl-db6a6120"), ex=ex, bl=bl, mid="om_2")
    assert ex.caps() == ["backlog.note"] and "上次提交到 bl-db6a6120 的结果不明" in fs.replies[-1][1]
    assert "之前已经" not in fs.replies[-1][1]


# ---------------------------------------------------------------- re-queue risk checks


def test_requeue_checks_this_turns_risky_conclusion(world, reg):
    # Filed last time, queue failed; this conclusion adds "re-authorize OAuth" -> judge risk on this run's title +
    # acceptance + notes before re-queueing, do not re-queue. No risk check on re-queue / old item text only -> red
    ex = BlEx(status={"queue.add": ["failed"]})
    go(world, reg, qwen=good(world), ex=ex)
    old = item("bl-00000001", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}")
    _, fs, _, _, _ = go(world, reg, qwen=good(world, fix_note="还要重新 OAuth 授权登录"), ex=ex, mid="om_2", bl=Bl(old))
    assert ex.caps() == ["backlog.add", "queue.add"] and "授权" in fs.replies[-1][1] and "没交派活器" in fs.replies[-1][1]


def test_crash_recovery_requeue_checks_this_turns_acceptance(world, reg):
    # Thread record lost, old item found by marker: old text is safe but this acceptance requires a paid subscription -> note only. Old title / notes only -> red
    mine = item("bl-0000aaaa", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}(Elsa 调查档)")
    _, fs, ex, _, _ = go(world, reg, qwen=good(world, acceptance="改用付费 IMAP 中转服务,要花钱订阅"), bl=Bl(mine))
    assert ex.caps() == ["backlog.note"] and "没交派活器" in fs.replies[-1][1]


def test_requeue_only_when_this_turn_still_fix(world, reg):
    # Queue failed last time, now action=none -> do not re-queue and say so; next time action=fix -> re-queue. Removing the action check -> red
    ex = BlEx(status={"queue.add": ["failed"]})
    go(world, reg, qwen=good(world), ex=ex)
    _, fs, _, _, _ = go(world, reg, qwen=good(world, action="none"), ex=ex, mid="om_2", bl=Bl(item("bl-00000001", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}")))
    assert ex.caps() == ["backlog.add", "queue.add"] and "没交派活器" in fs.replies[-1][1]
    go(world, reg, qwen=good(world), ex=ex, mid="om_3", bl=Bl(item("bl-00000001", "gmail-watch 把拉取前已归档的信当空邮件推送", notes=f"{EI.TAG} {ROOT}")))
    assert ex.caps() == ["backlog.add", "queue.add", "queue.add"]


class NoIdUnknownEx(BlEx):
    """backlog.add returns unknown with no id in the receipt (read-back mismatch)."""

    def execute(self, cid, args, **kw):
        out = super().execute(cid, args, **kw)
        if cid == "backlog.add" and out.status == "unknown":
            out.receipt.result.pop("id", None)
        return out


def test_unknown_add_without_id_not_resubmitted(world, reg):
    # add unknown without id: thread records status=unknown; asking again (even with new params) -> "result unknown, not
    # resubmitting", no executor call, no retry suggestion. Removing the no-id unknown guard -> red
    ex = NoIdUnknownEx(status={"backlog.add": "unknown"})
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex)
    assert "结果不明" in fs.replies[-1][1]
    assert json.loads((world.st / EI.FILE).read_text())[ROOT]["status"] == "unknown"
    _, fs, _, _, _ = go(world, reg, qwen=good(world, backlog_title="另一个标题"), ex=ex, mid="om_2")
    assert ex.caps() == ["backlog.add"] and "结果不明" in fs.replies[-1][1] and "不重复提交" in fs.replies[-1][1]
    assert "重试" not in fs.replies[-1][1]


def test_requeue_reads_full_item_when_not_in_candidates(world, reg):
    # Item to re-queue is not among candidates (quota / content changed) -> read the full item by id to judge risk;
    # authorization in its notes -> do not re-queue; unreadable -> do not re-queue. Skipping the full text -> red
    ex = BlEx(status={"queue.add": ["failed"]})
    go(world, reg, qwen=good(world), ex=ex)
    far = item("bl-00000001", "无关标题", status="open", notes="很长。" * 400 + "要 Alex 重新 OAuth 授权")

    # not a candidate (no service mention / thread marker) but present in the DB
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_2", bl=Bl(far))
    assert ex.caps() == ["backlog.add", "queue.add"] and "授权" in fs.replies[-1][1]
    _, fs, _, _, _ = go(world, reg, qwen=good(world), ex=ex, mid="om_3", bl=Bl())
    assert ex.caps() == ["backlog.add", "queue.add"] and "读不到原排期" in fs.replies[-1][1]
    ok = item("bl-00000001", "无关标题", status="open", notes="普通备注")
    go(world, reg, qwen=good(world), ex=ex, mid="om_4", bl=Bl(ok))          # readable and safe -> re-queue
    assert ex.caps() == ["backlog.add", "queue.add", "queue.add"]
