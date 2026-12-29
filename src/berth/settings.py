"""The settings that Berth keeps itself: `settings.json` in the data folder. See
docs/configuration.md, "Settings that Berth keeps".

The first start takes them over from the host config. From then on only this file counts, and only
Berth writes it. `openid_connect` is another case: it is never taken over, and counts only while
the host config has none.

A file that cannot be used does not stop Berth: the web UI has to stay reachable to repair it.

Reading and writing it touches this one file and nothing else.
"""

import contextlib
import hashlib
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, ValidationError

from berth.host_config import (
    FIRST_LISTEN,
    Address,
    CatalogSettings,
    Engine,
    EngineName,
    HooksAddress,
    HostConfig,
    KeepDays,
    ListenAddress,
    LogLevel,
    Memory,
    ModelList,
    Models,
    Network,
    OmlxEngine,
    OneModelEngine,
    OpenIdConnect,
    Program,
    PublicUrl,
    Seconds,
    StoredEngine,
    conflicts,
)
from berth.problems import ConfigError, Problem, from_validation, place
from berth.profile import Strict
from berth.workloads_file import read_json, replace_file, written

FILE_NAME = "settings.json"
BEFORE_NAME = "settings.before.json"
"""The settings before the last change, for `berth settings --restore`."""
NOT_SET = "is not set yet. Set it on the Settings page of the web UI"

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
    engines: dict[EngineName, StoredEngine]
    usage_keep_days: KeepDays = 400
    listen: ListenAddress = FIRST_LISTEN
    public_url: PublicUrl | None = None
    trusted_proxies: list[Network] = []
    ui: bool = True
    openid_connect: OpenIdConnect | None = None


@dataclass(frozen=True)
class Addresses:
    """The settings that say where clients and browsers find Berth."""

    listen: Address
    public_url: str | None
    trusted_proxies: tuple[Network, ...]
    ui: bool

    @classmethod
    def of(cls, config: "HostConfig | Settings") -> "Addresses":
        proxies = tuple(config.trusted_proxies)
        return cls(config.listen, config.public_url, proxies, config.ui)

    def in_place[T: (HostConfig, Settings)](self, config: T) -> T:
        """These, with the rest of `config`."""
        values = {name: getattr(self, name) for name in ADDRESSES}
        return config.model_copy(update=values | {"trusted_proxies": [*self.trusted_proxies]})

    def different_from(self, other: "Addresses") -> list[str]:
        return [name for name in ADDRESSES if getattr(self, name) != getattr(other, name)]

    def written(self) -> dict[str, Any]:
        return {
            "listen": str(self.listen),
            "public_url": self.public_url,
            "trusted_proxies": [str(one) for one in self.trusted_proxies],
            "ui": self.ui,
        }


ADDRESSES = tuple(one.name for one in fields(Addresses))
FIRST_ADDRESSES = Addresses(FIRST_LISTEN, None, (), True)
_STAYS = "openid_connect"
"""The host config's goes before the one here, and neither is written into the other."""
NAMES = tuple(name for name in Settings.model_fields if name not in ("version", _STAYS))
"""Those that are taken over from the host config."""
_LATER = ("models", "catalog", "hooks_listen", "engines", "usage_keep_days", *ADDRESSES)
"""What a file from before Berth kept these does not have. They are then taken over from the host
config, as everything is without a file."""
_BY_PART = ("models", "catalog")
"""The groups of which the good settings are used when another one is bad. Of the engines, each
whole one is."""
_ENGINE: TypeAdapter[Engine] = TypeAdapter(Engine)
_STORED: TypeAdapter[StoredEngine] = TypeAdapter(StoredEngine)
_KEY_SETTINGS = ("admin_key_file", "admin_key_env")
"""Of an oMLX in the host config. They say where the key is until it is taken over."""


@dataclass(frozen=True)
class Stored:
    values: Mapping[str, Any]
    """The settings that can be used, as they are in the file."""
    bad: Mapping[str, str] = field(default_factory=dict)
    """Why the others cannot, by the place in the file. "" is the whole file."""
    missing: tuple[str, ...] = ()
    """Those that the file is too old for."""
    bad_engines: frozenset[str] = frozenset()
    """The engines that cannot be used. A name can hold a dot, so a place in `bad` can stand for a
    setting of one engine or for another engine."""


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
        Settings.model_validate({"models": {}, "engines": {}, **data})
        bad, wrong = {}, frozenset()
    except ValidationError as error:
        found = from_validation(FILE_NAME, error)
        bad = {one.where.partition(": ")[2]: one.reason for one in found}
        places = [one["loc"] for one in error.errors(include_url=False, include_input=False)]
        wrong = frozenset(str(at[1]) for at in places if len(at) > 1 and at[0] == "engines")

    def usable(name: str) -> bool:
        return not any(_within(where, name) for where in bad)

    values = {}
    for name in (*NAMES, _STAYS):
        if name not in data:
            continue
        if usable(name):
            values[name] = data[name]
        elif name == "engines" and isinstance(data[name], dict):
            values[name] = {one: v for one, v in data[name].items() if one not in wrong}
        elif name in _BY_PART and isinstance(data[name], dict):
            known = (Models if name == "models" else CatalogSettings).model_fields
            values[name] = {
                part: value
                for part, value in data[name].items()
                if part in known and usable(f"{name}.{part}")
            }
    return Stored(values, bad, missing, wrong)


