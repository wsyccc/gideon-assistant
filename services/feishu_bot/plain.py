# -*- coding: utf-8 -*-
"""Thin shim: the plain-language gate moved to src/gideon/plainout.py (shared by pushes and the bot)."""
from gideon.plainout import (DETAIL_RE, FALLBACK, HEAD_RE, HEADS, INTERNAL_RE, JARGON_RE, MAX_LINES,
                             REWRITE_PROMPT, default_rewrite, gate, plainify, problem, split, template)

__all__ = ["DETAIL_RE", "FALLBACK", "HEAD_RE", "HEADS", "INTERNAL_RE", "JARGON_RE", "MAX_LINES", "REWRITE_PROMPT",
           "default_rewrite", "gate", "plainify", "problem", "split", "template"]
