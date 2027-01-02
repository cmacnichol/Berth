"""Turns the host config and the workloads file into what each name serves.

`check` is what `berth check` and `berth serve` both run. It opens the two files and starts nothing.
With the local model source it lists names and reads sizes in the model folders. With the catalog it
opens the last inventory instead, looks at no model file and asks the catalog nothing.
"""

import math
import os
import re
import shutil
from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, get_args

from berth import custom_options, settings, splash
from berth.custom_options import CustomOptions, overlay
from berth.host_config import (
    Engine,
    HostConfig,
    ModelFormat,
    OmlxEngine,
    OneModelEngine,
    OpenIdConnect,
    budget_conflicts,
    checked_config,
    read_yaml,
    with_programs,
)
from berth.inventory import (
    CODEC,
    DRAFT,
    MODEL,
    NEEDED_ROLES,
    PROJECTOR,
    CatalogDraft,
    CatalogModel,
    Dependency,
    Inventory,
    InventoryProblem,
    read_cache,
)
from berth.inventory import FILE_NAME as INVENTORY
from berth.key_store import FILE_NAME as KEYS
from berth.key_store import SIGN_IN_SECRET, KeyStore
from berth.memory import (
    CONTEXT_STEP,
    ContextSizing,
    SharedLoad,
    Size,
    load_size,
    loads_that_never_fit,
    residents_that_do_not_fit,
)
from berth.model_files import FileMissing, FileProblem, Measured, ModelFolders, can_be
from berth.problems import (
    ENGINE_TYPES,
    ONLY_WHERE_CONFIGURED,
    ConfigError,
    Problem,
    place,
)
from berth.profile import (
    DEFAULT_TASK,
    EffectiveProfile,
    EngineProfile,
    Layer,
    Task,
    resolve_profile,
)
from berth.units import gb_to_bytes, show_gb
from berth.workloads_file import (
    FILE_NAME,
    ModelDefault,
    RegisteredModel,
    Workload,
    WorkloadsFile,
    read_workloads_file,
)

EngineFrom = Literal["workload", "model_default", "catalog", "host"]
"""What an engine was chosen by: `catalog` is a suggestion, `host` is `default_engine`."""


ContextBound = Literal["model", "memory", "engine"]
"""What keeps a supported context length from being longer: what the model was made for, the
memory, or the maximum of the engine."""


ContextFrom = Literal["profile", "supported", "engine", "load"]


@dataclass(frozen=True)
class ContextSupport:
    """What is known about the context length of a name, beside the one that it has."""

    supported: int | None = None
    """What Berth chooses for a name that gives none. None when the catalog does not say enough."""
    bound: ContextBound | None = None
    model: int | None = None
    """What the model was made for, as far as it is known."""
    set_by: ContextFrom = "engine"
    """Where the length of the name is from. `profile` is the workload's or the model default's, and
    `load` is an engine that picks it when it loads the model."""
    warnings: tuple[str, ...] = ()
    picked_at_load: bool = False
    """The engine picks the length when nobody has set one, so what is supported is not known
    before."""
    sized_at_load: bool = False
    """The length is the most. Each load gets what fits in the memory that is free then."""


@dataclass(frozen=True)
class DraftFile:
    alias: str
    path: Path | None


@dataclass(frozen=True)
class Resolved:
    """What a request for one name gets.

    With the catalog source a path is None until the catalog has said where the file is. An engine
    is only ever given one that `has_files`.
    """

    name: str
    alias: str
    engine: str
    profile: EffectiveProfile
    model: Path | None
    real_model: Path | None
    """`model` with links followed and names as they are on disk, from when it was last checked.
    This tells models apart: two paths to the same files are one model. A path of the catalog's is
    taken as it is."""
    draft: DraftFile | None
    size: Size
    context_bytes_per_token: int | None = None
    """Of the model and the draft together, when the catalog says it."""
    sizing: ContextSizing | None = None
    """When the context length of its load is chosen at the start, by the memory that is free. The
    length in `profile` is then the most, and `size` is with the one that room is made for without
    a request."""
    longest_context: int | None = None
    """The most tokens one request can have, as far as it is known."""
    context: ContextSupport | None = None
    """None where there is no context length to set."""
    revisions: Mapping[str, str] = field(default_factory=dict)
    """The catalog's revision of each file by role: from the inventory at first, and once the load
    has its files, of exactly those. Registered models have none."""
    real_draft: Path | None = None
    """The draft's path, as `real_model` is the model's."""
    dependencies: Mapping[str, str] = field(default_factory=dict)
    """The catalog's alias of each file the model always needs, by role. The draft is not one."""
    needed_files: Mapping[str, Path] = field(default_factory=dict)
    """The path of each of those, by role, as far as they are known. A registered model has its
    projector and codec here and no `dependencies`."""
    format: ModelFormat | None = None
    draft_format: ModelFormat | None = None
    """What the draft is when the engine wants another kind than the model's `format`."""
    engine_from: EngineFrom = "host"
    custom_options: tuple[str, ...] = ()
    """The names of those options of the profile that are from the custom options file. Their values
    are not to be shown."""
    next_engine: str | None = None
    """Where the catalog's suggestions now send this name, when it has a load on another engine and
    stays there until that is unloaded."""

    @property
    def aliases(self) -> dict[str, str]:
        """The alias of each file the load uses, by role."""
        draft = {DRAFT: self.draft.alias} if self.draft is not None else {}
        return {MODEL: self.alias, **self.dependencies, **draft}

    @property
    def has_files(self) -> bool:
        return (
            self.model is not None
            and all(role in self.needed_files for role in self.dependencies)
            and (self.draft is None or self.draft.path is not None)
        )

    def is_same_model(self, other: "Resolved") -> bool:
        """Whether an engine sees one model in both."""
        return self.alias == other.alias or (
            self.real_model is not None and self.real_model == other.real_model
        )

    def for_load(self, engine: Engine) -> "Resolved":
        """What the engine is given for a load that names with other request settings share."""
        with_requests = {name for name, _ in engine.request_options(self.profile)}
        if not with_requests:
            return self
        options = tuple(one for one in self.profile.options if one[0] not in with_requests)
        return replace(self, profile=replace(self.profile, options=options))

    def load_key(self, engine: Engine, *, shares: bool = True) -> Hashable:
        """Names with the same key share one load.

        It holds aliases and no paths or revisions: when an alias moves to other files, the load it
        has goes on answering until it is unloaded. Nor does it hold the options that the engine
        can be given with each request, unless it cannot be given them so now (`shares`).
        """
        profile = self.for_load(engine).profile if shares else self.profile
        return (
            self.alias,
            self.engine,
            profile.task,
            profile.context_length,
            self.draft.alias if self.draft is not None else None,
            profile.gpu_layers,
            profile.prompt_cache,
            engine.load_options(profile),
            profile.parallel if engine.parallel_is_load_setting else None,
        )


