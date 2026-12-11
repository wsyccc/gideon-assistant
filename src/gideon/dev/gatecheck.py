# -*- coding: utf-8 -*-
"""Single entry for the three gate self-hardening ratchets: exemption ratchet (`exemptions.py`) + rule-strength
ratchet (`rulestrength.py`) + deliberate-violation fixture-list ratchet (`fixtures.py`) run together in pre-push. All
three only scan git history / static worktree content and need not wait for the full suite, so they run after `envreg`
and before the hold gate (cheap checks first).
The fourth leg (`enforcedrun.py`, enforced_by must run) needs the junit result of the full suite and is wired separately
in `pushgate.prepush`, not here.

`bin/gideon-dev gate check` exposes the three legs as a manual command, so after editing rules / adding fixtures you
can see the result without going through a push.
"""
from __future__ import annotations

from pathlib import Path

from . import exemptions as EX
from . import fixtures as FX
from . import rulestrength as RS
from .pushgate import GitFn, default_git


def check(root: Path, *, git: GitFn = default_git) -> tuple[int, str]:
    """-> (rc, message). Runs the three legs in order and stops only when one really blocks (rc != 0). rc == 0 with a
    message (e.g. the exemption ratchet's "N new, approved with trailer") is informational and must not short-circuit
    the remaining legs (an early version returned on the first non-empty message, so the rule-strength / fixture-list
    ratchets never actually ran)."""
    msgs: list[str] = []
    for mod in (EX, RS, FX):
        rc, msg = mod.check(root, git=git)
        if msg:
            msgs.append(msg)
        if rc:
            return rc, "\n".join(msgs)
    return 0, "\n".join(msgs)