def not_set_up(host: Mapping[str, Any]) -> Stored | None:
    """What stands in for the file at the first start with a host config that leaves out what Berth
    needs before it can load anything. Berth then starts, to be set up in the web UI."""
    if all(name in host for name in ("memory", "models", "engines")):
        return None
    bad = {} if "memory" in host else {"memory.budget_gb": NOT_SET}
    return Stored({}, bad, tuple(name for name in NAMES if name in host))


def in_place_of(host: Mapping[str, Any], stored: Stored) -> dict[str, Any]:
    """The host config's data with the stored settings, and none of its own for them. The host
    config still has the programs of the engines (`berth.host_config.with_programs`)."""
    own = {name: v for name, v in host.items() if name not in NAMES or name in stored.missing}
    kept = {name: v for name, v in stored.values.items() if name != _STAYS}
    data = {"memory": _NO_BUDGET, **own, **kept}
    if any(_within(where, "usage_keep_days") for where in stored.bad):
        data["usage_keep_days"] = 0  # which deletes nothing. Another number could
    if "models" not in stored.missing:
        data.setdefault("models", {})
    if "catalog" not in stored.missing:
        given = host.get("catalog") or {}
        if isinstance(given, Mapping):
            # The token's file is still a setting of the host config.
            rest = {k: v for k, v in given.items() if k not in CatalogSettings.model_fields}
            given = {**rest, **stored.values.get("catalog", {})}
        data["catalog"] = given
    if "engines" not in stored.missing:
        before, programs = host.get("engines"), host.get("programs")
        before = before if isinstance(before, Mapping) else {}
        programs = programs if isinstance(programs, Mapping) else {}
        engines = {}
        for name, engine in stored.values.get("engines", {}).items():
            if engine["type"] == "omlx":
                old = before.get(name)
                same = isinstance(old, Mapping) and old.get("type") == "omlx"
                keys = {k: old[k] for k in _KEY_SETTINGS if k in old} if same else {}
                engines[name] = {**engine, **keys}
                continue
            program = programs.get(engine["program"])
            fits = isinstance(program, Mapping) and program.get("type") == engine["type"]
            engines[name] = {**engine, "program": program["program"] if fits else ()}
        data["engines"] = engines
    return data


def _engine_with(kept: StoredEngine, name: str, config: HostConfig) -> Engine:
    """The engine as it is used. Without its program when the host config has none by that name."""
    data = kept.model_dump(mode="json")
    if isinstance(kept, OneModelEngine):
        program = config.programs.get(kept.program)
        data["program"] = program.words if program and program.type == kept.type else ()
    elif isinstance(now := config.engines.get(name), OmlxEngine):
        data |= {k: v for k, v in now.model_dump(mode="json").items() if k in _KEY_SETTINGS}
    return _ENGINE.validate_python(data)


def _kept_form(name: str, engine: Engine, programs: Mapping[str, Program]) -> StoredEngine:
    """An engine of the host config as Berth keeps it."""
    data = engine.model_dump(mode="json", exclude=set(_KEY_SETTINGS))
    if isinstance(engine, OneModelEngine):
        fits = [
            one
            for one, program in programs.items()
            if program.type == engine.type and program.words == engine.program
        ]
        # `with_programs` has one by the name of each engine there.
        data["program"] = name if name in fits or not fits else fits[0]
    return _STORED.validate_python(data)


def without_the_bad(config: HostConfig, stored: Stored) -> tuple[HostConfig, dict[str, str]]:
    """The config without the stored settings that do not go with the rest of it, and why, with
    those that were bad already."""
    bad = dict(stored.bad)
    if "engines" not in stored.missing:
        # One at a time: without it, another one may have no conflict any more.
        while found := [
            # A conflict is in one setting of an engine, and no setting has a dot in its name.
            (where.removeprefix("engines.").rpartition(".")[0], where, reason)
            for where, reason in conflicts(config)
            if where.startswith("engines.")
        ]:
            engine, where, reason = found[0]
            bad[where] = reason
            left = {name: one for name, one in config.engines.items() if name != engine}
            config = config.model_copy(update={"engines": left})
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
    given = _flat(
        {n: host[n] for n in NAMES if n in host and n not in stored.missing and n != "engines"}
    )
    kept = _flat({name: value for name, value in stored.values.items() if name != "engines"})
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
    if "engines" not in stored.missing:
        moved += _engines_no_longer_used(host, stored, file)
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


