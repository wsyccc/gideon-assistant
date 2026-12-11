# -*- coding: utf-8 -*-
"""Rule-strength ratchet (check 2 of the self-hardening trio; idea from another repo's `rulestrength.mjs`): rules may
only get stricter, never silently looser. In the push range, compared with the merge-base:

- a rule file was deleted (`rules/**/*.md` lost an id)
- a rule's `enforcement` dropped from `machine` to `judgment`
- a rule's `enforced_by` lost files (enforcing code / tests removed from the list "claimed by this rule")

-> blocked. Only these structured frontmatter fields are judged; finer behavioral softening (a rule's internal strings /
thresholds quietly relaxed) is covered by the other two legs: deleting deliberate-violation fixtures is blocked by the
`fixtures.py` list ratchet; skipped fixture tests are blocked by `enforcedrun.py` ("enforced_by must run"). The three
legs together are the full defense; this one only covers "what the rule itself says".

A downgrade the owner explicitly approved -> add a `Rule-Downgrade: <reason>` line to a commit message (>= 6 chars, any
commit in the push range counts). The trailer itself is the audit trail; no separate local ledger.

Wiring: `bin/gideon-dev prepush` (`gatecheck.py`), together with the exemption ratchet, before the hold gate.
"""
from __future__ import annotations

from pathlib import Path

from . import ratchet as RT
from . import rules as RL
from .pushgate import GitFn, default_git

TRAILER_KEY = "Rule-Downgrade"
RC_UNDECIDABLE = 2
RC_DOWNGRADE = 6


def rules_at_rev(root: Path, rev: str, git: GitFn = default_git) -> dict[str, RL.Rule]:
    """Rules in the `<rev>` tree keyed by id; rule files malformed in that historical version are skipped (not this
    check's business; `load_rules()` still blocks malformed files in the current worktree)."""
    out: dict[str, RL.Rule] = {}
    for rel in RT.ls_tree(root, rev, "rules", git=git):
        if not rel.endswith(".md"):
            continue
        text = RT.show(root, rev, rel, git=git)
        if text is None:
            continue
        try:
            r = RL.parse_rule_text(Path(rel), text)
        except RL.RuleError:
            continue
        out[r.id] = r
    return out


def problems(before: dict[str, RL.Rule], after: dict[str, RL.Rule]) -> list[str]:
    out = []
    for rid, b in sorted(before.items()):
        a = after.get(rid)
        if a is None:
            out.append(f"rule {rid} was deleted (original file {b.path})")
            continue
        if b.enforcement == "machine" and a.enforcement != "machine":
            out.append(f"rule {rid}'s enforcement dropped from machine to {a.enforcement}")
        lost = sorted(set(b.enforced_by) - set(a.enforced_by))
        if lost:
            out.append(f"rule {rid}'s enforced_by lost: {lost}")
    return out


def render(probs: list[str]) -> str:
    lines = ["⛔ Rule strength may only go up, never down; in this push:"]
    lines += [f"   - {p}" for p in probs]
    lines.append(f"   -> Only with the owner's explicit approval: add a `{TRAILER_KEY}: <real reason>` line to a commit message"
                 " (>= 6 chars, recorded in this push's git history)")
    return "\n".join(lines)


def check(root: Path, *, base: str = "", git: GitFn = default_git) -> tuple[int, str]:
    """-> (rc, message). rc 0 = no downgrade (or approved by trailer); 2 = diff base not computable; 6 = blocked."""
    b = base or RT.resolve_base(root, git)
    if not b:
        return RC_UNDECIDABLE, "⛔ Rule-strength ratchet undecidable: cannot compute a diff base (no origin/main / main)"
    before = rules_at_rev(root, b, git)
    after = rules_at_rev(root, "HEAD", git)
    probs = problems(before, after)
    if not probs:
        return 0, ""
    reason = RT.trailer(RT.commit_messages(root, b, "HEAD", git), TRAILER_KEY)
    if reason:
        return 0, f"(rule-strength ratchet: {len(probs)} downgrades detected, approved with `{TRAILER_KEY}: {reason}`)"
    return RC_DOWNGRADE, render(probs)
