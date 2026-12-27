"""A chat answer that is streamed token by token and ends with the number of tokens, as the three
real engines send it to a client that asks for `stream_options.include_usage`. Berth's measurement
is such a client. The fake engines answer everybody else shorter, and without a number.
"""

import json
import time
from collections.abc import Iterator
from typing import Any

SPEEDS = "20000,1000"
"""Tokens per second: how fast the prompt is read, and how fast the answer is made."""
SLOW = "4000,250"
"""An answer of a second, so that a few milliseconds do not count."""
SECRET = "PRIVATE-ANSWER"
"""Every token of the answer. It may turn up nowhere in Berth."""


def wants_usage(request: dict[str, Any]) -> bool:
    options = request.get("stream_options") or {}
    return bool(request.get("stream") and options.get("include_usage"))


def prompt_tokens(request: dict[str, Any]) -> int:
    """A word is a token here."""
    return sum(len(message["content"].split()) for message in request["messages"])


def answer(request: dict[str, Any], speeds: str = SPEEDS) -> Iterator[tuple[float, bytes]]:
    """The pieces, each with the time it is due, in seconds after the request. What is late is sent
    at once, so the speed is right although a computer cannot sleep for a millisecond."""
    reads, makes = map(float, speeds.split(","))
    prompt, tokens = prompt_tokens(request), request["max_tokens"]
    due = prompt / reads
    for number in range(tokens):
        due = prompt / reads + number / makes
        yield due, _event({"content": f"{SECRET} "})
    yield due, _event({}, "length")
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": tokens,
        "total_tokens": prompt + tokens,
        "prompt_tokens_details": {"cached_tokens": 0},
    }
    yield due, _data({"id": "chatcmpl-1", "choices": [], "usage": usage}) + b"data: [DONE]\n\n"


def wait_until(moment: float) -> None:
    """By `time.perf_counter`. In short steps, because a system may end a long sleep later than a
    short one: on GitHub's macOS the first token came up to 0.13 s late, but not the last one."""
    while (left := moment - time.perf_counter()) > 0:
        time.sleep(min(left, 0.005))


def _event(delta: dict[str, str], reason: str | None = None) -> bytes:
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    return _data({"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [choice]})


def _data(said: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(said, separators=(",", ":")).encode() + b"\n\n"
