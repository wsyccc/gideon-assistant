"""Keep proper nouns in their original form: the prompt states the rule, and code maps known bad translations
from config/proper_nouns.toml back to the English original."""
from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path

CONF = Path(__file__).resolve().parents[2] / "config" / "proper_nouns.toml"

# Rule fragment embedded in Chinese LLM prompts (Chinese by design).
PROMPT_RULE = ("机构、学校、课程、人名等专有名词保留英文原名(如 Example City Oval、Learn to Skate),⛔ 不要硬译成中文;"
               "必要时在原名后括号加通行中文。")


@lru_cache(maxsize=4)
def _pairs(path: str) -> tuple[tuple[str, str], ...]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    pairs = [(zh, o["en"]) for o in data.get("org", ()) for zh in o.get("zh", ())]
    return tuple(sorted(pairs, key=lambda p: -len(p[0])))      # longest first, so short names don't eat prefixes


def fix(text: str, path: Path = CONF) -> str:
    """Replace known bad translations with the original name."""
    for zh, en in _pairs(str(path)):
        text = text.replace(zh, en)
    return text
