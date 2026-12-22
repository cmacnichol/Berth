"""Turns the host config and the workloads file into what each name serves.

`check` is what `berth check` and `berth serve` both run. It opens the two files, lists names and
reads sizes in the model folders, and starts nothing.
"""

import shutil
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from berth.host_config import (
    Engine,
    HostConfig,
    LlamaServerEngine,
    ModelFormat,
    OmlxEngine,
    read_host_config,
)
from berth.memory import (
    SharedLoad,
    Size,
    load_size,
    loads_that_never_fit,
    residents_that_do_not_fit,
)
from berth.model_files import FileProblem, ModelFolders
from berth.problems import ConfigError, Problem, place
from berth.profile import EffectiveProfile, EngineProfile, Layer, resolve_profile
from berth.units import gb_to_bytes
from berth.workloads_file import (
    FILE_NAME,
    ModelDefault,
    RegisteredModel,
    WorkloadsFile,
    read_workloads_file,
)


@dataclass(frozen=True)
class DraftFile:
    alias: str
    path: Path


@dataclass(frozen=True)
class Resolved:
    """What a request for one name gets."""

    name: str
    alias: str
    engine: str
    profile: EffectiveProfile
    model: Path
    projector: Path | None
    draft: DraftFile | None
    size: Size
    revisions: Mapping[str, str] = field(default_factory=dict)
    """The catalog's revision of each file by role, as prepare gives them. Registered models have
    none."""

    def load_key(self, engine: Engine) -> Hashable:
        """Names with the same key share one load.

        It holds aliases and no paths or revisions: when an alias moves to other files, the load it
        has goes on answering until it is unloaded.
        """
        profile = self.profile
        return (
            self.alias,
            self.engine,
            profile.task,
            profile.context_length,
            self.draft.alias if self.draft is not None else None,
            profile.gpu_layers,
            # On a multi-model engine Berth applies the parallel limit itself.
            profile.parallel if isinstance(engine, LlamaServerEngine) else None,
        )


@dataclass
class Checked:
    config: HostConfig
    file: WorkloadsFile
    names: dict[str, Resolved] = field(default_factory=dict)
    """Workloads and aliases that can be served."""
    rejected: dict[str, list[str]] = field(default_factory=dict)
    """Workloads and aliases that cannot be served, with the reasons. Also in `problems`."""
    problems: list[Problem] = field(default_factory=list)
    """What cannot be served, each with the reason. The other names still can."""


def check(config_path: Path) -> Checked:
    """Raises ConfigError when Berth could not start with these files at all."""
    config = read_host_config(config_path)
    errors = _key_file_problems(config, config_path.name)
    if config.models.source == "catalog":
        errors.append(
            Problem(
                place(config_path.name, "models", "source"),
                "the catalog model source is not built yet (docs/plan.md, step 4); use local",
            )
        )
    try:
        file = read_workloads_file(config.data_dir / FILE_NAME)
    except ConfigError as error:
        raise ConfigError([*errors, *error.problems]) from None
    if errors:
        raise ConfigError(errors)

    checked = Checked(config, file)
    checked.problems += _host_problems(config, config_path.name)
    _resolve_names(checked)
    _apply_memory(checked)
    return checked


def _key_file_problems(config: HostConfig, file: str) -> list[Problem]:
    """Only whether each file is there. The path is left out: it may be a pasted key."""
    paths = {
        ("keys", "inference_file"): config.keys.inference_file,
        ("keys", "admin_file"): config.keys.admin_file,
    }
    for name, engine in config.engines.items():
        if isinstance(engine, OmlxEngine) and engine.admin_key_file is not None:
            paths["engines", name, "admin_key_file"] = engine.admin_key_file
    if config.models.source == "catalog" and config.catalog is not None:
        paths["catalog", "token_file"] = config.catalog.token_file

    problems = []
    for where, path in paths.items():
        try:
            found = path.is_file()
        except OSError:
            found = False
        if not found:
            problems.append(Problem(place(file, *where), "there is no file at this path"))
    return problems