def with_files(load: Resolved, files: Mapping[str, Path]) -> Resolved:
    """The load with the paths the catalog gives for it, by role.

    Raises ValueError when one is missing or cannot be what the load needs. Only the text of a path
    is looked at: the catalog has verified the file, and an engine opens it.
    """
    roles = [MODEL, *load.dependencies, *([DRAFT] if load.draft is not None else [])]
    for role in roles:
        if role not in files:
            raise ValueError(f"it gives no path for the {role}")
        if role in load.dependencies:
            # One file, so a number in its name, as a shard has, means nothing.
            kind, fits = "gguf", files[role].suffix.lower() == ".gguf"
        else:
            kind = (load.draft_format if role == DRAFT else None) or load.format
            fits = kind is not None and can_be(files[role], kind)
        if not fits:
            raise ValueError(f"its path for the {role} is not one of a {kind} model")
    draft = None if load.draft is None else DraftFile(load.draft.alias, files[DRAFT])
    return replace(
        load,
        model=files[MODEL],
        real_model=files[MODEL],
        needed_files={role: files[role] for role in load.dependencies},
        draft=draft,
        real_draft=draft.path if draft is not None else None,
    )


def with_paths_of(load: Resolved, ready: Resolved) -> Resolved:
    """`load` with the files of `ready`, which is the same load."""
    return replace(
        load,
        model=ready.model,
        real_model=ready.real_model,
        needed_files=ready.needed_files,
        draft=ready.draft,
        real_draft=ready.real_draft,
    )


def without_files(load: Resolved) -> Resolved:
    """The same load when its paths may no longer be right, so that the catalog is asked."""
    draft = None if load.draft is None else DraftFile(load.draft.alias, None)
    return replace(load, model=None, real_model=None, needed_files={}, draft=draft, real_draft=None)


Section = Literal["models", "model_defaults", "workloads"]

Known = dict[tuple[Path, ModelFormat], Measured]
"""What was behind each registered path when it was last there."""


class ResidentsDoNotFit(ConfigError):
    """`refusals` says what does not fit; `problems` also has what else is wrong."""

    def __init__(self, others: list[Problem], refusals: list[Problem]) -> None:
        super().__init__([*others, *refusals])
        self.refusals = refusals


@dataclass
class Checked:
    config: HostConfig
    config_name: str
    """The host config's file name, for messages."""
    file: WorkloadsFile
    measured: Known = field(default_factory=dict)
    names: dict[str, Resolved] = field(default_factory=dict)
    """Workloads and aliases that can be served."""
    rejected: dict[str, list[str]] = field(default_factory=dict)
    """Workloads and aliases that cannot be served, with the reasons. Also in `problems`."""
    problems: list[Problem] = field(default_factory=list)
    """What cannot be served, each with the reason. The other names still can."""
    inventory: Inventory | None = None
    """The catalog's models, with the catalog source, once there is one."""
    notes: list[Problem] = field(default_factory=list)
    """Models of the catalog that cannot be served by their alias, with the reasons. The catalog
    lists every model it has, so that is no mistake in Berth's files."""
    kept: frozenset[str] = frozenset()
    """Names that have a load, and whose next one could not be served any more or would be on
    another engine."""
    bad_settings: Mapping[str, str] = field(default_factory=dict)
    """Why some of the settings that Berth keeps cannot be used, by their place in settings.json.
    Also in `problems`."""
    residents_left_out: bool = False
    """The resident models did not fit together when Berth started. None of them can be served."""
    has_settings: bool = False
    """The settings are from settings.json, and not from the host config. False too when some are
    still from there."""
    kept_settings: settings.Settings | None = None
    """As they are kept. Some of them count in `config` only after a restart."""
    custom: CustomOptions = field(default_factory=CustomOptions)
    """From the custom options file, as it was at the start."""
    versions: Mapping[str, str | None] = MappingProxyType({})
    """Of the program of each engine, by the engine's name, as far as they are known. `check` asks
    no program."""
    custom_notes: Sequence[Problem] = ()
    """What the custom options replace, and those that are for nothing. Only `check` gives them."""
    not_used: Sequence[Problem] = ()
    """Settings in the host config that say something else than settings.json, which counts."""

    @property
    def from_catalog(self) -> bool:
        return self.config.models.source == "catalog"

    @property
    def models(self) -> Mapping[str, RegisteredModel | CatalogModel]:
        """The models of the source in use, by alias."""
        if self.from_catalog:
            return self.inventory.models if self.inventory is not None else {}
        return self.file.models

    keys: KeyStore = field(default_factory=lambda: KeyStore(Path(KEYS)))
    """Those that Berth keeps itself. Only `check` gives them."""

    @property
    def all_settings(self) -> settings.Settings:
        return self.kept_settings or settings.of(self.config)

    @property
    def sign_in(self) -> OpenIdConnect | None:
        """The provider that counts: the host config's, or else the one that Berth keeps."""
        return self.config.openid_connect or self.all_settings.openid_connect

    def place(self, section: Section, name: str) -> str:
        file = _CATALOG if self.from_catalog and section == "models" else FILE_NAME
        return place(file, section, name)

    def reasons(self, section: Section, name: str) -> list[str]:
        """What is wrong with one entry of the file.

        A name can have reasons and still be in `names`: its files were there and are not now. It
        goes on answering while it is loaded.
        """
        where = self.place(section, name)
        return [one.reason for one in (*self.problems, *self.notes) if one.where == where]

    def setting_problems(self) -> list[Problem]:
        return [
            Problem(place(settings.FILE_NAME, *([where] if where else [])), reason)
            for where, reason in self.bad_settings.items()
        ]

    def host_problems(self) -> list[Problem]:
        return [p for p in self.problems if not p.where.startswith(f"{FILE_NAME}: ")]


_CATALOG = "catalog"


