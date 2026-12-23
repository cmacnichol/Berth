"""Turns the host config and the workloads file into what each name serves.

`check` is what `berth check` and `berth serve` both run. It opens the two files, lists names and
reads sizes in the model folders, and starts nothing.
"""

import os
import shutil
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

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
from berth.model_files import FileMissing, FileProblem, Measured, ModelFolders
from berth.problems import ConfigError, Problem, place
from berth.profile import EffectiveProfile, EngineProfile, Layer, resolve_profile
from berth.units import gb_to_bytes
from berth.workloads_file import (
    FILE_NAME,
    ModelDefault,
    RegisteredModel,
    Workload,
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
    real_model: Path
    """`model` with links followed and names as they are on disk, from when it was last checked.
    This tells models apart: two paths to the same files are one model."""
    projector: Path | None
    draft: DraftFile | None
    size: Size
    revisions: Mapping[str, str] = field(default_factory=dict)
    """The catalog's revision of each file by role, as prepare gives them. Registered models have
    none."""
    real_draft: Path | None = None
    """The draft's path, as `real_model` is the model's."""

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

    def reasons(self, section: Section, name: str) -> list[str]:
        """What is wrong with one entry of the file.

        A name can have reasons and still be in `names`: its files were there and are not now. It
        goes on answering while it is loaded.
        """
        where = place(FILE_NAME, section, name)
        return [problem.reason for problem in self.problems if problem.where == where]

    def host_problems(self) -> list[Problem]:
        return [p for p in self.problems if not p.where.startswith(f"{FILE_NAME}: ")]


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
    return resolve_file(config, config_path.name, file, {})


def resolve_file(
    config: HostConfig, config_name: str, file: WorkloadsFile, measured: Known
) -> Checked:
    """Raises ResidentsDoNotFit. Files that are missing now and are in `measured` count with the
    size they had, so that a loaded model goes on answering; it is still reported."""
    checked = Checked(config, config_name, file, dict(measured))
    checked.problems += _host_problems(config, config_name)
    _resolve_names(checked)
    _apply_memory(checked)
    return checked


def _key_file_problems(config: HostConfig, file: str) -> list[Problem]:
    """Only whether each key is there. The path or name is left out: it may be a pasted key."""
    paths = {
        ("keys", "inference_file"): config.keys.inference_file,
        ("keys", "admin_file"): config.keys.admin_file,
    }
    for name, engine in config.engines.items():
        if isinstance(engine, OmlxEngine) and engine.admin_key_file is not None:
            paths["engines", name, "admin_key_file"] = engine.admin_key_file
    if config.models.source == "catalog" and config.catalog is not None:
        paths["catalog", "token_file"] = config.catalog.token_file

    problems = [
        Problem(
            place(file, "engines", name, "admin_key_env"),
            "there is no environment variable with this name",
        )
        for name, engine in config.engines.items()
        if isinstance(engine, OmlxEngine)
        and engine.admin_key_env is not None
        and engine.admin_key_env not in os.environ
    ]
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
    resolver = _Resolver(checked.config, file, checked.measured)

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
        checked.names[name], reasons = resolver.resolve(name, alias, engine, profile)
    except _CannotServe as error:
        checked.rejected[name] = reasons = list(error.reasons)
    where = place(FILE_NAME, section, name)
    checked.problems += [Problem(where, reason) for reason in reasons]


class _CannotServe(Exception):
    def __init__(self, *reasons: str) -> None:
        super().__init__(*reasons)
        self.reasons = reasons


class _Resolver:
    def __init__(self, config: HostConfig, file: WorkloadsFile, measured: Known) -> None:
        self._config = config
        self._file = file
        self._measured = measured
        self._folders = ModelFolders(config.models.folders)

    def resolve(
        self, name: str, alias: str, engine_name: str | None, profile: EngineProfile | None
    ) -> tuple[Resolved, list[str]]:
        """Also says which files are missing now, when their sizes are known from before."""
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
        size, missing = self._size(model, draft, engine, effective)
        resolved = Resolved(
            name=name,
            alias=alias,
            engine=engine_name,
            profile=effective,
            model=model.files.model,
            real_model=self._measured[model.files.model, model.format].real,
            projector=model.files.projector,
            draft=draft,
            size=size,
            real_draft=self._measured[draft.path, model.format].real if draft else None,
        )
        return resolved, missing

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
    ) -> tuple[Size, list[str]]:
        roles = {"files.model": model.files.model}
        if model.files.projector is not None:
            if model.format != "gguf":
                raise _CannotServe("files.projector: only a gguf model has a separate projector")
            roles["files.projector"] = model.files.projector
        if draft is not None:
            roles[f"drafts.{draft.alias}"] = draft.path

        files: dict[Path, int] = {}  # keyed by real path, so a shared file counts once
        reasons, missing = [], []
        for role, path in roles.items():
            known = path, model.format
            try:
                self._measured[known] = self._folders.measure(path, model.format)
            except FileProblem as problem:
                before = isinstance(problem, FileMissing) and known in self._measured
                (missing if before else reasons).append(f"{role}: {problem}")
                if not before:
                    continue
            files |= self._measured[known].sizes
        if reasons:
            raise _CannotServe(*reasons, *missing)
        try:
            size = load_size(sum(files.values()), engine.overhead_factor, profile.memory_gb)
            return size, missing
        except ValueError as error:
            raise _CannotServe(str(error)) from None


