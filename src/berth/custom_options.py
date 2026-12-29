"""Engine options that no support profile has, from a file on the host: `custom_options_file` of the
host config. See docs/configuration.md, "Custom options".

Whoever can write that file has the host already, so nothing in it is refused, and Berth does not
support what comes of it. It is read at the start. Berth never writes it, and shows and logs only
the names of the options: a value may be a key.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, StringConstraints, ValidationError

from berth.problems import ConfigError, from_validation
from berth.profile import GivenOptions, Option, Strict


def _value(value: Any) -> Option:
    if not isinstance(value, str | int | float) or "\0" in str(value):
        raise ValueError("must be text, a number, true or false")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("must be a number that ends")
    return value


OptionName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$", max_length=128)
]
"""A long option, without the `--` before it."""
_Given = dict[OptionName, Annotated[Any, BeforeValidator(_value)]]


class CustomOptions(Strict):
    """By engine, by the alias of a model, and by workload. The later of these wins."""

    engines: dict[str, _Given] = {}
    models: dict[str, _Given] = {}
    workloads: dict[str, _Given] = {}

    def of(self, engine: str, alias: str, workload: str | None) -> dict[str, Option]:
        own = self.workloads.get(workload, {}) if workload is not None else {}
        return {**self.engines.get(engine, {}), **self.models.get(alias, {}), **own}


def read(path: Path, data: Mapping[str, Any]) -> CustomOptions:
    """Raises ConfigError. `data` is what the file has. No message repeats a value."""
    try:
        return CustomOptions.model_validate(data)
    except ValidationError as error:
        raise ConfigError(from_validation(path.name, error)) from None


@dataclass(frozen=True)
class Overlaid:
    options: GivenOptions
    custom: tuple[str, ...]
    """The names of those from the file."""


def overlay(
    options: GivenOptions, custom: Mapping[str, Option], opposites: Sequence[Sequence[str]]
) -> Overlaid:
    """The options of a load with the custom ones over them, which also win over their opposites."""
    if not custom:
        return Overlaid(options, ())
    merged = dict(options)
    for group in opposites:
        if any(custom.get(name, False) is not False for name in group):
            for name in group:
                merged.pop(name, None)
    merged.update(custom)
    return Overlaid(tuple(sorted(merged.items(), key=lambda one: one[0])), tuple(sorted(custom)))
