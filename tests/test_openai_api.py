# -*- coding: utf-8 -*-
"""openai_api tier: spends only gifted credit, the key never leaves friday, used up / inestimable falls back to the existing chain. Pool and OpenAI are both stand-ins."""
from __future__ import annotations

import fcntl
import json
import socket
import threading
import time

import pytest

from gideon.agents import openai_api as OA
from gideon.agents import poolclient as PC
from gideon.agents import runner as AR
from gideon.agents.base import AgentTask, Attempt
from gideon.agents.modelprefs import Chain, effective

NOW = 1_800_000_000.0
KEY = "sk-proj-" + "A1b2" * 10
ACCOUNT = "codex-api:codex_a"


REAL_LEDGER_DIR = OA.ledger_dir          # take the original function at collection (conftest later points it at a temp dir)


def lot(est=71.0, **over):
    row = {"account": ACCOUNT, "kind": "gift", "est": est, "margin": 7.0, "usable": est is not None and est > 7.0, "reliable": True,
           "expires_at": NOW + 86400 * 20, "reported_at": NOW - 3600}
    return {**row, **over}


def keys(*lots, account=ACCOUNT):
    return [{"account": account, "judged": list(lots)}]


@pytest.fixture
def friday(monkeypatch):
    """This host = friday, the pool says there is $71 of gifted credit. Change `state["keys"]` to change the pool reading."""
    state = {"keys": keys(lot()), "reads": 0}

    def read():
        state["reads"] += 1
        return state["keys"]

    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    monkeypatch.setattr(OA, "_read_keys", read)
    monkeypatch.setattr(OA.time, "time", lambda: NOW)
    return state


def pool_key(monkeypatch, *, pool_host=True, account=ACCOUNT, tier="paid"):
    """Stand-in for the pool's paid slot; returns the recorded (pick arguments, reports)."""
    seen = {"pick": [], "report": []}
    monkeypatch.setattr(PC, "account_list", lambda family, **kw: [{"name": "codex_seat"}, {"name": "codex_a"}])

    def pick(args, **kw):
        seen["pick"].append(args)
        return {"rc": 0, "result": {"kind": "choice", "account": account, "name": "codex_a", "tier": tier, "key_sha": "c159ee5c"},
                "remote": {"pool_host": pool_host}}

    monkeypatch.setattr(PC, "pick_family", pick)
    monkeypatch.setattr(OA.PF, "load_env", lambda out: ({"CODEX_API_KEY": KEY}, ""))
    monkeypatch.setattr(OA.CX, "report", lambda account, outcome, **kw: seen["report"].append((account, outcome, kw)) or True)
    return seen


def answer(text="ok", status="completed", usage=(1000, 200)):
    return json.dumps({"status": status, "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
                       "output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": text}]}]})


class Post:
    def __init__(self, status=200, body=None, exc=None):
        self.status, self.body, self.exc, self.calls = status, body if body is not None else answer(), exc, []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, json.loads(body), timeout))
        if self.exc:
            raise self.exc
        return self.status, self.body


def task(**over):
    return AgentTask(**{"name": "t-judge", "prompt": "does this count?", "expect": "text", **over})


class Fake:
    def __init__(self, name, ran):
        self.name, self.ran = name, ran

    def run(self, task, cwd=None, **kw):
        self.ran.append(self.name)
        return Attempt(self.name, "ok"), "from " + self.name


def fakes(ran, **over):
    return {**{n: Fake(n, ran) for n in AR.CHAIN}, **over}


# ---------------------------------------------------------------- how much of the gift is left

@pytest.mark.parametrize("row", [
    lot(est=7.0),                                  # down to the safety margin
    lot(est=0.0),
    lot(usable=False),
    lot(reliable=False),                           # reading too old / hit a cap = cannot be estimated
    lot(expires_at=NOW - 1),                       # expired
    lot(expires_at="next month"),                  # unreadable expiry date
    lot(est=None, usable=True),
    lot(reported_at=None),
    lot(kind="purchased"),                         # bought / postpaid: not a gift, ⛔ spends real money
    lot(kind="postpaid"),
])
def test_view_rejects_lots_that_are_not_spendable_gift(row):
    # removing any filter in view makes the matching row count as spendable
    assert OA.view(keys(row), NOW, lambda s: 0.0) == []


