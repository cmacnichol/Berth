"""Read and replace the top-level `model` field of a JSON request, leaving every other byte as is.

Parsing the body and writing it again would change numbers, spacing and escapes that belong to the
client and the engine, so the field is found by position and only its value is replaced.

For the one thing that is refused in a request for images, video or sound, all its names are looked
at too.
"""

import json
import re
from dataclasses import dataclass
from json.decoder import scanstring
from typing import Any

_SPACE = re.compile(r"[ \t\r\n]*")

ADAPTER_FILES = ("lora_path", "lora_paths")
"""With these, `mlx-serve` opens files on its own disk that the client names."""
NO_ADAPTERS = "the request names adapter files, which Berth does not pass on to an engine"


class BadRequestBody(ValueError):
    """Why Berth cannot use the body. The message never quotes the body."""


def _refuse_adapters(pairs: list[tuple[str, Any]]) -> None:
    if any(_names_adapters(name) for name, _ in pairs):
        raise BadRequestBody(NO_ADAPTERS)


def _names_adapters(name: str) -> bool:
    """The engine finds the names by searching the text of the body for them in quotes, so to it a
    longer name that ends with a quote and one of them is the same."""
    return name.rpartition('"')[2] in ADAPTER_FILES


# Values other than `model` are only skipped over, so numbers are not converted.
_SKIP = json.JSONDecoder(parse_int=str, parse_float=str)
_LOOK_FOR_ADAPTERS = json.JSONDecoder(
    parse_int=str, parse_float=str, object_pairs_hook=_refuse_adapters
)


@dataclass(frozen=True, slots=True)
class ModelField:
    """Where the `model` value is in a request body. `start` and `end` are byte positions."""

    name: str
    start: int
    end: int

    def replace(self, body: bytes, name: str) -> bytes:
        return body[: self.start] + json.dumps(name).encode() + body[self.end :]


def find_model(body: bytes, *, adapters: bool = True) -> ModelField:
    """Raises BadRequestBody, without `adapters` also when a name at any depth is one of
    ADAPTER_FILES."""
    try:
        return _find(body, adapters)
    except BadRequestBody:
        raise
    except (ValueError, IndexError, StopIteration, RecursionError):
        # `from None`: the original error can hold the body.
        raise BadRequestBody("the request body is not a JSON object") from None


def _find(body: bytes, adapters: bool) -> ModelField:
    values = _SKIP if adapters else _LOOK_FOR_ADAPTERS
    text = body.decode("utf-8")
    found: tuple[str, int, int] | None = None
    at = _skip_space(text, _expect(text, _skip_space(text, 0), "{"))
    if text[at] == "}":
        at += 1
    else:
        while True:
            key, at = scanstring(text, _expect(text, at, '"'))
            start = _expect(text, _skip_space(text, at), ":")
            start = _skip_space(text, start)
            value, end = values.raw_decode(text, start)
            if not adapters and _names_adapters(key):
                raise BadRequestBody(NO_ADAPTERS)
            if key == "model":
                if found is not None:
                    # Berth would route on one and the engine might read the other.
                    raise BadRequestBody("the request body has more than one 'model' field")
                if text[start] != '"' or not value:
                    raise BadRequestBody("'model' must be a non-empty string")
                found = value, start, end
            at = _skip_space(text, end)
            if text[at] == "}":
                at += 1
                break
            at = _skip_space(text, _expect(text, at, ","))
    if _skip_space(text, at) != len(text):
        raise ValueError("data after the object")
    if found is None:
        raise BadRequestBody("the request body has no 'model' field")
    name, start, end = found
    first = len(text[:start].encode())
    return ModelField(name, first, first + len(text[start:end].encode()))


def _skip_space(text: str, at: int) -> int:
    match = _SPACE.match(text, at)
    assert match is not None  # the pattern matches the empty string
    return match.end()


def _expect(text: str, at: int, char: str) -> int:
    if text[at] != char:
        raise ValueError(f"expected {char}")
    return at + 1