def _choose_draft(model: RegisteredModel, profile: EffectiveProfile) -> DraftFile | None:
    """The draft the profile names, else the only one. Never a plain load instead."""
    if not profile.drafting:
        return None
    if profile.task != "chat":
        raise _CannotServe(f"drafting is for chat, not for {profile.task}; turn it off")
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


def with_recorded_draft[E: (ModelDefault, Workload)](
    file: WorkloadsFile, alias: str, entry: E
) -> E:
    """An entry for this alias as it is saved: when it uses the model's only draft without naming
    it, with the draft's name, so that a draft registered later changes nothing."""
    profiles = [entry.profile]
    if isinstance(entry, Workload) and alias in file.model_defaults:
        profiles.append(file.model_defaults[alias].profile)
    drafting = next((one.drafting for one in profiles if one.drafting is not None), False)
    named = any(one.draft is not None for one in profiles)
    model = file.models.get(alias)
    if model is None or not drafting or named or len(model.drafts) != 1:
        return entry
    profile = entry.profile.model_copy(update={"draft": next(iter(model.drafts))})
    return entry.model_copy(update={"profile": profile})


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
        raise ResidentsDoNotFit(checked.problems, refusals)

    for room, shared in loads.items():
        for key, reason in loads_that_never_fit(shared, rooms[room]).items():
            for name in shared[key].names:
                _refuse(checked, name, reason)
        if room is not None:
            _refuse_displaced(checked, shared)


def _refuse_displaced(checked: Checked, loads: dict[Hashable, SharedLoad]) -> None:
    """A multi-model engine holds a model once, so a resident load keeps out its other loads.

    Two aliases of the same files are the same model to the engine.
    """
    residents = {}
    for load in loads.values():
        if load.resident:
            served = checked.names[load.names[0]]
            residents.setdefault(served.real_model, (served.alias, load))
    for load in loads.values():
        for name in load.names:
            if name not in checked.names:
                continue  # already refused
            served = checked.names[name]
            alias, resident = residents.get(served.real_model, (None, load))
            if resident is load:
                continue
            what = "load settings differ" if alias == served.alias else "alias differs"
            than = "those" if alias == served.alias else "that"
            _refuse(
                checked,
                name,
                f"its {what} from {than} of {'/'.join(resident.names)}, which is resident, and "
                "this engine cannot hold one model twice",
            )


def switching(checked: Checked) -> dict[str, list[str]]:
    """The workloads that would switch one model of a multi-model engine back and forth, each with
    the others: such an engine holds a model once, and they need it with other load settings or
    under another alias."""
    by_model: dict[Hashable, list[Resolved]] = {}
    for name in checked.file.workloads:
        served = checked.names.get(name)
        if served is not None and isinstance(checked.config.engines[served.engine], OmlxEngine):
            by_model.setdefault((served.engine, served.real_model), []).append(served)
    found = {}
    for sharing in by_model.values():
        keys = {one.name: one.load_key(checked.config.engines[one.engine]) for one in sharing}
        for name, key in keys.items():
            if others := [other for other in keys if keys[other] != key]:
                found[name] = others
    return found


def _refuse(checked: Checked, name: str, reason: str) -> None:
    del checked.names[name]
    checked.rejected[name] = [reason]
    section = "workloads" if name in checked.file.workloads else "models"
    checked.problems.append(Problem(place(FILE_NAME, section, name), reason))
