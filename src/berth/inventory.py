"""The catalog's inventory: its form, and the last usable one on disk.

A snapshot is used whole or not at all: one entry that Berth cannot read makes all of it bad, so
that a partial answer never replaces a good one. The form is in docs/hook-contract.md. The file is
Berth's own; no model file is looked at here.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints
from pydantic import model_validator as validator

from berth.problems import ConfigError
from berth.profile import Name
from berth.units import MIB
from berth.workloads_file import parse, replace_file

MODEL, PROJECTOR, DRAFT, PLE, CODEC = "model", "mmproj", "draft", "ple", "codec"


@dataclass(frozen=True)
class NeededRole:
    """What Berth knows of a file that a model always needs beside its own. Each is one GGUF file
    of a GGUF model."""

    called: str
    """In a reason, for people."""
    only_on: tuple[str, ...] | None = None
    """The engine types that can be given it. None: no engine is ruled out for it."""


NEEDED_ROLES = {
    PROJECTOR: NeededRole("projector"),
    PLE: NeededRole("per-layer embedding table", only_on=("llama-server",)),
    CODEC: NeededRole("codec", only_on=("crispasr",)),
}
ROLES = (MODEL, *NEEDED_ROLES, DRAFT)
"""The roles of files that Berth can give to an engine, as the catalog names them. Berth tells the
catalog these with each question."""


class InventoryProblem(Exception):
    """Why an inventory cannot be used. The message is for the operator."""


def _serving_path(value: Any) -> Path:
    """Checked as text only. The file is the catalog's, and an engine opens it."""
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError("must be a path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\\\"):
        raise ValueError("must be an absolute path on this host, without ..")
    return path


_MOST_TOKENS = 1 << 30
"""Some models say a number with 30 digits, which means that nobody has set one."""


def _length(value: Any) -> int | None:
    """A hint only, so what cannot be a length counts as not given and costs nothing else."""
    return value if type(value) is int and 0 < value <= _MOST_TOKENS else None


_MOST_PER_TOKEN = 16 * MIB
"""The largest models take below 1 MiB for a token."""


def _per_token(value: Any) -> int | None:
    """A hint only, as a length is."""
    return value if type(value) is int and 0 < value <= _MOST_PER_TOKEN else None


def _some_bytes(value: Any) -> int | None:
    """A hint only, as a length is. Without it the whole size counts."""
    return value if type(value) is int and value > 0 else None


ServingPath = Annotated[Path, BeforeValidator(_serving_path)]
ContextLength = Annotated[int | None, BeforeValidator(_length)]
BytesPerToken = Annotated[int | None, BeforeValidator(_per_token)]
OnDemandBytes = Annotated[int | None, BeforeValidator(_some_bytes)]
Revision = Annotated[str, StringConstraints(min_length=1, max_length=1000)]
Bytes = Annotated[int, Field(ge=0)]
Word = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+$", max_length=64)]


class Answer(BaseModel):
    """What the catalog sends. It may hold more than Berth knows, which is ignored."""

    model_config = ConfigDict(
        extra="ignore",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def read_answer[T: Answer](data: bytes, form: type[T], hook: str) -> T:
    """Raises ConfigError. Its text can go to a client, so it repeats no name that only the catalog
    has put there: where a role belongs there could be a path."""
    names = {name for one in Answer.__subclasses__() for name in one.model_fields}
    return parse(data, form, hook, names | {*ROLES})


class Dependency(Answer):
    alias: Name
    revision: Revision
    role: Word
    bytes: Bytes
    on_demand_bytes: OnDemandBytes = None
    """As a model's."""


class CatalogDraft(Answer):
    alias: Name
    revision: Revision
    engines: list[str]
    incompatible_engines: list[str] = []
    """As a model's, set for this draft."""
    bytes: Bytes
    on_demand_bytes: OnDemandBytes = None
    """As a model's."""
    context_bytes_per_token: BytesPerToken = None
    """As a model's. It comes on top of that."""
    on_serving_tier: bool
    file: ServingPath | None = None

    @validator(mode="after")
    def _complete(self) -> Self:
        if self.on_serving_tier and self.file is None:
            raise ValueError("is on the serving tier and has no file")
        return self


class CatalogModel(Answer):
    alias: Name
    revision: Revision
    format: Word
    """Berth serves some of them only."""
    engines: list[str]
    """The engine types it is expected to work with, partly the catalog's guess. Empty: unknown."""
    suggested_engines: list[str] = []
    """Those of them that the user chose in the catalog. An older catalog does not send it."""
    incompatible_engines: list[str] = []
    """The engine types the user set to Denied in the catalog, so none of them is in
    `engines`. An older catalog does not send it."""
    bytes: Bytes
    """0 when the catalog does not know."""
    on_demand_bytes: OnDemandBytes = None
    """How many of them are a table that `llama-server` can read from the file when it needs it.
    None when there is none, or the catalog does not say. Above `bytes` it cannot be right."""
    context_length: ContextLength = None
    """The most tokens the model was made for, prompt and answer together, not what an engine or
    this host can give. None when the catalog does not say."""
    context_bytes_per_token: BytesPerToken = None
    """What one more token of one request takes in memory, with 16-bit values. It may be too high,
    as for a model with a sliding window. None when the catalog does not say, or says something
    that cannot be."""
    on_serving_tier: bool
    files: dict[Word, ServingPath] = {}
    dependencies: list[Dependency]
    drafts: list[CatalogDraft]

    @validator(mode="after")
    def _complete(self) -> Self:
        roles = [MODEL, *(one.role for one in self.dependencies)]
        if self.on_serving_tier and any(role not in self.files for role in roles):
            raise ValueError("is on the serving tier and files does not have every role")
        _once((draft.alias for draft in self.drafts), "draft")
        return self

    def draft(self, alias: str) -> CatalogDraft | None:
        return next((draft for draft in self.drafts if draft.alias == alias), None)


class _Snapshot(Answer):
    generated_at: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    models: list[CatalogModel]

    @validator(mode="after")
    def _aliases(self) -> Self:
        _once((model.alias for model in self.models), "model")
        return self


def _once(aliases: Iterable[str], what: str) -> None:
    seen = set()
    for alias in aliases:
        if alias in seen:
            raise ValueError(f"lists the {what} {alias} twice")
        seen.add(alias)


@dataclass(frozen=True)
class Inventory:
    generated_at: str
    """As the catalog wrote it. Only shown."""
    models: Mapping[str, CatalogModel] = field(default_factory=dict)

    def revisions_with_a_path(self, alias: str) -> set[str]:
        """Of this alias's files, wherever they are listed: as a model, as what one always needs, or
        as a draft that matches one, chosen or not."""
        found = set()
        for model in self.models.values():
            if model.on_serving_tier:
                parts = [model, *model.dependencies]
                found |= {part.revision for part in parts if part.alias == alias}
            draft = model.draft(alias)
            if draft is not None and draft.on_serving_tier:
                found.add(draft.revision)
        return found


def read_inventory(data: bytes) -> Inventory:
    """Raises InventoryProblem."""
    try:
        snapshot = read_answer(data, _Snapshot, "inventory")
    except ConfigError as error:
        more = f" (and {len(error.problems) - 1} more)" if len(error.problems) > 1 else ""
        raise InventoryProblem(f"{error.problems[0]}{more}") from None
    return Inventory(snapshot.generated_at, {model.alias: model for model in snapshot.models})


FILE_NAME = "inventory.json"
"""In the data folder: the last inventory that Berth used."""


def read_cache(path: Path) -> Inventory | None:
    """The last usable inventory, or None when there is none yet. Raises InventoryProblem."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise InventoryProblem(f"cannot be read: {error.strerror}") from None
    return read_inventory(data)


def write_cache(path: Path, inventory: Inventory) -> None:
    """In the form of the catalog's answer. Raises OSError."""
    models = [
        model.model_dump(mode="json", exclude_none=True) for model in inventory.models.values()
    ]
    content = {"generated_at": inventory.generated_at, "models": models}
    replace_file(path, json.dumps(content, indent=2) + "\n")
