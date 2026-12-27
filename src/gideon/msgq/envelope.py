# -*- coding: utf-8 -*-
"""Envelope and queue config: an inbound adapter just fills its events into an `Envelope`; the queue knows nothing else."""
from __future__ import annotations

import dataclasses
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONFIG = Path("config") / "msgq.toml"
URGENT, NORMAL, BACKGROUND = 0, 1, 2


@dataclass(frozen=True)
class Envelope:
    source: str                      # origin: feishu / mcp …
    channel: str                     # consumer group: feishu:elsa, feishu:system … (each entry takes only its own)
    source_msg_id: str               # source message id; duplicates within a channel are processed once
    lane: str                        # session key: same key is serial, different keys run in parallel
    sender: str                      # speaker in the session (group topic = topic|person): only consecutive ones from the same person are batched
    person: str = ""                 # which person (rate limit; send confirmation checks "they said something afterwards")
    text: str = ""
    attachments: list = field(default_factory=list)
    reply: dict = field(default_factory=dict)        # reply channel (known to the outbound adapter)
    priority: int = NORMAL           # 0 urgent (confirm / cancel) jumps the queue, 2 background
    solo: bool = False               # not batched; a topic barrier (what was collected before is delivered and finalized first)
    private: bool = False
    received: float = 0.0            # time received (epoch seconds); 0 = set when stored
    payload: dict = field(default_factory=dict)      # the adapter's original event; deleted from the store once processed

    def doc(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def of(cls, doc: dict) -> "Envelope":
        return cls(**{f.name: doc[f.name] for f in dataclasses.fields(cls) if f.name in doc})


@dataclass(frozen=True)
class Cfg:
    bots: tuple = ()
    workers: int = 3
    quiet_s: float = 6.0
    lease_s: float = 90.0
    hard_timeout_s: float = 1800.0
    max_attempts: int = 3
    rate_per_min: int = 20
    rate_defer_s: float = 30.0
    min_free_mb: int = 400
    backlog_n: int = 15
    backlog_age_s: float = 600.0
    stale_s: float = 3600.0
    keep_done_days: int = 7


def load_cfg(root: Path = ROOT) -> Cfg:
    """config/msgq.toml → Cfg; no file = no queue. Misspelled key / non-positive number → ValueError (⛔ no silent default)."""
    p = root / CONFIG
    if not p.is_file():
        return Cfg()
    raw = dict(tomllib.loads(p.read_text(encoding="utf-8")).get("queue", {}))
    bots = raw.pop("bots", [])
    whole = {f.name: type(f.default) is int for f in dataclasses.fields(Cfg) if f.name != "bots"}

    def fine(k, v) -> bool:
        kinds = int if whole[k] else (int, float)
        return isinstance(v, kinds) and not isinstance(v, bool) and v > 0 and math.isfinite(v)
    bad = sorted(k for k, v in raw.items() if k not in whole or not fine(k, v))
    if not isinstance(bots, list) or not all(isinstance(b, str) for b in bots):
        bad.append("bots")
    if bad:
        raise ValueError(f"[queue] in {p} has unknown keys or keys with wrong type / value: {', '.join(bad)}")
    return Cfg(bots=tuple(bots), **raw)
