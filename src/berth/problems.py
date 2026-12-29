"""Problems found in Berth's files, worded for the person who edits them.

A message never repeats a value that could be a secret or an engine command: the setting's
place in the file is enough to find it.
"""

from collections.abc import Container, Iterable
from dataclasses import dataclass
from itertools import takewhile

from pydantic import ValidationError

ENGINE_TYPES = ("llama-server", "mlx-serve", "omlx", "basalt", "splash", "rapid-mlx")
ONLY_WHERE_CONFIGURED = frozenset({"basalt", "splash", "rapid-mlx"})
"""The types whose models no other type takes over: a model that the catalog lists for these only
is unavailable on a host without such an engine."""


@dataclass(frozen=True)
class Problem:
    where: str
    """The file and the setting in it, such as `workloads.json: workloads.coding`."""
    reason: str

    def __str__(self) -> str:
        return f"{self.where}: {self.reason}"


class ConfigError(Exception):
    """The files cannot be used at all. Holds every problem found, not only the first."""

    def __init__(self, problems: Iterable[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__("\n".join(str(problem) for problem in self.problems))


def place(file: str, *parts: str | int) -> str:
    """`place("berth.yml", "models", "folders", 0)` is `berth.yml: models.folders[0]`."""
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        else:
            path += f".{part}" if path else part
    return f"{file}: {path}" if path else file


def from_validation(
    file: str, error: ValidationError, names: Container[str] | None = None
) -> list[Problem]:
    """With `names`, a place ends before the first name that is not one of them."""
    problems = []
    for detail in error.errors(include_url=False, include_input=False):
        parts = list(detail["loc"])
        # Pydantic puts the chosen engine type into the path; it is not in the file.
        if len(parts) > 2 and parts[0] == "engines" and parts[2] in ENGINE_TYPES:
            del parts[2]
        # It marks a bad key, as opposed to a bad value, this way.
        if parts and parts[-1] == "[key]":
            parts.pop()
        if names is not None:
            parts = list(takewhile(lambda part: isinstance(part, int) or part in names, parts))
        problems.append(Problem(place(file, *parts), _reason(detail)))
    return problems


def _reason(detail: dict) -> str:
    match detail["type"]:
        case "missing":
            return "is required"
        case "extra_forbidden":
            return "is not a known setting"
        case "value_error":
            return str(detail["ctx"]["error"])
        case "union_tag_not_found":
            return f"type is required: {_either(ENGINE_TYPES)}"
        case "union_tag_invalid":
            return f"type must be {_either(ENGINE_TYPES)}; Berth cannot run other engines yet"
        case "model_type" | "model_attributes_type" | "dict_type":
            return "must be a group of named settings"
    message = detail["msg"]
    return message[0].lower() + message[1:]


def _either(names: tuple[str, ...]) -> str:
    return f"{', '.join(names[:-1])} or {names[-1]}"
