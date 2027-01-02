"""What is read of an answer beside the model's name, through the readers that `forward` uses. That
the answer itself stays as it is: tests/test_answer_model.py."""

import json
import random
from typing import Any

import pytest

from berth.answer_facts import AnswerFacts, Timings, Tokens
from berth.answer_model import StreamedAnswer, WholeAnswer

CHAT = "/v1/chat/completions"
COMPLETIONS = "/v1/completions"
RESPONSES = "/v1/responses"
EMBEDDINGS = "/v1/embeddings"
RERANK = "/v1/rerank"

USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 20,
    "total_tokens": 120,
    "prompt_tokens_details": {"cached_tokens": 60},
}
RESPONSES_USAGE = {
    "input_tokens": 100,
    "input_tokens_details": {"cached_tokens": 60},
    "output_tokens": 20,
    "output_tokens_details": {"reasoning_tokens": 5},
    "total_tokens": 120,
}
COUNTED = Tokens(input=100, cached=60, output=20)
TEXT: dict[str, Any] = {"model": "m", "choices": [{"delta": {"content": "hi"}}]}


def of_whole(path: str, body: Any, timings: Timings | None = "llama-server") -> AnswerFacts:
    facts = AnswerFacts(path, timings)
    answer = WholeAnswer("name", facts)
    for byte in body if isinstance(body, bytes) else json.dumps(body).encode():
        answer.feed(bytes([byte]))
    answer.end()
    return facts


def events(*bodies: Any) -> bytes:
    return b"".join(
        b"data: %b\n\n" % (body if isinstance(body, bytes) else json.dumps(body).encode())
        for body in bodies
    )


def of_stream(
    path: str, *bodies: Any, timings: Timings | None = None, size: int = 1_000_000
) -> AnswerFacts:
    """Read in pieces of `size` bytes."""
    facts = AnswerFacts(path, timings)
    answer = StreamedAnswer("name", facts)
    sent = events(*bodies)
    for at in range(0, len(sent), size):
        answer.feed(sent[at : at + size])
    answer.end()
    return facts


# --- Tokens ---


@pytest.mark.parametrize(
    ("path", "body", "tokens"),
    [
        (CHAT, {"usage": USAGE}, COUNTED),
        (COMPLETIONS, {"usage": USAGE}, COUNTED),
        (RESPONSES, {"usage": RESPONSES_USAGE}, COUNTED),
        (EMBEDDINGS, {"usage": {"prompt_tokens": 7, "total_tokens": 7}}, Tokens(7, 0, 0)),
        (RERANK, {"usage": {"prompt_tokens": 7, "total_tokens": 9}}, Tokens(7, 0, 0)),
        (RERANK, {"usage": {"total_tokens": 9}}, Tokens(9, 0, 0)),
    ],
    ids=["chat", "completions", "responses", "embeddings", "rerank", "rerank of oMLX"],
)
def test_the_counts_of_an_answer_that_is_not_streamed(
    path: str, body: dict[str, Any], tokens: Tokens
) -> None:
    assert of_whole(path, {"model": "m", "data": [1, 2]} | body).tokens == tokens
    assert of_whole(path, body | {"model": "m"}).tokens == tokens


@pytest.mark.parametrize("size", [1, 7, 1_000_000])
@pytest.mark.parametrize(
    ("path", "timings", "last", "tokens"),
    [
        (CHAT, "llama-server", {"choices": [], "usage": USAGE}, COUNTED),
        (COMPLETIONS, None, {"choices": [], "usage": USAGE}, COUNTED),
        (
            RESPONSES,
            None,
            {"type": "response.completed", "response": {"model": "m", "usage": RESPONSES_USAGE}},
            COUNTED,
        ),
        (
            CHAT,
            "llama-server",  # which leaves the cached part out of `prompt_n`
            {"timings": {"prompt_n": 40, "cache_n": 60, "predicted_n": 20, "predicted_ms": 1.5}},
            COUNTED,
        ),
        (
            CHAT,
            "mlx-serve",  # which counts it in
            {"timings": {"prompt_n": 100, "cached_n": 60, "predicted_n": 20}},
            COUNTED,
        ),
    ],
    ids=["chat", "completions", "responses", "timings of llama-server", "timings of mlx-serve"],
)
def test_the_counts_of_a_stream(
    path: str, timings: Timings | None, last: Any, tokens: Tokens, size: int
) -> None:
    assert of_stream(path, TEXT, TEXT, last, timings=timings, size=size).tokens == tokens
    assert of_stream(path, last, TEXT, b"[DONE]", timings=timings, size=size).tokens == tokens


