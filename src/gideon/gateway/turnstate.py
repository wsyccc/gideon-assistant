# -*- coding: utf-8 -*-
"""Types for one butler conversation turn: reply `Reply`, request `Request`, and the `Turn` flowing through the graph.

Request and state are separate: `Request` is what is fixed when the turn arrives (assembled prompt / original words / thread / speaker identity / switches), `Turn` is what the nodes record
(messages sent, tool table, round count, how often each gate bounced…). The graph itself is in `handleflow.py`, manual docs/design/gateway.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .toolloop import latest_question, partial_text
from .tools import cap_id


@dataclass(frozen=True)
class Persona:
    """One turn under a read-only family member profile: only the capabilities in allow, ⛔ no capability catalog / list-all / asking experts / recording gaps / read-only tools;
    system replaces the whole butler prompt; denied is what the model is told when it calls a tool outside the list. The executor also blocks by profile (gideon/readonly)."""
    allow: tuple[str, ...]
    system: str
    denied: str


@dataclass
class Reply:
    text: str
    calls: list[dict] = field(default_factory=list)
    rounds: int = 0
    degraded: str = ""
    evidence: str = ""                 # what this turn's read-only tools returned (for review of the draft, ⛔ no write results)
    live_checked: bool = False         # a live school query really ran this turn (school.exs_search / klasso_search)
    cache_used: bool = False           # the school content cache was really queried this turn (the bot records "this thread's answer came from cache" to judge whether the next message challenges it)
    gap: dict | None = None            # gap recorded this turn ({gap_id, outcome}); no gap = None
    unsure: bool = False               # check fully before answering: still "not sure / ask the school" after a bounce → the bot escalates Codex → Claude
    mail_unread: bool = False          # an original-email fact question ran out of bounces without reading the email: the reply is an unchecked guess; ⛔ do not send it even if escalation fails
    deals: dict | None = None          # deals question: {"check": criteria for the rewrite, "answer": code-assembled answer}; the bot's plain-language rewrite must pass it too, no escalation


@dataclass(frozen=True)
class Request:
    """This turn's request (field meanings in `agent.handle`)."""
    prompt: str                        # the assembled prompt (thread context + latest message)
    principal_kind: str
    principal_id: str
    message_id: str
    llm: Any
    executor: Any
    now: datetime | None = None
    gap_reporter: Any = None
    read_tools: dict | None = None
    cache_bypass: bool = False
    source_guard: dict | None = None
    lark_style: str = ""
    expert_asker: Any = None
    exhaust: dict | None = None
    extra_tools: tuple[str, ...] = ()
    deals_question: str | None = None
    persona: Persona | None = None
    hidden_caps: tuple[str, ...] = ()  # capabilities the model may not use this turn
    max_rounds: int = 10
    deadline_s: float = 540.0
    owner_confirm: frozenset = frozenset()

    @property
    def question(self) -> str:
        """Original words (the question carried by exhaust / deals_question; otherwise the latest message from the assembled prompt)."""
        return str((self.exhaust or {}).get("question") or self.deals_question or latest_question(self.prompt))

    @property
    def thread(self) -> str:
        """Thread context (used by the deals gate to detect follow-ups); system threads / non-chat entry = ''."""
        return self.prompt if self.deals_question is not None else ""


