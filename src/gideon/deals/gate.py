# -*- coding: utf-8 -*-
"""Exit gate for deals questions + code-built replies (design docs/design/deals-kb.md, "Exit gate").

Design decision: Elsa must never give expired or wrong deals information, so offers in replies are checked in code, not
by prompting:
- A deals question (`is_deals`: catalog criteria / names an O<n> id / the thread previously cited [O<n>]) answered without
  actually calling deals.search -> fails (never answer offers from memory / the web).
- Offers in the reply are cited as [O<n>]; the id must be in this turn's KB results (statuses re-judged against today).
- One offer per line (except the "细节:" (details) line, which pairs "[O12] link"); amounts / dates / links on a line without
  an id = an offer of unknown origin.
- Valid offers found but none listed (only "not sure / check the official site") -> fails.
- A valid (active) line needs its deadline; one without a deadline (unverified) must say "no deadline stated, seen on
  <date>";
  inactive ones (expired / stale / superseded) must say expired / possibly broken explicitly (negations like "not expired"
  don't count) and never recommend them.
- Dates on a line may only be that offer's dates in the KB (start / end / seen / source dates, or ones in its title /
  condition text) or today; links only that offer's source links;
  valid offers with a public source link must include it.
Failing: the agent is rejected (at most `RETRIES` times); still failing -> `direct_fallback` (never substitute `render`'s whole
method card / offer list: that answers beside the question; the code replies for tracking / want-to-buy / slang / comparison
do answer it and are used as before). The plain-language exit (the bot's plainout.answer_gate) checks rewrites with the same
`check`. The reply format follows the question, never a three-part template.
Keyword regexes, reply templates and rejection reasons are Chinese by design (they parse Chinese replies / are fed back to
Elsa's Chinese-writing model / are read by the owner).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from .. import plainout
from ..timeutil import home_tz
from . import buy as B
from . import catalog as C
from . import kb as K
from . import manswer as MA
from . import methods as M
from . import jargon as J
from . import owncard as OC
from . import portals as P
from . import sources as S

CAP = "deals.search"
#: Line start of the basis lines in escalated-tier replies (`feishu_bot/deepanswer.render`)
QUOTE_HEAD = "依据:"
TOOL = "deals__search"
CITE_RE = re.compile(r"[〔【\[(（]\s*O(\d{1,12})\s*[〕】\])）]")
#: Method-KB [M<n>] ids; ANY_CITE_RE matches both KBs (group 1 = O / M, group 2 = number)
MCITE_RE = re.compile(r"[〔【\[(（]\s*M(\d{1,12})\s*[〕】\])）]")
ANY_CITE_RE = re.compile(r"[〔【\[(（]\s*([OM])(\d{1,12})\s*[〕】\])）]")
URL_RE = re.compile(r"https?://[^\s<>()()〔〕【】\[\]「」\"',,。;;、]+")
#: Source line ("细节:" in a Q&A reply is rejected by the answer gate, so source links go in "来源:〔O12〕链接"; same checks for both)
DETAIL_RE = re.compile(r"^\s*(?:细节|详情|来源)\s*[::]")
CONCLUSION_RE = re.compile(r"^\s*结论\s*[:：]\s*")
COUNT_SUMMARY_RE = re.compile(r"(?P<scope>.*?)现在有\s*(?P<n>[0-9]+)\s*[个条]\s*(?P<topic>.*?)有效"
                              r"(?P<kind>\s*offers?\b|的\s*方法)(?P<tail>.*)", re.I)
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
DATE_RES = (
    (re.compile(r"(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})(?!\d)"), "ymd"),
    (re.compile(r"(?<![\d/.])(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?(?!\d)"), "md"),
    (re.compile(r"(?<![\d/.:\w])(\d{1,2})/(\d{1,2})(?![\d/])"), "md"),
    (re.compile(r"(?i)(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?!\d)"), "Md"),
)
# Amounts / points / percentages / miles: compare value + unit together (a KB "$20" written as "20%", or "100 积分" (100 points) as
# "$100", counts as invented)
_SUFFIX = r"刀|加元|加币|美元|美金|人民币|欧元|英镑|元|块|CAD|USD|RMB|CNY|EUR|GBP|积分|points?|pts|%|％|里程|miles"
MONEY_RE = re.compile(  # "$100 CAD": CAD is consumed with this number, never the prefix of the next one ("$5k USD, 500 spots" would yield an extra USD 500)
    r"(?:(?<![A-Za-z\d])(?P<pw>CAD|USD|RMB|CNY)\s*\$?\s*|(?P<pre>(?<![A-Za-z])(?:US|CA|C)\$|[$¥￥€£]))\s?"
    r"(?P<n1>\d(?:[\d,]*\d)?(?:\.\d+)?)\s*(?P<m1>[kK万])?(?:\s*(?P<s1>CAD|USD|加元|加币|美元|美金))?(?![A-Za-z\d])"
    rf"|(?<![A-Za-z\d.])(?<!\d,)(?P<n2>\d(?:[\d,]*\d)?(?:\.\d+)?)\s*(?P<m2>[kK万])?\s*(?P<s2>{_SUFFIX})(?![A-Za-z])", re.I)
#: Unit -> which kinds it may be ("$" / "刀" (bucks) may be CAD or USD; "元" / "块" (yuan / bucks) may also be RMB); same kind if the sets intersect
UNITS = {"%": {"pct"}, "％": {"pct"}, "积分": {"pts"}, "point": {"pts"}, "points": {"pts"}, "pts": {"pts"},
         "里程": {"miles"}, "miles": {"miles"},
         "cad": {"CAD"}, "加元": {"CAD"}, "加币": {"CAD"}, "c$": {"CAD"}, "ca$": {"CAD"},
         "usd": {"USD"}, "美元": {"USD"}, "美金": {"USD"}, "us$": {"USD"},
         "¥": {"CNY", "JPY"}, "￥": {"CNY", "JPY"}, "rmb": {"CNY"}, "cny": {"CNY"}, "人民币": {"CNY"},
         "€": {"EUR"}, "欧元": {"EUR"}, "eur": {"EUR"}, "£": {"GBP"}, "英镑": {"GBP"}, "gbp": {"GBP"},
         "$": {"CAD", "USD"}, "刀": {"CAD", "USD"}, "元": {"CAD", "USD", "CNY"}, "块": {"CAD", "USD", "CNY"}}
INACTIVE_RE = re.compile(r"已经?过期|过期了|过期|已经?失效|失效|已经?结束|结束了|不能用|不再有效|被.{0,16}取代|已取代|已被砍|被砍|已下架|下架了")
NODEADLINE_RE = re.compile(r"(?:没|未|没有)(?:写|标|注明|给|说|提)?明?(?:截止|到期)|截止日?期?(?:未知|不明|没写|未写|没说|未注明)")
NEG_RE = re.compile(r"(?:还没有?|没有|并没有?|并未|未|不会|不是|没|别)\s*(?:已经?)?$")
# "Says it's valid / urges applying": must not appear on an inactive entry's line, in an inactive id's part of the detail
# line, or in a reply citing no valid id (e.g. "expired, but you can still apply";
# with only expired entries left, an un-cited "this promo is still open, apply on the official site"; an inactive line saying
# "expired, now valid again").
# Before matching, remove the code reply's fixed phrases, expiry words and this offer's own text in code label slots; an
# immediately adjacent negation ("can't apply", "no valid ones") doesn't count (`_claims_valid`).
# "Restored" only means restored-valid / relaunched ("expired, price restored to normal" is a faithful statement).
RECOMMEND_RE = re.compile(
    r"仍然?(?:可|能|有效|在|开放)|(?:依然|依旧|照样|照常)(?:可|能|有效|在)|还(?:能|可以|可)(?:办|用|申请|拿|上车|领|参加|开|注册|买)"
    r"|还(?:有效|在(?:进行|继续|搞|做|办))|(?:可以|能)(?:办|申请|用|上车|领|参加)"
    r"|恢复(?:了)?(?:有效|上线|开放|发放|申请|办理|可用|可办|可以|能|活动|优惠|正常)|重新(?:开放|上线|开始|推出|有效|开)"
    r"|又(?:能|可以|可|开|有了|回来|上线|有效)|回来了|复活|返场|回归|有效(?!期)"
    r"|去\s*(?:官网|门店|店里|网上|线上|app|网站)?\s*(?:办理?|申请|开户|开卡|注册|领取?)"
    r"|赶紧|快去|抓紧|值得办|推荐(?:办|申请)|冲[!!。]?$|上车", re.I)
STEP_ADVICE_RE = re.compile(r"要?按(?:上面|前面|上述|以上)(?:的)?步骤(?:去|来|完成)?(?:办理?|申请|操作)")
#: Condition / eligibility wording (smuggled into a "not in the KB" remark, the line is checked word for word as usual)
COND_RE = re.compile(r"资格|符合|条件|要求|门槛|限(?:制|于|定|时)?|仅|必须|才能|免年费|年费|新户|新客")
#: Guarantees (methods are forum claims, never present them as certain)
PROMISE_RE = re.compile(r"一定(?:会|能|可以)?(?:报销|退|到账|成功|行|过)|保证|肯定(?:会|能)|百分百|100\s*%|稳(?:赚|拿|过)|必(?:定|然)(?:会|能)?(?:报销|退|到账|成功)")
PROMISE_NEG_RE = re.compile(r"(?:不|没|无法|不能|未必|别)\s*$")
# -- when a number from the question counts as a restatement rather than a claim (see `_echoes`)
CLAUSE_RE = re.compile(r"[,\uff0c\u3002;\uff1b!\uff01?\uff1f\n:\uff1a]")
SENTENCE_RE = re.compile(r"[\u3002;\uff1b!\uff01?\uff1f\n]")
ECHO_DENY_BEFORE_RE = re.compile(r"(?:不是|并非|并不是|没有|没查到|查不到|没看到|不到|没提到?|没写)[^,\uff0c\u3002;\uff1b\d]{0,8}$")
ECHO_DENY_AFTER_RE = re.compile(r"^\s*(?:这个|的)?(?:说法|数)?(?:不对|不是|没有依据|没依据|查不到|没查到|对不上|库里没|不准)"
                                # "你问的 $500,库里没查到" (not found): the whole clause after the comma only denies it (not one about something else)
                                r"|^\s*[,\uff0c]\s*(?:库里|原文里?)?(?:没查到|查不到|没有依据|没依据|对不上)(?:这个(?:数|说法)?)?\s*(?=$|[,\uff0c\u3002;\uff1b!\uff01])")
ASK_SCOPE_RE = re.compile(r"[,\uff0c\u3002;\uff1b!\uff01\n:\uff1a]")       # question marks stay: they are what we look for
ASKING_RE = re.compile(r"(?:吗|么)\s*(?:[?\uff1f]|$)|[?\uff1f]\s*$")
#: Reward / threshold / limit word right before the number: a number there states offer terms
REWARD_SLOT_RE = re.compile(r"(?i)(?:奖励|返现|返利|返|送|赠|开卡|门槛|要刷|刷满|刷|消费满|满|上限|额度|可报销|能报销|报销|credit|bonus)"
                            r"\s*(?:是|为|有|高达|到|可得|可以|最高)?\s*(?:约|大约)?\s*$")
#: Number directly called a reward / limit afterwards ("$500 是可报销金额" = $500 is reimbursable)
REWARD_AFTER_RE = re.compile(r"^\s*(?:就)?是[^,\uff0c\u3002;\uff1b]{0,6}(?:奖励|返现|返利|门槛|额度|上限|金额)")
ECHO_MINE_AFTER_RE = re.compile(r"^\s*(?:左右)?\s*(?:的)?\s*[那这](?:张|单|笔|次|个|条)")
ECHO_MINE_BEFORE_RE = re.compile(r"(?:多付|多花|多|贵|再加|加价|补|你(?:的|买的?|付的?|订的?|定的?|花的?|之前[^,\uff0c\u3002]{0,4}))\s*$")
#: Operations asserted on a method line: methods are forum / group claims and not compared word for word, but operations that
#: risk money or the account must not be given as the way to do it unless in the source. Each group = one thing said several ways
OPERATION_RES = tuple(re.compile(p, re.I) for p in (
    r"转给|转让|转赠|转卖|转手|过户|转到(?:别人|他人|同行)",
    r"同行人|亲友账户|别人账户|他人账户|家人账户",
    r"卖给|卖掉|出售|挂二手",
    r"代理|第三方|代订|代购|中介|黄牛",
    r"注销|销卡|关卡|销户|关户",
    r"套现|刷单|虚假",
    r"拒付|争议款|dispute|chargeback",
    r"申诉|投诉",
    r"改名",
))
#: Advising against the operation, or saying the source doesn't mention it, is not an assertion
OPERATION_DENY_RE = re.compile(r"(?:不要|别|不能|不可以|不用|不必|不建议|避免|不让|没法|不支持)(?:再|去|通过|走|用|找|把[^,\uff0c\u3002]{0,8})?\s*$")
OPERATION_UNSAID_RE = re.compile(r"没说|没提|没写|没查到|不确定|查不到|库里没")
#: "The source doesn't say X" only exempts that X: not if the sentence turns (但 / 可以先 / 建议 = but / you can first / suggest)
OPERATION_TURN_RE = re.compile(r"但|不过|可以先|可先|建议|直接")
OPERATION_UNSAID_AFTER_RE = re.compile(r"^[^,\uff0c\u3002;\uff1b但]{0,8}?(?:没说|没提|没写|没查到|查不到|不确定)")
#: "按上面的步骤做 / 照着做" (follow the steps above): with a single valid entry (only) it refers to that one
ONLY_STEPS_RE = re.compile(r"(?:要?按|照着?)(?:上面|前面|上述|以上)(?:的)?(?:步骤|做法)?[^,，、。;；\n]{0,6}(?:做|办理?|申请|操作)")
CLAIM_NEG_RE = re.compile(r"(?:不|没|别|未|无|非|勿)(?:再|能|会|是|可|还|当|用|有|太|现在|目前|已经?|可以){0,2}\s*$")
# Double negation = affirmation ("expired, but it's not that you can't use it")
DOUBLE_NEG_RE = re.compile(r"(?:不是|并不是|并非|不会|不能|没有|未必|不)\s*(?:不|没|无|未|别)(?:再|能|会|是|可|还|当|用|有|太|现在|目前|已经?|可以){0,2}\s*$")
# Is the reply talking about offers (when the question wasn't recognised as a deals question and the model queried the KB on
# its own, check that before judging "says valid / doesn't mention expired";
# a small-talk question that happened to query the KB, answered "the underground parking spot can still be used tomorrow",
# must not be blocked)
OFFERISH_RE = re.compile(r"(?i)活动|offer|优惠|奖励|返现|返利|开卡|开户|礼卡|推荐码|羊毛|撸毛|bonus|promo|deal|cashback")
NOVALID_RE = re.compile(r"(?:没有|没|无|并无)[^。;;,,!!??\n]{0,10}有效(?!期)")  # "没有有效期限制" (no expiry limit) isn't saying nothing is valid
#: Says outright that the entries found don't answer this question -> don't force listing unrelated ones
MISMATCH_RE = re.compile(r"(?:不是|并非)(?:在说|说的|讲的)?(?:你问的|这张卡|这件事|这个)|跟你问的[^。;;\n]{0,6}(?:不是|无关|对不上|不一样)"
                         r"|(?:答不了|对不上|没说到|没讲到|没提到|没有提到|没有说到)(?:你问的|这个问题|这件事|这张卡)|没有?能直接(?:回答|答上)")
# Valid entries that haven't started yet: the line must give the start date (date right before "开始 / 起" (starts), or
# after "开始日期: / 从" (start date: / from)); never say it can be done now / has started
START_AFTER_RE = re.compile(r"[日号]?\s*(?:才|就|正式|将|会)?\s*(?:开始|起|开放|上线|开启|生效)")  # Y-M-D dates don't consume "日" (day)
#: A bare "于" (on) doesn't count ("截止于12月31日" = ends on Dec 31, "于12月1日发帖" = posted on Dec 1)
START_BEFORE_RE = re.compile(r"(?:开始|起始|生效|开放|上线)(?:日期?|时间)?\s*[::是为在于]?\s*$|(?:从|自)\s*$")
#: The verb is consumed whole before looking further (atomic group, so "现在办理不了" (can't apply now) doesn't backtrack
#: into "现在办" (apply now)); adverbs like "就 / 还 / 也 / 都 / 已经" (still / already ...) may sit in between
#: ("现在还可以申请" = can still apply now, "现在已经可以申请" = can already apply now)
NOW_RE = re.compile(r"(?:现在|马上|立即|立刻|即刻|今天|当下|随时|目前)\s*(?:就|还|也|都|已经?)?\s*(?:可以|能够?|可)?\s*(?:去)?\s*"
                    r"(?>办理|办|申请|开户|开卡|注册|领取|领|参加|上车|用)(?![不没])|已经?开始|正在进行|进行中|已经?(?:开放|上线|开启)")
#: "Anytime" after an earlier "after <date> / once it starts" refers to after the start (not "can do it now")
NOW_ANCHOR_RE = re.compile(r"(?:\d{1,2}\s*[月/]\s*\d{1,2}\s*[日号]?|开始|开放|上线)\s*(?:以后|之后|后|起)\s*(?:就|再|才)?\s*$")
#: For not-yet-started entries, a drill-down step whose text says "can do it now" is replaced with this sentence (the code
#: reply must not itself claim it can be done now)
STEP_NOT_YET = "开始后再看原帖步骤"
# A deals question with an empty result: the reply must say explicitly that nothing is recorded (otherwise an empty KB let
# "that Amex new-customer promo works, don't worry" through).
# Only phrasings like "not recorded / not found / not in the KB" count; not a generic "没有……活动" (no ... event) ("an event
# with no quota limit")
# "Not found" must also be about offers / the KB ("no deadline found, but the Amex new-member bonus exists" doesn't count)
_NONE_OBJ = r"(?:offer|优惠|活动|条目|记录|奖励|这类|相关)"
NONE_RE = re.compile(r"没有?收录|未收录|(?:库|目录)里(?:还|暂时|目前)?(?:没有?|无)"
                     rf"|(?:没找到|找不到|查不到|没查到)[^。;;,,!!??\n]{{0,12}}{_NONE_OBJ}"
                     rf"|(?:暂时|目前|现在|还)没有(?:这类|相关|你问的|任何|收录)?\s*(?:的\s*)?{_NONE_OBJ}"
                     rf"|没有(?:这类|相关|你问的|任何)(?:的)?\s*{_NONE_OBJ}", re.I)
OFFER_REF_RE = re.compile(r"(?<![A-Za-z0-9])[Oo](\d{1,9})(?![A-Za-z0-9])")
#: A method id in the question ("how to do M3") only counts if [M3] was cited in the thread or the question uses brackets
#: (never drill into a method for "any deal on the M3 MacBook")
METHOD_REF_RE = re.compile(r"(?<![A-Za-z0-9])[Mm](\d{1,9})(?![A-Za-z0-9])")
# Such "offer phrasing" on a line without an id = an offer of unknown origin (e.g. "Rogers still gives free earbuds" with no
# amount or date is still invented)
CLAIM_RE = re.compile(r"(?i)免费|送|赠|返现|返利|折扣|打折|立减|月供减|减免|免年费|cashback|bonus|(?<![a-z])off(?![a-z])")
# Contract and annual-fee negations, numbers and qualifiers belong to the source text and must not be checked off by single
# characters or substrings.
OFFER_TERM_RE = re.compile(r"合[约約同]|[签簽绑綁][约約]|年[费費]")
TERM_SEP_RE = re.compile(r"[。；;！!？?，]|(?<!\d)[,.．]|[.．](?!\d)|,(?!\d{3}(?!\d))")
TERM_SCOPE_RE = re.compile(r"^(?:且|并(?:且)?)?(?:如果|若|只有|只在|期限|为期|至少|最多|仅限|只限|限于|适用于|仅首年|只免首年|"
                           r"首年|次年|第[一二三四五六七八九十\d]+年)")
TERM_STATUS_RE = re.compile(r"[:：](?=\s*截止)")
# When the question isn't a deals question and the model queried the KB anyway, the deals gate applies only if the reply
# "talks about offers" (otherwise school answers like "drop-off at 8:10", teacher message dates,
# school-portal links, or a failed KB lookup would get school answers rejected). Talking about offers = cites an id / offer
# words / urges applying or opening an account / offer phrasing
# ("送" / "赠" (give / free) don't count as in everyday "接送 / 送到学校" (pick-up / drop off at school)); not a generic
# "还可以用" (can still use) ("can still use the underground parking tomorrow")
APPLY_RE = re.compile(r"申请|办理|开户|开卡|注册|去\s*(?:官网|门店|店里|网上|线上|app|网站)\s*办", re.I)
#: Same as OFFERISH_RE without "活动" (event / promo): in school / family context it's an everyday word (e.g. "the child can still join the
#: school activity" was rejected as urging)
OFFER_WORD_RE = re.compile(r"(?i)offer|优惠|奖励|返现|返利|开卡|开户|礼卡|推荐码|羊毛|撸毛|bonus|promo|deal|cashback")
OFFER_CLAIM_RE = re.compile(r"(?i)免费|(?<!接)(?:送|赠)(?![到去回走进往过来])|返现|返利|折扣|打折|立减|月供减|减免|免年费|cashback|bonus"
                            r"|(?<![a-z])off(?![a-z])")
# Follow-up words like "那个怎么申请" (how do I apply for that one): a deals question only if an earlier reply in the thread cited [O<n>] and this is a
# follow-up (switching to another topic in the same thread must not be pulled in)
FOLLOWUP_RE = re.compile(r"那个|这个|这条|那条|它|第\s*[一二三四五六七八1-8]\s*[个条]|[①②③④⑤⑥⑦⑧]|怎么(?:办|申请|弄|操作|拿|开|做|刷|用)|步骤|链接|截止|"
                         r"多少|还有效|有效吗|过期|详细|细节|条件|推荐码|到账")
# Follow-up references ("那个 / 第二个 / ②" = that one / the second / #2); a question with only generic words ("链接",
# "多少", "截止" = link, how much, deadline) must be short to
# count as a follow-up (otherwise asking for a school event sign-up link in a deals thread
# was treated as a follow-up, drilled into the previous offer and skipped the school-source gate)
REF_WORD_RE = re.compile(r"那个|这个|这条|那条|它|第\s*[一二三四五六七八1-8]\s*[个条]|[①②③④⑤⑥⑦⑧]")
FOLLOWUP_MAX = 10  # max chars (whitespace / punctuation removed) for generic-word-only follow-ups: "the link?", "deadline when?", "what are the conditions"
ORDINAL = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, **{str(i): i for i in range(1, 9)}}
# Connector characters allowed on offer lines (lines with an id, or attributed to the drilled-down offer); any other
# characters must appear in that offer's KB text (otherwise a real id could carry
# invented "free phone, no contract"). More than NOVEL_MAX characters / words not in the source = fails.
GLUE_CHARS = set("的了是有个条在和跟与及或也都还就再很最更已经可能会要能这那它们你我他她现目前另外相关比如给说看到写没未不别先当用效从起"
                 "截止开始过期失效结束有效日期月日号年前后内含共约等其中如果需要可以并且但是而且之后之前一二三四五六七八九十")
NOVEL_MAX = 4
GLUE_WORDS = {"offer", "offers", "the", "and", "or", "for", "to", "of", "in", "on", "at", "by", "with", "is", "are", "now", "link", "via"}
#: Fixed phrases of code replies (status complements in `_line` / `render_detail`); their characters on offer lines don't
#: count as invented
FIXED_PHRASES = ("不能当有效的用", "先别当有效的", "想看现在有效的", "有人说不一定成", "美国的", "已过期", "原帖", "来源说已结束",
                 "已失效", "可能已失效", "有人提过", "已被新的 offer 取代", "怎么申请", "链接 / 推荐码", "要满足的条件", "时限", "奖励到账",
                 "注意", K.NOT_FOUND, "开始后再看原帖步骤")
#: `direct_fallback`'s own fixed sentences: not offer content, removed before the unsourced-claim check (whole sentences only)
DIRECT_HEAD = "撸毛库里查到的条目没有能直接回答你这句的,我先不凭印象答你。"
DIRECT_PICK = "库里最相关的是这条,想看完整步骤就说它的编号:"
DIRECT_NONE = "库里没收录你问的这类。"
DIRECT_DEAD = "库里查到的相关条目都已过期或可能失效。"
#: Follow-up: the entry given was already covered by the previous reply in the thread, don't offer the full steps again
DIRECT_SHOWN = "上面讲过的是这条,里面没写到能直接回答你这句的:"
FIXED_PHRASES += (DIRECT_HEAD, DIRECT_PICK, DIRECT_SHOWN, OC.PERSONAL)
#: Fixed phrases of method-KB code replies: merged only when checking unsourced claims on a method line (not into the shared
#: table above - the urging check would first remove "有人说有效" (someone says it works),
#: letting "[O7] expired, but someone says it works" slip through)
METHOD_PHRASES = FIXED_PHRASES + MA.LABELS
#: Before / within an [O<n>] segment on the "细节" (details) line only these are allowed besides the link (code replies
#: write "来源" (source), "已过期,原帖" (expired, original post)); no other Chinese characters at all -
#: not even connectors ("details: still valid now" is all connectors) = smuggling offer content into the detail line
DETAIL_HEAD_WORDS = ("来源", "原帖", "链接", "详情", "细节", "官网", "官方", "条款", "页面", "帖子", "地址", "如下", "以下", "下面", "见",
                     "和", "及", "与", "的", "是", "在")
#: Fallback words for recognising deals questions when the catalog is unreadable (a broken config must not let un-looked-up
#: offer answers through)
FALLBACK_KEYWORDS = ("撸毛", "羊毛", "offer", "优惠", "特价", "开卡", "开户奖励", "返现", "返利", "cashback", "promo", "deal", "推荐码")

RULES = ("回答规则(出口由代码核,不合格打回):⓪ 按他这句实际问的直接回答(结合话题上下文:追问就接着上一轮答),查到的条目和 answer 字段"
         "只是素材 / 要查的清单,⛔ 照抄整张方法卡 / offer 清单,⛔ 写「结论:/ 发生了什么:/ 要你做什么:」,跟问题无关的条目不用列,"
         "查到的条目答不了他问的就明说「库里没收录 / 查到的跟你问的不是一回事」;"
         "① 只用这次查到的条目,⛔ 凭记忆 / 网上说法补 offer;② 提到的每条 offer 单独一行,带〔O编号〕;"
         "③ 有效的写截止日(X月X日),来源链接放最后一行「来源:〔O12〕链接」;④ status=unverified 的说「没写截止日期,X月X日看到的」;"
         "⑤ inactive 里的只能明说已过期 / 可能已失效,⛔ 当有效的推荐;⑥ not_started 的写「X月X日开始」(start_day),⛔ 说现在能办;"
         "⑦ 金额 / 日期只能写条目原文里的或他自己问句里的;⑧ 结果带 live = 库里没答上 / 问的是现在怎么撸、已按撸毛来源总表(结果里 sources)"
         "在后台实时搜(搜完代码发给 Alex:回在他问的这个话题里,没话题才私信),用 answer 里那几句说清在搜 / 搜过,总表里每个来源都要点名(没接通 / 没查成的写在「没查:」后面),"
         "⛔ 自己去网上搜了写进回答;⑨ 方法库(结果 lib=methods)每条方法单独一行带〔M编号〕,methods[] 的写对话日期(status_note),"
         "risky 要说风险,methods_inactive[] 的只能说已失效 / 待复核,⛔ 当能用的推荐;"
         "⑩ 他问自己已经开了的卡的开卡任务 / 进度(结果 intent=owncard):只答这张卡的门槛、期限和去哪看进度(card.progress),"
         "⛔ 列别的卡 / 酒店 / 商家促销;库里没有这张卡就照实说,在实时搜就说在搜。")
RETRY = ("你的回答没过撸毛知识库出口核对:{why}。只改这一处,其余照旧按他问的直接答(⛔ 改成照抄 answer 里的方法卡 / offer 清单,"
         "⛔ 套「结论 / 发生了什么 / 要你做什么」;直接给改好的完整回答 —— 他看不到上一版,⛔ 写「改动:」、交代改了哪里或为补数道歉):" + RULES)
#: Lines in a rewritten draft that say what changed / apologize for the previous one: the reader never saw it, so sent as is
#: they leak internal process
RETRY_META_RE = re.compile(r"^\s*[((]?\s*(?:改动|修改)(?:说明|之处|的地方|一下)?\s*[::][^\n]*(?:只补|只改|只把|只加|其余|原样|补了|补成|改成了|一处|这处)"
                           r"|^\s*(?:抱歉|不好意思|对不起)[^\n]{0,20}(?:补了?数|自己补|编了|没照)")


def strip_retry_meta(text: str) -> str:
    """Drop "改动:..." (changes) / apology-for-added-numbers lines from a rewritten draft (`RETRY_META_RE`); others stay.
    A line carrying a link found nowhere else is kept (a link fix often shares that line, and links are only retried once)."""
    lines = (text or "").splitlines()
    meta = [bool(RETRY_META_RE.search(ln)) for ln in lines]
    kept = {u for ln, m in zip(lines, meta) if not m for u in URL_RE.findall(ln)}
    return "\n".join(ln for ln, m in zip(lines, meta) if not m or set(URL_RE.findall(ln)) - kept).strip()
#: How many rejections (a single one used to swap an on-point answer for the code list over one phrase)
RETRIES = 2
NOT_SEARCHED = "这是撸毛 / offer 问题,但你没查撸毛知识库就答了:先用 deals__search 查(不带 node 会按目录定位),只按查到的条目答"
#: Asked about the welcome-bonus task of an own card but not queried with the original question (the connector must see
#: "我开了" (I opened) to keep only this card and to start a live search when the KB has none)
OWNCARD_NOT_SEARCHED = ("他问的是自己已经开了的卡的开卡任务 / 进度:用 deals__search 带 query=他的原话「{q}」查(⛔ 改写问句、⛔ 带 node),"
                        "只答这张卡的门槛、期限和去哪看进度,⛔ 列别的卡 / 酒店 / 商家促销")
#: Lines that aren't offer content for own-card questions (`_render_owncard`'s summary / progress; same wording in replies)
OWNCARD_META_RE = re.compile(r"^\s*(?:你开的|库里没有|库里没收录|你那份|进度\s*[::])")
JARGON_NOT_SEARCHED = ("这是问撸毛黑话 / 缩写的意思:先用 deals__search 带原问句(query)查黑话表,按查到的含义答(或直接照抄结果里的 answer);表里没有的照实说没有,⛔ 凭印象解释")
FAIL_TEXT = ("撸毛知识库这会儿查不了,我先不答。offer 我只按知识库里核过有效期的条目答,免得给你过期或错的信息;"
             "这次没连上库,过几分钟再问我一次。")
NUMS = "①②③④⑤⑥⑦⑧"
MAX_OFFER_LINES = 5
TITLE_MAX = 36


# ---------------------------------------------------------------- context from this turn's tool results

@dataclass
class Ctx:
    applies: bool
    searched: bool = False
    offers: dict = field(default_factory=dict)  # ref -> view (valid + inactive)
    last: dict | None = None  # latest successful lookup result (for the fallback reply)
    today: date | None = None
    asked: bool = False  # the question itself is a deals question (not just a side call of deals.search by the model)
    question: str = ""  # original question (portal comparison checks the queried site matches)
    thread: str = ""
    portal_q: bool = False  # original question is a portal comparison (incl. follow-ups in the thread)
    jargon_q: tuple = ()  # original question asks a slang meaning (asked words, jargon.jargon_terms)
    results: list = field(default_factory=list)  # every successful lookup this turn (in order; the fallback picks the matching one)
    buy_ask: object = None  # original question is "want X, cheapest path" (incl. follow-up conditions in the thread): buy.Ask
    track: tuple | None = None  # original question creates / cancels / lists tracking (buy.track_intent)
    calls: list = field(default_factory=list)  # all tool calls this turn (tracking is checked against receipts)
    owncard: dict | None = None  # welcome-bonus task of an own card: this turn's result queried with the original question
    owncard_missing: bool = False  # asked that, but not queried with the original question (rewritten search only / none)


def _results(calls: list[dict]) -> list[dict]:
    out = []
    for c in calls or []:
        if c.get("capability") != CAP:
            continue
        r = c.get("result") or {}
        if r.get("status") != "succeeded":
            continue
        res = (r.get("receipt") or {}).get("result")
        if isinstance(res, dict):
            out.append(res)
    return out


def is_followup(question: str | None) -> bool:
    """Looks like a follow-up to the previous reply: has a reference ("how do I apply for that one", "the second one's link");
    generic-word-only questions ("the link?", "deadline when?") must be short (`FOLLOWUP_MAX`)."""
    q = question or ""
    if REF_WORD_RE.search(q):
        return True
    return bool(FOLLOWUP_RE.search(q)) and len(re.sub(r"[\W_]+", "", q)) <= FOLLOWUP_MAX


def offer_talk(text: str) -> bool:
    """The reply talks about offers (see the comments above `APPLY_RE` / `OFFER_CLAIM_RE`): for non-deals questions only such
    replies go through the deals gate."""
    t = text or ""
    return bool(ANY_CITE_RE.search(t) or OFFER_REF_RE.search(t) or OFFER_WORD_RE.search(t) or APPLY_RE.search(t)
                or OFFER_CLAIM_RE.search(t))


def _refs(ln: str) -> list[str]:
    """Ids cited on a line ([O12] [M3] -> O12 / M3, in order)."""
    return [f"{p}{n}" for p, n in ANY_CITE_RE.findall(ln or "")]


def _ok(v: dict | None) -> bool:
    """Is this valid: offers use kb.VALID (active / unverified), methods use methods.VALID (active / risky) - the two KBs
    name statuses differently."""
    return bool(v) and v.get("status") in (M.VALID if v.get("lib") == "method" else K.VALID)


def method_question(question: str | None) -> bool:
    """The question is a method question (method-catalog criteria); unreadable catalog -> no (the offer-KB criteria still
    cover it)."""
    try:
        return M.load().is_question(question or "")
    except M.MethodCatalogError:
        return False


def _method_ref(question: str, thread: str) -> str | None:
    """The question names a method id: bracketed [M3], or a bare M3 previously cited as [M3] in the thread (not "M3 MacBook")."""
    q = question or ""
    m = MCITE_RE.search(q)
    if m:
        return f"M{m.group(1)}"
    for m in METHOD_REF_RE.finditer(q):
        if re.search(r"[〔【\[(（]\s*M" + m.group(1) + r"\s*[〕】\])）]", thread or ""):
            return f"M{m.group(1)}"
    return None


def _jargon_q(question: str | None) -> tuple:
    """Question asks about slang -> the asked words; unreadable table / not slang -> () (slang is incidental, never break the
    deals gate)."""
    try:
        return tuple(J.jargon_terms(question or ""))
    except (OSError, ValueError):
        return ()


def is_deals(question: str | None, thread: str = "", cat: C.Catalog | None = None) -> bool:
    """Deals question: catalog criteria (catalog.is_deals_question); the question names an offer id ("how to do O12"); or an
    earlier reply in the thread cited [O<n>]
    and this is a follow-up ("how do I apply for that one"). Unreadable catalog -> fallback words, never "not deals"."""
    q = question or ""
    if not q:
        return False
    if OFFER_REF_RE.search(q) or (ANY_CITE_RE.search(thread or "") and is_followup(q)) or _method_ref(q, thread):
        return True
    if P.is_question(q, thread):  # portal comparison, incl. "and amazon.com?" right after a comparison in the thread
        return True
    if _jargon_q(q):  # slang meaning: at least one word in the slang table (not every "what does X mean")
        return True
    if B.track_intent(q, thread) is not None or B.ask_of(q, thread) is not None:  # buy / tracking
        return True
    if method_question(q):  # methods / techniques: e.g. gift-card churning, card retention
        return True
    try:
        return (cat or C.load()).is_deals_question(q)
    except C.CatalogError:
        return bool(C.hits(q, FALLBACK_KEYWORDS))


def context(question: str | None, calls: list[dict], cat: C.Catalog | None = None, thread: str = "") -> Ctx:
    """Does this turn go through the deals gate: a deals question (`is_deals`), or deals.search was called this turn."""
    called = any(c.get("capability") == CAP for c in calls or [])
    asked = is_deals(question, thread, cat)
    ctx = Ctx(applies=called or asked, asked=asked, question=question or "", thread=thread or "",
              portal_q=bool(question) and P.is_question(question or "", thread), jargon_q=_jargon_q(question), calls=list(calls or []))
    if question and not ctx.portal_q and not ctx.jargon_q:
        ctx.track = B.track_intent(question, thread)
        ctx.buy_ask = None if ctx.track else B.ask_of(question, thread)
        ctx.applies = ctx.applies or bool(ctx.track) or ctx.buy_ask is not None
    for res in _results(calls):
        ctx.results.append(res)
        if res.get("qtype") == "jargon":
            continue  # slang results don't count as offer-KB lookups or fallbacks (an offer question with only a slang lookup must not pass "not in the KB")
        if res.get("qtype") == "track_hint" or (res.get("qtype") == "buy" and not B.ask_of(question or "", thread)):
            continue  # tracking hints / offer questions misrouted to buy: never count as an offer-KB lookup
        ctx.searched = True
        ctx.last = res
        for v in (list(res.get("offers") or []) + list(res.get("inactive") or []) + list(res.get("methods") or [])
                  + list(res.get("methods_inactive") or []) + [res.get("detail")]):
            if isinstance(v, dict) and v.get("ref"):
                # drill-down detail (with step text) comes last and overrides the summary of the same id; methods (M<n>) share the table.
                # A list summary queried afterwards must not wipe an earlier detail: it only lacks steps / source text, so merge
                # (status etc. from the later query win, so an old detail can't hide a newer "expired")
                ctx.offers[v["ref"]] = {**(ctx.offers.get(v["ref"]) or {}), **v}
        if res.get("today"):
            ctx.today = K._day(res["today"])
    if not ctx.jargon_q and not asked and any(r.get("qtype") == "jargon" for r in ctx.results):
        # the model looked up a slang question (word not in the table, strict match fails): if the question itself asks for a
        # meaning, check by the question's words (never trust the tool's words alone: asking one term
        # while looking up another must not pass); otherwise use the tool's words. Not if the original question is an offer question
        # (a side slang lookup must not bypass offer checks)
        try:
            loose = tuple(J.jargon_terms(question or "", loose=True))
        except (OSError, ValueError):
            loose = ()
        jr = next(r for r in reversed(ctx.results) if r.get("qtype") == "jargon")
        ctx.jargon_q = loose or tuple(str(t) for t in (jr.get("jargon") or {}).get("asked") or ())
    if ctx.jargon_q:
        jr = _jargon_result(ctx)
        if jr is not None:  # slang question with a slang result covering the asked words: counts as looked up (code lookup / fallback use it)
            ctx.searched, ctx.last = True, jr
    if ctx.buy_ask is not None:  # buy: counts as looked up only if the lookup matches the ask (item + country + spec; not "need" once conditions were asked),
        br = _buy_result(ctx)  # otherwise the agent looks it up once more with params_for's full query (never fall back on the mismatched one)
        ctx.searched, ctx.last = br is not None, br
    if ctx.track:  # tracking: the fallback uses only tracking capability receipts (never let the agent run "watch X daily" against the offer KB)
        ctx.searched = True
    if question and OC.asks(question) and not OFFER_REF_RE.search(question) \
            and not (ctx.portal_q or ctx.jargon_q or ctx.track or ctx.buy_ask is not None):
        # welcome-bonus task / progress of an own card: only the query made with the original question counts (the connector then
        # keeps just this card's entries and starts a live search if the KB has none); a rewritten broad search = not checked,
        # so reject / code queries with the original question
        ctx.applies = True
        # it must be this card that was queried (not another one); questions naming an id go through the drill-down branch
        try:
            want = OC.key(question, cat or C.load())
        except C.CatalogError:
            want = None
        oc = next((r for r in reversed(ctx.results) if r.get("intent") == OC.INTENT
                   and (want is None or _card_ok(want, str((r.get("card") or {}).get("key") or "")))), None)
        if oc is not None:
            ctx.owncard, ctx.last = oc, oc
        else:
            ctx.owncard_missing, ctx.searched = True, False
    return ctx


def _buy_result(ctx: Ctx) -> dict | None:
    for r in reversed(ctx.results):
        if r.get("qtype") == "buy" and B.fits(ctx.buy_ask, r):
            return r
    return None


# ---------------------------------------------------------------- checks

def dates_in(text: str) -> list[tuple]:
    """-> [(year or None, month, day)]; links removed first (digits in links aren't dates)."""
    t = URL_RE.sub(" ", text or "")
    out = []
    for rx, kind in DATE_RES:
        for m in rx.finditer(t):
            if kind == "ymd":
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            elif kind == "md":
                y, mo, d = None, int(m.group(1)), int(m.group(2))
            else:
                y, mo, d = None, MONTHS[m.group(1).lower()[:3]], int(m.group(2))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                out.append((y, mo, d))
        t = rx.sub(" ", t)
    return out


def _known_dates(v: dict) -> set[date]:
    ds = set()
    for k in ("start_day", "end_day", "seen_day", "first_day", "status_day", "ok_day", "bad_day"):  # the last three are method-view fields (status dates remain usable after the source list is truncated)
        d = K._day(v.get(k)) if v.get(k) else None
        if d:
            ds.add(d)
    for s in v.get("sources") or []:
        if s.get("day"):
            ds.add(K._day(s["day"]))
    return ds


def _own_text_dates(v: dict) -> list[tuple]:
    steps = v.get("steps") or {}
    blob = " ".join([str(v.get(k) or "") for k in ("title", "reward", "conditions", "content", "risks")]
                    + [str((x or {}).get("text") or "") for x in steps.values() if isinstance(x, dict)])
    return dates_in(blob)


def _date_ok(d: tuple, v: dict, today: date) -> bool:
    y, mo, dd = d
    for k in _known_dates(v) | {today}:
        if k.month == mo and k.day == dd and (y is None or y == k.year):
            return True
    return any(x[1:] == d[1:] and (y is None or x[0] in (None, y)) for x in _own_text_dates(v))


def _has(rx: re.Pattern, text: str) -> bool:
    for m in rx.finditer(text or ""):
        if NEG_RE.search(text[max(0, m.start() - 6):m.start()]):
            continue
        return True
    return False


def money(text: str) -> list[tuple[str, float, frozenset]]:
    """-> [(text, value, possible units)]; links excluded. Values scaled by k / 万 (10k); units per UNITS (a currency prefix
    wins, a more specific trailing CAD / 加元 (Canadian dollars) etc. overrides)."""
    out = []
    for m in MONEY_RE.finditer(URL_RE.sub(" ", text or "")):
        num, mult = (m.group("n1"), m.group("m1")) if m.group("n1") else (m.group("n2"), m.group("m2"))
        unit = (m.group("pw") or m.group("pre")) if m.group("n1") else m.group("s2")
        if m.group("n1") and unit == "$" and m.group("s1"):  # "$100 CAD": the trailing currency is more specific than a bare $
            unit = m.group("s1")
        try:
            x = float(num.replace(",", ""))
        except ValueError:
            continue
        x *= 1000 if mult in ("k", "K") else 10000 if mult == "万" else 1
        out.append((m.group(0).strip(), round(x, 2), frozenset(UNITS.get(unit.lower(), {unit.lower()}))))
    return out


def _own_fields(v: dict) -> list[str]:
    steps = v.get("steps") or {}
    return ([str(v.get(k) or "") for k in ("title", "reward", "conditions", "content", "risks", "evidence")]
            + [str(x.get("text") or "") if isinstance(x, dict) else str(x or "") for x in steps.values()])


def _own_blob(v: dict) -> str:
    """Break between fields so a trailing USD of the reward doesn't become the next field's currency."""
    return "\n。\n".join(_own_fields(v))


def _money_ok(ln: str, v: dict, asked: tuple = ()) -> str | None:
    """Amounts / points / percentages on a line must be numbers present in this offer's KB text with the same unit (title /
    reward / conditions / content / steps);
    otherwise -> that text. Only numbers with units count (the 16 in iPhone 16 doesn't); "$" matches "刀" / "加元" (bucks / CAD), not "%" /
    "积分" (points), and "美元" (USD) != "加元" (CAD).
    asked = numbers from the question itself (`asked_nums`): restating them isn't adding numbers, but only in the `_echoes` ways
    (asked "is the reward $500", the model must not send $500 as a verified reward)."""
    have = money(_own_blob(v))
    mine = [(raw, x, units, any(x == hx and units & hu for _, hx, hu in have)) for raw, x, units in money(ln)]
    originals = [raw for raw, *_, known in mine if known]  # numbers from the KB text: one in the same sentence = correcting them by contrast
    for raw, x, units, known in mine:
        if not known and not (_asked(x, units, asked) and _echoes(ln, raw, originals)):
            return raw
    return None


def _unexplained_money(ln: str, asked: tuple) -> bool:
    """A line with no KB entry to compare: is there an amount that neither restates the question nor has a clear source."""
    return any(not (_asked(x, units, asked) and _echoes(ln, raw, ())) for raw, x, units in money(ln))


def _echoes(ln: str, raw: str, originals) -> bool:
    """Whether this number (said in the question) restates their words instead of stating a fact: denied / asked back, about
    their own order / extra money they plan, or contrasted with a number from the source. In a reward / threshold / limit slot
    ("奖励是 $500", "$500 是可报销金额") without denial = stated as fact."""
    text = URL_RE.sub(" ", ln)
    for m in re.finditer(re.escape(raw) + r"(?![\d.]|,\d)", text):
        before = CLAUSE_RE.split(text[:m.start()])[-1]
        after = text[m.end():]
        asking = ASK_SCOPE_RE.split(after)[0]                  # only the clause holding the number: "$500, want the steps?" isn't asking about it
        if ECHO_DENY_BEFORE_RE.search(before) or ECHO_DENY_AFTER_RE.search(after) or ASKING_RE.search(asking):
            continue
        if REWARD_SLOT_RE.search(before) or REWARD_AFTER_RE.search(after):
            return False
        sentence = SENTENCE_RE.split(text[:m.start()])[-1] + m.group(0) + SENTENCE_RE.split(after)[0]
        if not (any(o in sentence for o in originals) or ECHO_MINE_AFTER_RE.search(after) or ECHO_MINE_BEFORE_RE.search(before)):
            return False
    return True


def asked_nums(question: str) -> tuple:
    """Numbers said in the question -> ((value, unit set | None), ...): with a unit only that unit counts ("100 积分" (points)
    never allows "$100"); without one ("多付 100" = paid 100 extra) any unit does; dates (3/5, 3月5日) don't count. k / 万 scaled."""
    q = URL_RE.sub(" ", question or "")
    for rx, _ in DATE_RES:
        q = rx.sub(" ", q)
    out = [(x, units) for _, x, units in money(q)]
    bare = MONEY_RE.sub(" ", q)
    # numbers inside ids (O12, M34, iPhone16) don't count as said by them
    out += [(float(n.replace(",", "")), None) for n in re.findall(r"(?<![\d.A-Za-z])\d[\d,]*(?:\.\d+)?", bare) if n.strip(",")]
    return tuple(out)


def _asked(x: float, units: frozenset, asked: tuple) -> bool:
    return any(x == ax and (au is None or units & au) for ax, au in asked)


def _drop(t: str, words) -> str:
    for w in words:
        t = t.replace(w, " ")
    return t


def _variants(s: str) -> list[str]:
    """The source text and its possibly truncated forms in code replies (trailing "…" removed), longest first."""
    out = {y.rstrip("…").strip() for y in (s, *(_clean(s, c) for c in (24, 30, 36, 40, 60)))} if (s or "").strip() else set()
    return sorted((y for y in out if len(y) >= 2), key=len, reverse=True)


def _own_slots(t: str, v: dict) -> str:
    """Remove the title after the id, the bracketed reward and method drill-down text. Offer steps are checked by position
    in problem."""
    for s in _variants(str(v.get("title") or "")):
        t = re.sub(r"([〔【\[(（]\s*[OM]\d{1,12}\s*[〕】\])）])\s*" + re.escape(s), r"\1 ", t)
    for s in _variants(str(v.get("reward") or "")):
        t = re.sub(r"[((]\s*" + re.escape(s) + r"\s*…?\s*[))]", " ", t)
    if v.get("lib") == "method":
        # method drill-down (manswer.render_detail): "是什么:<text>" (what it is), "风险:<text>" (risk) and "①<step>" are
        # KB text (quoting a dead method's description is faithful reporting)
        for label, key in MA.SLOTS.items():
            for s in _variants(str(v.get(key) or "")):
                t = re.sub(re.escape(label) + r"\s*[::]\s*" + re.escape(s), " ", t)
        for x in (v.get("steps") or {}).values():
            for s in _variants(str((x.get("text") if isinstance(x, dict) else x) or "")):
                t = re.sub(r"[①②③④⑤⑥⑦⑧⑨⑩]\s*" + re.escape(s), " ", t)
        if v.get("sources"):  # the whole "来源对话:" (source conversations) line is code-built from sources (incl. faithful "on Nov 10 someone on
            # the forum said it works"); only the verbatim segment counts
            t = t.replace("来源对话:" + MA._sources_line(v), " ")
    return t


def _latest_kb_result(ctx: Ctx, *, list_only: bool = False) -> dict | None:
    return next((r for r in reversed(ctx.results) if not isinstance(r.get("portal"), dict)
                 and r.get("qtype") not in ("buy", "track_hint", "jargon")
                 and not (list_only and r.get("detail"))), None)


def _count_summary(text: str, ctx: Ctx, listed: set[str], today: date) -> bool | None:
    """Verify a complete valid-count conclusion. Ordinary paragraphs return None; unverifiable counts return False."""
    label = CONCLUSION_RE.match(text)
    if not label or "有效" not in text:
        return None
    body = text[label.end():].strip()
    count = COUNT_SUMMARY_RE.fullmatch(body)
    res = _latest_kb_result(ctx, list_only=True)
    if res is None:
        return False if count else None
    methods = res.get("lib") == "methods"
    valid = res.get("methods" if methods else "offers") or []
    inactive = res.get("methods_inactive" if methods else "inactive") or []
    pairs = [(v, ctx.offers[v["ref"]]) for v in valid + inactive]
    lookup_day = K._day(res.get("today")) or today
    # drill-downs keep the list scope but may refresh an entry's validity or start date.
    current = all(v["status"] == latest["status"] and _upcoming(v, lookup_day) == _upcoming(latest, today)
                  for v, latest in pairs)
    if current:
        rendered = MA.render(res) if methods else _render_offers(res)
        if f"结论:{body}".replace("，", ",") == rendered.partition("\n")[0].replace("，", ","):
            return True
    if not count:
        return None
    if count["tail"].strip() not in ("", "。", ".") or methods != count["kind"].endswith("方法"):
        return False
    where = str(res.get("where") or "撸毛方法库") if methods else _offer_where(res)
    if count["scope"].strip().casefold() not in ("", _clean(where, 24).strip().casefold()):
        return False
    terms = res.get("terms") or []
    topic = re.sub(r"\s+", "", count["topic"]).casefold()
    named_topic = "、".join(terms).casefold() + "相关的"
    if topic and (not terms or topic not in ("与你问的相关的", named_topic, f"跟{named_topic}")):
        return False
    # offer "有效" (valid) counts only verified deadlines (no-deadline ones don't); methods still go by methods.VALID
    refs = {v["ref"] for v, latest in pairs if (_ok(latest) if methods else latest.get("status") == "active")
            and not _upcoming(latest, today) and (not topic or v.get("match"))}
    shown = refs & listed
    counts = {len(shown)} if shown else set()
    total = int(res.get("valid_n") or len(valid)) if methods else len(valid)
    if total == len(valid):
        counts.add(len(refs))
    elif current and not topic:
        counts.add(total)
    return count["n"] in {str(n) for n in counts}


#: Count wording without "结论:" ("现在有 3 个有效 offer" = 3 valid offers now)
PLAIN_COUNT_RE = re.compile(r"有\s*(\d+)\s*[个条][^。;;,,，；\n]{0,16}?有效\s*(?:的\s*)?offers?", re.I)


def _plain_count_bad(text: str, ctx: Ctx, listed: set[str], today: date) -> bool:
    """"有 N 个有效 offer" (N valid offers) in a normal answer: N must equal the verified (active, started) entries of the last offer
    lookup, or those listed in the reply; no-deadline ones don't count. Method KB / no such wording -> skip."""
    m = PLAIN_COUNT_RE.search(text or "")
    res = _latest_kb_result(ctx, list_only=True)
    if not m or res is None or res.get("lib") == "methods":
        return False
    act = {v["ref"] for v in res.get("offers") or [] if isinstance(v, dict) and v.get("ref")
           and (ctx.offers.get(v["ref"]) or v).get("status") == "active" and not _upcoming(ctx.offers.get(v["ref"]) or v, today)}
    return int(m.group(1)) not in {len(act), len(act & listed)}


def _claims_valid(text: str, v: dict | None = None, count_summary: bool = False, methods: bool = False) -> str | None:
    """Text in `text` saying "valid / doable / relaunched / go do it"; none -> None. First remove this offer's own text in
    code label slots (`_own_slots`),
    fixed phrases and expiry words ("不再有效" = no longer valid); immediately adjacent negations ("不能办" = can't apply,
    "没有有效的" = none valid) don't count - only the few adjacent characters are checked, not the whole clause
    ("you can still apply regardless"); double negations ("并不是不可以用" = it's not that it can't be used) count. Valid-count conclusions are verified by `_count_summary`."""
    t = _own_slots(text or "", v) if v else (text or "")
    for p in FIXED_PHRASES:
        t = t.replace(p, " ")
    t = INACTIVE_RE.sub(" ", t)
    for m in _claim_hits(t, v, methods):
        head = re.split(r"[,,。;;!!??\n、]", t[:m.start()])[-1]
        if CLAIM_NEG_RE.search(head) and not DOUBLE_NEG_RE.search(head):
            continue
        if count_summary and m.group(0) == "有效":
            continue
        return m.group(0)
    return None


def _claim_hits(t: str, v: dict | None, methods: bool = False):
    """Urging phrasing: the offer set (RECOMMEND_RE); when talking about methods (v is a method, or an un-cited line while the
    result has methods) also "照着做 / 去刷" (follow it / go spend) etc. (MA.DO_RE),
    by position. Offer-only replies don't get the method set ("可以试试" (worth a try) in an offer reply is unchanged)."""
    hits = list(RECOMMEND_RE.finditer(t))
    if (v is not None and v.get("lib") == "method") or (v is None and methods):
        hits += list(MA.DO_RE.finditer(t))
    elif not _ok(v):
        hits += list(STEP_ADVICE_RE.finditer(t))
    return sorted(hits, key=lambda m: m.start())


def _upcoming(v: dict | None, today: date) -> bool:
    """Valid but before its start date (relative to this lookup's today); methods have no start date."""
    return bool(v) and v.get("lib") != "method" and v.get("status") in K.VALID and K.not_started(v, today)


def _start_ok(ln: str, start: date) -> bool:
    """A not-yet-started line must give its start date and say it is a start ("12月1日开始 / 起" = starts Dec 1,
    "开始日期:12月1日" = start date: Dec 1, "从 12月1日" = from Dec 1), not just a date;
    every date next to "开始" (start) must be it ("not starting Dec 1, starting Dec 31"); one immediately negated
    ("not starting Dec 1") doesn't count."""
    t = URL_RE.sub(lambda m: " " * len(m.group(0)), ln or "")
    ok = False
    for s, e, d in _dated(t):
        if not (START_AFTER_RE.match(t, e) or START_BEFORE_RE.search(t[max(0, s - 8):s])):
            continue
        if d[1:] != (start.month, start.day) or d[0] not in (None, start.year):
            return False
        head = START_BEFORE_RE.sub("", re.split(r"[,,。;;!!??\n、]", t[:s])[-1])
        if not (CLAIM_NEG_RE.search(head) and not DOUBLE_NEG_RE.search(head)):
            ok = True
    return ok


def _claims_now(text: str) -> str | None:
    """Text saying "can do it now / already started"; immediately negated ones don't count, double negations do (as
    `_claims_valid`)."""
    t = text or ""
    for m in NOW_RE.finditer(t):
        head = re.split(r"[,,。;;!!??\n、]", t[:m.start()])[-1]
        if CLAIM_NEG_RE.search(head) and not DOUBLE_NEG_RE.search(head):
            continue
        if NOW_ANCHOR_RE.search(head):  # "12月1日后随时可以申请" (can apply any time after Dec 1)
            continue
        return m.group(0)
    return None


def _not_yet_text(s: str, up: bool) -> str:
    """Not-yet-started entries: "already started / can do it now" phrasing in title / reward text must not be repeated
    verbatim by the code reply."""
    if not up or not _claims_now(s):
        return s
    t = re.sub(r"(?:" + NOW_RE.pattern + r")\s*[,,::;;、!!]?\s*", "", s).strip(" ,,::;;、")
    return t or "这条 offer"


def _http(v: dict) -> list[str]:
    return [s["url"] for s in v.get("sources") or [] if str(s.get("url", "")).startswith(("http://", "https://"))]


def _url_ok(u: str, v: dict) -> bool:
    u = u.rstrip("/.")
    return any(u == x.rstrip("/.") for x in _http(v))


def _novel(ln: str, v: dict) -> list[str]:
    """Characters / English words on an offer line that aren't in the KB text (after removing ids, links, dates, numbers,
    punctuation, connectors and this section's fixed phrases)."""
    steps = v.get("steps") or {}
    blob = " ".join([str(v.get(k) or "") for k in ("title", "merchant", "reward", "conditions", "content", "status_note", "status_reason",
                                                   "risks", "evidence")]
                    + [str((x or {}).get("text") if isinstance(x, dict) else x or "") for x in steps.values()])
    have, words = set(blob), {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z+\-]+", blob)}
    t = ANY_CITE_RE.sub(" ", URL_RE.sub(" ", ln))
    for p in (METHOD_PHRASES if v.get("lib") == "method" else FIXED_PHRASES):  # remove code-reply fixed phrases / step labels as whole segments only (never count their characters as "in the source")
        t = t.replace(p, " ")
    for rx, _ in DATE_RES:
        t = rx.sub(" ", t)
    t = re.sub(r"^\s*(?:结论|发生了什么|要你做什么)\s*[::]", " ", t)
    out = [w for w in re.findall(r"[A-Za-z][A-Za-z+\-]+", t) if w.lower() not in words and w.lower() not in GLUE_WORDS]
    out += [ch for ch in t if "\u3400" <= ch <= "\u9fff" and ch not in have and ch not in GLUE_CHARS]
    return out


def _blob(views: list[dict]) -> str:
    """Source text of these entries (title / merchant / reward / conditions / content / status / risk / quotes / steps)."""
    out = []
    for v in views:
        out += [str(v.get(k) or "") for k in ("title", "merchant", "reward", "conditions", "content", "status_note",
                                              "status_reason", "risks", "evidence")]
        out += [str((x or {}).get("text") if isinstance(x, dict) else x or "") for x in (v.get("steps") or {}).values()]
    return " ".join(out)


def _unsupported_operation(ln: str, views: list[dict]) -> str | None:
    """A line giving, as the way to do it, an operation the source lacks ("退票后把余额转给同行人") -> that word; advising against / saying it's not mentioned don't count."""
    have = _blob(views)
    text = URL_RE.sub(" ", ln)
    for rx in OPERATION_RES:
        if any(not OPERATION_DENY_RE.search(CLAUSE_RE.split(have[:m.start()])[-1]) for m in rx.finditer(have)):
            continue                                        # the source only advises against it ("不要注销卡" = don't close the card): not the source saying to do it
        for m in rx.finditer(text):
            before = CLAUSE_RE.split(text[:m.start()])[-1]
            said = list(OPERATION_UNSAID_RE.finditer(before))
            unsaid = bool(said) and not OPERATION_TURN_RE.search(before[said[-1].end():])
            if not (OPERATION_DENY_RE.search(before) or unsaid or OPERATION_UNSAID_AFTER_RE.search(text[m.end():])):
                return m.group(0)
    return None


def _term_clauses(text: str) -> list[str]:
    text = ANY_CITE_RE.sub(" ", URL_RE.sub(" ", text))
    text = re.sub(r"[*_`\u200b-\u200d\ufeff]+", "", text)
    found = []
    # split at full-width commas first; keep thousands separators and 顿号 (the enumeration comma "、"), which may join clauses under one negation.
    clauses = [re.sub(r"(?<!\d) | (?!\d)", "", " ".join(unicodedata.normalize("NFKC", part).split()))
               for part in TERM_SEP_RE.split(text)]
    terms = [bool(OFFER_TERM_RE.search(part)) for part in clauses]
    scopes = [not term and bool(TERM_SCOPE_RE.match(part)) for part, term in zip(clauses, terms)]
    for i, term in enumerate(terms):
        if term:
            start, end = i, i + 1
            while start > 0 and scopes[start - 1]:
                start -= 1
            while end < len(clauses) and scopes[end]:
                end += 1
            found.append(",".join(clauses[start:end]))
    return found


def _unsupported_term(ln: str, v: dict) -> str | None:
    """Contract and annual-fee clauses must equal the same-id entry's text, keeping negations, numbers and qualifiers."""
    if v.get("lib") == "method":
        return None
    heading = plainout.HEAD_RE.match(ln)
    body = (heading.group(2) if heading else ln).lstrip()
    ref = ANY_CITE_RE.match(body[1:].lstrip() if body and body[0] in NUMS else body)
    if ref:
        body = ref.string[ref.end():].lstrip()
        title, reward = str(v.get("title") or ""), str(v.get("reward") or "")
        if title and reward:
            pair = re.match(re.escape(title) + r"\s*[(（]\s*" + re.escape(reward)
                            + r"\s*[)）](?=\s*(?:$|[:：，,。；;]))", body)
            if pair:
                body = f"{title}；{reward}{body[pair.end():]}"
    claims = _term_clauses(TERM_STATUS_RE.sub("；", body))
    if not claims:
        return None
    evidence = {clause for field in _own_fields(v) for clause in _term_clauses(field)}
    return next((claim for claim in claims if claim not in evidence), None)


def _end_ok(ln: str, end: date) -> bool:
    """A valid entry's line needs its deadline; a year, if written, must match; the date right after "截止" (deadline) must be it (a
    start date can't pose as the deadline)."""
    hit = [d for d in dates_in(ln) if d[1:] == (end.month, end.day) and d[0] in (None, end.year)]
    if not hit:
        return False
    for m in re.finditer(r"截止(?:日期?)?\s*[::是为到至]?\s*", URL_RE.sub(" ", ln)):
        nxt = dates_in(URL_RE.sub(" ", ln)[m.end():m.end() + 14])
        if nxt and not (nxt[0][1:] == (end.month, end.day) and nxt[0][0] in (None, end.year)):
            return False
    return True


def problem(text: str, ctx: Ctx) -> str | None:
    """OK -> None; failing -> plain reason (fed to the rejection / plain-language rewrite; Chinese by design)."""
    if not ctx.applies:
        return None
    if ctx.jargon_q:  # slang meaning: check only against this turn's slang result covering the asked words;
        jr = _jargon_result(ctx)  # before comparison ("what is a cashback portal" asks a meaning; must not be rejected by the comparison branch for lacking a URL)
        return J.problem(text, jr) if jr is not None else JARGON_NOT_SEARCHED
    if ctx.track:  # create / cancel / list tracking: check against that capability's receipt this turn
        return B.track_problem(text, ctx.track, ctx.calls)
    if ctx.buy_ask is not None:  # buying something via the cheapest path
        br = _buy_result(ctx)
        if br is None:
            return f"这是想买东西找最便宜的买法:用 deals__search 带 query=「{params_for(ctx.question, ctx.thread)['query']}」查,照抄结果里的 answer"
        return B.problem(text, br)
    if (text or "").strip() == P.FAIL_TEXT.strip() and fallback(ctx) == P.FAIL_TEXT:
        return None  # comparison-failed fallback text: allowed only when the fallback itself would give it (the model must not use it to skip re-querying)
    if ctx.last is not None and isinstance(ctx.last.get("portal"), dict) and (ctx.portal_q or not ctx.offers):
        # portal comparison: check only against portals / rates / links read this time; if a normal offer question already found
        # [O<n>] entries this turn and then also compared portals
        # -> still check against the offer KB (the comparison fallback must not displace entries already found)
        pr = ctx.last["portal"]
        if ctx.portal_q:
            return P.mismatch(ctx.question, pr) or P.problem(text, pr)  # first check that the queried site is the one asked about
        if ctx.asked or P.talks(text, pr):
            return P.problem(text, pr)
        return None  # small-talk question where the model compared portals but the reply doesn't mention cashback: skip
    if ctx.portal_q and ctx.searched:  # asked for a comparison but only queried the offer KB: reject, asking to compare per the original question
        return "这是返利网比价问题:用 deals__search 带上原问句(含网址)查,只按查到的各返利网费率答"
    talk = ctx.asked or ctx.owncard_missing or ctx.owncard is not None or offer_talk(text)  # own-card questions are checked too
    if not talk:  # not a deals question and the reply isn't about offers (school / family question that queried the KB): skip the deals gate
        return None
    if ctx.owncard_missing:
        return OWNCARD_NOT_SEARCHED.format(q=_clean(ctx.question, 120))
    if not ctx.searched:
        return NOT_SEARCHED
    today = ctx.today or datetime.now(home_tz()).date()
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    cited = [r for ln in lines for r in _refs(ln)]
    listed = {r for ln in lines if not DETAIL_RE.match(ln) for r in _refs(ln)}
    for r in cited:
        if r not in ctx.offers:
            return f"〔{r}〕不在这次查到的知识库条目里,只能引用查到的编号"
    oc = ctx.owncard
    if oc is not None:
        # own-card question: only this card's entries may be cited (the connector narrowed them), and say where to see progress
        mine = {v["ref"] for v in list(oc.get("offers") or []) + list(oc.get("inactive") or []) if isinstance(v, dict) and v.get("ref")}
        name = (oc.get("card") or {}).get("label") or "这张卡"
        for r in dict.fromkeys(cited):
            if r not in mine:
                return (f"他问的是自己已经开了的 {name} 的开卡任务,〔{r}〕不是这张卡的开卡奖励:⛔ 列别的卡 / 酒店 / 商家促销,"
                        "只答这张卡的门槛、期限和去哪看进度(照结果里的 answer)")
        if not OC.PROGRESS_RE.search(text or ""):
            return "他问的是自己已经开了的卡的开卡任务:要告诉他去哪看开卡奖励进度(照抄结果 answer 里「进度:」那行)"
    want = _method_ref(ctx.question, ctx.thread)
    if want and want not in cited:  # asked about [M3] but answered another method
        return f"问的是〔{want}〕:用 deals__search 带 method={want} 下钻,只按那一条答"
    only = ctx.offers[cited[0]] if len(set(cited)) == 1 else None  # only one offer discussed (drill-down): un-cited lines belong to it too
    # steps count as quoted only when the code reply's three lines are reproduced in full after the same offer's conclusion.
    # position and whole line must match, so prefixes like "怎么申请:可以申请" (how to apply: you can apply) or "去官网申请" (apply on the official site)
    # in advice aren't stripped.
    heading = plainout.HEAD_RE.match(lines[0]) if only is not None else None
    quoted_steps = (
        only is not None and only.get("steps") and only.get("lib") != "method"
        and heading and heading.group(1) == "结论" and _refs(lines[0]) == [only["ref"]]
        and [ln.strip() for ln in lines[1:4]] == _offer_step_lines(only, up=_upcoming(only, today))
    )
    valid_cited = any(_ok(ctx.offers[r]) for r in cited)
    inactive_cited = any(not _ok(ctx.offers[r]) for r in cited)
    has_valid = any(_ok(o) for o in ctx.offers.values())
    has_inactive = any(not _ok(o) for o in ctx.offers.values())
    whole = text or ""
    # talking about offers: a deals question / cites ids / offer phrasing in the reply (small-talk questions that queried the
    # KB aren't blocked by the urging / not-mentioning-expiry checks)
    deals_talk = ctx.asked or bool(cited) or bool(OFFERISH_RE.search(whole))
    check_unbound_terms = any(o.get("lib") != "method" for o in ctx.offers.values()) or (
        not ctx.offers and ctx.asked and (ctx.last or {}).get("lib") != "methods"
    )
    lv = live_text((ctx.last or {}).get("live"))
    live_line = lv[1] if lv else ""
    asked = asked_nums(ctx.question)                  # restating numbers from the question ("109 加币那张" = the 109 CAD one) isn't adding numbers
    dated: set[str] = set()                           # methods whose conversation date an earlier line already gave (required once)
    for i, ln in enumerate(lines):
        refs = _refs(ln)
        if DETAIL_RE.match(ln):
            bad = _detail_problem(ln, ctx, today)
            if bad:
                return bad
            continue
        if len(set(refs)) > 1:
            return f"一行写了好几条 offer(〔{'〕〔'.join(dict.fromkeys(refs))}〕):每条 offer 单独一行"
        urls = URL_RE.findall(ln)
        v = ctx.offers[refs[0]] if refs else only
        claim_line = "" if quoted_steps and 1 <= i <= 3 else ln
        if not refs and deals_talk:
            # an un-cited line saying "still doable / valid": only inactive ones cited / none cited (only inactive left, or nothing
            # recorded) -> it is about an inactive / off-KB offer;
            # other inactive entries in the result -> unclear which one is meant (citing only the valid one, then "the Black Friday
            # one still works" on the next line).
            # only a complete valid-count conclusion may say "valid" without an id.
            count_summary = _count_summary(ln, ctx, listed, today)
            methods = any(o.get("lib") == "method" for o in ctx.offers.values()) or any(r.get("lib") == "methods" for r in ctx.results)
            said = _claims_valid(claim_line, only, count_summary=count_summary is True, methods=methods)
            if said and not valid_cited:
                return f"回答里没有有效的 offer(查到的都已过期 / 可能失效,或没收录),⛔ 劝他去办 / 说还有效(「{said}」)"
            # with a single entry (only), "按上面的步骤做" (follow the steps above) refers to it (expired offers found elsewhere must not
            # get it rejected); naming another one ("黑五那条仍可用" = the Black Friday one still works) is still blocked
            step = ONLY_STEPS_RE.search(claim_line) if only is not None and _ok(only) and not REF_WORD_RE.search(ln) else None
            if said and step and said in step.group(0):
                # drop that phrase and recheck the line (e.g. "黑五优惠仍可申请" appended); "黑五那条照着做" naming another is still blocked
                said = _claims_valid(claim_line.replace(step.group(0), " "), only, count_summary=count_summary is True, methods=methods)
            if said and any(not _ok(o) and o is not only for o in ctx.offers.values()):
                return f"有已失效的 offer 时,没带编号的行 ⛔ 劝办 / 说有效(「{said}」不知道说的是哪条)"
            if count_summary is False or (count_summary is None and _plain_count_bad(ln, ctx, listed, today)):
                return "结论的有效条数与最新查库结果或正文列出的条目对不上,请照查库结果答"
            now_said = _claims_now(ln) if any(_upcoming(ctx.offers[r], today) for r in cited) else None
            if now_said:  # a not-yet-started entry was cited: an un-cited "can do it now" line may refer to it (unclear which with several cited)
                return f"引的 offer 里有还没到开始日的,没带编号的行 ⛔ 说现在就能办 / 已开始(「{now_said}」)"
        methods_here = [o for o in ([v] if v is not None else list(ctx.offers.values())) if o.get("lib") == "method"]
        if methods_here and (op := _unsupported_operation(ln, methods_here)):
            return f"「{op}」这种操作在知识库这条方法的原文里没有,⛔ 当做法写(只照原文说;库里没提就明说没提)"
        if v is None:
            if urls:
                return f"链接 {urls[0][:60]} 没标是哪条 offer 的:链接放最后一行「细节:〔O编号〕链接」"
            if check_unbound_terms and _term_clauses(ln) and whole.strip() != fallback(ctx).strip():
                return "合约或年费说法没带知识库编号,请分开写在各自 offer 的编号行"
            if [d for d in dates_in(ln) if not _date_ok(d, {}, today)] or _unexplained_money(ln, asked) or CLAIM_RE.search(ln):
                return f"这行像是在说 offer 却没带知识库编号:「{ln.strip()[:40]}」;每条 offer 都要带〔O编号〕,库里没有的 ⛔ 写"
            continue
        for d in dates_in(ln):
            if not _date_ok(d, v, today):
                return (f"〔{v['ref']}〕那行的日期 {d[1]}月{d[2]}日 跟知识库对不上(库里:{v.get('status_note', '')}),"
                        "只能写库里的截止 / 看到日期")
        for u in urls:
            if not _url_ok(u, v):
                return f"〔{v['ref']}〕那行的链接 {u[:60]} 不是它在知识库里的来源链接"
        bad = _money_ok(ln, v, asked)
        if bad:
            return f"〔{v['ref']}〕那行的「{bad}」在知识库这条 offer 的原文里没有,⛔ 自己补数"
        said = _claims_valid(claim_line, v) if not _ok(v) else None
        if said:
            return f"〔{v['ref']}〕已失效,⛔ 再劝他去办 / 说它有效(「{said}」)"
        now_said = _claims_now(ln) if _upcoming(v, today) else None
        if now_said:
            return f"〔{v['ref']}〕{K.md(v.get('start_day'))}才开始,⛔ 说现在就能办 / 已开始(「{now_said}」)"
        term = _unsupported_term(claim_line, v)
        if term and whole.strip() != fallback(ctx).strip():
            return f"〔{v['ref']}〕那行有原文里没有的说法(「{term[:28]}」),合约或年费请照抄知识库的完整分句"
        if not refs and ln.lstrip().startswith(("要你做什么", "结论")):  # summary / advice lines of a drill-down aren't offer content; only guard against smuggled offer phrasing
            if CLAIM_RE.search(ln):
                return f"「{ln.strip()[:6]}」那行出现了 offer 说法(「{CLAIM_RE.search(ln).group(0)}」),offer 内容只能写在带编号的行"
            continue
        # a method (forum / group technique) explained per the question is bound to be reworded: check only status / amounts / dates /
        # links, never word for word.
        # With a single offer, an id-less "not in the KB / not what you asked" line and a leading "# title" (no offer wording /
        # amount) answer the question rather than state offer content, so no word-for-word check either;
        # ones carrying condition / eligibility wording don't count ("not that; all business customers qualify")
        meta = not refs and not COND_RE.search(ln) and not CLAIM_RE.search(ln) and not money(ln) and (
            bool(NONE_RE.search(ln) or MISMATCH_RE.search(ln)) or (i == 0 and bool(plainout.TITLE_RE.match(ln))))
        # the code-built live-search progress sentence (live_text) isn't offer content either (the done_kb fallback appends it)
        meta = meta or bool(not refs and live_line and ln.strip().rstrip("。") == live_line)
        # own-card question: "你开的 X 开卡奖励,库里…" and "进度:去 App 看" answer the question, not offer content (only without
        # amounts / dates / offer wording)
        meta = meta or bool(oc is not None and not refs and OWNCARD_META_RE.search(ln) and not money(ln) and not CLAIM_RE.search(ln)
                            and not dates_in(ln))
        if v.get("lib") == "method":
            # methods are forum / group claims: no guarantees, no "no risk" (without word-for-word checks, unsourced "sure refund" /
            # "no ban" could ride on a method); "can't guarantee reimbursement" is an honest warning and doesn't count
            pm = next((m for m in PROMISE_RE.finditer(ln) if not PROMISE_NEG_RE.search(ln[max(0, m.start() - 4):m.start()])), None)
            if pm:
                return f"〔{v['ref']}〕是论坛 / 群里的说法,⛔ 打包票(「{pm.group(0)}」),照实说有人做成过、有风险"
            if MA.NO_RISK_RE.search(ln):
                return f"〔{v['ref']}〕是论坛 / 群里的说法,⛔ 说没风险(「{MA.NO_RISK_RE.search(ln).group(0)}」)"
        nov = _novel(ln, v) if v.get("lib") != "method" and not meta else []
        if len(nov) > NOVEL_MAX:
            return (f"〔{v['ref']}〕那行有知识库这条 offer 原文里没有的说法(「{''.join(nov[:8])}」),"
                    "offer 内容只能照库里的标题 / 奖励 / 条件 / 步骤写,⛔ 自己补")
        if not refs:
            continue
        if v.get("lib") == "method":  # method KB: status phrasing checked the method way, no deadline / start date
            bad = MA.status_problem(ln, v, dated=v["ref"] in dated)
            if bad:
                return bad
            dated.add(v["ref"])
            continue
        st = v.get("status")
        if st == "active":
            end = K._day(v.get("end_day"))
            if end and not _end_ok(ln, end):
                return f"〔{v['ref']}〕要写截止日 {end.month}月{end.day}日(写年份就写 {end.year} 年)"
        elif st == "unverified":
            if not _has(NODEADLINE_RE, ln) or not _seen_ok(ln, K._day(v.get("seen_day")) if v.get("seen_day") else None):
                return f"〔{v['ref']}〕没写截止日期:那行要说「没写截止日期,{K.md(v.get('seen_day'))}看到的」(看到的日子只能写这天)"
        elif not _has(INACTIVE_RE, ln):
            return f"〔{v['ref']}〕{v.get('status_note', '已失效')}:那行要明说已过期 / 可能已失效,⛔ 当有效 offer 推荐"
        if _upcoming(v, today):
            start = K._day(v.get("start_day"))
            if not _start_ok(ln, start):
                return f"〔{v['ref']}〕{K.md(start)}才开始:那行要写开始日「{K.md(start)}开始」(写年份就写 {start.year} 年),⛔ 说得像现在就能办"
    last = ctx.last or {}
    found = [v["ref"] for v in list(last.get("offers") or []) + list(last.get("methods") or []) if isinstance(v, dict) and _ok(v)]
    # list offers only for deals questions / replies talking about offers (incl. "that one can still be applied for, go to
    # the official site"); a school question that queried the KB and found valid offers,
    # answered purely about school, must not be rejected - replies not about offers were already passed above
    # nor force unrelated entries when the reply says the KB has none / what was found doesn't answer this
    if found and not any(r in found or _ok(ctx.offers[r]) for r in listed) \
            and not (NONE_RE.search(whole) or MISMATCH_RE.search(whole)):
        return (f"这次查到了 {len(found)} 条有效 offer(〔{'〕〔'.join(found[:3])}〕),回答里一条都没列;"
                "跟他问的相关就按规则用上,答不了他问的就明说「库里没收录 / 查到的跟你问的不是一回事」,⛔ 只说不确定 / 让他自己去官网看")
    if deals_talk and has_inactive and not has_valid and not cited and not (_has(INACTIVE_RE, whole) or NOVALID_RE.search(whole)):
        return "这次查到的 offer 都已过期 / 可能失效:回答要明说(或直接照抄 answer 原文),⛔ 不提失效、说得像还能办"
    asks_which = ctx.owncard is not None and not (ctx.owncard.get("card") or {}).get("known")   # unrecognized card: the reply asks which one
    if ctx.asked and not ctx.offers and not asks_which and not (NONE_RE.search(whole) or NOVALID_RE.search(whole)):
        return "知识库里没有收录你问的这类 offer:回答要明说没收录(或直接照抄 answer 原文),⛔ 说得像有这个活动"
    lv = (ctx.last or {}).get("live")
    if ctx.asked and live_text(lv):
        # live search started / done: replying only "not in the KB" or stating a different progress (e.g. "DM sent" right after
        # starting) fails
        need, ban = LIVE_SAY[_live_state(lv)]
        if not need.search(whole) or ban.search(whole):
            return ("这次库里没答上、已在后台实时搜:回答要照实说实时搜的进度(结果里 answer 写好了,直接照抄),"
                    "⛔ 只说库里没有、⛔ 说成别的进度")
        if (lv.get("in_thread") or lv.get("other_topic")) and DM_SAY_RE.search(whole):
            return ("实时搜的结果会回在他问的这个话题里,⛔ 说私信 / 等私信(结果里 answer 写好了,直接照抄)")
        wrong = WHERE_BAN["here" if lv.get("in_thread") else "other" if lv.get("other_topic") else "dm"]
        if wrong.search(whole):            # wrong about where the result is (fell back to DM / another thread, never "posted in this thread")
            return "实时搜的结果在哪说错了(这个话题 / 之前问的话题 / 私信),照抄结果里 answer 的说法"
        miss = _unnamed(whole, lv)
        if miss:
            # every source in the deals source table must be named; unconnected / failed ones after "没查:" (not checked), never silently skipped or
            # claimed as checked
            return (f"撸毛来源总表里的「{'、'.join(miss[:4])}」没点名或点错了:查了的写在前面,没接通 / 没查成的写在「没查:」后面"
                    "并说原因(结果里 answer 写好了,直接照抄)")
    for r in dict.fromkeys(cited):
        v = ctx.offers[r]
        if _ok(v) and _http(v) and not any(_url_ok(u, v) for u in URL_RE.findall(whole)):
            return f"〔{r}〕要带来源链接(放最后一行「细节:〔{r}〕链接」)"
    return None


def _seen_ok(ln: str, seen: date | None) -> bool:
    """unverified line: needs "the day it was seen" = its seen_day (today is otherwise a legal date, which would present
    an uncorroborated offer as just seen);
    the date nearest to "看到 / 见到" (seen) on either side must be it ("posted Nov 18, …, seen on Nov 20" puts the date
    after).
    seen_day missing (old data) -> only a date is required."""
    t = URL_RE.sub(lambda m: " " * len(m.group(0)), ln or "")
    ds = _dated(t)
    if seen is None:
        return bool(ds)
    def same(d: tuple) -> bool:
        return d[1:] == (seen.month, seen.day) and d[0] in (None, seen.year)
    if not any(same(d) for _, _, d in ds) or not re.search(r"看到|见到|看见", t):  # must state the day it was seen (a post date alone doesn't count)
        return False
    for m in re.finditer(r"看到|见到|看见", t):
        near = [(m.start() - e, d) for s, e, d in ds if e <= m.start() and m.start() - e <= 14]
        near += [(s - m.end(), d) for s, e, d in ds if s >= m.end() and s - m.end() <= 10]
        if near and not same(min(near, key=lambda x: x[0])[1]):
            return False
    return True


def _dated(t: str) -> list[tuple[int, int, tuple]]:
    """-> [(start, end, (year or None, month, day))], positions aligned with the source (recognised dates replaced by
    equal-length spaces so positions don't shift)."""
    out = []
    for rx, kind in DATE_RES:
        for m in rx.finditer(t):
            if kind == "ymd":
                d = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            elif kind == "md":
                d = (None, int(m.group(1)), int(m.group(2)))
            else:
                d = (None, MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
            if 1 <= d[1] <= 12 and 1 <= d[2] <= 31:
                out.append((m.start(), m.end(), d))
        t = rx.sub(lambda m: " " * len(m.group(0)), t)
    return out


def _detail_problem(ln: str, ctx: Ctx, today: date) -> str | None:
    """The "细节:" (details) line: [O12] followed by its own link; every link must be preceded by an id. The line's content is checked
    too -
    before an id only "来源" (source)-type words are allowed; each id segment's amounts (with units), unsourced claims and dates are
    checked against its own entry; inactive segments must say expired and never urge / say valid."""
    marks = list(ANY_CITE_RE.finditer(ln))
    head = ln[:marks[0].start()] if marks else ln
    if URL_RE.search(head):
        return "「细节」行的链接要跟在它那条 offer 的〔O编号〕后面"
    if not marks and [d for d in dates_in(head) if not _date_ok(d, {}, today)]:
        return "「细节」行有日期却没带 offer 编号"
    rest = _drop(DETAIL_RE.sub(" ", head, count=1), DETAIL_HEAD_WORDS)
    junk = [w for w in re.findall(r"[A-Za-z][A-Za-z+\-]+", rest) if w.lower() not in GLUE_WORDS]
    junk += [ch for ch in rest if "㐀" <= ch <= "鿿"]
    if junk or re.search(r"\d", rest):  # digits / dates before the id are not allowed either ("details: 12/25 [O12] link")
        return f"「细节」行〔O编号〕前面只写「来源」,⛔ 夹带 offer 内容(「{DETAIL_RE.sub('', head).strip()[:20]}」);内容写在带编号的行"
    for i, m in enumerate(marks):
        v = ctx.offers[f"{m.group(1)}{m.group(2)}"]
        seg = ln[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(ln)]
        for u in URL_RE.findall(seg):
            if not _url_ok(u, v):
                return f"「细节」行〔{v['ref']}〕后面的链接 {u[:60]} 不是它在知识库里的来源链接"
        for d in dates_in(seg):
            if not _date_ok(d, v, today):
                return f"「细节」行〔{v['ref']}〕的日期 {d[1]}月{d[2]}日 跟知识库对不上"
        bad = _money_ok(seg, v)
        if bad:
            return f"「细节」行〔{v['ref']}〕后面的「{bad}」在知识库这条 offer 的原文里没有,⛔ 自己补数"
        now_said = _claims_now(seg) if _upcoming(v, today) else None
        if now_said:  # detail line checked too ("[O12] already started, link")
            return f"「细节」行〔{v['ref']}〕{K.md(v.get('start_day'))}才开始,⛔ 说现在就能办 / 已开始(「{now_said}」)"
        if not _ok(v):
            if not (_has(INACTIVE_RE, seg) or (v.get("lib") == "method" and _has(MA.REVIEW_RE, seg))):
                return f"「细节」行〔{v['ref']}〕已失效,要明说已过期"
            said = _claims_valid(seg, v)
            if said:
                return f"「细节」行〔{v['ref']}〕已失效,⛔ 再劝办 / 说它有效(「{said}」)"
        term = _unsupported_term(seg, v)
        if term:
            return f"「细节」行〔{v['ref']}〕有原文里没有的说法(「{term[:28]}」),合约或年费请照抄知识库的完整分句"
        nov = _novel(_drop(seg, DETAIL_HEAD_WORDS), v)
        if nov:  # zero tolerance on the detail line (a four-character allowance could fit "免年费" = no annual fee)
            return (f"「细节」行〔{v['ref']}〕后面有知识库这条 offer 原文里没有的说法(「{''.join(nov[:8])}」),"
                    "细节行只放〔O编号〕和它的来源链接,⛔ 自己补")
    return None


# ---------------------------------------------------------------- code-built replies (pass the plain-language checks: three sections, <= 8 lines, no technical identifiers; Chinese by design)

def _clean(s: str, cap: int = TITLE_MAX) -> str:
    t = plainout.scrub(s or "")
    if len(t) <= cap:
        return t
    cut = t[:cap - 1]
    if re.match(r"[A-Za-z0-9$,.%％万]", t[cap - 1]):  # cut inside a number / word: back off before it (never cut "$1000" into "$100…", which would fail the amount check)
        cut = re.sub(r"[A-Za-z0-9$¥￥€£,.]+$", "", cut) or cut
    full = money(t)  # the truncated amount (with unit) must still be in the source: "$20 万" ($200k) cut before "万" becomes "$20" -> back off further
    while cut and any(not any(x == fx and u & fu for _, fx, fu in full) for _, x, u in money(cut)):
        cut = cut[:-1]
    return re.sub(r"[$¥￥€£\s]+$", "", cut) + "…"


def _line(v: dict, i: int, today: date) -> str:
    tail = []
    if v.get("regions") == ["US"]:
        tail.append("美国的")
    if v.get("ymmv"):
        tail.append("有人说不一定成")
    up = _upcoming(v, today)
    reward = f"({_clean(_not_yet_text(v['reward'], up), 24)})" if v.get("reward") else ""
    note = v.get("status_note", "")
    if v.get("status") not in K.VALID:
        note += ",不能当有效的用" if v.get("status") == "expired" else ",先别当有效的"
    return (f"{NUMS[i]}〔{v['ref']}〕{_clean(_not_yet_text(v['title'], up))}{reward}:{note}"
            + (f"({'、'.join(tail)})" if tail else "") + "。")


LIVE_WHERE = "美卡论坛和网上"  # legacy wording when the source table is unreadable; otherwise sources are named from the record / table
#: Required / forbidden phrases per state in deals replies carrying live (`problem`): never just "not in the KB"; right after
#: starting, "live search done, DM sent" must not pass on keywords alone (stating the opposite of the real progress)
LIVE_SAY = {
    # claiming "checked every source, nothing" right after starting = wrong progress
    # "已发在这个话题里" = the "已私信" case when the result returns to the original thread (`THREAD_WORDS`)
    "started": (re.compile(r"在搜|正在.{0,4}搜|搜完"), re.compile(r"已私信|已发在|搜过|没搜到|没搜成|查了一遍|挨个查|都没有这类|都没找到")),
    "running": (re.compile(r"在搜|还在跑|正在.{0,4}搜|搜完"), re.compile(r"已私信|已发在|没搜到|没搜成")),
    "done": (re.compile(r"已私信|私信你了|私信给你了|已发在(这个|你之前问的那个)话题"), re.compile(r"在搜|还在跑|没搜到|没搜成")),
    "done_kb": (re.compile(r"已私信|私信你了|私信给你了|已发在(这个|你之前问的那个)话题"), re.compile(r"在搜|还在跑|没搜到|没搜成|实时搜过")),
    "unsure_kb": (re.compile(r"没确认"), re.compile(r"已私信|已发在|实时搜过")),
    "done0": (re.compile(r"没搜到"), re.compile(r"已私信|已发在|在搜|还在跑")),
    "failed": (re.compile(r"没搜成|没搜全"), re.compile(r"已私信|已发在|在搜|还在跑")),
    "error": (re.compile(r"没启动成|没起来"), re.compile(r"已私信|已发在|在搜|还在跑|搜过")),
    "unsure": (re.compile(r"没确认"), re.compile(r"已私信|已发在")),
}
#: Result returns to the asked thread (live view in_thread): LIVE_TEXT's "私信" (DM) wording becomes thread wording (in order, longest first)
THREAD_WORDS = (("结果的私信没确认发出", "结果没确认发出"), ("私信没确认发出", "结果没确认发出"), ("没收到私信的话", "没看到结果的话"),
                ("已私信你", "已发在这个话题里"), ("等我私信", "等我在这里回你"), ("私信你", "发在这个话题里"),
                ("看私信", "看这个话题里的结果"))
#: Result is in another thread asked earlier (task already pushing / pushed, live view other_topic)
OTHER_WORDS = (("结果的私信没确认发出", "结果没确认发出"), ("私信没确认发出", "结果没确认发出"), ("没收到私信的话", "那边没看到结果的话"),
               ("已私信你", "已发在你之前问的那个话题里"), ("等我私信", "等我在你之前问的那个话题里回"),
               ("私信你", "发在你之前问的那个话题里"), ("看私信", "看你之前问的那个话题"))
#: Destinations not to claim, by where the result is (live view in_thread / other_topic / neither = DM)
WHERE_BAN = {"here": re.compile(r"之前问的那个(话题|会话)"), "other": re.compile(r"(发|回)在这(个|里|儿)(话题|会话)?"),
             "dm": re.compile(r"(发|回)在(这个|你之前问的那个)(话题|会话)|(发|回)在这(里|儿)")}
#: Returning to the thread but the reply still says DM ("别私信" (don't DM) and other negations don't count)
DM_SAY_RE = re.compile(r"(?<![别不])(私信|私聊)")
#: Live-search states: (conclusion phrase, explanation, action). Never use words like "valid / doable / can apply" (the
#: exit gate treats them as urging).
#: {where} = sources queried per the deals source table, {missed} = ";没查:微信群(还没授权读群)…" (not checked: WeChat
#: group (not authorized yet)…) (`_cover`)
LIVE_TEXT = {
    # check the KB entries are still valid first, live-search only if not enough, DM the most doable way; no vague "几分钟" (few minutes) promises
    "started": ("我正在实时搜", "我先核库里的条目还在不在有效期,不够就按撸毛来源总表实时搜(查{where}),搜完整理好现在最可行的做法和原帖链接私信你{missed}",
                "不用你做,等我私信"),
    "running": ("我正在实时搜", "{ago}开始的实时搜还在跑(按来源总表查{where}),搜完私信你{missed}", "不用你做,等我私信"),
    "done": ("刚实时搜过", "{ago}按撸毛来源总表查过{where},{what}已私信你,都是论坛 / 网上的说法、还没核实{missed}",
             "看私信,办之前看原帖最新回复和官方条款"),
    # enough valid KB entries, no live search this time (KB first; don't still say "刚实时搜过" (just searched), it contradicts the
    # source record; no "有效" (valid) in the text - without an id the exit gate rejects it as urging)
    "done_kb": ("刚核过撸毛库", "{ago}先核了撸毛库里的条目(查{where}),库里的条目够回答你这个问题,{what}已私信你,这次没实时搜{missed}",
                "看私信,办之前看原帖最新回复和官方条款"),
    "unsure_kb": ("刚核过撸毛库", "{ago}先核了撸毛库里的条目(查{where}),库里的条目够回答你这个问题,私信没确认发出{missed}",
                  "没收到私信的话过半小时再问我,我再核一遍"),
    "done0": ("实时搜也没搜到", "{ago}按撸毛来源总表查过{where},也没搜到相关的{missed}", "不用你做,有新的我再告诉你"),
    "unsure": ("刚实时搜过", "{ago}按来源总表实时搜过{where},结果的私信没确认发出{missed}", "没收到私信的话过半小时再问我,我重搜一遍"),
    # report what was checked even when the search failed / didn't start (otherwise a checked forum would be missing from the
    # reply and rejected)
    "failed": ("实时搜没搜成", "{ago}实时搜没搜全{did}{missed}", "过十几分钟再问我一次"),
    "error": ("实时搜没启动成", "实时搜这会儿没启动成{did}{missed}", "过几分钟再问我一次"),
}


def _cover(live: dict) -> tuple[str, str, str]:
    """(where, missed, did) from the live view's source coverage (`deals.live.coverage`). No coverage (table unreadable) ->
    old wording, no naming;
    did = ",查了:A、B" (checked: A, B) (used when failed / not started; empty if nothing was checked, never posing the old wording as checked)."""
    cov = live.get("coverage") if isinstance(live.get("coverage"), dict) else {}
    did, missed = list(cov.get("did") or []), list(cov.get("missed") or [])
    where = "、".join(did) if did else LIVE_WHERE
    return (where, (";" + S.MISSED_MARK + "、".join(missed) if missed else ""),
            (f",查了:{'、'.join(did)}" if did else ""))


def _unnamed(text: str, live) -> list[str]:
    """Sources missing / misnamed in the reply (checked only when the live view carries coverage; unreadable table -> skip)."""
    cov = live.get("coverage") if isinstance(live, dict) and isinstance(live.get("coverage"), dict) else None
    if not cov or not isinstance(cov.get("results"), dict):
        return []
    try:
        table = S.load()
    except S.SourceError:
        return []
    return S.unnamed(text, table, cov["results"])


def _ago(m) -> str:
    m = int(m or 0)
    return "刚才" if m < 1 else f"{m} 分钟前" if m < 60 else f"{m // 60} 小时前"


def _live_state(live) -> str:
    st = str(live.get("state") or "") if isinstance(live, dict) else ""
    if st == "done" and not live.get("leads"):
        return "done0"
    if live.get("kb_only") and st in ("done", "unsure"):
        return st + "_kb"
    return st


def live_text(live) -> tuple[str, str, str] | None:
    """res["live"] (view from `deals.live.start`) -> (conclusion phrase, explanation, action); no live search / unknown
    state -> None."""
    if not isinstance(live, dict):
        return None
    st = _live_state(live)
    t = LIVE_TEXT.get(st)
    if t is None:
        return None
    where, missed, did = _cover(live)
    n = int(live.get("leads") or 0)
    what = f"整理好的做法和 {n} 条来源" if live.get("analysis") else f"搜到的 {n} 条线索"
    body, todo = t[1], t[2]
    words = THREAD_WORDS if live.get("in_thread") else OTHER_WORDS if live.get("other_topic") else ()
    for a, b in words:                        # results return to the thread: never say "私信你" (DM you)
        body, todo = body.replace(a, b), todo.replace(a, b)
    return t[0], body.format(ago=_ago(live.get("minutes_ago")), n=n, where=where, missed=missed, what=what, did=did), todo


def render(res: dict) -> str:
    """deals.search result -> one reply (Elsa may send it verbatim; fallback when the exit gate fails).
    With res["live"] (KB didn't answer, live search started) -> say searching / searched / failed, never just "not in the KB".
    With res["portal"] (portal comparison) -> the comparison reply (the copy the connector stored, otherwise built now)."""
    if isinstance(res.get("portal"), dict):
        return res["portal"].get("answer") or P.render(res["portal"])
    if res.get("qtype") in ("buy", "track_hint"):  # buy / tracking hint: built by the connector
        return str(res.get("answer") or "")
    if res.get("qtype") == "jargon":  # slang meaning
        return res.get("answer") or J.render(res)
    if res.get("lib") == "methods":  # methods / techniques KB
        return MA.render(res)
    if res.get("intent") == OC.INTENT:              # welcome-bonus task of an own card: answer only that card, never a promo list
        return _render_owncard(res)
    if res.get("detail"):
        return render_detail(res["detail"], res.get("today"))
    return _render_offers(res)


def _render_owncard(res: dict) -> str:
    """Welcome-bonus task / progress of an own card, in Q&A format: the KB's verified entry (threshold, period, deadline) / only an
    unverified one (say don't rely on it yet) / none (other entries are something else); report a running live search; end with
    where to see progress. Never list other cards / hotels / merchant promos. Passes `problem` itself."""
    card = res.get("card") if isinstance(res.get("card"), dict) else {}
    name, prog = card.get("label") or "这张卡", (card.get("progress") or OC.PROGRESS_DEFAULT).rstrip("。")
    if not card.get("known"):
        return ("你开的是哪张卡?说一下卡的全名(比如 Amex Cobalt、Rogers Mastercard),我按那张卡查开卡任务。\n"
                f"进度:{prog}。")
    today = K._day(res.get("today")) if res.get("today") else datetime.now(home_tz()).date()
    offers = [v for v in res.get("offers") or [] if isinstance(v, dict)]
    act = [v for v in offers if OC.active(v, today)]
    pick = (act or offers or [None])[0]
    lines = []
    if act:
        lines.append(f"你开的 {name} 开卡奖励,库里核实过的是这条:")
    elif pick is not None and pick.get("status") == "active":         # verified, not started yet (never call it unverified)
        lines.append(f"你开的 {name} 开卡奖励,库里这条还没到开始日:")
    elif pick is not None:
        lines.append(f"库里没有 {name} 核实过有效期的开卡奖励,只有这条没核实的,先别当准的:")
    else:
        others = f"(查到的 {res['others_n']} 条都是别的卡或促销,跟你问的不是一回事)" if res.get("others_n") else ""
        lines.append(f"库里没收录 {name} 的开卡奖励{others}。")
        if res.get("inactive"):
            lines.append(f"这张卡库里另有 {len(res['inactive'])} 条旧的,都已过期或可能失效。")
    if pick is not None:
        up = _upcoming(pick, today)
        tail = "(美国的)" if pick.get("regions") == ["US"] else ""
        reward = f"({_clean(_not_yet_text(pick['reward'], up), 60)})" if pick.get("reward") else ""
        # reward text untruncated (the threshold is what was asked; the list view cuts it)
        # spend / annual fee written only in the conditions go on the same line; copied verbatim, the gate checks the fee clause word for word
        cond = " ".join(str(pick.get("conditions") or "").split())
        cond = f";{_clean(cond, 80)}" if cond else ""
        lines.append(f"〔{pick['ref']}〕{_clean(_not_yet_text(pick['title'], up), 60)}{reward}:{pick.get('status_note', '')}{tail}{cond}。")
        if pick.get("steps"):
            lines.append(_offer_step_lines(pick, up=_upcoming(pick, today))[1])     # conditions / time limit (source text)
        lines.append(OC.PERSONAL)
    lv = live_text(res.get("live"))
    if lv:
        lines.append(f"{lv[1]}。")
    lines.append(f"进度:{prog}。")
    if pick is not None and _http(pick):
        lines.append(f"来源:〔{pick['ref']}〕{_http(pick)[-1]}")
    return "\n".join(lines)


def _offer_where(res: dict) -> str:
    names = [n.get("title", "").split(" › ")[-1] for n in res.get("nodes") or []]
    return "、".join(names[:3]) + ("等" if len(names) > 3 else "") if names else "撸毛知识库"


def _render_offers(res: dict) -> str:
    offers, inactive = list(res.get("offers") or []), list(res.get("inactive") or [])
    where = _offer_where(res)
    names = res.get("nodes")
    terms = res.get("terms") or []
    lv = live_text(res.get("live"))
    if not offers and not inactive and lv:
        head = ("撸毛知识库的目录里没找到你问的这类 offer" if res.get("routed") == "none"
                else f"{_clean(where, 30)}目前知识库里没有收录 offer" if names else "撸毛知识库目前没有收录你问的 offer")
        return (f"结论:{head},{lv[0]}。\n"
                f"发生了什么:库里没收录这一类;{lv[1]},不凭印象编。\n"
                f"要你做什么:{lv[2]}。")
    if not offers and not inactive:
        if res.get("routed") == "none":
            return ("结论:撸毛知识库的目录里没找到你问的这类 offer。\n"
                    "发生了什么:offer 我只按知识库答,库里没收录这一类,不凭印象编。\n"
                    "要你做什么:可以直接说商家或类别再问(如 Rogers、Amex 开卡、银行开户)。")
        return (f"结论:{_clean(where, 30)}目前知识库里没有收录 offer。\n"
                "发生了什么:这个目录下暂时没有条目,新 offer 进库后才会有;不凭印象编。\n"
                "要你做什么:不用你做,有新的我再告诉你。")
    matched = [v for v in offers if v.get("match")]
    show = matched if terms and matched else offers
    room_inactive = min(len(inactive), 2 if show else MAX_OFFER_LINES)
    show_v = show[:MAX_OFFER_LINES - room_inactive]
    show_i = inactive[:MAX_OFFER_LINES - len(show_v)]
    what = "、".join(t for t in terms[:2]) if terms else ""
    rel = f"跟 {what} 相关的" if what and matched else ""
    if len(terms) > 2 and matched:
        rel = "与你问的相关的"  # match can come from any search term, so it can't be attributed to the first two words.
    today = K._day(res.get("today")) if res.get("today") else datetime.now(home_tz()).date()
    up = sum(_upcoming(v, today) for v in show)  # not-yet-started entries don't count toward "现在有 N 个" (N available now)
    # no deadline = unverified, never counted as "有效" (valid)
    unv = sum(v.get("status") == "unverified" and not _upcoming(v, today) for v in show)
    unv_s = f"{unv} 个没写截止日期、没核实"
    if up and up == len(show):
        head = f"{_clean(where, 24)}有 {up} 个{rel}offer 还没开始"
    elif len(show) - up - unv:
        head = (f"{_clean(where, 24)}现在有 {len(show) - up - unv} 个{rel}有效 offer" + (f",另有 {unv_s}" if unv else "")
                + (f",另有 {up} 个还没开始" if up else ""))
    else:
        head = f"{_clean(where, 24)}没有核实过有效期的{rel}offer,有 {unv_s}" + (f",另有 {up} 个还没开始" if up else "")
    if terms and not matched and offers:
        head += f"(没有直接提到 {what} 的)"
    extra = len(show) - len(show_v)
    if inactive:
        head += f",另有 {len(inactive)} 个已过期或可能失效"
    if extra > 0:
        head += f";列出前 {len(show_v)} 个"
    lines = [f"结论:{head[:78]}。"]
    for i, v in enumerate(show_v + show_i):
        lines.append(("发生了什么:" if i == 0 else "") + _line(v, i, today))
    if not show_v:
        lines[0] = f"结论:{_clean(where, 24)}现在没有有效的 offer,知识库里的都已过期或可能失效。"
    todo = "想办哪个就说编号(比如 " + show_v[0]["ref"] + "),我给你详细步骤;不用你做别的。" if show_v else "不用你做,有新的我再告诉你。"
    if lv:  # all expired / none mention the ask / "how to now": a live search was started; say searching / searched, same line count
        why = "你问的是现在怎么撸" if res.get("qtype") == "method" and matched else "库里没有直接说到你问的"
        todo = (todo.rstrip("。") + f";{why},{lv[1]}。" if show_v
                else f"{lv[2]};{lv[1]}。")
    lines.append(f"要你做什么:{todo}")
    links = [f"〔{v['ref']}〕{_http(v)[-1]}" for v in show_v if _http(v)]
    if links:
        lines.append("细节:来源 " + " ".join(links))
    return "\n".join(lines)


def _offer_step_lines(v: dict, *, up: bool = False) -> list[str]:
    steps = v.get("steps") or {}

    def st(k: str, cap: int = 60) -> str:
        step = steps.get(k)
        text = step.get("text") if isinstance(step, dict) else step
        x = _clean(text or K.NOT_FOUND, cap)
        return STEP_NOT_YET if up and _claims_now(x) else x  # not-yet-started step text saying "can do it now": never repeat verbatim

    return [
        f"发生了什么:怎么申请:{st('apply')};链接 / 推荐码:{st('link', 40)}",
        f"要满足的条件:{st('requirement')};时限:{st('time_limit', 40)}",
        f"奖励到账:{st('payout')};注意:{st('caveats')}",
    ]


def render_detail(v: dict, today: str | date | None = None) -> str:
    """Single drill-down: apply / conditions + deadline / posting / notes, "未找到" (not found) for missing ones; today = this lookup's
    today (not-yet-started entries don't tell the owner to act now)."""
    up = _upcoming(v, K._day(today) if today else datetime.now(home_tz()).date())
    title = _clean(_not_yet_text(v.get("title", ""), up), 30)
    lines = [f"结论:〔{v['ref']}〕{title}:{v.get('status_note', '')}。"]
    if v.get("status") not in K.VALID:
        lines[0] = f"结论:〔{v['ref']}〕{title}{v.get('status_note', '已失效')},不能当有效的用。"
    lines.extend(_offer_step_lines(v, up=up))
    if v.get("status") not in K.VALID:
        lines.append("要你做什么:这条已经不能办了,别照着做;想看现在有效的,问我这家现在有什么 offer。")
    elif up:  # never tell the owner to act now
        lines.append(f"要你做什么:{K.md(v.get('start_day'))}开始后再按上面的步骤办,现在还办不了;写「未找到」的办之前去官方页面确认。")
    else:
        lines.append("要你做什么:按上面的步骤办;写「未找到」的是知识库里还没核到,办之前去官方页面确认。")
    if _http(v):
        lines.append(f"细节:〔{v['ref']}〕" + ("已过期,原帖 " if v.get("status") not in K.VALID else "") + _http(v)[-1])
    return "\n".join(lines)


def _jargon_result(ctx: Ctx) -> dict | None:
    """Latest slang lookup this turn covering the asked words (qtype = jargon); asking one term but only looking up another ->
    None (never pass / fall back on it)."""
    want = {J.norm(t) for t in ctx.jargon_q}
    for r in reversed(ctx.results):
        if r.get("qtype") != "jargon":
            continue
        asked = {J.norm(str(t)) for t in (r.get("jargon") or {}).get("asked") or ()}
        if want <= asked:
            return r
    return None


def fallback(ctx: Ctx) -> str:
    """Reply when the exit gate fails: the code reply of the latest lookup; nothing looked up = say honestly it couldn't. If a
    portal comparison was asked but the latest result is
    not for that site (wrong site / offer KB) -> the "comparison failed" text (never substitute a wrong-site / KB reply)."""
    if ctx.track:  # tracking: with a receipt use the capability's own reply; otherwise say honestly it wasn't done
        return B.track_fallback(ctx.track, ctx.calls)
    if ctx.buy_ask is not None:
        br = _buy_result(ctx)
        return render(br) if br is not None else FAIL_TEXT
    if ctx.jargon_q:  # slang: the code reply of the matching lookup; otherwise look up the slang table now (local file, no network)
        jr = _jargon_result(ctx)
        if jr is None:
            try:
                jr = J.answer(ctx.question)
            except (OSError, ValueError):
                jr = None
        if jr is not None:
            return render(jr)
    if ctx.portal_q and ctx.last is not None:
        pr = ctx.last.get("portal")
        if not isinstance(pr, dict) or P.mismatch(ctx.question, pr):
            return P.FAIL_TEXT
    if ctx.last is not None and isinstance(ctx.last.get("portal"), dict) and not ctx.portal_q and ctx.offers:
        latest = _latest_kb_result(ctx)  # misrouted buy / tracking hints are never the fallback
        if latest is not None:
            return render(latest)  # normal offer question: fall back on the lookup that found entries, not a side comparison
    if ctx.last is not None:
        return render(ctx.last)
    return FAIL_TEXT


def direct_fallback(ctx: Ctx) -> str:
    """The reply when it still fails after the retries (answer what was asked, no template): never substitute `render`'s whole
    method card / offer list. The code replies for tracking / want-to-buy / slang / comparison do answer it -> `fallback` as before;
    otherwise say the KB has nothing that answers this directly, report a running live search, and give the most relevant id
    (drill down if wanted). Passes `problem` itself (locked by tests)."""
    if ctx.owncard is not None:                 # own-card question: the code reply answers that card (threshold / live progress / where to see progress)
        return render(ctx.owncard)
    if ctx.owncard_missing:                     # code querying with the original question failed too
        return FAIL_TEXT
    last = ctx.last
    if ctx.track or ctx.buy_ask is not None or ctx.jargon_q or ctx.portal_q or last is None \
            or isinstance(last.get("portal"), dict) or last.get("qtype") in ("buy", "track_hint", "jargon"):
        return fallback(ctx)
    # when the live search judged "the KB entries suffice" (done_kb), don't also say the KB has nothing direct; report progress only
    kb_ok = isinstance(last.get("live"), dict) and _live_state(last["live"]) in ("done_kb", "unsure_kb")
    lines = [] if kb_ok else [DIRECT_HEAD]
    views = [v for v in list(last.get("offers") or []) + list(last.get("methods") or []) + [last.get("detail")] if isinstance(v, dict)]
    valid = [v for v in views if v.get("ref") and _ok(v)]
    om = OFFER_REF_RE.search(ctx.question or "")          # asked about M34 / O12: give that one (never another from the last query)
    want = f"O{om.group(1)}" if om else _method_ref(ctx.question, ctx.thread)
    # follow-up: prefer an entry the previous reply covered that was found again this turn; for a keyword query with no entry
    # matching any keyword, don't substitute the first valid one; node-only lookups (no keywords) and ones the live search judged
    # sufficient (kb_ok) still give the first one
    # a question naming a new merchant / card uses this turn's results, not old entries from the thread
    follow = not _names_target(ctx.question or "", merchant_only=True)
    shown = [r for r in (gideon_cites(ctx.thread) if follow else []) if _ok(ctx.offers.get(r))]
    drilled = (last.get("detail") or {}).get("ref")
    if drilled in shown:                # "the second one's link" drilled into it this turn: give it, not the first from history
        shown.insert(0, shown.pop(shown.index(drilled)))
    if want and _ok(ctx.offers.get(want)):
        pick = ctx.offers[want]
    elif shown:
        pick = ctx.offers[shown[0]]
    else:
        pick = next((v for v in valid if v.get("match")), valid[0] if valid and (kb_ok or not last.get("terms")) else None)
    if pick is None and not views and not (last.get("inactive") or last.get("methods_inactive")):
        lines.append(DIRECT_NONE)
    elif pick is None and not valid:
        lines.append(DIRECT_DEAD)
    lv = live_text(last.get("live"))
    if lv and not kb_ok:                    # searching / searched: report progress (no id: an id-less progress line would read as being about it)
        lines.append(f"{lv[1]}。")
    if pick is not None and (not lv or kb_ok):      # done_kb = the KB suffices -> still give it (this gate requires at least one valid entry listed)
        today = ctx.today or datetime.now(home_tz()).date()
        ln = MA._line(pick, 0) if pick.get("lib") == "method" else _line(pick, 0, today)
        lines += [DIRECT_SHOWN if pick["ref"] in shown else DIRECT_PICK, ln[1:]]      # strip the number "①"
        full = ctx.offers.get(pick["ref"]) or pick          # list summaries lack sources, the drill-down detail has them
        if _http(full):                     # valid entries need a source link (checked by this gate)
            lines.append(f"来源:〔{pick['ref']}〕{_http(full)[-1]}")
    if lv and kb_ok:                        # KB suffices: progress goes last (before, it would read as being about the next line)
        lines.append(f"{lv[1]}。")
    return "\n".join(lines)


def ctx_of(res: dict, question: str | None = None, thread: str = "") -> Ctx:
    """Results the code looked up itself (fallback when Qwen is unavailable) -> exit-gate context; thread = thread context
    (a follow-up like "how do I apply for that one" also counts as a deals question)."""
    return context(question, [{"capability": CAP, "status": "succeeded", "result": {"status": "succeeded", "receipt": {"result": res}}}],
                   thread=thread)


#: Line prefix of Gideon's messages in the thread context (`bot.build_context` writes "Gideon: <text>")
SPEAKER_RE = re.compile(r"(?m)^(?=Gideon\s*[::])")


#: Where a Gideon reply ends: the next speaker ("Alex: ", a relative's name, `build_context` writes "<name>: <text>") or a
#: section heading ("【Alex 的最新一句】" = Alex's latest message);
#: the code reply's own labels ("结论:", "细节:" = conclusion, details) don't count
TURN_END_RE = re.compile(r"(?m)^(?:【|(?!Gideon|结论|发生了什么|要你做什么|细节|详情|来源)[^\s::【〔]{1,20}: )")


def last_refs(thread: str) -> list[str]:
    """Ids in the **latest** Gideon reply in the thread that cited [O<n>] (deduped in order); no "Gideon:" lines = the whole
    thread.
    Never count first occurrences across the whole thread (after answering Amex [O3] [O5] then Rogers [O12] [O9], "the
    second one" would become O5);
    never count ids in user messages after the reply (a user mentioning [O99] would make "the second one" O99).
    If the latest reply cited only methods [M<n>] -> [] (never skip past it to offers in an earlier reply; method follow-ups
    use `last_cites`)."""
    return [r[1:] for r in last_cites(thread) if r.startswith("O")]


def gideon_cites(thread: str) -> list[str]:
    """Like `last_cites` but only Gideon's replies (an [O12] the user mentioned, or a reply that only asked to clarify, don't count
    as covered); no "Gideon:" line in the thread = []."""
    for part in reversed(SPEAKER_RE.split(thread or "")):
        if not part.startswith("Gideon"):
            continue
        end = TURN_END_RE.search(part)
        refs = list(dict.fromkeys(_refs(part[:end.start()] if end else part)))
        if refs:
            return refs
    return []


def last_cites(thread: str) -> list[str]:
    """Like `last_refs` for both KBs: [O12] [M3] in the latest Gideon reply citing ids -> ["O12", "M3"] (deduped in order)."""
    for part in reversed(SPEAKER_RE.split(thread or "")):
        end = TURN_END_RE.search(part) if part.startswith("Gideon") else None
        refs = list(dict.fromkeys(_refs(part[:end.start()] if end else part)))
        if refs:
            return refs
    return []


def _names_target(question: str, merchant_only: bool = False) -> bool:
    """The question itself locates a merchant / category in the catalog ("how much is the Amex new-member bonus"): look up by the question, never
    replace it with old ids from the thread. merchant_only:
    only merchant names count (with a reference like "how do I apply for this phone plan", the category word just repeats the previous
    one - never switch to listing the whole category). Unreadable catalog = not located."""
    q = question or ""
    try:  # method-catalog channel names count as naming a new target too (after a method reply, "Chexy steps" must not drill into the previous one)
        mcat = M.load()
        if any(C.hits(q, n.aliases) for n in mcat.nodes if not n.id.endswith("/" + C.OTHER)) or \
                (not merchant_only and mcat.keyword_hit(q)):
            return True
    except M.MethodCatalogError:
        pass
    try:
        cat = C.load()
    except C.CatalogError:
        return False
    return any(C.hits(q, n.aliases) for n in cat.nodes) if merchant_only else bool(cat.route(q))


def params_for(question: str, thread: str = "") -> dict:
    """Params for the code-side lookup: question names an offer id -> drill into it; a follow-up (question names no
    merchant / category) and the latest reply cited exactly one id /
    the question says which number -> drill into that one (locating "how do I apply for that one" in the catalog finds nothing); otherwise
    locate by the question in the catalog."""
    ti = None if P.is_question(question or "", thread) or _jargon_q(question) else B.track_intent(question or "", thread)
    if ti is not None:  # tracking: the code lookup only gets the hint (writes need the model); the query must be recognisable
        return {"query": B.track_query(ti)}
    a = None if P.is_question(question or "", thread) or _jargon_q(question) else B.ask_of(question or "", thread)
    if a is not None:  # buy: conditions supplied in the thread -> full canonical query; first ask -> original question (ask everything missing at once)
        return {"query": B.query_for(a, question or "")}
    if P.is_question(question or "", thread):  # portal comparison (before ids: "o2.com: which portal pays most" must not drill into O2)
        try:
            return {"query": P.query_for(question or "", thread)[:200]}  # expand the follow-up "and amazon.com?" into a full query
        except P.PortalError:
            return {"query": (question or "")[:200]}
    m = OFFER_REF_RE.search(question or "")
    if m:
        return {"offer": f"O{m.group(1)}"}
    if OC.asks(question):                                 # own card: the original question (the connector must see "我开了" = I opened)
        return {"query": (question or "")[:200]}
    mr = _method_ref(question or "", thread)
    if mr:
        return {"method": mr}
    follow = is_followup(question) and not _names_target(question, merchant_only=bool(REF_WORD_RE.search(question or "")))
    refs = last_cites(thread) if follow else []
    if refs:
        n = re.search(r"第\s*([一二三四五六七八1-8])\s*[个条]|([①②③④⑤⑥⑦⑧])", question or "")
        idx = (ORDINAL[n.group(1)] if n.group(1) else NUMS.index(n.group(2)) + 1) if n else (1 if len(refs) == 1 else 0)
        if 1 <= idx <= len(refs):
            r = refs[idx - 1]
            return {"method": r} if r.startswith("M") else {"offer": r}
    return {"query": (question or "")[:200]}


def check_for(ctx: Ctx):
    """For the plain-language rewrite (plainout.gate check=): the rewrite must pass the deals gate too."""
    return lambda t: problem(t, ctx)


def check_without_quotes(check, accepted: str):
    """Before sending an accepted escalated-tier draft: its "依据:...「quote」" lines are verified source text and are not checked as a
    deals reply (a bonus / date in a teacher's words would swap out an accepted school answer). Other lines are checked; only
    basis lines appearing verbatim in `accepted` are exempt."""
    quotes = [ln.strip() for ln in (accepted or "").splitlines() if ln.strip().startswith(QUOTE_HEAD)]

    def checked(text: str) -> str | None:        # only a line that is wholly that basis is exempt; embedded in another sentence it is checked
        return check("\n".join(ln for ln in (text or "").splitlines() if ln.strip() not in quotes))
    return checked


def _card_ok(want: str, got: str) -> bool:
    """Own card: did the tool query the card asked about (`owncard.same_card` covers); when the question names no card (empty key), the
    "which card" result of the original question is empty-keyed too and counts as correct (not unchecked / KB unavailable)."""
    return got == "" if want == "" else OC.same_card(want, got, covers=True)
