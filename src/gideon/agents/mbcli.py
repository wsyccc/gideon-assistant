# -*- coding: utf-8 -*-
"""Arguments and dispatch of `bin/gideon-dev mistakebook …`.

Samples live only on the machine running the Feishu bot (server); commands typed elsewhere are forwarded over ssh. The whole argument set (question / wrong answer / names …) goes via stdin, ⛔ never into ssh or remote argv.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path

from ..config import REPO_ROOT
from . import mbmask as MK
from . import mbquality as MQ
from . import mistakebook as MB

RECORD_FIELDS = ("question", "wrong", "why", "right", "cause", "confirmed_by", "thread", "message", "bot")


def add_parser(sub) -> None:
    mb = sub.add_parser("mistakebook", help="mistake book: record / view / clean / export training data (docs/design/mistakebook.md)")
    mbsub = mb.add_subparsers(dest="verb", required=True)

    def verb(name: str, help: str) -> argparse.ArgumentParser:
        return mbsub.add_parser(name, help=help)

    verb("remote", "internal: command forwarded from another machine (arguments read from stdin)")
    verb("stats", "counts: trainable / to complete / only queue timeouts / good examples").add_argument("--json", action="store_true")
    x = verb("audit", "review candidate answers awaiting confirmation + spot-check good examples (cloud, high tier)")
    x.add_argument("--count", type=int, default=12)
    x.add_argument("--days", type=int, default=7)
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--json", action="store_true")
    x = verb("record", "main session records one wrong model answer: question + wrong answer + why + right answer")
    x.add_argument("--question", default="")
    x.add_argument("--wrong", default="")
    x.add_argument("--why", default="")
    x.add_argument("--right", default="")
    x.add_argument("--cause", choices=("model", "code"), default="model", help="code = a code rule problem, not collected")
    x.add_argument("--confirmed-by", choices=MQ.CONFIRMERS, default="", help="who confirmed the right answer; omitted = candidate only")
    x.add_argument("--thread", default="", help="Feishu thread root message id (om_…)")
    x.add_argument("--message", default="", help="message id of the wrong bot reply: take question and wrong answer from the thread")
    x.add_argument("--bot", choices=("elsa", "system"), default="elsa")
    x.add_argument("--stdin", action="store_true", help="read fields from JSON on stdin")
    x = verb("confirm", "mark an entry's right answer as confirmed")
    x.add_argument("id")
    x.add_argument("--by", choices=MQ.CONFIRMERS, default="owner")
    x = verb("exclude", "exclude an entry from training (not deleted)")
    x.add_argument("id")
    x.add_argument("--reason", required=True)
    verb("reclassify", "fix existing data: back up → re-mask → replay correction chains → report buckets (view only by default)").add_argument("--apply", action="store_true")
    verb("export", "export training JSONL; refused if unmasked private data remains").add_argument("--out", default="")
    x = verb("names", "third-party name list: --add a name to mask; --ignore marks a false match (not a name)")
    x.add_argument("--add", action="append", default=[])
    x.add_argument("--ignore", action="append", default=[])
    x = verb("flag", "manually record one de-identified mistake (locally forced masking)")
    x.add_argument("--qwen-output", required=True)
    x.add_argument("--final-answer", default="")
    x.add_argument("--reason", default="")
    x.add_argument("--signal", default="feishu_flag")
    x.add_argument("--source", default="cli")


# ---------------------------------------------------------------- forwarding to the sample machine

def store_host() -> str:
    """Single home of the samples = the machine the Feishu bot runs on (services.toml)."""
    raw = tomllib.loads((REPO_ROOT / "config" / "services.toml").read_text(encoding="utf-8"))
    return next((str(s.get("host")) for s in raw.get("service") or () if s.get("id") == "feishu-bot"), "server")


def forward_alias() -> str:
    """This is the sample machine / a local sample path is set → ""; otherwise that machine's ssh alias (identity unknown → error, ⛔ no silent local record)."""
    if os.environ.get(MB.PATH_ENV):
        return ""
    from .. import config as C
    from .. import hostid
    want = store_host()
    if hostid.host_id() == want:
        return ""
    alias = next((m.ssh for m in C.load(check_handlers=False).machines if m.id == want), "")
    if not alias:
        raise ValueError(f"{want} has no ssh alias in machines.toml, cannot forward the mistake book")
    return alias