def check(config_path: Path) -> Checked:
    """Raises ConfigError when Berth could not start with these files at all."""
    data = with_programs(read_yaml(config_path))
    stored = _stored_settings(data)
    new = stored is None
    if stored is None:
        stored = settings.not_set_up(data)
    if stored is None:
        config = checked_config(data, config_path.name)
        bad: dict[str, str] = {}
    else:
        now = settings.in_place_of(data, stored)
        kept = set(settings.NAMES) - set(stored.missing)
        config = checked_config(now, config_path.name, kept)
        config, bad = settings.without_the_bad(config, stored)
        if not settings.budget_is_bad(bad) and (wrong := budget_problems(config)):
            bad["memory.budget_gb"] = "; ".join(wrong)
    custom = CustomOptions()
    if (path := config.custom_options_file) is not None:
        custom = custom_options.read(path, read_yaml(path))

    def resolved(inventory: Inventory | None = None) -> Checked:
        checked = resolve_file(
            config,
            config_path.name,
            file,
            {},
            inventory,
            bad_settings=bad,
            leave_residents_out=stored is not None,
            has_settings=stored is not None and not stored.missing,
            kept_settings=settings.of(config, stored),
            custom=custom,
        )
        checked.custom_notes = _custom_notes(checked, custom_file)
        if stored is not None:
            checked.not_used = settings.no_longer_used(
                data, stored, config_path.name, config.data_dir / INVENTORY
            )
        checked.not_used = [*checked.not_used, *keys.not_used(config, config_path.name)]
        checked.keys = keys
        return checked

    custom_file = config.custom_options_file.name if config.custom_options_file else ""
    keys = KeyStore.read(config.data_dir / KEYS)
    errors = _key_file_problems(config, config_path.name, keys)
    try:
        path = config.data_dir / FILE_NAME
        # A new Berth has none. Later a missing one is a mistake: it holds all the workloads.
        file = WorkloadsFile(version=1) if new and not path.exists() else read_workloads_file(path)
    except ConfigError as error:
        raise ConfigError([*errors, *error.problems]) from None
    if errors:
        raise ConfigError(errors)
    if config.models.source == "local":
        return resolved()
    inventory, problem = None, None
    try:
        inventory = read_cache(config.data_dir / INVENTORY)
        if inventory is None and config.catalog.inventory_cache is not None:
            inventory = read_cache(config.catalog.inventory_cache)
        if inventory is None:
            problem = "there is no inventory yet; berth serve asks the catalog for it"
    except InventoryProblem as error:
        problem = f"the last inventory cannot be used: {error}; berth serve asks for a new one"
    checked = resolved(inventory)
    if problem is not None:
        checked.problems.insert(0, Problem(INVENTORY, problem))
    return checked


def data_folder(data: Mapping[str, Any]) -> Path | None:
    """The one that a host config names, if it can be one."""
    folder = data.get("data_dir")
    usable = isinstance(folder, str) and Path(folder).is_absolute()
    return Path(folder) if usable else None


def _stored_settings(data: Mapping[str, Any]) -> settings.Stored | None:
    if (folder := data_folder(data)) is None:
        return None  # which the host config's own check says
    return settings.read(folder / settings.FILE_NAME)


def budget_problems(config: HostConfig) -> list[str]:
    """`budget_conflicts` for a budget that is not in the host config."""
    return [
        reason if where == "memory.budget_gb" else f"{where} {reason}"
        for where, reason in budget_conflicts(config)
    ]


def resolve_file(
    config: HostConfig,
    config_name: str,
    file: WorkloadsFile,
    measured: Known,
    inventory: Inventory | None = None,
    keep: Mapping[str, Resolved] = MappingProxyType({}),
    *,
    bad_settings: Mapping[str, str] = MappingProxyType({}),
    leave_residents_out: bool = False,
    has_settings: bool = False,
    kept_settings: settings.Settings | None = None,
    stay: bool = True,
    custom: CustomOptions | None = None,
    versions: Mapping[str, str | None] = MappingProxyType({}),
) -> Checked:
    """Raises ResidentsDoNotFit, or with `leave_residents_out` refuses the names of those that do
    not fit together, so that Berth can start and the others are served.

    Files that are missing now and are in `measured` count with the size they had, so that a loaded
    model goes on answering; it is still reported.

    `keep` does the same for the catalog source: what names that have a load were served with. One
    that this inventory cannot serve any more stays as it was. With `stay` one that would be on
    another engine now does too.
    """
    checked = Checked(
        config,
        config_name,
        file,
        dict(measured),
        inventory=inventory,
        bad_settings=bad_settings,
        has_settings=has_settings,
        kept_settings=kept_settings or settings.of(config),
        custom=custom or CustomOptions(),
        versions=versions,
    )
    checked.problems += checked.setting_problems()
    checked.problems += _host_problems(checked, settings.FILE_NAME if has_settings else config_name)
    if (why := settings.stops_loads(config, bad_settings)) is None:
        _resolve_names(checked, keep, stay)
    else:
        # The one reason. Without the model folders, say, each file would seem to be wrong too.
        for name in {**checked.models, **file.workloads}:
            _refuse(checked, name, f"nothing can be loaded: {why}")
    _apply_memory(checked, keep, leave_residents_out)
    return checked


def _key_file_problems(config: HostConfig, file: str, keys: KeyStore) -> list[Problem]:
    """Only whether each key file that still counts is there. The path or name is left out: it
    may be a pasted key."""
    paths: dict[tuple[str, ...], Path] = {("keys", "admin_file"): config.keys.admin_file}
    if config.keys.inference_file is not None:
        paths["keys", "inference_file"] = config.keys.inference_file
    for name, engine in config.engines.items():
        if isinstance(engine, OmlxEngine) and engine.admin_key_file is not None:
            paths["engines", name, "admin_key_file"] = engine.admin_key_file
    if config.models.source == "catalog" and config.catalog.token_file is not None:
        paths["catalog", "token_file"] = config.catalog.token_file
    if config.openid_connect is not None and config.openid_connect.client_secret_file is not None:
        paths[SIGN_IN_SECRET] = config.openid_connect.client_secret_file

    problems = [
        Problem(
            place(file, "engines", name, "admin_key_env"),
            "there is no environment variable with this name",
        )
        for name, engine in config.engines.items()
        if isinstance(engine, OmlxEngine)
        and engine.admin_key_env is not None
        and engine.admin_key_env not in os.environ
        and keys.takes_over("engines", name)
    ]
    for where, path in paths.items():
        always = where in (("keys", "admin_file"), SIGN_IN_SECRET)
        if not always and not keys.takes_over(*where):
            continue
        try:
            found = path.is_file()
        except OSError:
            found = False
        if not found:
            problems.append(Problem(place(file, *where), "there is no file at this path"))
    return problems


