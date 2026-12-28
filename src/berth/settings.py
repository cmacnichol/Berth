"""The settings that Berth keeps itself: `settings.json` in the data folder. See
docs/configuration.md, "Settings that Berth keeps".

The first start takes them over from the host config. From then on only this file counts, and only
Berth writes it. One that cannot be used does not stop Berth: the web UI has to stay reachable to
repair it.

Reading and writing it touches this one file and nothing else.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from berth.host_config import HostConfig, LogLevel, Memory, ModelList, Seconds
from berth.problems import ConfigError, Problem, from_validation, place
from berth.profile import Strict
from berth.workloads_file import read_json, replace_file, written

FILE_NAME = "settings.json"

_NO_BUDGET = {"budget_gb": 0.001}
"""In place of memory settings that cannot be used. Nothing is loaded with it: every name is
refused as long as `Stored.stops_loads`."""


class Settings(Strict):
    """Each has the name, the values and the default that it has in the host config."""

    version: Literal[1] = 1
    memory: Memory
    hold_s: Seconds = 120
    drain_after_s: Annotated[float, Field(ge=0)] = 30
    log_level: LogLevel = "info"
    model_list: ModelList = ModelList()


NAMES = tuple(name for name in Settings.model_fields if name != "version")


@dataclass(frozen=True)
class Stored:
    values: Mapping[str, Any]
    """The settings that can be used, as they are in the file."""
    bad: Mapping[str, str] = field(default_factory=dict)
    """Why the others cannot, by the place in the file. "" is the whole file."""


def stops_loads(bad: Mapping[str, str]) -> str | None:
    """Why nothing can be loaded: without a memory setting nobody knows what fits. Each other
    setting has a default to go on with."""
    for where, reason in bad.items():
        if not where or where.partition(".")[0] == "memory":
            return f"{place(FILE_NAME, *([where] if where else []))}: {reason}"
    return None


def has_no_budget(config: HostConfig, bad: Mapping[str, str]) -> bool:
    """Its memory settings are only what stands in for those that cannot be used."""
    return stops_loads(bad) is not None and config.memory == Memory.model_validate(_NO_BUDGET)


def read(path: Path) -> Stored | None:
    """None when there is no such file."""
    try:
        data = read_json(path.read_bytes(), FILE_NAME)
    except FileNotFoundError:
        return None
    except OSError as error:
        return Stored({}, {"": f"cannot be read: {error.strerror}"})
    except ConfigError as error:
        return Stored({}, {"": error.problems[0].reason})
    if not isinstance(data, dict):
        return Stored({}, {"": "must be a group of named settings"})
    try:
        Settings.model_validate(data)
        bad = {}
    except ValidationError as error:
        found = from_validation(FILE_NAME, error)
        bad = {one.where.partition(": ")[2]: one.reason for one in found}
    if data.get("version") != 1:
        return Stored({}, {"": "is not of a form that this Berth knows"})
    wrong = {where.partition(".")[0] for where in bad}
    return Stored({name: data[name] for name in NAMES if name in data and name not in wrong}, bad)


def in_place_of(host: Mapping[str, Any], stored: Stored) -> dict[str, Any]:
    """The host config's data with the stored settings, and none of its own for them."""
    others = {name: value for name, value in host.items() if name not in NAMES}
    return {**others, "memory": _NO_BUDGET, **stored.values}


def no_longer_used(host: Mapping[str, Any], stored: Stored, file: str) -> list[Problem]:
    """The settings of the host config that say something else than the stored ones: somebody may
    have changed them there and wonder why nothing happens."""
    given = _flat({name: host[name] for name in NAMES if name in host})
    kept = _flat(stored.values)
    default = _flat(
        {
            name: written(one.default) if isinstance(one.default, Strict) else one.default
            for name, one in Settings.model_fields.items()
        }
    )
    return [
        Problem(
            place(file, name),
            f"is not used any more: Berth keeps this setting in {FILE_NAME}. Change it in the web "
            "UI, and take it out here",
        )
        for name, value in given.items()
        if name not in stored.bad and value != kept.get(name, default.get(name))
    ]


def _flat(data: Mapping[str, Any]) -> dict[str, Any]:
    """With the place of each setting in a group, such as `memory.budget_gb`."""
    flat = {}
    for name, value in data.items():
        if isinstance(value, Mapping):
            flat |= {f"{name}.{inner}": one for inner, one in value.items()}
        else:
            flat[name] = value
    return flat


def of(config: HostConfig) -> Settings:
    return Settings(**{name: getattr(config, name) for name in NAMES})


def applied(config: HostConfig, settings: Settings) -> HostConfig:
    return config.model_copy(update={name: getattr(settings, name) for name in NAMES})


def version_of(settings: Settings, bad: Mapping[str, str]) -> str:
    """As that of the entries: the same settings have the same version, also after a restart."""
    text = json.dumps([written(settings), dict(bad)], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def write(path: Path, settings: Settings) -> None:
    replace_file(path, json.dumps(written(settings), indent=2) + "\n")