def _host_problems(config: HostConfig, file: str) -> list[Problem]:
    problems = []
    for index, folder in enumerate(config.models.folders):
        if not folder.is_dir():
            problems.append(
                Problem(place(file, "models", "folders", index), "there is no folder at this path")
            )
    for name, engine in config.engines.items():
        if isinstance(engine, LlamaServerEngine) and shutil.which(engine.command[0]) is None:
            problems.append(
                Problem(place(file, "engines", name, "command"), "its program was not found")
            )
    return problems


def _resolve_names(checked: Checked) -> None:
    file = checked.file
    resolver = _Resolver(checked.config, file)

    for alias in file.model_defaults:
        if alias not in file.models:
            checked.problems.append(
                Problem(
                    place(FILE_NAME, "model_defaults", alias),
                    "there is no registered model with this alias",
                )
            )
    for alias in file.models:
        if alias in file.workloads:
            checked.problems.append(
                Problem(
                    place(FILE_NAME, "models", alias),
                    "a workload has the same name, so this model cannot be requested by its "
                    "alias; rename the workload",
                )
            )
            continue
        _add(checked, resolver, "models", alias, alias, None, None)
    for name, workload in file.workloads.items():
        _add(
            checked, resolver, "workloads", name, workload.alias, workload.engine, workload.profile
        )


def _add(
    checked: Checked,
    resolver: "_Resolver",
    section: str,
    name: str,
    alias: str,
    engine: str | None,
    profile: EngineProfile | None,
) -> None:
    try:
        checked.names[name] = resolver.resolve(name, alias, engine, profile)
    except _CannotServe as error:
        checked.rejected[name] = list(error.reasons)
        where = place(FILE_NAME, section, name)
        checked.problems += [Problem(where, reason) for reason in error.reasons]


class _CannotServe(Exception):
    def __init__(self, *reasons: str) -> None:
        super().__init__(*reasons)
        self.reasons = reasons


class _Resolver:
    def __init__(self, config: HostConfig, file: WorkloadsFile) -> None:
        self._config = config
        self._file = file
        self._folders = ModelFolders(config.models.folders)

    def resolve(
        self, name: str, alias: str, engine_name: str | None, profile: EngineProfile | None
    ) -> Resolved:
        model = self._file.models.get(alias)
        if model is None:
            raise _CannotServe(f"there is no registered model with the alias {alias}")
        default = self._file.model_defaults.get(alias, ModelDefault())

        engine_name, engine = self._engine(model.format, engine_name, default.engine)
        layers = [Layer(f"default of model {alias}", default.profile)]
        if profile is not None:
            layers.insert(0, Layer(f"workload {name}", profile))
        effective, reasons = resolve_profile(
            layers, engine=engine_name, allowed=engine.settings, context=engine.context
        )
        if effective is None:
            raise _CannotServe(*reasons)

        draft = _choose_draft(model, effective)
        size = self._size(model, draft, engine, effective)
        return Resolved(
            name=name,
            alias=alias,
            engine=engine_name,
            profile=effective,
            model=model.files.model,
            projector=model.files.projector,
            draft=draft,
            size=size,
        )

    def _engine(
        self, model_format: ModelFormat, workload: str | None, default: str | None
    ) -> tuple[str, Engine]:
        """The workload's engine, else the model's default, else the host's for the format."""
        name = workload or default or self._config.models.default_engine.get(model_format)
        if name is None:
            raise _CannotServe(
                f"no engine: the workload and the model name none, and the host config has no "
                f"default engine for {model_format}"
            )
        engine = self._config.engines.get(name)
        if engine is None:
            raise _CannotServe(f"there is no engine {name} in the host config")
        if model_format not in engine.formats:
            raise _CannotServe(f"engine {name} does not serve {model_format}")
        return name, engine

    def _size(
        self,
        model: RegisteredModel,
        draft: DraftFile | None,
        engine: Engine,
        profile: EffectiveProfile,
    ) -> Size:
        roles = {"files.model": model.files.model}
        if model.files.projector is not None:
            if model.format != "gguf":
                raise _CannotServe("files.projector: only a gguf model has a separate projector")
            roles["files.projector"] = model.files.projector
        if draft is not None:
            roles[f"drafts.{draft.alias}"] = draft.path

        files: dict[Path, int] = {}  # keyed by real path, so a shared file counts once
        reasons = []
        for role, path in roles.items():
            try:
                files |= self._folders.measure(path, model.format)
            except FileProblem as problem:
                reasons.append(f"{role}: {problem}")
        if reasons:
            raise _CannotServe(*reasons)
        try:
            return load_size(sum(files.values()), engine.overhead_factor, profile.memory_gb)
        except ValueError as error:
            raise _CannotServe(str(error)) from None


