# -*- coding: utf-8 -*-
"""gideon-doctor trigger criteria: does Alex's message look like dissatisfaction with the previous answer?
Pure code: never calls a model, never touches the network.

Design decision: don't review every conversation, only those where the owner sounds dissatisfied (insults, a strong
"that's wrong", questioning the answer). Prefer false positives over misses (false positives are filtered by the
scheduled step's local Qwen re-check / the cloud review; a miss means nobody ever looks at it):

- `STRONG`: insult / strong denial / "you didn't do what I asked" / repeating the previous message word for word ->
  case filed directly (no local-model check);
- `WEAK`: doubt (这不对吧 "that's wrong", 为啥 "why", 你确定 "are you sure"), correction (我说的是… "I meant", 不是 20 日 "not the 20th"), confusion (啥意思 "what?", 没看懂 "don't get it"), rephrasing
  the same request, escalate.PUSHBACK_RE -> case filed as weak; the scheduled step asks local Qwen first;
- "no earlier bot reply in the thread" (nothing to be unhappy about) is checked by the scheduled step after reading
  the thread, not here (the bot process must not make an extra Feishu read).

The regex word lists below match Chinese user messages and are Chinese by design.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..gateway import escalate

STRONG, WEAK = "strong", "weak"

#: Insults / emotional outbursts
INSULT_RE = re.compile(r"傻[逼bB屄叉]|你(真|好|太)?傻|犯傻|\bs\s?b\b|蠢|笨蛋|垃圾(?!回收|分类|桶|车|袋|日|处理|邮件|短信)|废物|智障|白痴|弱智|脑子(呢|有|进|坏)|妈的|他妈|tmd|卧槽|我靠|什么玩意|离谱|"
                       r"胡说|瞎说|乱说|乱讲|胡扯|扯淡|放屁|有病|无语|服了你|气死", re.I)
#: Strong denial
DENY_RE = re.compile(r"你(又|还|真的)?错了|大错|完全不对|根本(不对|不是|没)|不对不对|这不对[^吧]|这不对$|说错了|搞错|弄错|答非所问|"
                     r"不是这个意思|不是我要的|我不是这个意思|胡来|乱来|瞎搞|乱搞")
#: Did not do what was asked
DISOBEY_RE = re.compile(r"没(有)?按(我|照)|不按我|没照我|我(都)?说了|说过了|跟你说过|告诉过你|又忘|还是不行|还是没|怎么还是|怎么又|"
                        r"你(怎么)?没(看|查|读|做|听|发|改)|让你.{0,10}(结果|怎么|你却)|叫你.{0,10}(结果|怎么|你却)")
#: Doubt / correction / confusion (weak: also common in normal questions, re-checked by the local model)
DOUBT_RE = re.compile(r"不对吧|不对啊|不对$|^不对|对吗|是吗[?？]?$|真的吗|你确定|确定吗|为啥|为什么|凭什么|怎么回事|啥意思|什么意思|没看懂|看不懂|"
                      r"我说的是|我问的是|我的意思是|我是说|我要的是|不是让你|我让你|我叫你|^不是|不是\s*\d|而不是|有问题吧|不太行|不行吧")

SAME = 0.9          # near-identical to Alex's previous message in the thread = repeating an unfulfilled request -> strong
SIMILAR = 0.5       # same request rephrased -> weak
SAME_LEN = 0.8      # "word for word" also needs length ratio >= this (similarity divides by the shorter text, so a
                    # longer message containing the shorter one would otherwise score 1.0)


@dataclass(frozen=True)
class Signal:
    level: str          # strong / weak
    rule: str           # insult / deny / disobey / repeat-same / repeat / doubt / pushback
    hit: str            # matched text fragment (for the ledger / prompt)


def _clean(text: str) -> str:
    """Question forms like 对不对 / 是不是 ("right?") are not denials: strip them first so "这样对不对?" doesn't hit 不对 (wrong)."""
    return re.sub(r"对不对|是不是|行不行|好不好", "", (text or "").strip())


def classify(text: str, prior_user: list[str] = ()) -> Signal | None:
    """Alex's message + his earlier messages in this thread -> dissatisfaction signal (None = not unhappy).
    prior_user excludes the current message."""
    t = _clean(text)
    if not t:
        return None
    for rule, rx in (("insult", INSULT_RE), ("deny", DENY_RE), ("disobey", DISOBEY_RE)):
        m = rx.search(t)
        if m:
            return Signal(STRONG, rule, m.group(0))
    sims = [(escalate.similar(text, p), min(len(text), len(p)) / max(len(text), len(p), 1)) for p in prior_user if p]
    best = max((s for s, _ in sims), default=0.0)
    if sims and sims[-1][0] >= SAME and sims[-1][1] >= SAME_LEN:
        # Only vs. his immediately previous message (a normal request repeated turns later is not a repeat), and
        # lengths must be close (a follow-up that quotes the original is not "saying it again").
        return Signal(STRONG, "repeat-same", text[:40])
    m = DOUBT_RE.search(t)
    if m:
        return Signal(WEAK, "doubt", m.group(0))
    m = escalate.PUSHBACK_RE.search(t)
    if m:
        return Signal(WEAK, "pushback", m.group(0))
    if best >= SIMILAR:
        return Signal(WEAK, "repeat", text[:40])
    return None
