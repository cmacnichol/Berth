"""Which version an engine has, and which one Berth's list of its options was made from. Both are
only for the operator: nothing in Berth goes by a version."""

import re
from dataclasses import dataclass
from typing import Any

_LONGEST = 64


@dataclass(frozen=True)
class MadeFrom:
    """The source of an engine that a list in Berth was made from, and when."""

    commit: str
    date: str
    version: str | None = None
    """None when the commit is not that of a version."""


def version_in(answer: Any, name: str) -> str | None:
    """The version that an engine's answer has under this name. None for all that is not a short
    text to show, because an engine's answer is not to be trusted."""
    return _shown(answer.get(name) if isinstance(answer, dict) else None)


def version_in_text(output: str, pattern: re.Pattern[str]) -> str | None:
    """The same for what a program prints: the first group of the first match, by the same rules."""
    found = pattern.search(output)
    return _shown(found[1]) if found is not None else None


def _shown(said: Any) -> str | None:
    if not isinstance(said, str):
        return None
    said = said.strip()
    return said if 0 < len(said) <= _LONGEST and said.isprintable() else None