def _forward(alias: str, a: argparse.Namespace, argv: list[str]) -> int:
    from ..dev import dispatchhost as DH
    if a.verb == "record" and a.stdin:                      # local stdin can be read only once: read it, then pass along with the args
        argv = ["mistakebook", "record",
                *(f"--{k.replace('_', '-')}={v}" for k, v in _record_fields(a).items() if v)]
    p = DH.ssh_run(alias, ["mistakebook", "remote"], timeout=900, text=False,
                   stdin_bytes=json.dumps(argv, ensure_ascii=False).encode("utf-8"))
    sys.stdout.write((p.stdout or b"").decode("utf-8", "replace"))
    sys.stderr.write((p.stderr or b"").decode("utf-8", "replace"))
    return p.returncode


def _parse_remote(text: str) -> argparse.Namespace:
    argv = json.loads(text)
    if not isinstance(argv, list) or argv[:1] != ["mistakebook"] or argv[1:2] == ["remote"]:
        raise ValueError("the forwarded command is not a mistakebook command")
    ap = argparse.ArgumentParser(prog="gideon-dev")
    add_parser(ap.add_subparsers(dest="cmd", required=True))
    return ap.parse_args([str(x) for x in argv])


# ---------------------------------------------------------------- verbs

def _record_fields(a: argparse.Namespace) -> dict:
    if a.stdin:
        raw = json.loads(sys.stdin.read())
        if not isinstance(raw, dict):
            raise ValueError("stdin must be a JSON object")
        return {k: str(raw.get(k) or "") for k in RECORD_FIELDS}
    return {k: str(getattr(a, k, "") or "") for k in RECORD_FIELDS}


def _client(bot: str):
    from ..connectors.feishu import Feishu, load_secret
    if bot != "system":
        return Feishu()
    from .. import notifycat
    b = notifycat.load().bots["system"]
    return Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))


def card_plain(raw: dict) -> str:
    """Body of a raw card read-back (`raw_card=True`): text sits in nodes of `json_card`; not that shape → ""."""
    try:
        card = json.loads(json.loads(raw["body"]["content"])["json_card"])
    except (KeyError, TypeError, ValueError):
        return ""
    out: list[str] = []

    def walk(n) -> None:
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            tag = n.get("tag")
            if tag == "br":
                out.append("\n")
                return
            prop = n["property"] if isinstance(n.get("property"), dict) else n
            if isinstance(prop.get("content"), str):
                out.append(prop["content"])
            for v in prop.values():
                if isinstance(v, (dict, list)):
                    walk(v)
            if tag in ("markdown", "div", "heading", "card_header", "code_block", "list", "collapsible_panel"):
                out.append("\n")
    if isinstance(card, dict):
        walk(card.get("header"))
        walk(card.get("body"))
    return re.sub(r"\n{2,}", "\n", "".join(out)).strip()


def fetch_exchange(fs, message_id: str) -> dict:
    """The wrong reply → {thread, wrong, question} (read-only Feishu; cards carry text only in the raw JSON)."""
    from ..connectors.feishu import parse_message
    raw = fs.get_message_raw(message_id, raw_card=True)
    if not raw or raw.get("deleted"):
        raise ValueError(f"cannot read message {message_id} in Feishu")
    if (raw.get("sender") or {}).get("sender_type") != "app":
        raise ValueError(f"{message_id} is not a bot reply, can't be a wrong model answer")
    root, tid = str(raw.get("root_id") or ""), str(raw.get("thread_id") or "")
    msgs = fs.thread_messages(tid) if tid else ([fs.get_message(root)] if root else [])
    msgs = [m for m in msgs if m]
    cut = next((i for i, m in enumerate(msgs) if m.get("id") == message_id), None)
    before = msgs[:cut] if cut is not None else []      # old reply fell off the latest page: question unknown, ⛔ don't substitute later messages
    if not tid:
        before = msgs                                   # only the thread root: it precedes the reply
    last = next((i for i in range(len(before) - 1, -1, -1) if before[i].get("from_bot")), -1)      # only this round's question
    asked = "\n".join(str(m.get("text") or "") for m in before[last + 1:] if not m.get("from_bot"))
    wrong = card_plain(raw) or str(parse_message(raw).get("text") or "")
    if re.fullmatch(r"\[[^\]\n]{0,12}消息\]", wrong):      # Chinese by design: matches the Feishu parser placeholder "[…消息]"
        raise ValueError(f"cannot read the body of {message_id}, give the full wrong answer with --wrong")
    return {"thread": root or tid or message_id, "wrong": wrong, "question": asked}


