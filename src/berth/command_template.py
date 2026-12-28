"""What the command lines of engines have in common: splitting a program into arguments and adding
options to a command line.

Pure. The rules of each engine type are in its own module, such as `berth.llama_server`.
"""

import shlex
from collections.abc import Sequence

from berth.profile import Option


def split_command(text: str) -> tuple[str, ...]:
    """Split a text into arguments. No shell is involved.

    Quotes group words. A backslash is an ordinary character, so Windows paths work.
    """
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        return tuple(lexer)
    except ValueError:
        raise ValueError("has a quote that is not closed") from None


def argument(value: Option) -> str | None:
    """The argument of an engine option, or None for one that takes none."""
    return None if value is True else str(value)


def added_options(options: Sequence[tuple[str, Option]]) -> list[str]:
    """The arguments for the options of an engine profile. No value of one is read as another
    option: see `berth.profile`."""
    return [
        part
        for name, value in options
        for part in (f"--{name}", argument(value))
        if part is not None
    ]