def test_the_last_counts_hold_and_are_not_added_up() -> None:
    def counted(wrote: int) -> dict[str, Any]:
        return TEXT | {"usage": USAGE | {"completion_tokens": wrote}}

    assert of_stream(CHAT, *(counted(n) for n in range(21))).tokens == COUNTED
    assert of_stream(CHAT, counted(20), TEXT | {"usage": None}).tokens == COUNTED

    def timed(wrote: int) -> dict[str, Any]:
        return TEXT | {"timings": {"prompt_n": 40, "cache_n": 60, "predicted_n": wrote}}

    every = [timed(n) for n in range(21)]
    assert of_stream(CHAT, *every, timings="llama-server").tokens == COUNTED


def test_counts_in_more_than_one_event_go_together() -> None:
    first = {"usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 60}}}
    assert of_stream(CHAT, first, TEXT, {"usage": {"completion_tokens": 20}}).tokens == COUNTED


def test_usage_goes_before_timings_whichever_comes_first() -> None:
    timed = {"timings": {"prompt_n": 1, "cache_n": 1, "predicted_n": 1}}
    for order in ([timed, {"usage": USAGE}], [{"usage": USAGE}, timed], [timed | {"usage": USAGE}]):
        assert of_stream(CHAT, *order, timings="llama-server").tokens == COUNTED


def test_without_the_cached_count_nothing_is_cached() -> None:
    usage = {"prompt_tokens": 100, "completion_tokens": 20}
    for without in ({}, {"prompt_tokens_details": None}, {"prompt_tokens_details": {}}):
        assert of_whole(CHAT, {"usage": usage | without}).tokens == Tokens(100, 0, 20)
    timed = {"timings": {"prompt_n": 100, "predicted_n": 20}}
    for engine in ("llama-server", "mlx-serve"):
        assert of_stream(CHAT, timed, timings=engine).tokens == Tokens(100, 0, 20)


def test_nothing_read_and_nothing_written_are_counts_too() -> None:
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    assert of_whole(CHAT, {"usage": usage}).tokens == Tokens(0, 0, 0)


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        [],
        "100",
        {"prompt_tokens": 100},
        {"completion_tokens": 20},
        {"input_tokens": 100, "output_tokens": 20},  # the names of another endpoint
        {"prompt_tokens": "100", "completion_tokens": 20},
        {"prompt_tokens": 100.0, "completion_tokens": 20},
        {"prompt_tokens": True, "completion_tokens": 20},
        {"prompt_tokens": -1, "completion_tokens": 20},
        {"prompt_tokens": 10**30, "completion_tokens": 20},
        USAGE | {"more": "x" * 70_000},
    ],
)
def test_counts_that_cannot_be_used_are_not_known(usage: Any) -> None:
    assert of_whole(CHAT, {"usage": usage}).tokens is None
    assert of_stream(CHAT, TEXT | {"usage": usage}).tokens is None


@pytest.mark.parametrize("body", [b"", b"[1]", b"no json", b'{"usage":', b'{"a":1}{"usage":{}}'])
def test_what_is_not_one_object_says_nothing(body: bytes) -> None:
    facts = of_whole(CHAT, body)
    assert (facts.tokens, facts.error) == (None, False)


def test_timings_are_read_only_where_they_are_known_to_be_right() -> None:
    timed = {"timings": {"prompt_n": 40, "cache_n": 60, "predicted_n": 20}}
    assert of_stream(CHAT, timed, timings=None).tokens is None
    assert of_whole(CHAT, timed).tokens is None  # not streamed, and there `usage` always is


# --- Errors, and the end ---


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "out of memory", "code": 500}},
        {"error": "out of memory"},
        {"model": "m", "choices": [], "error": {}},
        {"type": "error", "message": "out of memory"},
        {"type": "response.failed", "response": {"error": {"code": "server_error"}}},
        {"response": {"model": "m", "usage": None, "error": {"code": "server_error"}}},
    ],
)
def test_an_error_with_a_good_status(body: dict[str, Any]) -> None:
    assert of_whole(RESPONSES, body).error
    for size in (1, 1_000_000):
        assert of_stream(RESPONSES, TEXT, body, TEXT, size=size).error


