"""The models and workloads file: `workloads.json` in the data folder. See docs/configuration.md.

Reading and writing it touches this one file and nothing else.
"""

import hashlib
import json
import os
import time
from collections.abc import Container
from pathlib import Path
from typing import Any, Literal, NoReturn

from pydantic import BaseModel, ValidationError

from berth.host_config import AbsolutePath, EngineName, ModelFormat
from berth.problems import ConfigError, Problem, from_validation
from berth.profile import EngineProfile, Name, Strict

FILE_NAME = "workloads.json"


class ModelFiles(Strict):
    """One path per file role."""

    model: AbsolutePath
    projector: AbsolutePath | None = None
    codec: AbsolutePath | None = None


class RegisteredModel(Strict):
    format: ModelFormat
    files: ModelFiles
    drafts: dict[Name, AbsolutePath] = {}


class ModelDefault(Strict):
    engine: EngineName | None = None
    profile: EngineProfile = EngineProfile()


class Workload(Strict):
    alias: Name
    engine: EngineName | None = None
    profile: EngineProfile = EngineProfile()


class WorkloadsFile(Strict):
    version: Literal[1]
    models: dict[Name, RegisteredModel] = {}
    model_defaults: dict[Name, ModelDefault] = {}
    workloads: dict[Name, Workload] = {}


class _NotAccepted(ValueError):
    pass


class _Twice(_NotAccepted):
    """The message is the name."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        names = [name for name, _ in pairs]
        twice = next(name for name in names if names.count(name) > 1)
        raise _Twice(twice)
    return result


def _constant(text: str) -> NoReturn:
    raise _NotAccepted(f"has {text}, which is not a JSON number")


def read_workloads_file(path: Path) -> WorkloadsFile:
    """Read and check the file's form, or raise ConfigError with every problem found.

    Whether each name can be served is decided later, against the host config.
    """
    try:
        return parse(path.read_bytes(), WorkloadsFile, path.name)
    except FileNotFoundError:
        reason = "not found in data_dir. Create it as described in docs/configuration.md"
    except OSError as error:
        reason = f"cannot be read: {error.strerror}"
    raise ConfigError([Problem(path.name, reason)])


def parse[T: BaseModel](
    data: bytes, form: type[T], where: str, names: Container[str] | None = None
) -> T:
    """JSON text as one of the classes above, or ConfigError with every problem found.

    With `names`, the problems repeat no other name from the text. Without, the text is of the
    person who reads them.
    """
    try:
        return form.model_validate(read_json(data, where, names))
    except ValidationError as error:
        raise ConfigError(from_validation(where, error, names)) from None


def read_json(data: bytes, where: str, names: Container[str] | None = None) -> Any:
    """The same for its first half: JSON text of any form."""
    try:
        return json.loads(
            data.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_constant
        )
    except UnicodeDecodeError:
        reason = "is not UTF-8 text"
    except json.JSONDecodeError as error:
        reason = f"is not valid JSON at line {error.lineno}, column {error.colno}: {error.msg}"
    except _Twice as error:
        name = f'"{error}"' if names is None or str(error) in names else "a name"
        reason = f"has {name} twice in one group"
    except _NotAccepted as error:
        reason = str(error)
    except (ValueError, RecursionError):  # such as a number with thousands of digits
        reason = "is not valid JSON"
    raise ConfigError([Problem(where, reason)])


def written(entry: BaseModel) -> dict[str, Any]:
    """As it is in the file, without the settings that are left out."""
    return entry.model_dump(mode="json", exclude_none=True)


def version_of(file: WorkloadsFile) -> str:
    """Two files with the same entries have the same version, whoever wrote them and when."""
    return hashlib.sha256(json.dumps(written(file), sort_keys=True).encode()).hexdigest()[:16]


def write_workloads_file(path: Path, file: WorkloadsFile) -> None:
    replace_file(path, json.dumps(written(file), indent=2) + "\n")


def replace_file(path: Path, text: str, *, private: bool = False) -> None:
    """Replaces the file in one step, so that a crash leaves the old one or the new one. Only
    Berth's account can read a `private` one. On Windows that is up to the folder."""
    new = path.with_name(path.name + ".new")
    if private:
        new.unlink(missing_ok=True)  # one that a crash has left keeps the rights it has

    def opened(name: str, flags: int) -> int:
        return os.open(name, flags, 0o600 if private else 0o666)

    with open(new, "w", encoding="utf-8", newline="\n", opener=opened) as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    for wait_s in (0.05, 0.2, 0.5, None):
        try:
            return os.replace(new, path)
        except PermissionError:
            # On Windows, while another program such as a backup has the file open.
            if wait_s is None:
                raise
            time.sleep(wait_s)
