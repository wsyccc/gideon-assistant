# -*- coding: utf-8 -*-
"""Mainland-SIM guard service: hang up incoming calls + push new SMS / calls to Alex only, via Elsa. Doc: docs/design/phone-guard.md.

Two threads: call line (reads call state every second, ringing goes to the hangup graph, ⛔ not queued on device.lock) and inbox line (incremental SMS and call log → push).
Commands sent to the phone are only the fixed literals in `phoneguard`. ⛔ SMS text goes into no model (the plain-wording rewrite is off before pushing) and is not stored by this service.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import hangup, numinfo
from .guardlib import adbdoor, phoneguard

TZ = ZoneInfo("America/Vancouver")
CALL_POLL_S = 1.0
INBOX_POLL_S = 4.0
RETRY_MAX_S = 600
STUCK_RING_S = 90                    # one call cannot ring this long: still ringing = the idle in between was missed, treat as a new call
# Chinese by design: GONE, CALL_RESULT and the push titles / bodies below are read by Alex.
GONE = "(这条短信在手机上已经没了,读不到原文)"
READ_FAIL_ALERT = 20                 # say so after this many consecutive unreadables (phone online)
LOOKBACK_MS = 48 * 3600 * 1000       # after deletion an _id is reused with an earlier time: read this far back, dedupe by seen
SMS_CATEGORY, CALL_CATEGORY, DOWN_CATEGORY = "phone.sms", "phone.call", "phone.offline"
SMS_COLS = ("_id", "date", "address")
CALL_COLS = ("_id", "date", "type", "duration", "call_screening_app_name", "number")
OUTGOING = 2
CALL_RESULT = {1: "⚠ 这通显示接通过,请看一眼手机", 3: "没接通(未接)", 4: "进了语音信箱", 5: "已拒接,没接通",
               6: "已拦截,没接通", 7: "在别的设备上接了"}


class DeviceDown(RuntimeError):
    """Phone unreachable (offline alerts belong to usb_watch; here we only reconnect)."""


class ReadError(RuntimeError):
    """Phone online, but the query result is unreadable."""


# ---------------- reading the phone ----------------

class Phone:
    """Only the device at `addr` (⛔ never without -s: with other devices online it would go to them). addr may be a function, read each time."""

    def __init__(self, adb: str, addr, run=subprocess.run):
        self.adb, self._run = adb, run
        self.addr = addr if callable(addr) else (lambda: addr)
        self.sleep = time.sleep

    def _adb(self, *args: str) -> "tuple[int, str]":
        try:
            # A machine with the gate installed goes straight to adb.real (this service sends fixed literals only); resolved each time: the gate may be (un)installed meanwhile
            r = self._run([adbdoor.real_binary(self.adb), *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=20, env={**os.environ, "ADB_MDNS": "0"})
        except (OSError, subprocess.TimeoutExpired) as e:
            raise DeviceDown(type(e).__name__) from None
        return r.returncode, r.stdout or ""

    def _target(self) -> str:
        addr = self.addr()
        if not addr:
            raise DeviceDown("no phone address (state/adb_wifi.txt)")
        return addr

    def shell(self, cmd: str) -> str:
        addr = self._target()
        rc, out = self._adb("-s", addr, "shell", cmd)
        if rc != 0:
            if self._adb("-s", addr, "get-state")[1].strip() == "device":
                raise ReadError(f"phone online but command failed rc={rc}")
            raise DeviceDown(f"adb rc={rc}")
        return out

    def connect(self) -> None:
        self._adb("connect", self._target())


def parse_rows(out: str, cols: "tuple[str, ...]") -> "tuple[list[dict], int]":
    """`content query` output → (rows, unreadable line count). The last column takes the rest of the line (number / sender may contain commas)."""
    if out.strip() == "No result found.":
        return [], 0
    pat = re.compile(r"^Row: \d+ " + ", ".join(f"{c}=(.*?)" for c in cols[:-1]) + rf", {cols[-1]}=(.*)$")
    rows, bad = [], 0
    for line in out.splitlines():
        if not line.strip():
            continue
        m = pat.match(line)
        if m:
            rows.append(dict(zip(cols, m.groups())))
        else:
            bad += 1
    if not rows:                                             # ⛔ do not include the raw line: it may be a number
        raise ReadError("unreadable query result (no line recognised, and no 'No result')")
    return rows, bad


def read_body(phone, sms_id: int, date: int) -> "str|None":
    """SMS text (multi-line as is); gone from the phone → None. Matched by id + time (a deleted _id gets reused)."""
    out = phone.shell(phoneguard.sms_body_cmd(sms_id, date))
    m = re.match(r"\s*Row: 0 body=(.*)", out, re.S)      # match the row first: the text itself may say No result found
    if m:
        return m.group(1).removesuffix("\n")
    if out.strip() == "No result found.":
        return None
    raise ReadError("unreadable SMS text")


# ---------------- progress (no resend once sent; catch up after disconnects) ----------------

class State:
    """{"sms" / "call": {"id", "date", "seen": {key: time}, "pending": {key: item}}}; items ⛔ never store SMS text."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {}
        # A present but broken file must raise: treating it as "first run" would skip every SMS received while down

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        os.replace(tmp, self.path)