def _choose_draft(model: RegisteredModel, profile: EffectiveProfile) -> DraftFile | None:
    """The draft the profile names, else the only one. Never a plain load instead."""
    if not profile.drafting:
        return None
    if profile.draft is not None:
        if profile.draft not in model.drafts:
            raise _CannotServe(f"drafting is on and the model has no draft {profile.draft}")
        return DraftFile(profile.draft, model.drafts[profile.draft])
    if len(model.drafts) != 1:
        raise _CannotServe(
            "drafting is on and the model has several drafts; name one with draft"
            if model.drafts
            else "drafting is on and the model has no draft"
        )
    [(alias, path)] = model.drafts.items()
    return DraftFile(alias, path)


def memory_rooms(config: HostConfig) -> dict[str | None, int]:
    """The bytes in each engine's pool, and under None what the pools leave of the budget.

    A load counts in its engine's pool when there is one, otherwise under None.
    """
    pools = {
        name: gb_to_bytes(engine.memory_pool_gb)
        for name, engine in config.engines.items()
        if isinstance(engine, OmlxEngine)
    }
    return {None: gb_to_bytes(config.memory.budget_gb) - sum(pools.values()), **pools}


def _apply_memory(checked: Checked) -> None:
    """Refuse resident marks that do not fit together, and names that can never be loaded."""
    config = checked.config
    rooms = memory_rooms(config)

    loads: dict[str | None, dict[Hashable, SharedLoad]] = {room: {} for room in rooms}
    for name, resolved in checked.names.items():
        room = resolved.engine if resolved.engine in rooms else None
        key = resolved.load_key(config.engines[resolved.engine])
        load = loads[room].setdefault(key, SharedLoad())
        load.add(name, resolved.size, resolved.profile.resident)

    refusals = [
        Problem(f"memory pool of engine {room}" if room else "memory budget", reason)
        for room, shared in loads.items()
        if (reason := residents_that_do_not_fit(shared.values(), rooms[room])) is not None
    ]
    if refusals:
        # Keep what is already known: a name's own problem may be the one to fix.
        raise ConfigError([*checked.problems, *refusals])

    for room, shared in loads.items():
        for key, reason in loads_that_never_fit(shared, rooms[room]).items():
            for name in shared[key].names:
                _refuse(checked, name, reason)
        if room is not None:
            _refuse_displaced(checked, shared)


def _refuse_displaced(checked: Checked, loads: dict[Hashable, SharedLoad]) -> None:
    """A multi-model engine holds a model once, so a resident load keeps out its other loads."""
    residents = {}
    for load in loads.values():
        if load.resident:
            alias = checked.names[load.names[0]].alias
            residents.setdefault(alias, load)
    for load in loads.values():
        for name in load.names:
            if name not in checked.names:
                continue  # already refused
            resident = residents.get(checked.names[name].alias)
            if resident is not None and resident is not load:
                _refuse(
                    checked,
                    name,
                    f"its load settings differ from those of {'/'.join(resident.names)}, which "
                    "is resident, and this engine cannot hold one model twice",
                )


def reject_engines_not_built(checked: Checked) -> None:
    """Refuse names on an engine Berth cannot run yet. Goes with build step 3 (docs/plan.md)."""
    for name, resolved in list(checked.names.items()):
        if isinstance(checked.config.engines[resolved.engine], OmlxEngine):
            _refuse(checked, name, f"Berth cannot run engine {resolved.engine} yet: it is omlx")


def _refuse(checked: Checked, name: str, reason: str) -> None:
    del checked.names[name]
    checked.rejected[name] = [reason]
    section = "workloads" if name in checked.file.workloads else "models"
    checked.problems.append(Problem(place(FILE_NAME, section, name), reason))
