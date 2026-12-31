"""Support profiles: which options of an engine type can be set, and what values each takes.

A support profile is Berth's, in its code, one for each engine type. It is not an engine profile,
which is a model's load settings. An engine and an engine profile can both give
the options that the support profile has, by name, and no others.

Pure: nothing here reads a file or starts anything.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from berth.profile import GivenOptions, Option
from berth.units import MIB
from berth.versions import MadeFrom

Kind = Literal[
    "flag",
    "whole number",
    "number",
    "choice",
    "size",
    "JSON object",  # given as text, because an option has one value
    "text",  # which each engine type checks itself, because what it may say differs
    # For oMLX, where false is a value and leaves nothing out: `berth.omlx_options` checks them.
    "true or false",
    "JSON list",
]

_SIZE = re.compile(r"([0-9]{1,9})(KB|MB|GB)?")

LARGEST_WHOLE = 2**31 - 1
"""The maximum of a whole number that states none: engines read most into 32 bits, and take a larger
one for another number, or do not start."""


def mib(value: Option) -> int:
    """The bytes of an option that counts in MiB. 0 for what is no such number: only a custom option
    can have that, and what it does is not known."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value < 1e12:
        return 0
    return int(value * MIB)


def _shown(number: float) -> str:
    return str(int(number)) if number == int(number) else f"{number:g}"


def _object(value: Option) -> dict[str, object] | None:
    """The object of JSON that this text is, or None. Python also reads what JSON does not allow."""
    try:
        read = json.loads(value) if isinstance(value, str) else None
        json.dumps(read, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return None
    return read if isinstance(read, dict) else None


@dataclass(frozen=True)
class SupportOption:
    """One option, with all that a form needs to offer it."""

    name: str
    """The long name, without the `--` before it."""
    kind: Kind
    when_left_out: str
    """What the engine does when the option is not given."""
    help: str
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    default: str = ""
    """The value that the engine takes without the option, when `when_left_out` says more than
    that."""

    def __post_init__(self) -> None:
        if self.kind == "whole number" and self.maximum is None and not self.choices:
            object.__setattr__(self, "maximum", LARGEST_WHOLE)

    def canonical(self, value: Option) -> Option:
        """The one way to write a value, so that `4` and `4.0` are the same."""
        if isinstance(value, bool):
            return value
        if self.kind in ("whole number", "number") and isinstance(value, float):
            return int(value) if value.is_integer() else value
        if self.kind in ("choice", "size"):
            return str(value)
        if self.kind == "JSON object" and (read := _object(value)) is not None:
            return json.dumps(read, sort_keys=True, separators=(",", ":"))
        return value

    def is_default(self, value: Option) -> bool:
        """Whether giving this value changes nothing."""
        if self.kind not in ("whole number", "number", "choice", "size"):
            return False
        return str(self.canonical(value)) == (self.default or self.when_left_out)

    def problem(self, value: Option) -> str | None:
        """Why this value cannot be given, or None. No message repeats a value.

        False leaves the option out, also one that the engine or the model default gives, so it is
        fine for every kind."""
        if value is False:
            return None
        if self.kind == "flag":
            return None if value is True else "must be true or false"
        if self.kind == "JSON object":
            return None if _object(value) is not None else "must be an object of JSON, as text"
        if self.kind == "choice":
            if value is not True and str(value) in self.choices:
                return None
            if value is True and "on" in self.choices:  # YAML reads a bare on as true
                return f'must be one of {", ".join(self.choices)}, as text: write "on" in quotes'
            return f"must be one of {', '.join(self.choices)}"
        if self.kind == "size":
            size = None if value is True else _SIZE.fullmatch(str(value))
            if size is not None and int(size[1]) > 0:
                return None
            return "must be a size above 0, such as 512MB or 2GB"
        whole = self.kind == "whole number"
        wrong = f"must be a {self.kind}{self._range()}"
        if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):
            return wrong
        if self.minimum is not None and value < self.minimum:
            return wrong
        if self.maximum is not None and value > self.maximum:
            largest = self.maximum == LARGEST_WHOLE
            return f"must be a whole number, at most {LARGEST_WHOLE}" if largest else wrong
        return None

    def _range(self) -> str:
        if self.minimum is None:
            return ""
        if self.maximum is None or self.maximum == LARGEST_WHOLE:
            return f", {_shown(self.minimum)} or more"
        return f" from {_shown(self.minimum)} to {_shown(self.maximum)}"


@dataclass(frozen=True)
class SupportProfile:
    engine: str
    """The engine type."""
    made_from: MadeFrom
    """The version of the engine whose options these are."""
    options: tuple[SupportOption, ...]
    refused: Mapping[str, str]
    """Options that are not offered and have a reason worth giving. A name that ends in `*` stands
    for all that begin with what is before it."""
    notes: str = ""
    """What an operator has to know before choosing an engine of this type, or nothing."""
    opposites: tuple[tuple[str, ...], ...] = ()
    """Groups of options of which an engine is given one at most. The most specific place that
    gives one of a group decides: the workload, then the model default, then the engine."""

    def option(self, name: str) -> SupportOption | None:
        return next((one for one in self.options if one.name == name), None)

    def clashes(self, options: Mapping[str, Option]) -> list[tuple[str, str]]:
        """The options of one place that exclude each other."""
        found = []
        for group in self.opposites:
            given = [name for name in group if options.get(name, False) is not False]
            if len(given) > 1:
                found.append((given[0], given[1]))
        return found

    def merge(
        self, engine_options: Mapping[str, Option] | None, own: Mapping[str, Option]
    ) -> dict[str, Option]:
        """What an engine on a command line is given: the model's options over the engine's, where
        false leaves one out."""
        merged = dict(engine_options or {})
        for group in self.opposites:
            if any(own.get(name, False) is not False for name in group):
                for name in group:
                    merged.pop(name, None)
        merged.update(own)
        return {name: value for name, value in merged.items() if value is not False}

    def canonical(self, options: Mapping[str, Option]) -> GivenOptions:
        """By name, each value in the one way to write it."""
        known = {one.name: one for one in self.options}
        return tuple(
            (name, known[name].canonical(value) if name in known else value)
            for name, value in sorted(options.items())
        )

    def load_options(
        self, engine_options: Mapping[str, Option] | None, own: Mapping[str, Option]
    ) -> GivenOptions:
        """The options of a load on a command line as they tell it from another load: what the
        engine is really given, without what it would do anyway."""
        known = {one.name: one for one in self.options}
        return self.canonical(
            {
                name: value
                for name, value in self.merge(engine_options, own).items()
                if name not in known or not known[name].is_default(value)
            }
        )

    def problem(self, name: str, value: Option) -> str | None:
        """Why this option cannot be given with this value, or None."""
        if (option := self.option(name)) is not None:
            return option.problem(value)
        reason = self.refused.get(name) or next(
            (
                reason
                for pattern, reason in self.refused.items()
                if pattern.endswith("*") and name.startswith(pattern[:-1])
            ),
            None,
        )
        if reason:
            return f"is not allowed: {reason}"
        return f"is not an option that Berth offers for {self.engine}"
