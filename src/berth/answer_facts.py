"""What an answer says about itself: its token counts, whether it is an error, and whether it has
said its last word. `berth.forward` adds how far it came. No I/O here.

`berth.answer_model` scans every answer as JSON for the client's model name, and hands on the few
fields that matter here. So text that only looks like one of them never gets here, and nothing of an
answer is kept but numbers and two marks. Which counts are read, and why: docs/design.md, "Usage
totals".
"""

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

MODEL, USAGE, TIMINGS, ERROR, TYPE = (
    b'"model"',
    b'"usage"',
    b'"timings"',
    b'"error"',
    b'"type"',
)
"""Names as they stand in JSON."""

RESPONSES_PATH = "/v1/responses"

Timings = Literal["llama-server", "mlx-serve"]
"""Whose way of counting the `timings` in a stream have."""

VIDEO_PATH = "/v1/video/generations"
SPEECH_PATH = "/v1/audio/speech"
TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
_MAX_BYTES = 64 * 1024
"""Of a `usage` or `timings`. They take a few hundred. A longer one is not read."""
_MAX_COUNT = 1_000_000_000
"""Of tokens in one answer. A larger number is a mistake, and would not fit into the totals."""
_CACHED = "cached_tokens in the details"
_COUNTS = {
    *("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens"),
    "n_prompt_tokens",
    *("prompt_n", "cache_n", "cached_n", "predicted_n"),
}
_NULL = b"null"
_LAST_EVENTS = (b'"response.completed"', b'"response.incomplete"', b'"transcript.text.done"')
"""Of a stream of `/v1/responses`, whose third, `response.failed`, brings an error, and of one of
`/v1/audio/transcriptions`, which has no `[DONE]`."""

# Events that are no output, whenever they come. An engine sends them while it still reads the
# prompt. `llama-server`: its progress, when the request asks for that, and the first two of
# `/v1/responses`. oMLX: those too, chunks with empty text, at once and every 10 s, and a chat chunk
# with a role and nothing else. Text in an answer cannot look like these, because JSON escapes its
# quotes.
NO_OUTPUT = re.compile(
    rb'"prompt_progress"\s*:|"type"\s*:\s*"response\.(?:created|in_progress)"'
    rb'|"delta"\s*:\s*\{\s*"role"\s*:\s*"assistant"\s*,\s*"content"\s*:\s*""\s*\}'
    rb'\s*,\s*"finish_reason"\s*:\s*null'
    rb'|"delta"\s*:\s*\{\s*"role"\s*:\s*"assistant"\s*\}'
    rb'|"text"\s*:\s*""\s*,\s*"logprobs"\s*:\s*null\s*,\s*"finish_reason"\s*:\s*null'
)


def is_output(line: bytes) -> bool:
    """Whether this whole line of an event stream brings output."""
    return line.startswith(b"data:") and not NO_OUTPUT.search(line)


@dataclass(frozen=True, slots=True)
class Tokens:
    input: int
    cached: int
    """A part of `input`."""
    output: int


class AnswerFacts:
    """Of one answer. The last counts in it are the ones that hold: an engine can send them with
    every event, each time for the whole answer so far."""

    def __init__(self, path: str, timings: Timings | None = None) -> None:
        """`path` is the endpoint's. `timings` says how to read those of a stream without `usage`,
        and None that they are not to be read."""
        self.error = False
        """The answer is an error, or has one in it, whatever its status."""
        self.had_output = False
        """A stream had output before any error. An error looks like output until its event is read,
        and both can come in one piece."""
        self.finished = False
        """A stream has said that nothing more follows."""
        self.broken = False
        """The engine did not answer, gave an error status or stopped in the middle."""
        self.whole_sent = False
        """All of the answer has gone to the client. A client may leave right after the last event
        of a stream, before the engine has closed it."""
        self.too_long: int | None = None
        """The tokens of a prompt that `llama-server` has refused because its context is shorter."""
        self._path = path
        self._timings = timings
        self._usage: dict[str, int] = {}
        self._timed: dict[str, int] = {}

    @property
    def passed_on(self) -> bool:
        """The answer has no name of a model in it, and goes to the client as it comes. A video can
        be a gigabyte in one event, and speech is a sound that a client may play while it comes."""
        return self._path in (VIDEO_PATH, SPEECH_PATH)

    @property
    def of_a_transcription(self) -> bool:
        """The answer can be plain text."""
        return self._path == TRANSCRIPTIONS_PATH

    def add(self, name: bytes, value: bytes | bytearray, streamed: bool) -> None:
        """One field directly in the answer or in an event of it, or directly in the `response` of
        one. `value` is as it stands there."""
        if name == ERROR:
            self.error = self.error or value != _NULL
            self.too_long = _counts(value).get("n_prompt_tokens", self.too_long)
        elif name == TYPE:
            self.error = self.error or value == ERROR
            self.finished = self.finished or (streamed and value in _LAST_EVENTS)
        elif name == USAGE:
            self._usage |= _counts(value)
        elif name == TIMINGS and streamed and self._timings is not None:
            self._timed |= _counts(value)

    def last_event(self) -> None:
        """The stream has sent its `[DONE]`."""
        self.finished = True

    @property
    def is_bad(self) -> bool:
        """Something is wrong with what has come so far."""
        return self.error or self.broken

    @property
    def tokens(self) -> Tokens | None:
        """None when the answer has not given them. Without the cached count that is 0."""
        return self._from_usage() or self._from_timings()

    def _from_usage(self) -> Tokens | None:
        given = self._usage
        if self._path == RESPONSES_PATH:
            return _tokens(
                given.get("input_tokens"), given.get(_CACHED), given.get("output_tokens")
            )
        read = given.get("prompt_tokens")
        if self._path == "/v1/embeddings":
            return _tokens(read, 0, 0)
        if self._path == "/v1/rerank":
            return _tokens(given.get("total_tokens") if read is None else read, 0, 0)
        return _tokens(read, given.get(_CACHED), given.get("completion_tokens"))

    def _from_timings(self) -> Tokens | None:
        given = self._timed
        read, wrote = given.get("prompt_n"), given.get("predicted_n")
        if self._timings == "llama-server":
            # It leaves the cached part out of `prompt_n`.
            cached = given.get("cache_n", 0)
            return _tokens(None if read is None else read + cached, cached, wrote)
        return _tokens(read, given.get("cached_n"), wrote)


def _tokens(read: int | None, cached: int | None, wrote: int | None) -> Tokens | None:
    return None if read is None or wrote is None else Tokens(read, cached or 0, wrote)


def _counts(value: bytes | bytearray) -> dict[str, int]:
    """The counts in this object that matter here, and the one in its details."""
    if len(value) > _MAX_BYTES:
        return {}
    try:
        given = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(given, dict):
        return {}
    found = {name: given[name] for name in _COUNTS & given.keys() if _is_count(given[name])}
    for name in ("prompt_tokens_details", "input_tokens_details"):
        details: Any = given.get(name)
        if isinstance(details, dict) and _is_count(details.get("cached_tokens")):
            found[_CACHED] = details["cached_tokens"]
    return found


def _is_count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_COUNT