def test_view_only_openai_accounts_and_counts_local_spend():
    assert OA.view(keys(lot(), account="claude-api:claude"), NOW, lambda s: 0.0) == []
    got = OA.view(keys(lot(71), lot(40, margin=4.0, reported_at=NOW - 60)), NOW, lambda s: 5.0)
    assert [(g.account, g.remaining, g.margin) for g in got] == [(ACCOUNT, 106.0, 11.0)]
    seen = []
    OA.view(keys(lot(71), lot(40, reported_at=NOW - 60)), NOW, lambda s: seen.append(s) or 0.0)
    assert seen == [NOW - 3600]                    # counted from the earliest reading (rather over-deduct)
    assert OA.view(keys(lot(71)), NOW, lambda s: 65.0) == []         # local spend down to the margin = used up


def test_spend_ledger_last_row_per_call_wins_and_respects_window():
    OA.record_spend({"id": "a", "at": NOW, "account": ACCOUNT, "cost": 0.5})
    OA.record_spend({"id": "a", "at": NOW, "account": ACCOUNT, "cost": 0.02})       # actual overwrites the pre-record
    OA.record_spend({"id": "b", "at": NOW - 10000, "account": ACCOUNT, "cost": 1.0})  # long before the reading: already in the bill
    assert OA.spent_since(NOW - 10) == pytest.approx(0.02)


def test_spend_on_another_key_counts_too():
    # two keys of one org each register the same 71: after one spends 70 the other has too little (red if deducted per account)
    OA.record_spend({"id": "c", "at": NOW, "account": "codex-api:other", "cost": 70.0})
    two = keys(lot()) + keys(lot(account="codex-api:other"), account="codex-api:other")
    assert OA.view(two, NOW, OA.spent_since) == []


def test_half_written_line_does_not_swallow_the_next_record():
    # red if the newline repair in record_spend is removed → the new pre-record joins the broken line and is lost whole
    OA.record_spend({"id": "a", "at": NOW, "account": ACCOUNT, "cost": 0.5})
    with OA.spend_path().open("ab") as fh:
        fh.write('{"id": "half", "task": "é'.encode("utf-8")[:-1])
    OA.record_spend({"id": "b", "at": NOW, "account": ACCOUNT, "cost": 1.0})
    assert OA.spent_since(NOW) == pytest.approx(1.5)


def test_ledger_does_not_follow_state_dir_env(monkeypatch, tmp_path):
    # red if the ledger follows agents_dir() → switching state dir starts another ledger
    here = REAL_LEDGER_DIR()
    for name in ("GIDEON_STATE_DIR", "XDG_STATE_HOME", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))
    assert REAL_LEDGER_DIR() == here


def test_spend_counts_shortly_before_the_billing_reading():
    # billing page lag: a direct call half an hour before the reading may not be in the balance yet, still deducted (red without BILLING_LAG_S)
    OA.record_spend({"id": "a", "at": NOW - 1800, "account": ACCOUNT, "cost": 0.5})
    assert OA.spent_since(NOW) == pytest.approx(0.5)


def test_gift_never_asks_pool_off_friday(monkeypatch):
    monkeypatch.setattr(OA, "_read_keys", lambda: pytest.fail("other machines should not ask the pool"))
    got, why = OA.gifts()                          # conftest: identity mac
    assert got == [] and "friday" in why


def test_gift_pool_unreadable_and_disabled(friday, monkeypatch):
    def boom():
        raise PC.PoolUnreachable("x")

    monkeypatch.setattr(OA, "_read_keys", boom)
    got, why = OA.gifts()
    assert got == [] and "PoolUnreachable" in why
    monkeypatch.setattr(OA, "load_conf", lambda path=None: None)
    assert OA.gifts()[0] == []


def test_gift_caches_pool_read(friday):
    assert OA.gifts()[0][0].account == ACCOUNT and OA.gifts()[0] and friday["reads"] == 1


@pytest.mark.parametrize("text", ["enabled = false\n", "enabled = true\n", "[price.x]\ninput = 'a'\n", "not toml ["])
def test_bad_or_off_config_disables_the_tier(tmp_path, text):
    p = tmp_path / "openai_api.toml"
    p.write_text(text, encoding="utf-8")
    assert OA.load_conf(p) is None


def test_repo_config_prices_the_models_codex_tiers_use():
    # red if the tier table changes model without a price → the whole tier is disabled
    from gideon.agents import modeltiers as MT
    conf = OA.load_conf()
    for name in ("codex.default", "codex.review", "codex.doctor"):
        assert conf.cost(MT.seed()[name].model, 1, 1) is not None, name


