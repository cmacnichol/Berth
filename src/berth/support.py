"""Support profiles: which options of an engine type can be set, and what values each takes.

A support profile is Berth's, in its code, one for each engine type. It is not an engine profile,
which is a model's load settings. An engine in the host config and an engine profile can both give
the options that the support profile has, by name, and no others.

Pure: nothing here reads a file or starts anything.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from berth.profile import Option
from berth.versions import MadeFrom

Kind = Literal["flag", "whole number", "number", "choice", "size"]

_SIZE = re.compile(r"[0-9]{1,9}(KB|MB|GB)?")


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

    def problem(self, value: Option) -> str | None:
        """Why this value cannot be given, or None. No message repeats a value.

        False leaves the option out, also one that the engine or the model default gives, so it is
        fine for every kind."""
        if value is False:
            return None
        if self.kind == "flag":
            return None if value is True else "must be true or false"
        if self.kind == "choice":
            if value is not True and str(value) in self.choices:
                return None
            return f"must be one of {', '.join(self.choices)}"
        if self.kind == "size":
            if value is not True and _SIZE.fullmatch(str(value)):
                return None
            return "must be a size, such as 512MB or 2GB"
        whole = self.kind == "whole number"
        wrong = f"must be a {self.kind}{self._range()}"
        if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):
            return wrong
        if self.minimum is not None and value < self.minimum:
            return wrong
        if self.maximum is not None and value > self.maximum:
            return wrong
        return None

    def _range(self) -> str:
        if self.minimum is not None and self.maximum is not None:
            return f" from {self.minimum:g} to {self.maximum:g}"
        return "" if self.minimum is None else f", {self.minimum:g} or more"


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

    def problem(self, name: str, value: Option) -> str | None:
        """Why this option cannot be given with this value, or None."""
        for option in self.options:
            if option.name == name:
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
