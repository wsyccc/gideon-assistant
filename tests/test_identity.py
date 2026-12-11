# -*- coding: utf-8 -*-
"""Identity follows the account: config/actors.toml [[account]] account → person; display names / salutations /
signatures are reference only. Design decision: a mailbox belongs to its owner even when he uses Sam's name (e.g. for
an employer-linked discount). Regression samples = salutations / signatures from a thread between the alternate
mailbox and a phone dealer (addresses, phone numbers and order numbers removed). Model-output fixtures are Chinese."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gideon import config as C
from gideon.config import Account, Actor, Registry
from gideon.core import identity as ID

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"
HOTMAIL, GMAIL = "alex.alt@example.com", "alex@example.com"

# the dealer thread (11 stored mails): the other side's salutations + Alex signing as Sam Lee in quotes
FVW = [
    ("RPP Order Updates", "orderupdates@examplewireless.example",
     "Request [RPP Select Accounts Order] Share your feedback with us RPP Order Updates Hello Sam Lee, we’d love to hear "
     "how we did on your recent request with Jordan."),
    ("Jordan N (RPP Order Updates)", "orderupdates@examplewireless.example",
     "Good Morning Sam, Hope you are doing well! No worries at all. It was my pleasure assisting you with your account! "
     "On December 3, 2026 at 10:33:29 PM UTC, Sam Lee alex.alt@example.com wrote: > Hi Jordan, > > Thanks for your help!"),
    ("Jordan N (RPP Order Updates)", "orderupdates@examplewireless.example",
     "Hi Sam, I did re-sent it to your work email this morning. On December 3, 2026 at 4:16:44 PM UTC, Sam Lee "
     "alex.alt@example.com wrote: > Hi Jordan, > > Thank you! Have you sent new code yet? > > Best Regards, > Sam Lee"),
    ("Jordan N (Rogers Preferred Program)", "rogerspreferred@examplewireless.example",
     "Hi Sam, That is the correct plan. But you would have to use the link I provided you with to place an order with us."),
]
# what the old deals mail judge actually wrote for this thread: the recipient treated as someone else (Chinese model output)
JUDGED = ["RPP 订单服务反馈问卷,让 Sam Lee 对最近一次请求打分", "Jordan 回复 Sam:订单已完成,今天发货"]


@pytest.fixture(scope="module")
def reg():
    return C.load(REPO_CONFIG, check_handlers=False)


def test_fvwireless_thread_recipient_is_alex_not_sam(reg):
    # Red if: the alex.alt entry in actors.toml is missing / points to sam; identity by salutation ("Hello Sam Lee" → Sam);
    # "Sam Lee alex.alt@example.com wrote" in a quote resolved to Sam by display name; recognized salutations not replaced with Alex
    box = ID.mailbox(reg, HOTMAIL)
    assert box.owner is not None and box.owner.id == "alex"
    assert [a.id for a in ID.mentioned_actors(reg, "Sam Lee")] == ["sam"]     # identifying by name is the wrong path
    assert ID.mail_actor(reg, HOTMAIL, "Sam Lee").id == "alex"                # by account = Alex
    for name, addr, text in FVW:
        assert ID.mail_actor(reg, addr, name) is None                           # the other side is unregistered: ⛔ no name-based guess
        names = ID.addressed_names(box, text)
        assert "Sam Lee" in names and "Sam" in names, text[:40]
    names = ID.addressed_names(box, FVW[0][2])
    assert [ID.as_owner(box, names, t) for t in JUDGED] == [
        "RPP 订单服务反馈问卷,让 Alex 对最近一次请求打分", "Jordan 回复 Alex:订单已完成,今天发货"]
    line = ID.owner_line(box, names)
    assert HOTMAIL in line and "是 Alex 的" in line and "「Sam Lee」" in line


def test_both_mailboxes_belong_to_alex(reg):
    # Red if: the Gmail account is unregistered (an e-signature request to "Sam Lee <alex@example.com>" that Alex signed himself);
    # the same owner's addresses do not recognize each other as "self"
    g, h = ID.mailbox(reg, "ALEX@Example.com"), ID.mailbox(reg, HOTMAIL)
    assert g.owner.id == h.owner.id == "alex"
    assert {GMAIL, HOTMAIL} <= g.addresses and g.addresses == h.addresses
    assert ID.addressed_names(g, "Hello Sam Lee,\r\nExample Residential has sent you a new Docusign document") == ("Sam Lee", "Sam")
    assert ID.addresses_of(reg, "sam") == frozenset()        # Sam's own address is unregistered: ⛔ Alex's addresses must not be attributed to her


def _reg(names=("Sam Lee",)):
    actors = (Actor("alex", "Alex", "owner", ("Alex",), True), Actor("sam", "Sam", "adult", ("Sam",), True))
    return Registry(experts=(), capabilities=(), machines=(), actors=actors,
                    accounts=(Account("email", "me@example.com", "alex", tuple(names)),))


def test_display_name_never_decides(reg):
    # Red if: an unregistered address is resolved to Alex by display name "Alex"; a registered address resolved to Sam by display name "Sam"
    r = _reg()
    assert ID.mail_actor(r, "someone@example.org", "Alex") is None
    assert ID.mail_actor(r, "ME@example.com ", "Sam").id == "alex"
    unknown = ID.mailbox(r, "other@example.org")
    assert unknown.owner is None and unknown.addresses == frozenset({"other@example.org"})
    assert ID.addressed_names(unknown, "Hello Sam Lee,") == () and ID.owner_line(unknown) == ""
    assert ID.as_owner(unknown, ("Sam Lee",), "需要 Sam Lee 签字") == "需要 Sam Lee 签字"


@pytest.mark.parametrize("text,to_names,want", [
    ("Hello Sam Lee, we'd love", (), ("Sam Lee", "Sam")),
    ("Hi Sam!\nThanks", (), ("Sam Lee", "Sam")),
    ("Dear sam lee:\nYour order", (), ("Sam Lee", "Sam")),
    ("Your document is ready.", (("Sam Lee", "ME@example.com"),), ("Sam Lee", "Sam")),   # To display name only
    ("Dear Sam and Alex, the class", (), ()),                              # a two-person salutation ⛔ is not attributed to one person
    ("> Hi Jordan, > > Thanks", (), ()),                                     # addresses the other party
    ("Appointment for patient Sam Lee on Dec 9.", (), ()),                 # mentioned in the body, not a salutation
    ("Hi Samsung team,", (), ()),
])
def test_addressed_names_only_greeting_or_to_header(text, to_names, want):
    # Red if: any name in the body / multi-person salutations / salutations to the other party count as addressing the recipient (Sam's real business rewritten as Alex's)
    assert ID.addressed_names(ID.mailbox(_reg(), "me@example.com"), text, to_names) == want


def test_quoted_or_late_greeting_is_not_this_mail(reg):
    # Red if: "Hello Sam," inside a quote / forward (addressing the real Sam) counts as this mail addressing the recipient;
    # a row of dashes treated as a quote start, so "Jordan N ---- Good Morning Sam," is missed
    box = ID.mailbox(_reg(), "me@example.com")
    quoted = ("Thanks, see you Friday.\nOn Mon, Dec 1, 2026 at 9:00 AM Coach <c@club.example> wrote:\n> Hello Sam,\n> practice moved")
    assert ID.addressed_names(box, quoted) == ()
    assert ID.addressed_names(box, "FYI below\n---------- Forwarded message ---------\nFrom: x\nHi Sam,\nyour order") == ()
    assert ID.addressed_names(box, "x " * 300 + "Hi Sam, late greeting") == ()
    dashed = "Re: Order Jordan N (RPP Order Updates) ---------------------------------------------- Good Morning Sam, Hope"
    assert ID.addressed_names(box, dashed) == ("Sam Lee", "Sam")


def test_sender_with_same_name_is_ambiguous():
    # Red if: when the sender is named Sam (not the owner's address), "Hi Sam," still resolves to the owner and the sender in the summary becomes Alex
    box = ID.mailbox(_reg(), "me@example.com")
    assert ID.addressed_names(box, "Hi Sam, here is mine", sender_name="Sam Lee", sender_addr="sam@work.example") == ()
    assert ID.addressed_names(box, "Hi Sam,", sender_name="Sam Lee", sender_addr="ME@example.com") == ("Sam Lee", "Sam")
    assert ID.addressed_names(box, "Hi Sam,", sender_name="Jordan N", sender_addr="j@fvw.example") == ("Sam Lee", "Sam")


def test_apple_and_outlook_forward_blocks_cut_the_head():
    # Red if: a salutation after Apple Mail "Begin forwarded message:" or a header block with Subject between From and Date still counts as this mail's
    box = ID.mailbox(_reg(), "me@example.com")
    assert ID.addressed_names(box, "See below\nBegin forwarded message:\n\nFrom: Coach\nHi Sam,\nmoved") == ()
    assert ID.addressed_names(box, "FYI\nFrom: Coach <c@x.example>\nSubject: Practice\nDate: Mon\nHi Sam,\nmoved") == ()


def test_sender_name_clash_only_drops_that_form():
    # Red if: a sender "Sam Li" sharing only the first name with the registered name makes an explicit To "Sam Lee" unrecognized;
    # one clashing registered name drops the other registered names too
    two = Registry(experts=(), capabilities=(), machines=(), actors=_reg().actors,
                   accounts=(Account("email", "me@example.com", "alex", ("Sam Lee", "Kingsley Smith")),))
    box = ID.mailbox(two, "me@example.com")
    assert ID.addressed_names(box, "Hi Sam,", (("Sam Lee", "me@example.com"),), sender_name="Sam Li", sender_addr="t@x.example") == ("Sam Lee",)
    assert ID.addressed_names(box, "Hi Sam,", sender_name="Sam Li", sender_addr="t@x.example") == ()
    got = ID.addressed_names(box, "Hi Kingsley,", (("Sam Lee", "me@example.com"),), sender_name="Sam Lee", sender_addr="t@x.example")
    assert got == ("Kingsley Smith", "Kingsley")


def test_owner_line_lists_only_names_this_mail_used():
    # Red if: the mail does not address the recipient by a registered name (only mentions patient Sam Lee) and the owner line still tells the model "Sam Lee is Alex"
    box = ID.mailbox(_reg(), "me@example.com")
    assert "Sam" not in ID.owner_line(box, ()) and "是 Alex 的" in ID.owner_line(box, ())
    assert "「Sam Lee」" in ID.owner_line(box, ("Sam Lee", "Sam"))


def test_as_owner_leaves_addresses_and_links():
    # Red if: sam@example.com in a to-do / sam inside a link is rewritten to Alex, giving a wrong contact address
    box = ID.mailbox(_reg(), "me@example.com")
    out = ID.as_owner(box, ("Sam Lee", "Sam"), "请 Sam 回信给 sam@example.com,见 https://x.example/sam/plan 和 www.sam.example")
    assert out == "请 Alex 回信给 sam@example.com,见 https://x.example/sam/plan 和 www.sam.example"
    # links followed by CJK punctuation / CJK: names outside the link are still replaced; apostrophe addresses and mailto query strings untouched
    out = ID.as_owner(box, ("Sam",), "https://example.com，Sam需签字;sam.o'neil@example.com;mailto:a@x.example?subject=Sam")
    assert out == "https://example.com，Alex需签字;sam.o'neil@example.com;mailto:a@x.example?subject=Sam"
    # RFC chars like ! in the local part and CJK path segments count as address / link
    out = ID.as_owner(box, ("Sam",), "联系 sam!alerts@example.com 或看 https://example.org/报名/Sam 请 Sam 确认")
    assert out == "联系 sam!alerts@example.com 或看 https://example.org/报名/Sam 请 Alex 确认"


def test_as_owner_single_pass():
    # Red if: full and short names are replaced in separate passes and the later pass re-matches the inserted owner name (owner Alex Lee, alias Alex Smith → "Alex Lee Lee")
    actors = (Actor("a", "Alex Lee", "owner", (), True),)
    box = ID.mailbox(Registry(experts=(), capabilities=(), machines=(), actors=actors,
                              accounts=(Account("email", "a@example.com", "a", ("Alex Smith",)),)), "a@example.com")
    assert ID.as_owner(box, ("Alex Smith", "Alex"), "请 Alex Smith 签字,Alex 也要到") == "请 Alex Lee 签字,Alex Lee 也要到"


def test_cc_only_or_other_to_with_same_name_is_not_owner():
    # Red if: To is Sam Lee at another address and our mailbox is only in Cc, yet "Dear Sam Lee" goes to the owner (the real recipient's to-do handed to the Cc);
    # or another To entry also named Sam Lee still resolves to the owner
    box = ID.mailbox(_reg(), "me@example.com")
    other = (("Sam Lee", "sam@work.example"),)
    assert ID.addressed_names(box, "Dear Sam Lee,\nplease sign", other, to_addrs=["sam@work.example"]) == ()
    assert ID.addressed_names(box, "Dear Sam Lee,", (), to_addrs=["sam@work.example"]) == ()   # To has only a bare address; our mailbox is in Cc
    two = (("Sam Lee", "sam@work.example"), ("Alex", "me@example.com"))
    assert ID.addressed_names(box, "Dear Sam Lee,", two, to_addrs=["sam@work.example", "me@example.com"]) == ()
    assert ID.addressed_names(box, "Dear Sam Lee,", (), to_addrs=["ME@example.com"]) == ("Sam Lee", "Sam")
    assert ID.addressed_names(box, "Dear Sam Lee,", (), to_addrs=None) == ("Sam Lee", "Sam")      # To unknown = no block


def test_load_people_ignores_unrelated_registry_errors(tmp_path):
    # Red if: one unrelated malformed capability registration makes the mailbox owner unreadable (the alternate mailbox loses "self-sent mail is not pushed")
    d = _cfg(tmp_path, "")
    (d / "capabilities.toml").write_text('[[capability]]\nid = "x"\n', encoding="utf-8")
    with pytest.raises(C.ConfigError):
        C.load(d, check_handlers=False)
    assert ID.mailbox(C.load_people(d), HOTMAIL).owner.id == "alex"
    (d / "actors.toml").write_text('[[account]]\nkind = "email"\nid = "x@example.com"\nactor = "nobody"\n', encoding="utf-8")
    with pytest.raises(C.ConfigError, match="points to an unregistered actor"):
        C.load_people(d)


def test_as_owner_whole_word_case_insensitive():
    # Red if: Samsung becomes Alexsung; full names split by case / newline are not replaced; short names replaced first break the full name ("Alex Lee")
    box = ID.mailbox(_reg(), "me@example.com")
    out = ID.as_owner(box, ("Sam Lee", "Sam"), "SAM\nLEE 的订单;Sam's plan;Samsung 不动;sam 去签")
    assert out == "Alex 的订单;Alex's plan;Samsung 不动;Alex 去签"
    assert ID.as_owner(box, (), "Sam 去签") == "Sam 去签"


def _cfg(tmp_path, extra: str) -> Path:
    d = tmp_path / "cfg"
    shutil.copytree(REPO_CONFIG, d)
    (d / "actors.toml").write_text((REPO_CONFIG / "actors.toml").read_text(encoding="utf-8") + extra, encoding="utf-8")
    return d


@pytest.mark.parametrize("extra,msg", [
    ('\n[[account]]\nkind = "email"\nid = "x@example.com"\nactor = "nobody"\n', "points to an unregistered actor"),
    ('\n[[account]]\nkind = "email"\nid = "ALEX.ALT@example.com"\nactor = "sam"\n', "registered twice"),
    ('\n[[account]]\nkind = "phone"\nid = "x@example.com"\nactor = "alex"\n', "kind must be one of"),
    ('\n[[account]]\nkind = "email"\nid = "not-an-address"\nactor = "alex"\n', "not an email address"),
    ('\n[[account]]\nkind = "email"\nid = "y@example.com"\nactor = "alex"\nnames = [" "]\n', "empty name"),
    ('\n[[account]]\nkind = "email"\nid = "y@example.com"\nactor = "alex"\nnames = "Sam Lee"\n', "wrong shape|expected"),
])
def test_account_registry_validation(tmp_path, extra, msg):
    # Red if: an account pointing to an unregistered person / one address (different case) with two owners / names given as a string and split into letters all pass silently
    with pytest.raises(C.ConfigError, match=msg):
        C.load(_cfg(tmp_path, extra), check_handlers=False)