def _when(ms: str) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, TZ).strftime("%m-%d %H:%M:%S") + "(本地)"
    except (ValueError, OverflowError, OSError):
        return "读不到"


class Inbox:
    """SMS and call log: read incrementally into the send queue (cursor moves at once) → push one by one, back off on failure, none blocks another."""

    def __init__(self, phone, state: State, push, judge=None, now=time.time, log=print, submit=None):
        self.phone, self.state, self.push, self.now, self.log = phone, state, push, now, log
        self.judge = judge or numinfo.judge
        self.submit = submit              # (fn, *args) -> Future: number judging in the background; None = inline
        self.judging = None               # (key, Future): one at a time

    def scan(self, kind: str) -> int:
        """Incrementally read into the send queue → number of unreadable records (skipped; the rest still taken)."""
        cur = self.state.data.get(kind)
        first = cur is None                       # first run only records the position, ⛔ no history replay
        cur = cur or {"id": 0, "date": 0, "pending": {}}
        seen = cur.setdefault("seen", {})
        cmd, cols = (phoneguard.sms_list_cmd, SMS_COLS) if kind == "sms" else (phoneguard.calls_cmd, CALL_COLS)
        rows, bad = parse_rows(self.phone.shell(cmd(cur["id"], max(0, cur["date"] - LOOKBACK_MS))), cols)
        fresh = False
        for r in rows:
            try:
                rid, date = int(r["_id"]), int(r["date"])
            except ValueError:
                bad += 1
                continue
            key = f"{r['_id']}:{r['date']}"
            cur["id"], cur["date"] = max(cur["id"], rid), max(cur["date"], date)
            if key in seen:
                continue
            seen[key], fresh = date, True
            if not first and not (kind == "call" and r["type"] == str(OUTGOING)):
                cur["pending"].setdefault(key, {"row": r, "tries": 0, "next": 0})
        if first or fresh:
            cur["seen"] = {k: d for k, d in seen.items() if d >= cur["date"] - LOOKBACK_MS}
            self.state.data[kind] = cur
            self.state.save()
        return bad

    def _sms_message(self, row: dict) -> "tuple[str, str]":
        num = numinfo.classify(row["address"])
        body = read_body(self.phone, int(row["_id"]), int(row["date"]))
        if body is None:
            body = GONE
        head = f"发件号:{num.raw or '读不到'}\n号码类型:{num.label}\n时间:{_when(row['date'])}"
        # Text written by outsiders: quote it whole, ⛔ so that "what you need to do:" inside it is not reformatted by the card as Elsa's words
        quoted = "\n".join(f"> {line}" for line in body.split("\n"))
        return f"大陆卡新短信 · {num.raw or '号码未显示'}", f"{head}\n\n{quoted}"

    def _call_message(self, row: dict) -> "tuple[str, str]":
        num = numinfo.classify(row["number"])
        loc = numinfo.where(num)
        kind = int(row["type"]) if str(row["type"]).isdigit() else -1
        result = CALL_RESULT.get(kind, f"类型 {row['type']}")
        app = row.get("call_screening_app_name") or "NULL"
        if app != "NULL" and kind in (5, 6):
            result += f"({app} 拦的)"
        title = "大陆卡来电" + ("已拒接" if kind in (5, 6) else "") + f" · {num.raw or '号码未显示'}"
        body = (f"号码:{num.raw or '未显示'}\n归属地:{loc}\n类型:{num.label}\n判断:{self.judge(num, loc)}\n"
                f"时间:{_when(row['date'])}\n结果:{result}")
        return title, body

    def _later(self, item: dict, new_id: bool = False) -> None:
        """Back off. new_id only when surely not sent: a new request id (tries) drops the dedupe protection of the earlier one."""
        if new_id:
            item["tries"] += 1
        item["waits"] = item.get("waits", 0) + 1
        item["next"] = self.now() + min(RETRY_MAX_S, 30 * 2 ** min(item["waits"], 5))

    def _call_text(self, key: str, row: dict) -> "list | None":
        """Text of the call notice; background judging not done → None (next round)."""
        if self.submit is None:
            return list(self._call_message(row))
        if self.judging is None:
            self.judging = (key, self.submit(self._call_message, row))
        if self.judging[0] != key or not self.judging[1].done():
            return None
        done, self.judging = self.judging[1], None
        return list(done.result())

    def flush(self, kind: str) -> None:
        cur = self.state.data.get(kind) or {}
        for key, item in sorted(cur.get("pending", {}).items(), key=lambda kv: int(kv[1]["row"]["_id"])):
            if item["next"] > self.now():
                continue
            rid = f"phone-{kind}:{key}:a{item['tries']}"
            if kind == "sms":                      # text read fresh each time, not stored; same item, same content, so replaying request_id is safe
                try:
                    title, body = self._sms_message(item["row"])
                except ReadError:                 # this one is unreadable: back off and retry, ⛔ do not block later ones
                    self._later(item)
                    self.state.save()
                    continue
                # Last send got no result and the text is now deleted: it may have arrived, ⛔ no new content under the same id; say so under a new one, ⛔ no silent drop
                if item.get("lost") or (item.get("inflight") == item["tries"] and body.endswith(GONE)):
                    item["lost"] = True
                    title = "大陆卡有一条短信可能没推到"
                    body = (body.partition("\n\n")[0] + "\n\n之前那次发送没拿到结果,手机上这条又没了。"
                            "没看到原文的话请到别处核对。")
                    rid = f"phone-{kind}:{key}:lost{item['tries']}"
                category = SMS_CATEGORY
            else:
                if "text" not in item:             # the call judgement may differ each time: store before sending so a replay is the same request
                    try:
                        text = self._call_text(key, item["row"])
                    except Exception as e:         # ⛔ do not log content: it may hold numbers
                        self.log(f"[phone-guard] call {key} notice could not be built ({type(e).__name__})")
                        self._later(item)
                        self.state.save()
                        continue
                    if text is None:
                        continue
                    item["text"] = text
                    self.state.save()
                (title, body), category = item["text"], CALL_CATEGORY
            item["inflight"] = item["tries"]
            self.state.save()
            status = self.push(title, body, category, rid)
            if status in ("succeeded", "unknown"):          # unknown = may have been delivered, ⛔ no resend
                del cur["pending"][key]
                self.log(f"[phone-guard] {kind} {key} → {status}")
            elif status == "running":       # same request id not settled: ask again next time, keep the in-flight mark
                self._later(item)
                self.log(f"[phone-guard] {kind} {key} no result yet, asking again with the same id later")
            else:
                item.pop("inflight", None)
                self._later(item, new_id=True)
                self.log(f"[phone-guard] {kind} {key} not sent ({status}), retrying later with a new id")
            self.state.save()

    def tick(self) -> None:
        """SMS and call log run separately: one failing to read does not block the other; the first error is raised at the end."""
        first: "Exception | None" = None

        def scan(kind):
            if bad := self.scan(kind):
                raise ReadError(f"{kind}: {bad} unreadable records")

        for kind in ("sms", "call"):
            for step in (scan, self.flush):          # send what is queued even if scanning fails
                try:
                    step(kind)
                except (ReadError, ValueError) as e:
                    first = first or (e if isinstance(e, ReadError) else ReadError(f"{kind}: unreadable value in records"))
        if first:
            raise first


