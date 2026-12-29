"""Reads the streamed answer of `mlx-serve` with a video, piece by piece. For `berth videos`.

The last event holds all pictures and the sound as base64, up to about 1.1 GB in one line, so it is
never held: what has come of it is decoded and given on.
"""

import binascii
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal

_LONGEST_TEXT = 65_536
"""Of a line, the pictures and the sound left out."""
_LONG_VALUE = re.compile(rb'"(data|audio_data)"\s*:\s*"')
_LONGEST_NAME = 32
"""More than the match above has, so that one cut in two is found."""


class BadAnswer(Exception):
    """The answer is not what `mlx-serve` 26.12.6 sends. Says why, without anything from it."""


class EngineError(Exception):
    """The engine's own message."""


@dataclass(frozen=True)
class Progress:
    step: int
    total: int


@dataclass(frozen=True)
class Shape:
    """Comes before the pictures."""

    width: int
    height: int
    frames: int
    fps: int

    @property
    def size(self) -> int:
        """How many bytes the pictures have together."""
        return self.width * self.height * 3 * self.frames


@dataclass(frozen=True)
class Sound:
    """Comes before the sound, and after the last picture."""

    rate: int
    channels: int


@dataclass(frozen=True)
class Data:
    """A piece of the pictures (RGB, 8 bits each), or of the sound (16 bits, little-endian)."""

    of: Literal["pictures", "sound"]
    bytes: bytes


class Complete:
    """The last event is over."""


type Part = Progress | Shape | Sound | Data | Complete


class AnswerReader:
    def __init__(self) -> None:
        self._line = bytearray()
        """What has come of the line, with nothing between the quotes of a long value."""
        self._searched = 0
        self._value: Literal["pictures", "sound"] | None = None
        """The long value that is being read."""
        self._rest = b""
        """The end of what came of it, too short to be decoded."""

    def feed(self, piece: bytes) -> Iterator[Part]:
        """Raises BadAnswer and EngineError."""
        while piece:
            if self._value is not None:
                text, quote, after = piece.partition(b'"')
                if data := self._decoded(text, last=bool(quote)):
                    yield Data(self._value, data)
                if quote:
                    self._value = None
                piece = quote + after
                continue
            self._line += piece
            piece = b""
            end = self._line.find(b"\n", self._searched)
            found = _LONG_VALUE.search(self._line, self._searched)
            if found is not None and (end < 0 or found.start() < end):
                piece = bytes(self._line[found.end() :])
                del self._line[found.end() :]
                self._searched = len(self._line)
                self._value = "pictures" if found[1] == b"data" else "sound"
                yield self._announced(self._value)
            elif end >= 0:
                piece = bytes(self._line[end + 1 :])
                line = bytes(self._line[:end])
                self._line.clear()
                self._searched = 0
                yield from _event(line)
            else:
                self._searched = max(self._searched, len(self._line) - _LONGEST_NAME)
                if len(self._line) > _LONGEST_TEXT:
                    raise BadAnswer("a line of it is too long")

    def _decoded(self, text: bytes, last: bool) -> bytes:
        text = self._rest + text
        whole = len(text) - len(text) % 4
        self._rest = text[whole:]
        if last and self._rest:
            raise BadAnswer("its pictures or sound are not base64")
        try:
            return binascii.a2b_base64(text[:whole], strict_mode=True)
        except binascii.Error:
            raise BadAnswer("its pictures or sound are not base64") from None

    def _announced(self, value: Literal["pictures", "sound"]) -> Shape | Sound:
        """What the line says before a long value."""
        said = _parsed(bytes(self._line) + b'"}')
        if said.get("type") != "complete":
            raise BadAnswer("it has pictures or sound in an event that is not the last")
        if value == "sound":
            if said.get("audio_format") != "pcm_s16le":
                raise BadAnswer("its sound has an unknown form")
            return Sound(_number(said, "audio_sample_rate"), _number(said, "audio_channels"))
        if said.get("format") != "rgb8":
            raise BadAnswer("its pictures have an unknown form")
        return Shape(*(_number(said, name) for name in ("width", "height", "frames", "fps")))


def _event(line: bytes) -> Iterator[Part]:
    line = line.strip()
    if not line.startswith(b"data:"):
        return  # an empty line or a comment
    said = _parsed(line)
    match said.get("type"):
        case "complete":
            yield Complete()
        case "error":
            raise EngineError(message_of(said) or "The engine could not make the video.")
        case "progress":
            step, total = said.get("step"), said.get("total")
            if isinstance(step, int) and isinstance(total, int) and 0 <= step <= total > 0:
                yield Progress(step, total)


def message_of(said: dict[str, Any]) -> str | None:
    """The message in an error, of the engine or of Berth."""
    error = said.get("error")
    message = error.get("message") if isinstance(error, dict) else said.get("message")
    return message if isinstance(message, str) and message else None


def _parsed(line: bytes) -> dict[str, Any]:
    try:
        said = json.loads(line.removeprefix(b"data:"))
    except ValueError:  # UnicodeDecodeError is one
        said = None
    if not isinstance(said, dict):
        raise BadAnswer("an event of it cannot be read")
    return said


def _number(said: dict[str, Any], name: str) -> int:
    value = said.get(name)
    if not isinstance(value, int) or not 0 < value < 1_000_000:
        raise BadAnswer(f"its {name} is missing or no number")
    return value