# ---------------------------------------------------------------- chain order: gift first, fall back when used up

def test_chain_puts_openai_first_only_when_gift_available(friday):
    base = tuple(AR.effective(AR.CHAIN, AR._wall()))
    assert tuple(AR.active_chain(AR.CHAIN)) == ("openai_api", *base)
    for level_chain in (AR.REVIEW_CHAIN, AR.CLOUD_CHAIN, AR.DOCTOR_CHAIN):
        assert AR.active_chain(level_chain)[0] == "openai_api"
    friday["keys"] = keys(lot(est=0.0))
    OA._MEMO.clear()
    assert tuple(AR.active_chain(AR.CHAIN)) == base          # acceptance: gift is 0 → original chain


def test_single_tier_slices_and_code_review_are_left_alone(friday):
    full = AR.active_chain(AR.CHAIN)
    assert tuple(AR.active_chain(("claude",))) == ("claude",)
    assert "openai_api" not in AR.active_chain(full[2:])
    assert "openai_api" not in AR.active_chain(Chain(("codex", "claude"), fixed=True))
    assert tuple(AR.active_chain(full)) == tuple(full)       # reordering twice does not stack


def test_doctor_style_effective_chain_still_gets_it(friday):
    # doctor.run.active_chain runs effective() first, then passes the result to run_agent: the whole chain's tiers must carry over
    ran = []
    got = Fake("openai_api", ran)
    res = AR.run_agent(task(), backends=fakes(ran, openai_api=got), chain=effective(AR.DOCTOR_CHAIN, AR._wall()))
    assert res.backend == "openai_api" and ran == ["openai_api"]


def test_run_agent_uses_gift_first_then_falls_back_when_used_up(friday, monkeypatch):
    pool_key(monkeypatch)
    ran = []
    post = Post()
    backends = fakes(ran, openai_api=OA.OpenAIApiBackend(post))
    res = AR.run_agent(task(), backends=backends)
    assert res.backend == "openai_api" and res.text == "ok" and ran == [] and len(post.calls) == 1
    friday["keys"] = keys(lot(est=0.0))
    OA._MEMO.clear()
    res = AR.run_agent(task(), backends=backends)
    assert res.backend == "qwen" and ran == ["qwen"] and len(post.calls) == 1


def test_run_agent_tool_tasks_skip_to_existing_chain(friday, monkeypatch):
    pool_key(monkeypatch)
    ran, post = [], Post()
    res = AR.run_agent(task(tools="write"), backends=fakes(ran, openai_api=OA.OpenAIApiBackend(post)))
    assert res.backend == "qwen" and not post.calls
    assert [(a.backend, a.status) for a in res.attempts] == [("openai_api", "skipped"), ("qwen", "ok")]


def test_high_level_drafts_without_gift_and_reviews_with_it(friday):
    # draft and review models must not be the same direct model: red if the openai_api filter line in high.py is removed → draft lands on openai_api
    class Gift(Fake):
        def run(self, task, cwd=None, **kw):
            self.ran.append(self.name)
            return Attempt(self.name, "ok"), '{"verdict": "pass", "comments": []}'

    ran = []
    res = AR.run_agent(task(level="high"), backends=fakes(ran, openai_api=Gift("openai_api", ran)))
    assert res.ok and ran == ["qwen", "openai_api"]


def test_run_agent_without_that_backend_does_not_list_it(friday):
    ran = []
    res = AR.run_agent(task(), backends=fakes(ran))
    assert [a.backend for a in res.attempts] == ["qwen"]


def test_backend_filter_accepts_a_plain_tuple_order(friday, monkeypatch):
    # the caller swaps active_chain for one returning a plain tuple (own backends, no direct tier): red if filtering assumes `fixed` → AttributeError
    monkeypatch.setattr(AR, "active_chain", lambda chain=None, now=None: ("openai_api", "qwen"))
    res = AR.run_agent(task(), backends=fakes([]))
    assert res.backend == "qwen" and [a.backend for a in res.attempts] == ["qwen"]


def test_plain_rewrite_tier_count_matches_longer_chain(friday):
    from gideon import plainout
    assert plainout.default_rewrite().tiers == len(AR.CHAIN) + 1