@pytest.mark.parametrize(
    "body",
    [
        {"error": None},
        {"type": "response.completed", "response": {"error": None}},
        {"type": "response.error_text.delta"},
        {"choices": [{"error": "in a choice"}], "data": {"error": "deeper"}, "x": [{"error": 1}]},
        {"response": {"output": [{"error": "in the output", "type": "error"}], "type": "error"}},
        {"object": "error"},
    ],
)
def test_what_is_no_error(body: dict[str, Any]) -> None:
    assert not of_whole(RESPONSES, body).error
    assert not of_stream(RESPONSES, body).error


def test_the_tokens_of_a_prompt_that_was_refused() -> None:
    error = {"code": 400, "message": "too long", "n_prompt_tokens": 9000, "n_ctx": 4096}
    assert of_whole(CHAT, {"error": error}).too_long == 9000
    assert of_whole(CHAT, {"error": error}).tokens is None
    for other in ({"n_prompt_tokens": "9000"}, "n_prompt_tokens", None, {}):
        assert of_whole(CHAT, {"error": other}).too_long is None


def test_when_a_stream_has_said_its_last_word() -> None:
    assert not of_stream(CHAT, TEXT).finished
    assert of_stream(CHAT, TEXT, b"[DONE]").finished
    assert not of_stream(CHAT, TEXT | {"text": "[DONE]"}).finished
    assert not of_stream(RESPONSES, {"type": "response.output_text.done"}).finished
    for last in ("response.completed", "response.incomplete"):
        assert of_stream(RESPONSES, {"type": last, "response": {}}).finished


# --- Text that looks like one of them ---

_LIKE = (
    '"usage":{"prompt_tokens":9,"completion_tokens":9}',
    '{"error":{"message":"no"}}',
    '\n\ndata: {"error":"no","usage":{"prompt_tokens":9,"completion_tokens":9}}\n\n',
    '","error":"no","usage":{"prompt_tokens":9,"completion_tokens":9},"timings":{"prompt_n":9}',
    '"type":"error"',
    "\\",
    'data: [DONE]\r\n\r\ndata: {"type":"error"}',
)


def test_text_is_never_taken_for_counts_or_an_error() -> None:
    """Whatever the engine leaves unescaped, wherever the text stands and wherever it is cut."""
    pick = random.Random(87)
    for _ in range(300):
        text = "".join(pick.choices(_LIKE, k=pick.randint(1, 4)))
        nested = {"usage": USAGE, "error": text, "timings": {"prompt_n": 9}, "type": "error"}
        body = {
            "choices": [{"delta": {"content": text, "tool_calls": [nested]}, "text": text}],
            text: text,
            "model": text,
            "output": nested,
        }
        written = json.dumps(body, ensure_ascii=pick.random() < 0.5).encode()
        if pick.random() < 0.5:
            written = written.replace(b"/", b"\\/")
        size = pick.randint(1, 40)
        for facts in (
            of_whole(CHAT, written),
            of_stream(CHAT, written, timings="llama-server", size=size),
        ):
            assert (facts.tokens, facts.error, facts.finished) == (None, False, False)
        with_counts = of_stream(CHAT, written, {"usage": USAGE}, size=size)
        assert (with_counts.tokens, with_counts.error) == (COUNTED, False)


def test_a_comment_and_another_field_of_an_event_are_not_read() -> None:
    facts = AnswerFacts(CHAT, "llama-server")
    answer = StreamedAnswer("name", facts)
    answer.feed(b': {"error":"no"}\n\nid: {"error":"no"}\nevent: error\ndatas: {"error":"no"}\n\n')
    answer.end()
    assert not facts.error


def test_an_event_in_several_lines() -> None:
    facts = AnswerFacts(CHAT)
    answer = StreamedAnswer("name", facts)
    answer.feed(b'data: {"model":"m","usage":{"prompt_tokens":100,\r\n')
    answer.feed(b'data: "completion_tokens":20}}\r\n\r\n')
    assert facts.tokens == Tokens(100, 0, 20)


def test_little_is_kept_of_a_large_answer() -> None:
    """An engine that sends another name with every event does not fill the memory either."""
    facts = AnswerFacts(CHAT, "llama-server")
    answer = StreamedAnswer("name", facts)
    for n in range(2_000):
        more = {f"name-{n}": n, "prompt_tokens": n, "completion_tokens": n}
        answer.feed(events(TEXT | {"usage": more, "timings": more, "error": None}))
    assert facts.tokens == Tokens(1999, 0, 1999)
    assert sum(len(kept) for kept in vars(facts).values() if isinstance(kept, dict)) < 10
