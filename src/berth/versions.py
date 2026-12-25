"""Which version an engine has, and which one Berth's list of its blocked options was made from.
Both are only shown, side by side: nothing in Berth goes by a version."""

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
    said = answer.get(name) if isinstance(answer, dict) else None
    if not isinstance(said, str):
        return None
    said = said.strip()
    return said if 0 < len(said) <= _LONGEST and said.isprintable() else None
