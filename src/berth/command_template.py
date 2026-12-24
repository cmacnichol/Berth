"""What the command templates of all one-model engines have in common: splitting one into arguments,
its placeholders, and reading an option from it.

Pure. The rules of each engine type are in its own module, such as `berth.llama_server`.
"""

import ipaddress
import re
import shlex
from collections.abc import Mapping, Sequence

from berth.profile import Option

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


def split_command(text: str) -> tuple[str, ...]:
    """Split a command template into arguments. No shell is involved.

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


def check_placeholders(
    command: Sequence[str], required: Sequence[str], optional: Sequence[str] = ()
) -> None:
    """Raise ValueError unless the command starts with a program and uses each required placeholder
    of the engine type, and none that the type does not know."""
    if not command:
        raise ValueError("is empty")
    if _PLACEHOLDER.search(command[0]):
        raise ValueError("must start with the program, not a placeholder")
    used = placeholders(command)
    known = (*required, *optional)
    if any(name not in known for name in used):
        names = ", ".join(f"{{{name}}}" for name in known)
        raise ValueError(f"has an unknown placeholder; the known ones are {names}")
    missing = [f"{{{name}}}" for name in required if name not in used]
    if missing:
        raise ValueError(f"must contain {', '.join(missing)}")


def placeholders(command: Sequence[str]) -> list[str]:
    return [name for part in command for name in _PLACEHOLDER.findall(part)]


def fill(command: Sequence[str], values: Mapping[str, str]) -> list[str]:
    """Values are put into arguments that are already split, so no value can add an argument."""
    return [_PLACEHOLDER.sub(lambda found: values[found[1]], part) for part in command]


def option_values(command: Sequence[str], *names: str) -> list[str]:
    """The values given to an option, in either form: `--name value` or `--name=value`.

    `_` counts as `-` in the name of a long option, as `llama-server` reads it.
    """
    values = []
    for index, part in enumerate(command):
        name, equals, value = part.partition("=")
        if name.startswith("--"):
            name = name.replace("_", "-")
        if name in names:
            if not equals:
                value = command[index + 1] if index + 1 < len(command) else ""
            values.append(value)
    return values


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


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


def why_blocked(name: str, names: Mapping[str, str], beginnings: Mapping[str, str]) -> str | None:
    """Why an engine profile may not give this option, or None. Both lists give a reason each."""
    reason = names.get(name) or next(
        (reason for beginning, reason in beginnings.items() if name.startswith(beginning)), None
    )
    return reason and f"is not allowed: {reason}"