@dataclass
class Turn:
    """State of one turn as it flows through the graph. Nodes mutate it in place (live object, ⛔ not checkpointed)."""
    req: Request
    reg: Any = None
    speaker: Any = None
    out: Reply | None = None           # once set, this is the turn's result
    out_logged: bool = True            # False = handed out directly, not into the mistake book (code-built deals answer / source bounce / cache lookup failed)
    # —— tools and messages
    msgs: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    all_tools: list = field(default_factory=list)
    picked: set = field(default_factory=set)
    read_tools: dict = field(default_factory=dict)
    gap_reporter: Any = None
    expert_asker: Any = None
    user_q: str = ""
    safe_q: str = ""                   # downgrade echo uses only the fully redacted latest message
    # —— what was found this turn
    calls: list = field(default_factory=list)
    seen: list = field(default_factory=list)       # what read-only tools returned
    sources: list = field(default_factory=list)    # sources of email addresses (mailguard)
    gap: dict | None = None
    tried: bool = False                # whether an existing tool / read-only tool was really called (look first, judge after)
    challenged: bool = False           # the first gap report was bounced once
    cache_used: bool = False
    live_checked: bool = False         # when the cache was judged wrong, a live query must really run to count as re-checking
    exs_live: bool = False             # the EXS portal was really read this turn (only this counts when a parent says "go look in the portal")
    high_seen: bool = False            # any high-priority source this turn (prefetched / read by a tool)
    expanded: bool = False             # the model called list-all → all tools
    # —— usage cards
    carded: set = field(default_factory=set)
    gated: set = field(default_factory=set)        # call keys not executed because "read the card first": re-calling next round with the card is not looping
    shown: set = field(default_factory=set)        # capabilities whose card was just given: counted as read only next round
    # —— loop control
    started: float = 0.0
    rnd: int = 0
    reply: str = ""                    # this round's model text (goes through the gates)
    content: str = ""                  # what the model said alongside tool calls
    tcs: list = field(default_factory=list)
    force: bool = False                # looping / text call handled: give no more tools
    text_ran: bool = False             # textual tool calls are parsed and run only once
    prev_keys: set = field(default_factory=set)    # last round's (tool, normalized args); seen again = looping
    compacted: bool = False            # retried once after compaction on context overflow
    # —— bounce counts per gate
    leaked: bool = False
    forced_live: bool = False
    exhaust_tries: int = 0
    deals_retries: int = 0
    guard_retried: bool = False
    link_retried: bool = False
    link_prev: Reply | None = None     # the version before a bounce (passed other checks): send it if the add-links round fails / invents a URL
    # —— passed between gates
    unread: list = field(default_factory=list)     # original-email fact question without reading the email
    dctx: Any = None                   # deals gate context
    deals_why: str | None = None       # last failure reason from the deals gate
    deals_out: dict | None = None      # the DB was also checked: the outgoing draft must carry the deals criteria too
    bounce: list = field(default_factory=list)     # messages appended for the model on bounce

    @property
    def notools(self) -> bool:
        return self.force or self.rnd > self.req.max_rounds

    @property
    def evidence(self) -> str:
        return "\n".join(self.seen)[-8000:]

    def partial(self, rnd: int, degraded: str) -> Reply:
        """Downgraded answer: say what was checked and what was not found (⛔ no invented answer), mark unsure so the caller escalates."""
        return Reply(text=partial_text(self.safe_q, self.calls, self.seen, reg=self.reg), calls=self.calls, rounds=rnd,
                     degraded=degraded, gap=self.gap, unsure=True, evidence=self.evidence)

    def give_up(self, degraded: str, rnd: int | None = None) -> None:
        """The turn cannot go on: failed in the add-links round → send the pre-bounce version; otherwise downgrade honestly."""
        self.out = self.link_prev if self.link_prev is not None else self.partial(self.rnd if rnd is None else rnd, degraded)

    def add_tools(self, caps) -> None:
        """Add these capabilities' tools to this turn's tool table (no duplicates)."""
        want = set(caps)
        have = {t["function"]["name"] for t in self.tools}
        self.tools.extend(t for t in self.all_tools
                          if cap_id(t["function"]["name"]) in want and t["function"]["name"] not in have)

    def say_back(self, ask: str, draft: str | None = None) -> None:
        """Bounce: this model reply + one sentence on what to change."""
        self.bounce = [{"role": "assistant", "content": self.reply if draft is None else draft},
                       {"role": "user", "content": ask}]
