"""The settings that Berth keeps itself: `settings.json` in the data folder. See
docs/configuration.md, "Settings that Berth keeps".

The first start takes them over from the host config. From then on only this file counts, and only
Berth writes it. One that cannot be used does not stop Berth: the web UI has to stay reachable to
repair it.

Reading and writing it touches this one file and nothing else.
"""

import hashlib
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from berth.host_config import (
    CatalogSettings,
    HooksAddress,
    HostConfig,
    LogLevel,
    Memory,
    ModelList,
    Models,
    Seconds,
    conflicts,
)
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
    models: Models
    catalog: CatalogSettings = CatalogSettings()
    hooks_listen: HooksAddress | None = None


NAMES = tuple(name for name in Settings.model_fields if name != "version")
_LATER = ("models", "catalog", "hooks_listen")
"""What a file from before Berth kept these does not have. They are then taken over from the host
config, as everything is without a file."""
_BY_PART = ("models", "catalog")
"""The groups of which the good settings are used when another one is bad."""


@dataclass(frozen=True)
class Stored:
    values: Mapping[str, Any]
    """The settings that can be used, as they are in the file."""
    bad: Mapping[str, str] = field(default_factory=dict)
    """Why the others cannot, by the place in the file. "" is the whole file."""
    missing: tuple[str, ...] = ()
    """Those that the file is too old for."""


def _within(where: str, group: str) -> bool:
    """Whether a place is this setting, or inside it. The whole file has all of them."""
    return not where or where == group or where.startswith((f"{group}.", f"{group}["))


def budget_is_bad(bad: Mapping[str, str]) -> bool:
    return any(_within(where, "memory") for where in bad)


def stops_loads(config: HostConfig, bad: Mapping[str, str]) -> str | None:
    """Why nothing can be loaded: without a memory setting nobody knows what fits, and without the
    source or its folders which models there are. Berth can go on without each other setting."""
    needed = ["memory", "models.source"]
    if config.models.source == "local":
        needed.append("models.folders")
    for where, reason in bad.items():
        if where == "models" or any(_within(where, each) for each in needed):
            return f"{place(FILE_NAME, *([where] if where else []))}: {reason}"
    return None


def has_no_budget(config: HostConfig, bad: Mapping[str, str]) -> bool:
    """Its memory settings are only what stands in for those that cannot be used."""
    return budget_is_bad(bad) and config.memory == Memory.model_validate(_NO_BUDGET)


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
    if data.get("version") != 1:
        return Stored({}, {"": "is not of a form that this Berth knows"})
    missing = tuple(name for name in _LATER if name not in data)
    try:
        Settings.model_validate({"models": {}, **data})
        bad = {}
    except ValidationError as error:
        found = from_validation(FILE_NAME, error)
        bad = {one.where.partition(": ")[2]: one.reason for one in found}

    def usable(name: str) -> bool:
        return not any(_within(where, name) for where in bad)

    values = {}
    for name in NAMES:
        if name not in data:
            continue
        if usable(name):
            values[name] = data[name]
        elif name in _BY_PART and isinstance(data[name], dict):
            known = (Models if name == "models" else CatalogSettings).model_fields
            values[name] = {
                part: value
                for part, value in data[name].items()
                if part in known and usable(f"{name}.{part}")
            }
    return Stored(values, bad, missing)


def in_place_of(host: Mapping[str, Any], stored: Stored) -> dict[str, Any]:
    """The host config's data with the stored settings, and none of its own for them."""
    own = {name: v for name, v in host.items() if name not in NAMES or name in stored.missing}
    data = {**own, "memory": _NO_BUDGET, **stored.values}
    if "models" not in stored.missing:
        data.setdefault("models", {})
    if "catalog" not in stored.missing:
        given = host.get("catalog") or {}
        if isinstance(given, Mapping):
            # The token's file is still a setting of the host config.
            rest = {k: v for k, v in given.items() if k not in CatalogSettings.model_fields}
            given = {**rest, **stored.values.get("catalog", {})}
        data["catalog"] = given
    return data