def test_plain_rewrite_retry_keeps_manual_order(friday, monkeypatch):
    # agy manually ordered before claude: the slice passed on for retry is marked use-as-is (red if the mark is lost → the Claude-first window reorders it)
    from gideon import plainout
    chains = []

    def run_agent(t, chain=None, **kw):
        chains.append(chain)
        return type("R", (), {"ok": False, "backend": "", "text": ""})()

    monkeypatch.setattr(AR, "run_agent", run_agent)
    monkeypatch.setattr(AR, "active_chain", lambda chain=None, now=None: Chain(("codex", "agy", "claude"), fixed=True))
    plainout.default_rewrite()("p", 1)
    assert chains[0] == ("agy", "claude") and chains[0].fixed
    assert tuple(effective(chains[0], AR._wall())) == ("agy", "claude")


# ---------------------------------------------------------------- one call

def test_success_request_shape_key_stays_in_header_and_spend_is_real(friday, monkeypatch):
    seen, post = pool_key(monkeypatch), Post()
    att, text = OA.OpenAIApiBackend(post).run(task())
    url, headers, body, _ = post.calls[0]
    assert (att.status, text, url) == ("ok", "ok", "https://api.openai.com/v1/responses")
    assert headers["Authorization"] == "Bearer " + KEY
    assert body["model"] and body["store"] is False and body["max_output_tokens"] == OA.load_conf().max_output_tokens
    assert body["input"][0]["content"] == [{"type": "input_text", "text": "does this count?"}]
    assert "tools" not in body                     # ⛔ no built-in tools
    assert body["service_tier"] == "default"       # estimate at the standard tier
    # reach the paid slot only by avoiding every subscription account
    assert seen["pick"][0]["avoid"] == ["codex:codex_seat", "codex:codex_a"] and seen["pick"][0]["allow_paid"] is True
    ledger = OA.spend_path().read_text(encoding="utf-8")
    assert KEY not in ledger + att.detail and "does this count" not in ledger
    assert OA.spent_since(0) == pytest.approx((1000 * 4 + 200 * 15) / 1e6)


def test_images_go_as_data_urls(friday, monkeypatch, tmp_path):
    pool_key(monkeypatch)
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG")
    post = Post()
    OA.OpenAIApiBackend(post).run(task(images=(str(img),)))
    part = post.calls[0][2]["input"][0]["content"][1]
    assert part["type"] == "input_image" and part["image_url"].startswith("data:image/png;base64,")
    assert part["detail"] == "high"             # unset = auto, the per-image token estimate is then no upper bound (red if removed)


@pytest.mark.parametrize("pool", [{"pool_host": False}, {"account": "codex-api:codex_seat"}, {"tier": "subscription"}])
def test_no_call_unless_pool_hands_that_key_on_friday(friday, monkeypatch, pool):
    pool_key(monkeypatch, **pool)
    post = Post()
    att = OA.OpenAIApiBackend(post).run(task())
    assert att.status == "unavailable" and not post.calls and OA.spent_since(0) == 0


def test_takes_whichever_gift_key_the_pool_hands_out(friday, monkeypatch):
    # both keys have gifts and the pool gives the later-expiring one → still used (red if only the first is accepted), booked on the one actually used
    other = "codex-api:codex_seat"
    friday["keys"] = keys(lot(expires_at=NOW + 86400)) + keys(lot(account=other), account=other)
    pool_key(monkeypatch, account=other)
    att, _ = OA.OpenAIApiBackend(Post()).run(task())
    booked = {json.loads(ln)["account"] for ln in OA.spend_path().read_text(encoding="utf-8").splitlines()}
    assert att.status == "ok" and booked == {other}


def test_no_call_when_cost_unknown_or_would_cross_margin(friday, monkeypatch):
    pool_key(monkeypatch)
    post = Post()
    monkeypatch.setattr(OA, "load_conf", lambda path=None: OA.Conf(100, 0, {}))
    assert "can't estimate" in OA.OpenAIApiBackend(post).run(task()).detail
    monkeypatch.setattr(OA, "load_conf", lambda path=None: OA.Conf(10_000_000, 0, {"gpt-6.2-sol": (4, 15)}))
    assert "safety margin" in OA.OpenAIApiBackend(post).run(task()).detail
    assert not post.calls


def test_timeout_keeps_worst_case_spend(friday, monkeypatch):
    pool_key(monkeypatch)
    att = OA.OpenAIApiBackend(Post(exc=TimeoutError())).run(task())
    assert att.status == "timeout" and OA.spent_since(0) > 0.4


