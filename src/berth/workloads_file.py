"""The models and workloads file: `workloads.json` in the data folder. See docs/configuration.md.

Reading it opens this one file and nothing else. Writing it is build step 2.
"""

import json
from pathlib import Path
from typing import Any, Literal, NoReturn

from pydantic import ValidationError

from berth.host_config import AbsolutePath, EngineName, ModelFormat
from berth.problems import ConfigError, Problem, from_validation
from berth.profile import EngineProfile, Name, Strict

FILE_NAME = "workloads.json"


class ModelFiles(Strict):
    """One path per file role."""

    model: AbsolutePath
    projector: AbsolutePath | None = None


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


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        names = [name for name, _ in pairs]
        twice = next(name for name in names if names.count(name) > 1)
        raise _NotAccepted(f'has "{twice}" twice in one group')
    return result


def _constant(text: str) -> NoReturn:
    raise _NotAccepted(f"has {text}, which is not a JSON number")


def read_workloads_file(path: Path) -> WorkloadsFile:
    """Read and check the file's form, or raise ConfigError with every problem found.

    Whether each name can be served is decided later, against the host config.
    """
    file = path.name
    try:
        data = json.loads(
            path.read_text(encoding="utf-8-sig"),
            object_pairs_hook=_object,
            parse_constant=_constant,
        )
        return WorkloadsFile.model_validate(data)
    except FileNotFoundError:
        reason = "not found in data_dir. Create it as described in docs/configuration.md"
    except OSError as error:
        reason = f"cannot be read: {error.strerror}"
    except UnicodeDecodeError:
        reason = "is not UTF-8 text"
    except json.JSONDecodeError as error:
        reason = f"is not valid JSON at line {error.lineno}, column {error.colno}: {error.msg}"
    except _NotAccepted as error:
        reason = str(error)
    except ValidationError as error:
        raise ConfigError(from_validation(file, error)) from None
    except (ValueError, RecursionError):  # such as a number with thousands of digits
        reason = "is not valid JSON"
    raise ConfigError([Problem(file, reason)])