class CallLine:
    """Call line: hang up when ringing; cannot hang up / cannot read → only tell Alex, do nothing else."""

    def __init__(self, phone, push, now=time.time, log=print, run=hangup.run, submit=None):
        self.phone, self.push, self.now, self.log, self.run = phone, push, now, log, run
        self.submit = submit              # alerts sent in the background: a stuck notify API ⛔ must not stop ring detection
        self.handled = False              # this call already handled (no more presses even if it could not be hung up)
        self.handled_at = 0.0

    def tick(self) -> None:
        call = phoneguard.parse_call_state(self.phone.shell(phoneguard.CALL_PROBE))
        if call is None:
            raise ReadError("unreadable call state")
        if call == phoneguard.IDLE or self.now() - self.handled_at > STUCK_RING_S:
            self.handled = False
        if call != phoneguard.RINGING or self.handled:
            return
        self.handled, self.handled_at = True, self.now()
        try:
            out = self.run(self.phone)
        except (DeviceDown, ReadError) as e:
            out = {"outcome": "unknown", "tries": 0, "call": str(e)}
        self.log(f"[phone-guard] call handled: {out}")
        if out.get("outcome") != "unknown":
            self.handled = False          # call confirmed over: a ring right after is a new call, handled again
            return
        at = int(self.now())
        alert = ("大陆卡来电没能确认挂断", "大陆卡有来电,我试着挂断,但读回来确认不了(可能还在响,或已被接通)。\n"
                 "我不会再对手机做别的,请看一眼手机。\n时间:" + _when(str(at * 1000)), CALL_CATEGORY, f"phone-hangup:{at}")
        if self.submit:
            self.submit(self.push, *alert)
        else:
            self.push(*alert)