def record(fields: dict, *, client=None) -> dict:
    f = dict(fields)
    if f.get("message"):
        got = fetch_exchange(client or _client(f.get("bot") or "elsa"), f["message"])
        for k in ("thread", "wrong", "question"):
            f[k] = f.get(k) or got[k]
    return MQ.record_manual(
        question=f.get("question", ""), wrong=f.get("wrong", ""), why=f.get("why", ""), right=f.get("right", ""),
        cause=f.get("cause") or "model", confirmed_by=f.get("confirmed_by", ""), thread=f.get("thread", ""),
        message_id=f.get("message", ""))


def _doctor_cases() -> dict:
    from ..doctor import store as S
    return S.cases()


def _print_buckets(counts: dict) -> None:
    for k, label in MQ.BUCKET_LABELS.items():
        print(f"  {counts.get(k, 0):5d}  {label}")


def _run(a: argparse.Namespace) -> int:
    if a.verb == "stats":
        st = MB.stats()
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=1))
        else:
            print(f"mistake book: {st['path']}, {st['total']} entries (mistakes {st['errors']} / positives {st['positives']})")
            _print_buckets(st["buckets"])
            for k, v in sorted(st["by_signal"].items()):
                print(f"  {k:24} {v}")
        return 0
    if a.verb == "audit":
        if not a.dry_run:
            MQ.sync_doctor(_doctor_cases())
        rep = MB.run_blind_audit(count=a.count, days=a.days, dry_run=a.dry_run)
        if a.json:
            print(json.dumps(rep, ensure_ascii=False, indent=1))
        else:
            print(f"review / blind audit: {rep['candidates']} entries ({rep['reviewing']} candidate answers), audited {rep['audited']}"
                  f" (failed check {rep['flagged']} / passed {rep['ok']} / errored {rep['failed']}, effort={rep['effort']})")
        return 0 if rep["failed"] == 0 else 1
    if a.verb == "record":
        rec = record(_record_fields(a))
        bucket, why = MQ.classify(next(v for v in MQ.views() if v["id"] == rec["id"]))
        print(json.dumps({"recorded": True, "id": rec["id"], "bucket": bucket, "note": why}, ensure_ascii=False))
        return 0
    if a.verb in ("confirm", "exclude"):
        hit = next((v for v in MQ.views() if v["id"] == a.id), None)
        if hit is None:
            print(f"{a.id} not in the mistake book", file=sys.stderr)
            return 1
        if a.verb == "confirm":
            if not hit["right"]:
                print(f"{a.id} has no right answer to confirm", file=sys.stderr)
                return 1
            MQ.add_event("confirm", [a.id], by=a.by)
        else:
            MQ.add_event("exclude", [a.id], reason=a.reason)
        bucket, why = MQ.classify(next(v for v in MQ.views() if v["id"] == a.id))
        print(json.dumps({"id": a.id, "bucket": bucket, "note": why}, ensure_ascii=False))
        return 0
    if a.verb == "reclassify":
        rep = MQ.reclassify(apply=a.apply, cases=_doctor_cases() if a.apply else None)
        print(json.dumps({k: v for k, v in rep.items() if k not in ("before", "after")}, ensure_ascii=False))
        print("Before the fix (current criteria):")
        _print_buckets(rep["before"])
        if a.apply:
            print("After:")
            _print_buckets(rep["after"])
        return 0
    if a.verb == "export":
        out = Path(a.out) if a.out else MB.store_path().parent / "export" / f"train-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
        MQ.sync_doctor(_doctor_cases())
        rep = MQ.export(out)
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0 if rep["ok"] else 1
    if a.verb == "names":
        base = MB.names_path()
        MK.save_names(base, a.add)
        MK.save_names(base.with_name("names-ignore.json"), a.ignore)
        print(json.dumps({"names": len(MK.load_names(base)), "ignore": len(MK.load_names(base.with_name('names-ignore.json')))}))
        return 0
    rec = MB.record_sample(
        signal=a.signal, source=a.source,
        messages=[{"role": "user", "content": a.reason or "(cli flag)"}],
        qwen_output=a.qwen_output, final_answer=a.final_answer, reason=a.reason,
    )
    print(json.dumps({"recorded": rec is not None, "id": rec["id"] if rec else None}, ensure_ascii=False))
    return 0 if rec is not None else 1


def main(a: argparse.Namespace, argv: list[str]) -> int:
    from ..dev.dispatchhost import ForwardError
    try:
        if a.verb == "remote":                               # forwarded: run here, ⛔ never forward again
            return _run(_parse_remote(sys.stdin.read()))
        alias = forward_alias()
        return _forward(alias, a, list(argv)) if alias else _run(a)
    except (ValueError, OSError, RuntimeError, ForwardError) as e:
        print(f"mistakebook: {e}", file=sys.stderr)
        return 2
