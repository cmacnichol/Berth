"""Read and replace the top-level `model` field of a JSON request, leaving every other byte as is.

Parsing the body and writing it again would change numbers, spacing and escapes that belong to the
client and the engine, so the field is found by position and only its value is replaced.
"""

import json
import re
from dataclasses import dataclass
from json.decoder import scanstring

_SPACE = re.compile(r"[ \t\r\n]*")
# Values other than `model` are only skipped over, so numbers are not converted.
_SKIP = json.JSONDecoder(parse_int=str, parse_float=str)


class BadRequestBody(ValueError):
    """The body has no usable `model` field. The message never quotes the body."""


@dataclass(frozen=True, slots=True)
class ModelField:
    """Where the `model` value is in a request body. `start` and `end` are byte positions."""

    name: str
    start: int
    end: int

    def replace(self, body: bytes, name: str) -> bytes:
        return body[: self.start] + json.dumps(name).encode() + body[self.end :]


def find_model(body: bytes) -> ModelField:
    try:
        return _find(body)
    except BadRequestBody:
        raise
    except (ValueError, IndexError, StopIteration, RecursionError):
        # `from None`: the original error can hold the body.
        raise BadRequestBody("the request body is not a JSON object") from None


def _find(body: bytes) -> ModelField:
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
            value, end = _SKIP.raw_decode(text, start)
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