# ---------------- daemon ----------------

def checkin_home() -> Path:
    return Path(os.environ.get("AUTOCHECKIN_HOME") or "~/services/android-checkin").expanduser()


def adb_path() -> str:
    """Location of adb (⛔ not the one on PATH, which may be the code-gate wrapper); gate presence is resolved each time in `Phone._adb`."""
    return os.environ.get("ADB") or str(Path("~/opt/platform-tools/adb").expanduser())


def default_push(title: str, body: str, category: str, request_id: str) -> str:
    from ..notifyclient import push
    try:
        # Sent-or-not goes by record id (request_id); force = ⛔ so the "same text within 24h" rule does not swallow one of two identical SMS in the same second
        return push(title, body, category, request_id=request_id, service="phone-guard", force=True)
    except Exception as e:     # the executor itself blew up: ask again later with the same id (sent ones have a receipt, unstarted ones are really sent)
        print(f"[phone-guard] push error {type(e).__name__}", flush=True)
        return "running"


def loop(step, every: float, phone, on_read_fail=None, stop: "threading.Event | None" = None) -> None:
    """One line: never exits on error; reconnects; alerts once when consecutive unreadables reach the threshold."""
    stop = stop or threading.Event()
    bad = 0
    while not stop.is_set():
        wait = every
        try:
            step()
            bad = 0
        except DeviceDown as e:
            print(f"[phone-guard] phone unreachable: {e}", flush=True)
            wait = 10
            try:
                phone.connect()
            except DeviceDown:
                pass
        except Exception as e:                   # ⛔ do not log the exception text: it may hold numbers / SMS text
            bad += 1
            print(f"[phone-guard] {type(e).__name__}" + (f":{e}" if isinstance(e, ReadError) else ""), flush=True)
            if bad == READ_FAIL_ALERT and on_read_fail:
                on_read_fail()
            wait = max(every, 5)
        stop.wait(wait)