def _custom_notes(checked: Checked, file: str) -> list[Problem]:
    """Names of options only: a value may be a key."""
    known = {
        "engines": checked.config.engines,
        "models": checked.models,
        "workloads": checked.file.workloads,
    }
    notes = [
        Problem(place(file, section, name), "there is no such name in Berth, so it does nothing")
        for section, names in known.items()
        for name in getattr(checked.custom, section)
        if name not in names
    ]
    default = ModelDefault()
    for name, served in checked.names.items():
        workload = checked.file.workloads.get(name)
        engine = checked.config.engines[served.engine]
        given = {
            *((workload.profile.options if workload else None) or {}),
            *(checked.file.model_defaults.get(served.alias, default).profile.options or {}),
            *(getattr(engine, "options", None) or {}),
        }
        if served.custom_options:
            over = [one for one in served.custom_options if one in given]
            replaced = f", which replace what Berth has for {', '.join(over)}" if over else ""
            notes.append(
                Problem(
                    place(file),
                    f"{name} is given the custom options {', '.join(served.custom_options)}"
                    f"{replaced}. Berth does not support what comes of them",
                )
            )
    return notes


def _host_problems(checked: Checked, settings_file: str) -> list[Problem]:
    config = checked.config
    problems = []
    folders = config.models.folders if config.models.source == "local" else []
    for index, folder in enumerate(folders):
        if not folder.is_dir():
            where = place(settings_file, "models", "folders", index)
            problems.append(Problem(where, "there is no folder at this path"))
    for name, engine in config.engines.items():
        if not isinstance(engine, OneModelEngine):
            continue
        where = place(settings_file, "engines", name, engine.program_setting)
        if not engine.program:
            kept = checked.all_settings.engines[name]
            problems.append(Problem(where, no_program(kept)))
        elif shutil.which(engine.program_path) is None:
            problems.append(Problem(where, "its program was not found"))
    return problems


def no_program(engine: settings.StoredEngine) -> str:
    return f"the host config has no program {engine.program} for {engine.type}, in programs"


def _resolve_names(checked: Checked, keep: Mapping[str, Resolved], stay: bool) -> None:
    file, models = checked.file, checked.models
    resolver = _Resolver(checked, stay)

    for alias in file.model_defaults:
        if alias not in models:
            _report(checked, "model_defaults", alias, resolver.unknown(alias))
    for alias in models:
        if alias in file.workloads:
            _report(
                checked,
                "models",
                alias,
                "a workload has the same name, so this model cannot be requested by its "
                "alias; rename the workload",
            )
            continue
        _add(checked, resolver, keep, "models", alias, Workload(alias=alias))
    for name, workload in file.workloads.items():
        _add(checked, resolver, keep, "workloads", name, workload)
    for name, served in keep.items():
        if name not in models and name not in file.workloads:
            _keep(checked, served)
            _report(checked, "models", name, resolver.unknown(name))


def _add(
    checked: Checked,
    resolver: "_Resolver",
    keep: Mapping[str, Resolved],
    section: Section,
    name: str,
    entry: Workload,
) -> None:
    try:
        checked.names[name], reasons = resolver.resolve(
            name, entry.alias, entry.engine, entry.profile, keep.get(name)
        )
        if checked.names[name].next_engine is not None:
            checked.kept |= {name}
    except _CannotServe as error:
        reasons = list(error.reasons)
        if name in keep:
            _keep(checked, keep[name])
        else:
            checked.rejected[name] = reasons
    _report(checked, section, name, *reasons)


def _keep(checked: Checked, served: Resolved) -> None:
    checked.names[served.name] = without_files(served)
    checked.kept |= {served.name}


def _report(checked: Checked, section: Section, name: str, *reasons: str) -> None:
    catalogs = checked.from_catalog and section == "models"
    (checked.notes if catalogs else checked.problems).extend(
        Problem(checked.place(section, name), reason) for reason in reasons
    )


class _CannotServe(Exception):
    def __init__(self, *reasons: str) -> None:
        super().__init__(*reasons)
        self.reasons = reasons