@pytest.mark.parametrize("status,kind,want,report", [
    (429, "quota_exhausted", "rate_limited", ["limited"]),
    (401, "auth_failed", "auth", ["auth_failed"]),
    (429, "", "rate_limited", []),                 # per-minute limit: transient, ⛔ no key cooldown
    (500, "", "failed", []),
])
def test_refusals_are_judged_by_pool_and_cost_nothing(friday, monkeypatch, status, kind, want, report):
    seen = pool_key(monkeypatch)
    asked = []
    monkeypatch.setattr(PC, "judge_text", lambda text, family, scope, **kw: asked.append((family, scope)) or PC.Verdict(kind=kind))
    att = OA.OpenAIApiBackend(Post(status=status, body=f'{{"error":"bad {KEY}"}}')).run(task())
    assert att.status == want and [r[1] for r in seen["report"]] == report and asked == [("api", "full")]
    assert KEY not in att.detail + json.dumps([{k: v for k, v in r[2].items() if k != "call_fn"} for r in seen["report"]])
    assert all(callable(r[2]["call_fn"]) for r in seen["report"])   # reports to the pool carry a time limit
    spent = OA.spent_since(0)
    assert spent == 0 if status < 500 else spent > 0.4     # 5xx may already have run, book the worst case


@pytest.mark.parametrize("status", [502, 504, 302])
def test_unclear_statuses_keep_worst_case_spend(friday, monkeypatch, status):
    pool_key(monkeypatch)
    monkeypatch.setattr(PC, "judge_text", lambda text, family, scope, **kw: PC.Verdict())
    att = OA.OpenAIApiBackend(Post(status=status, body="x")).run(task())
    assert att.status == "failed" and OA.spent_since(0) > 0.4


def test_whole_request_has_a_deadline(friday, monkeypatch):
    # the peer keeps sending and no single socket read times out: the total limit still times out, worst case stays booked (red if self._post is called directly → waits until released)
    pool_key(monkeypatch)
    monkeypatch.setattr(OA, "MIN_POST_S", 0.0)
    release = threading.Event()

    def stuck(url, headers, body, timeout):
        release.wait(5)
        return 200, answer()

    try:
        att = OA.OpenAIApiBackend(stuck).run(task(timeout_sec=0.2))
    finally:
        release.set()
    assert not isinstance(att, tuple) and att.status == "timeout" and OA.spent_since(0) > 0.1


def test_waiting_for_the_ledger_lock_counts_and_releases_the_reservation(friday, monkeypatch):
    pool_key(monkeypatch)
    clock, real = [0.0], OA.reserve
    monkeypatch.setattr(OA, "_clock", lambda: clock[0])

    def slow(*a):
        got = real(*a)
        clock[0] += 238
        return got

    monkeypatch.setattr(OA, "reserve", slow)
    post = Post()
    att = OA.OpenAIApiBackend(post).run(task(timeout_sec=240))
    assert att.status == "timeout" and not post.calls and OA.spent_since(0) == 0


def test_bare_credentials_are_masked_for_every_cloud_tier(friday):
    # red if the runner only masks labelled secrets → a bare key / JWT leaves as is
    jwt = "eyJ" + "a1B2" * 5 + "." + "c3D4" * 5 + "." + "e5F6" * 5
    sha = "bd9855f1a6b9" + "0" * 28
    seen = {}

    class Spy(Fake):
        def run(self, task, cwd=None, **kw):
            seen[self.name] = task.prompt
            return Attempt(self.name, "failed" if self.name != "claude" else "ok"), "ok"

    spies = {n: Spy(n, []) for n in ("openai_api", *AR.CHAIN)}
    AR.run_agent(task(prompt=f"look at {KEY} and {jwt}, commit {sha}"), backends=spies)
    assert KEY in seen.pop("qwen") and set(seen) == {"openai_api", "codex", "agy", "claude"}
    for text in seen.values():
        assert KEY not in text and jwt not in text and sha in text