def background(fn, *args) -> Future:
    """Compute on another thread (number judging may wait a minute on a model, ⛔ must not block new SMS)."""
    out: Future = Future()

    def run():
        try:
            out.set_result(fn(*args))
        except Exception as e:
            out.set_exception(e)

    threading.Thread(target=run, daemon=True).start()
    return out


def inbox_step(phone, state_dir: Path, push):
    """One step of the inbox line. The progress file is read only on the first step: a broken one fails this line only, ⛔ not the call hangup."""
    box: "list[Inbox]" = []

    def step():
        if not box:
            box.append(Inbox(phone, State(state_dir / "watch.json"), push, submit=background))
        box[0].tick()

    return step


def serve(phone: Phone, state_dir: Path, push=default_push) -> int:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(state_dir / "watch.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[phone-guard] one is already running", file=sys.stderr)
        return 1
    calls = CallLine(phone, push, submit=background)

    def read_failed():
        push("大陆卡守卫读不到手机短信 / 通话记录", "手机在线,但短信或通话记录(或本机的进度文件)连续读不出来,新短信和来电通知可能没推。"
             "来电挂断另走一条线。请让 gideon-android 查一下。", DOWN_CATEGORY, f"phone-read-fail:{int(time.time()) // 86400}")

    def call_failed():
        background(push, "大陆卡守卫读不到通话状态", "手机在线,但通话状态连续读不出来,来电时这边可能不会挂断(手机上的拦截应用照常)。"
             "请让 gideon-android 查一下。", DOWN_CATEGORY, f"phone-call-fail:{int(time.time()) // 86400}")

    print("[phone-guard] started", flush=True)
    step = inbox_step(phone, state_dir, push)
    threading.Thread(target=loop, args=(step, INBOX_POLL_S, phone, read_failed), daemon=True).start()
    loop(calls.tick, CALL_POLL_S, phone, call_failed)
    return 0


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="phone-guard", description="Mainland-SIM guard: hang up calls, push SMS / calls to Alex")
    ap.add_argument("--dry-run", action="store_true",
                    help="read one round and only print what would be pushed (SMS text as a length): no push, no hangup; needs --state-dir")
    ap.add_argument("--state-dir", default="", help="temporary progress directory for a dry run (⛔ not the live one)")
    ap.add_argument("--from-start", action="store_true", help="in a dry run treat existing records as new (to check parsing)")
    a = ap.parse_args(argv)
    home = checkin_home()
    live = home / "state" / "phone"
    if a.dry_run != bool(a.state_dir) or (a.from_start and not a.dry_run):
        ap.error("--dry-run and --state-dir go together; --from-start is for dry runs only")
    if a.dry_run and Path(a.state_dir).resolve() == live.resolve():
        ap.error("a dry run cannot use the live progress directory")
    # ⛔ SMS text goes into no model: the plain-wording gate would have a model (maybe cloud) rewrite a failing body. All pushes here are built by code, so turn it off.
    os.environ["GIDEON_PLAIN"] = "off"

    def addr() -> str:
        try:
            return (home / "state" / "adb_wifi.txt").read_text().strip()
        except OSError:
            return ""

    phone = Phone(adb_path(), addr)
    if not a.dry_run:
        return serve(phone, live)

    def dry(title, body, category, request_id):
        if category == SMS_CATEGORY:          # dry-run output is read by people / agents: ⛔ no raw text
            head, _, text = body.partition("\n\n")
            body = f"{head}\n\n({len(text)} chars of text, not printed in a dry run)"
        print(f"--- {category} {request_id}\n{title}\n{body}")
        return "succeeded"

    state = State(Path(a.state_dir) / "watch.json")
    if a.from_start:
        state.data = {k: {"id": 0, "date": 0, "pending": {}} for k in ("sms", "call")}
    phone.connect()
    Inbox(phone, state, dry).tick()
    print("call state:", phoneguard.parse_call_state(phone.shell(phoneguard.CALL_PROBE)))
    return 0