class _Resolver:
    def __init__(self, checked: Checked, stay: bool) -> None:
        self._stay = stay
        self._config = checked.config
        self._custom = checked.custom
        self._versions = checked.versions
        self._kept = checked.all_settings.engines
        self._file = checked.file
        self._models = checked.models
        self._from_catalog = checked.from_catalog
        self._no_inventory = checked.from_catalog and checked.inventory is None
        self._measured = checked.measured
        self._budget = memory_rooms(checked.config)[None]
        self._folders = ModelFolders([] if self._from_catalog else checked.config.models.folders)

    def unknown(self, alias: str) -> str:
        if self._no_inventory:
            return "the catalog has not given Berth its models yet"
        if self._from_catalog:
            return f"the catalog lists no model with the alias {alias}"
        return f"there is no registered model with the alias {alias}"

    def resolve(
        self,
        name: str,
        alias: str,
        named: str | None,
        profile: EngineProfile | None,
        loaded: Resolved | None,
    ) -> tuple[Resolved, list[str]]:
        """Also says which files are missing now, when their sizes are known from before.

        `named` is the workload's engine, and `loaded` what the name has a load with.
        """
        model = self._models.get(alias)
        if model is None:
            raise _CannotServe(self.unknown(alias))
        if model.format not in get_args(ModelFormat):
            raise _CannotServe(f"it is a {model.format} model, which Berth cannot serve")
        default = self._file.model_defaults.get(alias, ModelDefault())

        layers = [Layer(f"default of model {alias}", default.profile)]
        if profile is not None:
            layers.insert(0, Layer(f"workload {name}", profile))
        engine_name, engine_from = _choose_engine(
            self._config, model, named, default.engine, _task(one.profile for one in layers)
        )
        next_engine = None
        if (
            loaded is not None
            and self._stay
            and engine_from in ("catalog", "host")
            and loaded.engine != engine_name
            and model.format in self._config.engines[loaded.engine].formats
        ):
            next_engine = engine_name
            engine_name, engine_from = loaded.engine, loaded.engine_from
        engine = self._config.engines[engine_name]
        if isinstance(engine, OneModelEngine) and not engine.program:
            raise _CannotServe(f"engine {engine_name}: {no_program(self._kept[engine_name])}")
        effective, reasons = resolve_profile(
            layers,
            engine=engine_name,
            allowed=engine.settings,
            context=engine.context,
            tasks=engine.tasks,
            option_problem=engine.option_problem,
            opposites=engine.support.opposites if engine.support else (),
            prompt_cache=engine.default_prompt_cache,
            drafting=engine.default_drafting,
        )
        if effective is None:
            raise _CannotServe(*engine.explain(reasons))
        if reasons := engine.profile_problems(effective):
            raise _CannotServe(*engine.explain(reasons))
        custom = overlay(
            effective.options,
            self._custom.of(engine_name, alias, name if name in self._file.workloads else None),
            engine.support.opposites if engine.support else (),
        )
        effective = replace(effective, options=custom.options)
        given = any(layer.profile.context_length is not None for layer in layers)
        if picked := _picks_context(engine, None) and not isinstance(model, CatalogModel):
            effective = effective if given else replace(effective, context_length=None)
        try:
            if isinstance(model, CatalogModel):
                served = _of_the_catalog(
                    name, model, engine_name, engine, effective, self._versions.get(engine_name)
                )
                served = _with_context(served, model, engine, self._budget, given)
                file = model.files.get(MODEL)
                _look_for_codec(served, engine, [alias, *([file.name] if file else [])])
                more = {"engine_from": engine_from, "next_engine": next_engine}
                return replace(served, custom_options=custom.custom, **more), []
            draft = _choose_draft(model, effective)
        except _CannotServe as error:
            raise _CannotServe(*engine.explain(list(error.reasons))) from None
        for role, (setting, _) in _beside(model).items():
            if (why := _not_given(role, model.format, engine_name, engine)) is not None:
                raise _CannotServe(f"files.{setting}: {why}")
        size, missing = self._size(model, draft, engine, effective)
        resolved = Resolved(
            name=name,
            alias=alias,
            engine=engine_name,
            profile=effective,
            model=model.files.model,
            real_model=self._measured[model.files.model, model.format].real,
            draft=draft,
            size=size,
            real_draft=(
                self._measured[draft.path, engine.draft_format(model.format)].real
                if draft
                else None
            ),
            needed_files={role: path for role, (_, path) in _beside(model).items()},
            format=model.format,
            draft_format=engine.draft_format(model.format),
            engine_from=engine_from,
            custom_options=custom.custom,
            context=ContextSupport(
                set_by="profile" if given else "load" if picked else "engine", picked_at_load=picked
            )
            if picked or effective.context_length is not None
            else None,
        )
        _look_for_codec(resolved, engine, [model.files.model.name])
        return resolved, missing

    def _size(
        self,
        model: RegisteredModel,
        draft: DraftFile | None,
        engine: Engine,
        profile: EffectiveProfile,
    ) -> tuple[Size, list[str]]:
        roles = {"files.model": model.files.model}
        roles |= {f"files.{setting}": path for setting, path in _beside(model).values()}
        if draft is not None:
            roles[f"drafts.{draft.alias}"] = draft.path

        files: dict[Path, int] = {}  # keyed by real path, so a shared file counts once
        reasons, missing = [], []
        for role, path in roles.items():
            of_draft = role.startswith("drafts.")
            kind = engine.draft_format(model.format) if of_draft else model.format
            known = path, kind
            try:
                self._measured[known] = self._folders.measure(path, kind)
            except FileProblem as problem:
                before = isinstance(problem, FileMissing) and known in self._measured
                (missing if before else reasons).append(f"{role}: {problem}")
                if not before:
                    continue
            files |= self._measured[known].sizes
        if reasons:
            raise _CannotServe(*reasons, *missing)
        try:
            size = load_size(
                sum(files.values()),
                engine.overhead_factor,
                engine.overhead_gb,
                profile.memory_gb,
                engine.cache_bytes(profile),
                in_part=engine.reads_from_disk,
            )
            return size, missing
        except ValueError as error:
            raise _CannotServe(str(error)) from None


def _task(profiles: Iterable[EngineProfile]) -> Task:
    """What a load is for, by the first profile that says it."""
    return next((one.task for one in profiles if one.task is not None), DEFAULT_TASK)


def _choose_engine(
    config: HostConfig,
    model: RegisteredModel | CatalogModel,
    workload: str | None,
    default: str | None,
    task: Task,
) -> tuple[str, EngineFrom]:
    """The workload's engine, else the model default's, else one of a type the user suggested in
    the catalog, else the host's for the format. Every choice of an engine is made here."""
    chosen: EngineFrom
    if workload is not None:
        name, chosen = workload, "workload"
    elif default is not None:
        name, chosen = default, "model_default"
    else:
        name, chosen = _engine_for(config, model, task)
    engine = config.engines.get(name)
    if engine is None:
        raise _CannotServe(f"there is no engine {name} that can be used")
    if model.format not in engine.formats:
        raise _CannotServe(f"engine {name} does not serve {model.format}")
    return name, chosen


def _engine_for(
    config: HostConfig, model: RegisteredModel | CatalogModel, task: Task
) -> tuple[str, EngineFrom]:
    """The engine of a model when Berth's own entries name none."""
    host = next((e for f, e in config.models.default_engine.items() if f == model.format), None)
    if isinstance(model, CatalogModel):
        suggested = [
            name
            for name, engine in config.engines.items()
            if engine.type in model.suggested_engines
            and model.format in engine.formats
            and task in engine.tasks
        ]
        if suggested:
            return host if host in suggested else suggested[0], "catalog"
        # No other engine takes its place: which types may work is partly the catalog's guess.
        if host is not None and config.engines[host].type in model.incompatible_engines:
            raise _CannotServe(
                f"no engine: the default engine for {model.format} is {host}, and its type "
                f"{config.engines[host].type} is set to Denied for this model in the catalog"
            )
        # What the catalog lists is partly its guess, so it only counts when none of it can run.
        configured = {engine.type for engine in config.engines.values()}
        runnable = (set(ENGINE_TYPES) - ONLY_WHERE_CONFIGURED) | configured
        if model.engines and not set(model.engines) & runnable:
            why = (
                "for which the settings have no engine"
                if set(model.engines) & ONLY_WHERE_CONFIGURED
                else "which Berth cannot run"
            )
            notes = f". {splash.NOTES}" if "splash" in model.engines else ""
            raise _CannotServe(
                f"no engine: the catalog lists it for {_type_names(model.engines)} only, "
                f"{why}{notes}"
            )
    if host is None:
        raise _CannotServe(
            f"no engine: the workload and the model name none, and the settings have no "
            f"default engine for {model.format}"
        )
    return host, "host"