@pytest.mark.parametrize("down,reviewer", [((), "agy"), (("agy",), "claude"), (("claude", "agy"), "codex")])
def test_codex_draft_is_not_reviewed_by_the_same_model_first(friday, down, reviewer):
    # Qwen unavailable, codex drafts: direct call does not review, codex reviews only when no one else can (red if reviewing follows REVIEW_CHAIN → openai_api goes first)
    ran = []

    class Tier(Fake):
        def run(self, task, cwd=None, **kw):
            review = task.name.endswith("-review")
            if self.name == "qwen" or (review and self.name in down):
                return Attempt(self.name, "unavailable")
            if review:
                self.ran.append(self.name)
            return Attempt(self.name, "ok"), '{"verdict": "pass", "comments": "fine"}' if review else "plan"

    res = AR.run_agent(task(level="high"), backends={n: Tier(n, ran) for n in ("openai_api", *AR.CHAIN)})
    assert res.ok and ran == [reviewer]


def test_trickled_response_is_cut_off_at_the_deadline():
    # the peer sends one byte every 0.05s: no single read times out, at the total limit it must raise and disconnect (red if reading reverts to one read() → returns only after 3s)
    srv = socket.create_server(("127.0.0.1", 0))
    closed = threading.Event()

    def serve():
        conn, _ = srv.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 60\r\n\r\n")
            try:
                for _ in range(60):
                    time.sleep(0.05)
                    conn.sendall(b"x")
            except OSError:
                closed.set()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            OA._post(f"http://127.0.0.1:{srv.getsockname()[1]}/", {}, b"{}", 0.3)
        assert time.monotonic() - started < 1.5 and closed.wait(2)
    finally:
        t.join(5)
        srv.close()


