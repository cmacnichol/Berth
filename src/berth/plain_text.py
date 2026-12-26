"""What of a text in somebody else's words may go into the log, into state and to a client.

It is a list of what may stay. One of what has to go could not be complete: a folder's name may have
spaces, a key looks like anything, and an address may be any name. The choice, and what it cannot
tell apart, is in docs/design.md, "The catalog's words".
"""

import re
from collections.abc import Container

LEFT_OUT = "..."

_WORD = re.compile(r"[^\W\d_]{1,20}(?:['\u2019][^\W\d_]{1,3})?")
"""Letters only. Most keys have digits, or are longer."""
_JOINED = frozenset({"high-water", "input/output", "one-time", "read-only"})
"""Words that ModelHarbor and the system use in reasons. Any other word with such a sign in it is
more likely a name or a part of a path."""
_NUMBER = re.compile(r"\d{1,12}(?:\.\d{1,3})?(?:%|s|[kKMGT]i?B)?")
_SIGN = re.compile(r"[^\w\\/~]{0,3}")
_FILE = re.compile(r"[\w-][\w.-]{0,119}\.(?:gguf|safetensors|json)", re.IGNORECASE)
"""Of a model. Its name says which file is meant and nothing about where it is."""

_OPENING, _CLOSING, _ENDING = "\"'([{<", "\"')]}>", ".,;:!?"
_SLASH = re.compile(r"[\\/]")
_QUOTED = re.compile(r"""(?<![^\s(\[{<=:,])(?:'[^']*'|"[^"]*")""")
_PATH_BEGINS = re.compile(r"[\\/~]|\.\.?[\\/]|[A-Za-z]:[\\/]|[A-Za-z]+://")


def plain(text: str, known: Container[str] = ()) -> str:
    """The text on one line, with nothing in it but plain words, numbers, names of model files and
    the names in `known`. Anything else is left out, and `...` stands there instead."""
    text = "".join(c if c.isprintable() else " " for c in text)
    found: list[str] = []
    path_at: int | None = None
    """Where in `found` a path began that may go on after a space."""
    for word in _QUOTED.sub(_as_one_word, text).split():
        begun = word.lstrip(_OPENING)
        core = begun.rstrip(_CLOSING + _ENDING)
        if _may_stay(word, core, known):
            found.append(word)
        else:
            if not _SLASH.search(core) or _PATH_BEGINS.match(core):
                path_at = None
            elif path_at is not None:  # what came since was a part of a folder's name
                del found[path_at:]
            *folders, name = _SLASH.split(core)
            if folders and _FILE.fullmatch(name) and not any(c in core for c in "?=&#;"):
                before, after = word[: len(word) - len(begun)], begun[len(core) :]
                found.append(f"{before}{LEFT_OUT}/{name}{after}")
                path_at = None
            else:
                if found[-1:] != [LEFT_OUT]:
                    found.append(LEFT_OUT)
                if folders and path_at is None:
                    path_at = len(found) - 1
        if word[-1] in _CLOSING + _ENDING:
            path_at = None
    return " ".join(found)


def _as_one_word(quoted: re.Match[str]) -> str:
    """A path in quotation marks ends with them, whatever spaces it has."""
    return quoted[0].replace(" ", "\0") if _SLASH.search(quoted[0]) else quoted[0]


def _may_stay(word: str, core: str, known: Container[str]) -> bool:
    if core in known:
        return True
    if "::" in word:  # an address that ends or begins with it
        return False
    return core.lower() in _JOINED or any(
        kind.fullmatch(core) for kind in (_WORD, _NUMBER, _SIGN, _FILE)
    )