def _type_names(types: Iterable[str]) -> str:
    """The catalog's words, without anything that cannot be the name of a type."""
    names = [one for one in dict.fromkeys(types) if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", one)]
    return ", ".join(names) or "other engines"


def engines_by_default(
    checked: Checked, model: RegisteredModel | CatalogModel
) -> dict[Task, tuple[str, EngineFrom] | None]:
    """The engine of a model when neither a workload nor its default names one, for each task. None
    when there is none."""
    found: dict[Task, tuple[str, EngineFrom] | None] = {}
    for task in get_args(Task):
        try:
            found[task] = _choose_engine(checked.config, model, None, None, task)
        except _CannotServe:
            found[task] = None
    return found


def _beside(model: RegisteredModel) -> dict[str, tuple[str, Path]]:
    """What a registered model always needs beside its own file: by role, the setting in `files`
    and the path."""
    files = model.files
    given = {PROJECTOR: ("projector", files.projector), CODEC: ("codec", files.codec)}
    return {role: (setting, path) for role, (setting, path) in given.items() if path is not None}


def _not_given(role: str, model_format: str, engine_name: str, engine: Engine) -> str | None:
    """Why the engine cannot be given the file with this role, or None."""
    needed = NEEDED_ROLES[role]
    if model_format != "gguf":
        return f"only a gguf model has a separate {needed.called}"
    if needed.only_on is not None and engine.type not in needed.only_on:
        return (
            f"it needs its {needed.called} as a file of its own, which Berth can give to "
            f"{' and '.join(needed.only_on)} only; engine {engine_name} is of type {engine.type}"
        )
    return None


def _look_for_codec(load: Resolved, engine: Engine, names: Iterable[str]) -> None:
    """Some speech models start without their codec and then fail on each request, so that they look
    healthy. Only what is known to need one is refused. `names` are what the model goes by."""
    if CODEC in {*load.needed_files, *load.dependencies}:
        return
    if engine.needs_codec(load.profile, names):
        from_catalog = bool(load.revisions)
        how = "link it to the model in the catalog" if from_catalog else "name it in files.codec"
        raise _CannotServe(
            f"this kind of speech model needs its codec, which is a file of its own; {how}"
        )


def _of_the_catalog(
    name: str,
    model: CatalogModel,
    engine_name: str,
    engine: Engine,
    profile: EffectiveProfile,
    version: str | None,
) -> Resolved:
    """What the inventory says about a load. Its paths are only used when the catalog does not
    answer; otherwise prepare gives them."""
    dependencies: dict[str, Dependency] = {}
    for needed in model.dependencies:
        role = NEEDED_ROLES.get(needed.role)
        if role is None:
            raise _CannotServe(
                f"it needs {needed.alias} as its {needed.role}, which Berth cannot give an engine"
            )
        if (why := _not_given(needed.role, model.format, engine_name, engine)) is not None:
            raise _CannotServe(why)
        if needed.role in dependencies:
            raise _CannotServe(f"the catalog lists more than one {role.called} for it")
        dependencies[needed.role] = needed

    chosen = _choose(profile, [draft.alias for draft in model.drafts], _usable(model, engine))
    draft = model.draft(chosen) if chosen is not None else None
    parts: list[CatalogModel | Dependency | CatalogDraft] = [model, *dependencies.values()]
    revisions = {MODEL: model.revision} | {r: one.revision for r, one in dependencies.items()}
    if draft is not None:
        parts.append(draft)
        revisions[DRAFT] = draft.revision
    unknown = [part.alias for part in parts if part.bytes == 0]
    if unknown and profile.memory_gb is None:
        raise _CannotServe(
            f"the catalog does not know the size of {unknown[0]}; state the model's with memory_gb"
        )
    per_token = model.context_bytes_per_token
    if per_token is not None and draft is not None:
        per_token += draft.context_bytes_per_token or 0
    table = sum(
        part.on_demand_bytes
        for part in parts
        if part.on_demand_bytes is not None and part.on_demand_bytes <= part.bytes
    )
    read_on_demand = table > 0 and engine.reads_on_demand(profile, version)
    try:
        size = load_size(
            sum(part.bytes for part in parts),
            engine.overhead_factor,
            engine.overhead_gb,
            profile.memory_gb,
            engine.cache_bytes(profile),
            engine.context_bytes(profile, per_token or 0),
            on_demand_bytes=table if read_on_demand else 0,
            in_part=engine.reads_from_disk,
        )
    except ValueError as error:
        why = str(error)
        if table and not read_on_demand and engine.type == "llama-server":
            why += (
                f". {show_gb(table)} of them are a table that llama-server can read from the file, "
                'which counts only when Berth is sure of it: see docs/configuration.md, "Memory"'
            )
        raise _CannotServe(why) from None

    resolved = Resolved(
        name=name,
        alias=model.alias,
        engine=engine_name,
        profile=profile,
        model=None,
        real_model=None,
        draft=DraftFile(draft.alias, None) if draft is not None else None,
        size=size,
        context_bytes_per_token=per_token,
        longest_context=profile.context_length or model.context_length,
        revisions=revisions,
        dependencies={role: one.alias for role, one in dependencies.items()},
        format="gguf" if model.format == "gguf" else "mlx",
        draft_format=engine.draft_format("gguf" if model.format == "gguf" else "mlx"),
    )
    files = dict(model.files) if model.on_serving_tier else {}
    files.pop(DRAFT, None)
    if draft is not None and draft.on_serving_tier and draft.file is not None:
        files[DRAFT] = draft.file
    try:
        return with_files(resolved, files)
    except ValueError:
        return resolved


_LEAST = 2048
"""With room for less, the length counts as not known: it says more about the numbers than about the
model, and is too short to measure the speed with."""


def _picks_context(engine: Engine, own: int | None) -> bool:
    """Whether the engine picks the length for a model that was made for `own` tokens. Not when its
    configured maximum may be below what it would pick: it can only be told an exact length."""
    limits = engine.context
    return (
        engine.picks_context
        and limits is not None
        and (limits.max is None or (own is not None and limits.max >= own))
    )


def _with_context(
    load: Resolved, model: CatalogModel, engine: Engine, budget: int, given: bool
) -> Resolved:
    """The load with the context length that is supported, when nobody has set one and its engine
    is given that. `budget` is what the memory pools leave.

    It goes by the whole budget, whatever else is loaded, and never by what is free. The memory of a
    token is only estimated, and often too high, so nothing is refused because of it."""
    limits, asked = engine.context, load.profile.context_length
    if limits is None or asked is None:
        return load
    own, fits = model.context_length, None
    picked = _picks_context(engine, own)
    at_start = engine.sizes_context and load.profile.task == "chat"
    # With a `memory_gb` somebody has said what the load takes, so its context has to fit in that.
    in_load = engine.context_in_load or (at_start and load.size.stated)
    each = None
    if load.context_bytes_per_token is not None:
        room = load.size.size if in_load else budget
        fixed = load.size.files + gb_to_bytes(engine.overhead_gb) + engine.cache_bytes(load.profile)
        if not in_load:
            fixed = min(fixed, load.size.least)
        if model.bytes == 0:  # the catalog does not know, so only what was stated is known
            fixed = load.size.least
        each = engine.bytes_per_token(load.profile, load.context_bytes_per_token)
        fits = max(0, room - fixed) // each
        fits = fits // CONTEXT_STEP * CONTEXT_STEP or fits

    # Splash makes its models smaller to fit, so there this is no reason for less than the default.
    # With a `memory_gb` on `llama-server` the default was always used, whatever it took.
    least = limits.default if in_load else _LEAST
    supported, bound = None, None
    if not picked and own is not None and fits is not None and fits >= min(least, own):
        lengths: dict[ContextBound, int] = {"model": own, "memory": fits}
        if limits.max is not None:
            lengths["engine"] = limits.max
        bound = min(lengths, key=lambda one: lengths[one])
        supported = lengths[bound]
    chosen = supported is not None and not given and (engine.chooses_context or at_start)
    length = supported if chosen and supported is not None else asked

    warnings = []
    if given and own is not None and length > own:
        warnings.append(
            f"{length:,} tokens are more than the {own:,} that the model was made for. The engine "
            "may cut that, give worse answers or not start"
        )
    sizing = None
    if at_start and not in_load and each and fits is not None and fits >= min(_LEAST, length):
        least_size, first = load.size.least, min(length, limits.default)
        files = load.size.files
        in_least = math.ceil(files * engine.overhead_factor) - files
        sizing = ContextSizing(least_size, in_least, each, first, length)
        size = sizing.size(first)
        load = replace(load, size=replace(load.size, size=size, context=size - least_size))

    enough = limits.default if in_load else 0
    if given and fits is not None and length > max(fits, enough):
        where = "the memory that the load reserves" if in_load else "the memory budget"
        warnings.append(
            f"{length:,} tokens for each request may not fit in {where}, also when nothing else "
            f"is loaded: by the catalog's numbers {fits:,} do. "
            + (
                "The model gets what fits when it is loaded"
                if sizing is not None
                else "That is often too low, so the length is used all the same"
            )
        )
    set_by: ContextFrom = "profile" if given else "supported" if chosen else "engine"
    if picked and not given:
        set_by = "load"
    return replace(
        load,
        profile=replace(load.profile, context_length=None if set_by == "load" else length),
        sizing=sizing,
        longest_context=own if set_by == "load" else length,
        context=ContextSupport(
            supported, bound, own, set_by, tuple(warnings), picked, sizing is not None
        ),
    )


def try_context(
    checked: Checked, name: str | None, entry: Workload | ModelDefault, alias: str
) -> tuple[Resolved | None, list[str]]:
    """What this entry would get if it were saved, or why it could not be served. Nothing is
    changed. `name` is the workload's, and None for the default of the model `alias`. Whether the
    load fits in the memory budget is not looked at."""
    workload = entry if isinstance(entry, Workload) else Workload(alias=alias)
    file = checked.file
    if isinstance(entry, ModelDefault):
        defaults = {**file.model_defaults, alias: entry}
        file = file.model_copy(update={"model_defaults": defaults})
    trial = replace(checked, file=file, measured=dict(checked.measured))
    try:
        served, _ = _Resolver(trial, stay=False).resolve(
            name or alias, alias, workload.engine, workload.profile, None
        )
    except _CannotServe as problem:
        return None, list(problem.reasons)
    return served, []


def _usable(model: CatalogModel, engine: Engine) -> list[str]:
    """The drafts that may work with the engine. One that names no engine type might, and one that
    the user set to Denied with this type does not."""
    return [
        one.alias
        for one in model.drafts
        if engine.type not in one.incompatible_engines
        and (not one.engines or engine.type in one.engines)
    ]


def _choose_draft(model: RegisteredModel, profile: EffectiveProfile) -> DraftFile | None:
    aliases = list(model.drafts)
    chosen = _choose(profile, aliases, aliases)
    return DraftFile(chosen, model.drafts[chosen]) if chosen is not None else None


def _choose(profile: EffectiveProfile, drafts: list[str], usable: list[str]) -> str | None:
    """The draft the profile names, else the only usable one. Never a plain load instead."""
    if not profile.drafting:
        return None
    if profile.task != "chat":
        raise _CannotServe(f"drafting is for chat, not for {profile.task}; turn it off")
    if profile.draft is not None:
        if profile.draft not in drafts:
            raise _CannotServe(f"drafting is on and the model has no draft {profile.draft}")
        return profile.draft
    if len(usable) != 1:
        raise _CannotServe(
            "drafting is on and the model has several drafts; name one with draft"
            if usable
            else "drafting is on and the model has no draft for this engine"
            if drafts
            else "drafting is on and the model has no draft"
        )
    return usable[0]


def named_draft(checked: Checked, workload: Workload) -> str | None:
    """The draft a workload names, itself or by its model's default, whether or not it can be served
    now. None with drafting off, or when no draft is named."""
    default = checked.file.model_defaults.get(workload.alias, ModelDefault())
    profiles = workload.profile, default.profile
    engine = workload.engine or default.engine
    model = checked.models.get(workload.alias)
    if engine is None and model is not None:
        engine = _engine_if_any(checked.config, model, None, None, _task(profiles))
    if not _drafting(checked.config, engine, profiles):
        return None
    return next((one.draft for one in profiles if one.draft is not None), None)


def _engine_if_any(
    config: HostConfig,
    model: RegisteredModel | CatalogModel,
    workload: str | None,
    default: str | None,
    task: Task,
) -> str | None:
    try:
        return _choose_engine(config, model, workload, default, task)[0]
    except _CannotServe:
        return None


def _drafting(config: HostConfig, engine: str | None, profiles: Iterable[EngineProfile]) -> bool:
    """Whether drafting is on by the first profile that says it, else by the engine."""
    given = next((one.drafting for one in profiles if one.drafting is not None), None)
    if given is not None:
        return given
    return engine in config.engines and config.engines[engine].default_drafting


def with_recorded_draft[E: (ModelDefault, Workload)](checked: Checked, alias: str, entry: E) -> E:
    """An entry for this alias as it is saved in the file of `checked`: when it uses the model's
    only draft without naming it, with the draft's name, so that a draft that comes later changes
    nothing. Only the file, the config and the models of `checked` are looked at."""
    default = checked.file.model_defaults.get(alias, ModelDefault())
    layers = [entry, default] if isinstance(entry, Workload) else [entry]
    profiles = [one.profile for one in layers]
    model = checked.models.get(alias)
    if model is None or any(one.draft is not None for one in profiles):
        return entry
    named = entry.engine if isinstance(entry, Workload) else None
    by_default = default.engine if isinstance(entry, Workload) else entry.engine
    engine = _engine_if_any(checked.config, model, named, by_default, _task(profiles))
    if not _drafting(checked.config, engine, profiles):
        return entry
    if isinstance(model, CatalogModel):
        if engine is None:
            return entry
        usable = _usable(model, checked.config.engines[engine])
    else:
        usable = list(model.drafts)
    if len(usable) != 1:
        return entry
    profile = entry.profile.model_copy(update={"draft": usable[0]})
    return entry.model_copy(update={"profile": profile})


def memory_rooms(config: HostConfig) -> dict[str | None, int]:
    """The bytes in each engine's pool, and under None what the pools leave of the budget.

    A load counts in its engine's pool when there is one, otherwise under None.
    """
    pools = {
        name: gb_to_bytes(engine.memory_pool_gb)
        for name, engine in config.engines.items()
        if isinstance(engine, OmlxEngine) and engine.memory_pool_gb is not None
    }
    left = gb_to_bytes(config.memory.budget_gb) - sum(pools.values())
    return {None: max(0, left), **pools}  # below 0 only with a budget that is refused as a whole


def memory_maxima(config: HostConfig) -> dict[str, int]:
    """The most bytes that each multi-model engine without a pool may take of what the pools leave.
    Its loads count there, together with those of the other engines."""
    return {
        name: gb_to_bytes(engine.memory_max_gb)
        for name, engine in config.engines.items()
        if isinstance(engine, OmlxEngine) and engine.memory_max_gb is not None
    }


@dataclass(frozen=True)
class MemoryLimit:
    """How much the loads of some engines may take together. A load has to fit in every limit that
    has its engine."""

    name: str
    engines: frozenset[str]
    capacity: int
    engine: str | None = None
    """When it is the pool or the maximum of one engine."""
    note: str = ""
    """What a message says after the size, when the name is not in it."""


def memory_limits(config: HostConfig) -> list[MemoryLimit]:
    """The budget first, as far as it is shared, then each pool and each maximum."""
    rooms = memory_rooms(config)
    limits = [
        MemoryLimit(f"memory pool of engine {name}", frozenset({name}), capacity, name)
        if name is not None
        else MemoryLimit("memory budget", frozenset(config.engines) - rooms.keys(), capacity)
        for name, capacity in rooms.items()
    ]
    for name, capacity in memory_maxima(config).items():
        what = f"memory_max_gb of engine {name}"
        limits.append(MemoryLimit(what, frozenset({name}), capacity, name, f", the {what}"))
    return limits


def _apply_memory(
    checked: Checked, keep: Mapping[str, Resolved], leave_residents_out: bool
) -> None:
    """Refuse resident marks that do not fit together, and names that can never be loaded."""
    config = checked.config

    loads: dict[Hashable, SharedLoad] = {}
    engine_of: dict[Hashable, str] = {}
    for name, resolved in checked.names.items():
        key = resolved.load_key(config.engines[resolved.engine])
        engine_of[key] = resolved.engine
        load = loads.setdefault(key, SharedLoad())
        load.add(name, resolved.size, resolved.profile.keep_loaded)
    limits = [
        (limit, {key: load for key, load in loads.items() if engine_of[key] in limit.engines})
        for limit in memory_limits(config)
    ]

    refusals = [
        Problem(limit.name, reason)
        for limit, shared in limits
        if (reason := residents_that_do_not_fit(shared.values(), limit.capacity)) is not None
    ]
    if refusals and leave_residents_out:
        checked.residents_left_out = True
        for limit, shared in limits:
            reason = residents_that_do_not_fit(shared.values(), limit.capacity)
            for load in shared.values() if reason is not None else ():
                for name in load.names if load.resident else ():
                    if name in checked.names:
                        _refuse(checked, name, f"{limit.name}: {reason}")
        return _apply_memory(checked, keep, leave_residents_out)
    if refusals:
        # Keep what is already known: a name's own problem may be the one to fix.
        raise ResidentsDoNotFit(checked.problems, refusals)

    refused: set[Hashable] = set()
    for limit, shared in limits:
        reasons = loads_that_never_fit(shared, limit.capacity, limit.note)
        for key, reason in reasons.items():
            if key in refused:
                continue  # the shared budget is too small for it as well
            refused.add(key)
            for name in shared[key].names:
                _refuse(checked, name, reason)
                if name in keep:
                    del checked.rejected[name]
                    _keep(checked, keep[name])
        if limit.engine is not None:
            for name, reason in displaced(shared.values(), checked.names).items():
                _refuse(checked, name, reason)


def displaced(loads: Collection[SharedLoad], names: Mapping[str, Resolved]) -> dict[str, str]:
    """The names that no load can be had for, with the reason: a multi-model engine holds a model
    once, so a resident load keeps out its other loads. `loads` are those of one such engine, and a
    name of theirs that is not in `names` has been refused already.

    Two aliases of the same files are the same model to the engine.
    """
    reasons = {}
    residents = [(names[load.names[0]], load) for load in loads if load.resident]
    for load in loads:
        for name in load.names:
            if name not in names:
                continue
            served = names[name]
            alias, resident = next(
                ((one.alias, load) for one, load in residents if one.is_same_model(served)),
                (None, load),
            )
            if resident is load:
                continue
            what = "load settings differ" if alias == served.alias else "alias differs"
            than = "those" if alias == served.alias else "that"
            reasons[name] = (
                f"its {what} from {than} of {'/'.join(resident.names)}, which is resident, and "
                "this engine cannot hold one model twice"
            )
    return reasons


def switching(checked: Checked) -> dict[str, list[str]]:
    """The workloads that would switch one model of a multi-model engine back and forth, each with
    the others: such an engine holds a model once, and they need it with other load settings or
    under another alias."""
    engines = checked.config.engines
    served = [
        checked.names[name]
        for name in checked.file.workloads
        if name in checked.names and isinstance(engines[checked.names[name].engine], OmlxEngine)
    ]
    keys = {one.name: one.load_key(engines[one.engine]) for one in served}
    found = {
        one.name: [
            other.name
            for other in served
            if other.engine == one.engine
            and other.is_same_model(one)
            and keys[other.name] != keys[one.name]
        ]
        for one in served
    }
    return {name: others for name, others in found.items() if others}


def _refuse(checked: Checked, name: str, reason: str) -> None:
    checked.names.pop(name, None)
    checked.rejected[name] = [reason]
    _report(checked, "workloads" if name in checked.file.workloads else "models", name, reason)