def _engines_no_longer_used(
    host: Mapping[str, Any], stored: Stored, file: str
) -> Iterator[Problem]:
    """Those of the host config that Berth keeps otherwise, or not at all."""
    engines, kept = host.get("engines"), stored.values.get("engines", {})
    if {"", "engines"} & stored.bad.keys():
        return
    for name, engine in engines.items() if isinstance(engines, Mapping) else ():
        if name in stored.bad_engines:
            continue
        try:
            given = _ENGINE.validate_python(engine)
            before = _kept_form(name, given, {})
            same = (
                name in kept
                and _STORED.validate_python(
                    {**kept[name], **({"program": name} if "program" in kept[name] else {})}
                )
                == before
            )
        except ValidationError:
            same = False
        if not same:
            yield Problem(
                place(file, "engines", name),
                "is not used any more, but for its program: Berth keeps the engines in "
                f"{FILE_NAME}. Change them on the Engines page of the web UI. Before you take this "
                "out here, give its program in programs",
            )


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


def of(config: HostConfig, stored: Stored | None = None) -> Settings:
    """The settings that the config has. With `stored`, each engine keeps the name of its program,
    also one that the host config does not have, and the sign-in provider is the stored one."""
    values = {name: getattr(config, name) for name in NAMES}
    if stored is not None:
        values[_STAYS] = stored.values.get(_STAYS)
    catalog = {name: getattr(config.catalog, name) for name in CatalogSettings.model_fields}
    kept = stored.values.get("engines", {}) if stored is not None else {}
    engines = {
        name: _STORED.validate_python(kept[name])
        if name in kept
        else _kept_form(name, engine, config.programs)
        for name, engine in config.engines.items()
    }
    return Settings(**values | {"catalog": CatalogSettings(**catalog), "engines": engines})


def after_a_restart(config: HostConfig, settings: Settings) -> HostConfig:
    """The config with all of the settings."""
    values = {name: getattr(settings, name) for name in NAMES}
    catalog = {name: getattr(settings.catalog, name) for name in CatalogSettings.model_fields}
    values["catalog"] = config.catalog.model_copy(update=catalog)
    values["engines"] = {
        name: _engine_with(engine, name, config) for name, engine in settings.engines.items()
    }
    return config.model_copy(update=values)


def applied(config: HostConfig, settings: Settings) -> HostConfig:
    """The same as far as it counts at once. The source of the models stays as it is, and with it
    what that source needs and the new one does not have."""
    new = after_a_restart(config, settings)
    new = new.model_copy(update={"usage_keep_days": config.usage_keep_days})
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
    if settings.usage_keep_days != config.usage_keep_days:
        yield "usage_keep_days"


def version_of(settings: Settings, bad: Mapping[str, str]) -> str:
    """As that of the entries: the same settings have the same version, also after a restart."""
    text = json.dumps([settings.model_dump(mode="json"), dict(bad)], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def write(path: Path, settings: Settings) -> None:
    """Also those without a value: one that is not in the file is taken from the host config."""
    write_text(path, json.dumps(settings.model_dump(mode="json"), indent=2) + "\n")


def write_text(path: Path, text: str) -> None:
    """The file from before is kept beside it, if it can be used."""
    before = None
    with contextlib.suppress(OSError, UnicodeDecodeError):
        now = read(path)
        if now is not None and not now.bad:
            before = path.read_text(encoding="utf-8")
    if before is not None and before != text:
        replace_file(path.with_name(BEFORE_NAME), before)
    replace_file(path, text)


def restore(path: Path) -> None:
    """Puts the settings from before the last change back. These are then the ones from before.
    Raises ConfigError."""
    before = read(path.with_name(BEFORE_NAME))
    if before is None:
        raise ConfigError([Problem(BEFORE_NAME, "there is none: Berth has kept no earlier ones")])
    if before.bad:
        raise ConfigError([Problem(place(BEFORE_NAME, w), why) for w, why in before.bad.items()])
    text = path.with_name(BEFORE_NAME).read_text(encoding="utf-8")
    write_text(path, text)


def reset_addresses(path: Path) -> None:
    """Berth listens on this computer only, with the web UI on. All else stays as it is, also what
    cannot be used. Raises ConfigError."""
    now = read(path)
    if now is None:
        why = "there is none yet: the addresses are those of the host config"
        raise ConfigError([Problem(FILE_NAME, why)])
    if "" in now.bad:
        raise ConfigError([Problem(FILE_NAME, f"{now.bad['']}. Try --restore")])
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    write_text(path, json.dumps(data | FIRST_ADDRESSES.written(), indent=2) + "\n")