def test_ledger_lock_wait_is_bounded(friday, monkeypatch):
    # another process holds the ledger lock: give up at the time limit, no request sent (red with a blocking flock → waits until released)
    pool_key(monkeypatch)
    monkeypatch.setattr(OA, "MIN_POST_S", 0.1)
    release = threading.Event()
    post = Post()
    with open(f"{OA.spend_path()}.lock", "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        timer = threading.Timer(3.0, lambda: (release.set(), fcntl.flock(holder, fcntl.LOCK_UN)))
        timer.start()
        try:
            att = OA.OpenAIApiBackend(post).run(task(timeout_sec=0.5))
        finally:
            timer.cancel()
    assert att.status == "timeout" and not post.calls and not release.is_set()


def test_pool_calls_get_only_the_time_left(friday, monkeypatch):
    seen = []
    pool_key(monkeypatch)
    real = PC.pick_family
    monkeypatch.setattr(PC, "account_list", lambda family, **kw: seen.append(kw["timeout"]) or [])
    monkeypatch.setattr(PC, "pick_family", lambda args, **kw: seen.append(kw["timeout"]) or real(args))
    OA.OpenAIApiBackend(Post()).run(task(timeout_sec=12))
    assert len(seen) == 2 and all(0 < x <= 7 for x in seen)          # 12s minus the 5s reserved for the request


def test_answer_survives_a_ledger_that_cannot_be_updated(friday, monkeypatch):
    # updating the ledger fails after success (disk full): answer still used, the pre-recorded worst case remains (red if OSError escapes → a paid answer is lost)
    pool_key(monkeypatch)
    real = OA.record_spend

    def post(url, headers, body, timeout):
        def full(row):
            raise OSError(28, "No space left")
        monkeypatch.setattr(OA, "record_spend", full)
        return 200, answer()

    att, text = OA.OpenAIApiBackend(post).run(task())
    monkeypatch.setattr(OA, "record_spend", real)
    assert att.status == "ok" and text == "ok" and OA.spent_since(0) > 0.1


def test_caller_chosen_model_and_effort_are_used(friday, monkeypatch):
    # call site names high explicitly (mistake-book spot check): follow it, ⛔ not overridden by the tier table
    pool_key(monkeypatch)
    post = Post()
    OA.OpenAIApiBackend(post).run(task(tier="review", codex_effort="high"))
    assert post.calls[0][2]["reasoning"] == {"effort": "high"}
    att = OA.OpenAIApiBackend(post).run(task(codex_model="gpt-unpriced"))
    assert att.status == "unavailable" and len(post.calls) == 1


def test_image_estimate_cannot_be_configured_below_the_high_detail_cap(tmp_path):
    p = tmp_path / "openai_api.toml"
    p.write_text("enabled = true\nmax_output_tokens = 10\nimage_tokens = 0\n", encoding="utf-8")
    assert OA.load_conf(p) is None


def test_keeps_asking_past_several_keys_without_gift(friday, monkeypatch):
    pool_key(monkeypatch)

    def pick(args, **kw):
        n = sum(a.startswith("codex-api:no") for a in args["avoid"])
        account = f"codex-api:no{n}" if n < 5 else ACCOUNT
        return {"rc": 0, "result": {"kind": "choice", "account": account, "name": "x", "tier": "paid", "key_sha": "s"},
                "remote": {"pool_host": True}}

    monkeypatch.setattr(PC, "pick_family", pick)
    att, _ = OA.OpenAIApiBackend(Post()).run(task())
    assert att.status == "ok"


def test_codex_draft_on_another_model_keeps_the_normal_review_order(friday, monkeypatch):
    # draft and review models differ = not self-review, the direct call may review (red if only the backend name is checked → agy goes first)
    ran = []

    class Tier(Fake):
        def run(self, task, cwd=None, **kw):
            review = task.name.endswith("-review")
            if self.name == "qwen":
                return Attempt(self.name, "unavailable")
            if review:
                self.ran.append(self.name)
            return Attempt(self.name, "ok"), '{"verdict": "pass", "comments": "fine"}' if review else "plan"

    res = AR.run_agent(task(level="high", codex_model="gpt-other"),
                       backends={n: Tier(n, ran) for n in ("openai_api", *AR.CHAIN)})
    assert res.ok and ran == ["openai_api"]


def test_redirect_is_not_followed_with_the_key():
    req = OA.urllib.request.Request(OA.URL, headers={"Authorization": "Bearer " + KEY})
    assert OA._NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://elsewhere.invalid/") is None
    kinds = [type(h) for h in OA._OPENER.handlers]
    assert OA._NoRedirect in kinds and OA.urllib.request.HTTPRedirectHandler not in kinds


def test_reservation_rechecks_balance_under_lock(friday, monkeypatch):
    # enough at chain time, another process spent it before the pre-record: ⛔ no request (red if the recheck in reserve is removed)
    pool_key(monkeypatch)
    real = OA.pick_key

    def pick_then_someone_else_spends(wanted, *a):
        OA.record_spend({"id": "other", "at": NOW, "account": ACCOUNT, "cost": 70.0})
        return real(wanted, *a)

    monkeypatch.setattr(OA, "pick_key", pick_then_someone_else_spends)
    post = Post()
    att = OA.OpenAIApiBackend(post).run(task())
    assert att.status == "unavailable" and not post.calls and OA.spent_since(0) == pytest.approx(70.0)


def test_time_spent_getting_the_key_counts_against_task_timeout(friday, monkeypatch):
    pool_key(monkeypatch)
    clock, real = [0.0], OA.pick_key
    monkeypatch.setattr(OA, "_clock", lambda: clock[0])

    def slow(wanted, *a):
        clock[0] += 50
        return real(wanted, *a)

    monkeypatch.setattr(OA, "pick_key", slow)
    post = Post()
    OA.OpenAIApiBackend(post).run(task(timeout_sec=240))
    assert post.calls[0][3] == 190


@pytest.mark.parametrize("state,used,status", [
    ({"expires_at": NOW + 100}, 0, "unavailable"),   # the gift expires before the request would finish
    ({}, 238, "timeout"),                            # picking the key used up this order's time
])
def test_no_paid_request_when_gift_or_time_runs_out_first(friday, monkeypatch, state, used, status):
    friday["keys"] = keys(lot(**state))
    pool_key(monkeypatch)
    clock, real = [0.0], OA.pick_key
    monkeypatch.setattr(OA, "_clock", lambda: clock[0])

    def slow(wanted, *a):
        clock[0] += used
        return real(wanted, *a)

    monkeypatch.setattr(OA, "pick_key", slow)
    post = Post()
    att = OA.OpenAIApiBackend(post).run(task(timeout_sec=240))
    assert att.status == status and not post.calls and OA.spent_since(0) == 0


def test_asks_again_when_pool_hands_a_key_without_gift(friday, monkeypatch):
    pool_key(monkeypatch)
    asked = []

    def pick(args, **kw):
        asked.append(args["avoid"])
        account = "codex-api:nogift" if "codex-api:nogift" not in args["avoid"] else ACCOUNT
        return {"rc": 0, "result": {"kind": "choice", "account": account, "name": "x", "tier": "paid", "key_sha": "s"},
                "remote": {"pool_host": True}}

    monkeypatch.setattr(PC, "pick_family", pick)
    att, _ = OA.OpenAIApiBackend(Post()).run(task())
    assert att.status == "ok" and len(asked) == 2 and "codex-api:nogift" in asked[1]


def test_plain_rewrite_keeps_one_order_across_retries(friday, monkeypatch):
    # first pass goes direct, gift used up before retry: slicing by index must still start at qwen (red if reordering each time → qwen skipped)
    from gideon import plainout
    chains = []

    def run_agent(t, chain=None, **kw):
        chains.append(tuple(chain))
        return type("R", (), {"ok": True, "backend": chain[0], "text": "ok"})()

    monkeypatch.setattr(AR, "run_agent", run_agent)
    go = plainout.default_rewrite()
    go("p", 0)
    friday["keys"] = keys(lot(est=0.0))
    OA._MEMO.clear()
    go("p", 1)
    assert chains[0][0] == "openai_api" and chains[1][0] == "qwen"


@pytest.mark.parametrize("body", [answer(status="incomplete"), "not JSON", "[]"])
def test_unfinished_or_unreadable_answer_is_not_ok(friday, monkeypatch, body):
    pool_key(monkeypatch)
    att = OA.OpenAIApiBackend(Post(body=body)).run(task())
    assert att.status == "failed"


def test_reservation_is_on_disk_before_the_request_goes_out(friday, monkeypatch):
    # sending before the pre-record is on disk: if this host loses power after acceptance the entry is gone (red without fsync in record_spend)
    pool_key(monkeypatch)
    events, real = [], OA.os.fsync
    monkeypatch.setattr(OA.os, "fsync", lambda fd: events.append("fsync") or real(fd))

    def post(url, headers, body, timeout):
        events.append("post")
        return 200, answer()

    OA.OpenAIApiBackend(post).run(task())
    assert events.index("fsync") < events.index("post")


def test_no_request_when_the_reservation_cannot_be_synced(friday, monkeypatch):
    # cannot write to disk = ledger unreliable: ⛔ do not send (red if the fsync error is swallowed)
    pool_key(monkeypatch)

    def broken(fd):
        raise OSError("disk")

    monkeypatch.setattr(OA.os, "fsync", broken)
    post = Post()
    att = OA.OpenAIApiBackend(post).run(task())
    assert att.status == "unavailable" and not post.calls


@pytest.mark.parametrize("left,limit", [(100.0, None), (5.0, 5.0), (0.0, 2.1)])
def test_refusal_judging_and_reporting_share_one_budget(friday, monkeypatch, left, limit):
    # judging and reporting each getting a copy of the remaining time → downgrade at most twice as late; together they stay within what is left (only one 2s grace near the deadline)
    seen = pool_key(monkeypatch)
    clock, given = [0.0], []
    monkeypatch.setattr(OA, "_clock", lambda: clock[0])

    def judge(text, family, scope, *, timeout):
        given.append(timeout)
        clock[0] += timeout                       # judging is slow: uses all the time given
        return PC.Verdict(kind="auth_failed")

    monkeypatch.setattr(PC, "judge_text", judge)
    monkeypatch.setattr(PC, "report_outcome", lambda args, *, timeout: given.append(timeout) or {})
    OA.OpenAIApiBackend(Post())._refused(ACCOUNT, KEY, "c159ee5c", 401, "bad", left)
    seen["report"][0][2]["call_fn"]({})
    assert sum(given) <= (limit if limit is not None else 2 * PC.JUDGE_TIMEOUT_S)
    assert min(given) > 0 and (left < 100 or given[1] > 1)     # with enough time, reporting gets a decent limit


def test_ledger_survives_unicode_line_separators():
    # task name with U+2028: reading the ledger with splitlines breaks the entry and misses the deduction (red if reverted to splitlines)
    OA.record_spend({"id": "u", "at": NOW, "task": "a\u2028b\u0085c", "cost": 3.0})
    assert OA.spent_since(0) == 3.0


def test_ledger_appends_take_the_file_lock():
    # updating after the reply does not take the pre-record lock: half lines of two processes could interleave → the append itself must queue (red without flock in record_spend)
    OA.record_spend({"id": "a", "at": NOW, "cost": 1.0})
    with OA.spend_path().open("rb") as held:
        OA.fcntl.flock(held, OA.fcntl.LOCK_EX)
        t = threading.Thread(target=OA.record_spend, args=({"id": "b", "at": NOW, "cost": 2.0},))
        t.start()
        t.join(0.3)
        waited = t.is_alive()
        OA.fcntl.flock(held, OA.fcntl.LOCK_UN)
    t.join(5)
    assert waited and OA.spent_since(0) == 3.0