def without_the_bad(config: HostConfig, stored: Stored) -> tuple[HostConfig, dict[str, str]]:
    """The config without the stored settings that do not go with the rest of it, and why, with
    those that were bad already."""
    bad = dict(stored.bad)
    models, catalog, hooks = config.models, config.catalog, config.hooks_listen
    for where, reason in conflicts(config):
        # One that is missing because it was bad has its reason already.
        if not any(_within(where, one) or _within(one, where) for one in stored.bad):
            bad[where] = reason
        if where.startswith("models.default_engine."):
            engines = dict(models.default_engine)
            engines.pop(where.rpartition(".")[2], None)  # type: ignore[call-overload]
            models = models.model_copy(update={"default_engine": engines})
        elif where == "catalog.url":
            catalog = catalog.model_copy(update={"url": None})
        elif where == "hooks_listen":
            hooks = None
    update = {"models": models, "catalog": catalog, "hooks_listen": hooks}
    return config.model_copy(update=update), bad


def no_longer_used(
    host: Mapping[str, Any], stored: Stored, file: str, inventory: Path
) -> list[Problem]:
    """The settings of the host config that say something else than the stored ones: somebody may
    have changed them there and wonder why nothing happens."""
    given = _flat({n: host[n] for n in NAMES if n in host and n not in stored.missing})
    kept = _flat(stored.values)
    default = _flat(
        {
            name: written(one.default) if isinstance(one.default, Strict) else one.default
            for name, one in Settings.model_fields.items()
        }
        | {"models": written(Models())}
    )
    cache = given.pop("catalog.inventory_cache", None)
    given.pop("catalog.token_file", None)
    moved = []
    if cache is not None and _plain("", cache) != _plain("", str(inventory)):
        why = f"is not used any more: Berth keeps the inventory in {inventory.name} in the data "
        moved = [Problem(place(file, "catalog.inventory_cache"), f"{why}folder. Take it out here")]
    return moved + [
        Problem(
            place(file, name),
            f"is not used any more: Berth keeps this setting in {FILE_NAME}. Change it in the web "
            "UI, and take it out here",
        )
        for name, value in given.items()
        if not any(_within(where, name) for where in stored.bad)
        and _plain(name, value) != _plain(name, kept.get(name, default.get(name)))
    ]


def _plain(name: str, value: Any) -> Any:
    """One spelling for values that mean the same."""
    if isinstance(value, list):
        return [_plain(name, one) for one in value]
    if not isinstance(value, str):
        return value
    return value.rstrip("/") if name == "catalog.url" else os.path.normcase(os.path.normpath(value))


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
    values = {name: getattr(config, name) for name in NAMES}
    catalog = {name: getattr(config.catalog, name) for name in CatalogSettings.model_fields}
    return Settings(**values | {"catalog": CatalogSettings(**catalog)})


def after_a_restart(config: HostConfig, settings: Settings) -> HostConfig:
    """The config with all of the settings."""
    values = {name: getattr(settings, name) for name in NAMES}
    catalog = {name: getattr(settings.catalog, name) for name in CatalogSettings.model_fields}
    values["catalog"] = config.catalog.model_copy(update=catalog)
    return config.model_copy(update=values)


def applied(config: HostConfig, settings: Settings) -> HostConfig:
    """The same as far as it counts at once. The source of the models stays as it is, and with it
    what that source needs and the new one does not have."""
    new = after_a_restart(config, settings)
    now = config.models
    if new.models.source == now.source:
        return new
    models, catalog = {"source": now.source}, {}
    more: dict[str, Any] = {}
    if now.source == "local":
        models["folders"] = new.models.folders or now.folders
    else:
        catalog["url"] = new.catalog.url or config.catalog.url
        more["hooks_listen"] = new.hooks_listen or config.hooks_listen
    more["models"] = new.models.model_copy(update=models)
    more["catalog"] = new.catalog.model_copy(update=catalog)
    return new.model_copy(update=more)


def waits_for_a_restart(config: HostConfig, settings: Settings) -> Iterator[str]:
    """The settings that are kept and do not count yet."""
    if settings.models.source != config.models.source:
        yield "models.source"


def version_of(settings: Settings, bad: Mapping[str, str]) -> str:
    """As that of the entries: the same settings have the same version, also after a restart."""
    text = json.dumps([settings.model_dump(mode="json"), dict(bad)], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def write(path: Path, settings: Settings) -> None:
    """Also those without a value: one that is not in the file is taken from the host config."""
    replace_file(path, json.dumps(settings.model_dump(mode="json"), indent=2) + "\n")
