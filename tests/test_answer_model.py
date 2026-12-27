import json
import random

import pytest

from berth.answer_facts import AnswerFacts
from berth.answer_model import Answer, StreamedAnswer, Untouched, WholeAnswer, find_fields

NAME = 'my "wörkload"'
QUOTED = json.dumps(NAME).encode()
CHAT = "/v1/chat/completions"


def whole(*pieces: bytes) -> tuple[list[bytes], bytes]:
    """What went out for each piece, and at the end."""
    return passed(WholeAnswer(NAME, AnswerFacts(CHAT)), *pieces)


def streamed(*pieces: bytes) -> tuple[list[bytes], bytes]:
    return passed(StreamedAnswer(NAME, AnswerFacts(CHAT)), *pieces)


def passed(answer: Answer, *pieces: bytes) -> tuple[list[bytes], bytes]:
    return [bytes(answer.feed(piece)) for piece in pieces], bytes(answer.end())


def renamed(body: bytes) -> bytes:
    out, rest = whole(body)
    return b"".join(out) + rest


# --- Which values are replaced ---


@pytest.mark.parametrize(
    "body",
    [
        b'{"model":%s}',
        b' {\t"id" : 1.0e0,\r\n "model" : %s , "z":[ NaN, -Infinity, "\\ud800", -0.0 ] }\n',
        b'{"\\u006dodel":%s}',
        b'{"response":{"id":"r","model":%s,"output":[]},"type":"response.created"}',
        b'{"model":%s,"response":{"model":%s},"big":123456789012345678901}',
        b'{"\\u0072esponse":{"model":%s}}',
        b'{"model":%s,"model":%s}',
        '{"mödel":"é","model":%s,"text":"日本"}'.encode(),
        b'{"text":"not UTF-8: \xff","model":%s}',
    ],
)
@pytest.mark.parametrize(
    "value", [b'"engine-name"', b'"caf\\u00e9/\\"x"', b'""', b"null", b"7", b'{"model":["a"]}']
)
def test_only_the_value_changes(body: bytes, value: bytes) -> None:
    count = body.count(b"%s")
    assert renamed(body.replace(b"%s", value)) == body.replace(b"%s", QUOTED)
    assert count


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"models":"m","Model":"m","data":"model"}',
        b'{"text":"{\\"model\\":\\"m\\"} \\\\","n":1}',
        b'{"choices":[{"model":"m","delta":{"model":"m"}}]}',
        b'{"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"\\"model\\":\\"m\\""}}]}}]}',
        b'{"response":{"output":[{"model":"m"}],"error":{"model":"m"}}}',
        b'{"response":[{"model":"m"}],"other":{"model":"m"}}',
        b'{"response":"model","x":{"model":"m"}}',
        b'{"other":{"response":{"model":"m"}}}',
        b'[{"model":"m"}]',
        b'"model"',
        b"7",
    ],
)
def test_an_answer_without_the_field_does_not_change(body: bytes) -> None:
    assert renamed(body) == body


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b" \n",
        b"upstream failed",
        b'{"model":"m"',
        b'{"model":"m","choices":[',
        b'{"model":"m',
        b'{"model":"m"}}',
        b'{"model":"m"} x',
        b'{"model":"m",}',
        b'{"model":"m",broken}',
        b'{"model":"m","a":[1,]}',
        b'{"model":"m","a":[1 2]}',
        b'{"model":"m","a":[1}}',
        b'{"model":"m","a":01}',
        b'{"model":"m","a":"\\x"}',
        b'{"model":"m","a":"\n"}',
        b'{"model":"m" "a":1}',
        b'{"a":{"b":1,},"model":"m"}',
        b'{"model":}',
        b'{"model" "m"}',
        b'{model:"m"}',
        b'{"model":"m","a":' + b"[" * 200_000,
    ],
)
def test_what_is_not_json_does_not_change(body: bytes) -> None:
    assert renamed(body) == body


def test_depth_and_length_have_no_limit() -> None:
    deep = b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b',"n":' + b"9" * 10_000 + b',"model":%s}'
    assert renamed(deep % b'"m"') == deep % QUOTED


def test_any_json_is_read_as_python_reads_it() -> None:
    """Against a check that parses: the same values, and nothing else in the bytes."""
    chance = random.Random(47)
    texts = ["", "m", "model", '"model":"x"', "\\", 'a"b', "é\n", "{", "]", ",", "\ud800"]
    keys = ["model", "response", "a", 'x"', "é"]

    def value(depth: int) -> object:
        kind = chance.randrange(8 if depth < 5 else 5)
        if kind < 3:
            return chance.choice(texts)
        if kind < 5:
            return chance.choice([0, -1.5, 2e30, None, True, False, 12345678901234567890])
        if kind == 5:
            return [value(depth + 1) for _ in range(chance.randrange(4))]
        return fields(depth)

    def fields(depth: int) -> dict[str, object]:
        chosen = chance.sample(keys, chance.randrange(len(keys)))
        return {key: value(depth + 1) for key in chosen}

    for _ in range(3000):
        data = fields(0)
        body = json.dumps(
            data,
            ensure_ascii=chance.random() < 0.5,
            indent=chance.choice([None, 1]),
            separators=chance.choice([(",", ":"), (" , ", " : ")]),
        ).encode("utf-8", "surrogatepass")
        got = renamed(body)
        for held in (data, data.get("response")):
            if isinstance(held, dict) and "model" in held:
                held["model"] = NAME
        assert json.loads(got) == data
        # One byte less or one changed: read, or left alone, as Python does.
        at = chance.randrange(len(body))
        broken = body[:at] + chance.choice([b"", b'"', b"}", b",", b"0"]) + body[at + 1 :]
        try:
            json.loads(broken.decode("latin-1"))
        except ValueError:
            assert renamed(broken) == broken


# --- An answer that is not streamed ---


def test_spaces_go_out_at_once_and_the_rest_when_it_is_complete() -> None:
    out, rest = whole(b"  ", b"\n", b' {"mod', b'el": ', b'"m"}', b"\n")
    assert out == [b"  ", b"\n", b" ", b"", b"", b""]
    assert rest == b'{"model": ' + QUOTED + b"}\n"


def test_what_is_no_object_is_not_held() -> None:
    answer = WholeAnswer(NAME, AnswerFacts(CHAT))
    assert (answer.feed(b" "), answer.unchanged) == (b" ", False)
    assert (answer.feed(b"\nno"), answer.unchanged) == (b"\nno", True)
    assert (answer.feed(b'{"model":"m"}'), answer.end()) == (b'{"model":"m"}', b"")


def test_what_is_held_of_an_answer_that_is_cut_off() -> None:
    assert (WholeAnswer(NAME, AnswerFacts(CHAT)).held(), Untouched().held()) == (b"", b"")
    answer = WholeAnswer(NAME, AnswerFacts(CHAT))
    answer.feed(b' {"model":"m"')
    assert answer.held() == b'{"model":"m"'


# --- A streamed answer ---

STREAM = (
    ': ping "model":"m"\n\n'
    'data: {"id":"c-1","model":"m","choices":[{"delta":{"text":"日本 \\"model\\":\\"m\\""}}]}\n\n'
    'event: response.created\r\ndata: {"type":"x","response":{"model":"m"}}\r\n\r\n'
    ":\r\n\r\n"
    'data:{"model":"m"}\r\r'
    'id: 7\rretry: 5\r\ndata: {"model":\ndata: "m",\r: in between\rdata\ndata:"n":1}\n\n'
    'data: {"model":\ndata: {"a":\ndata: 1}}\n\n'
    'database: {"model":"m"}\n\n'
    'data: {"error":{"message":"no \\n data: here"}}\n\n'
    'data: {"model":"m", broken\n\n'
    'data {"model":"m"}\n\n'
    "\n\r\n"
    "data: [DONE]\n\n"
).encode()
EXPECTED = (
    STREAM.replace(b'"id":"c-1","model":"m"', b'"id":"c-1","model":' + QUOTED)
    .replace(b'"response":{"model":"m"}', b'"response":{"model":' + QUOTED + b"}")
    .replace(b'data:{"model":"m"}', b'data:{"model":' + QUOTED + b"}")
    .replace(b'data: "m",', b"data: " + QUOTED + b",")
    .replace(b'data: {"model":\ndata: {"a":\ndata: 1}}', b'data: {"model":\ndata: ' + QUOTED + b"}")
)


def test_a_stream_in_one_piece() -> None:
    assert EXPECTED.count(QUOTED) == 5
    assert streamed(STREAM) == ([EXPECTED], b"")


def test_a_stream_cut_anywhere() -> None:
    for at in range(len(STREAM) + 1):
        out, rest = streamed(STREAM[:at], STREAM[at:])
        assert (b"".join(out), rest) == (EXPECTED, b""), at
    for size in (1, 2, 3, 7):
        pieces = [STREAM[at : at + size] for at in range(0, len(STREAM), size)]
        out, rest = streamed(*pieces)
        assert (b"".join(out), rest) == (EXPECTED, b""), size


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"], ids=["LF", "CRLF", "CR"])
def test_an_event_goes_out_with_the_byte_that_completes_it(ending: bytes) -> None:
    event = b'data: {"model":"m"}' + ending
    answer = StreamedAnswer(NAME, AnswerFacts(CHAT))
    for _ in range(2):
        assert answer.feed(event) == b""
        # With CRLF it is complete at the CR already. The LF follows by itself.
        assert answer.feed(ending[:1]) == b'data: {"model":' + QUOTED + b"}" + ending + ending[:1]
        assert answer.feed(ending[1:]) == ending[1:]
    assert answer.end() == b""


def test_what_is_not_data_goes_out_as_it_comes() -> None:
    pieces = [b": wai", b"ting", b"\n", b"\n", b":\r", b"\n\r\n", b"event: a\n", b"i", b"d: 1\n"]
    pieces += [b"x" * 100_000, b'data: {"model":"m"}', b"\n"]
    assert streamed(*pieces) == (pieces, b"")


def test_a_data_line_is_held_from_its_first_byte() -> None:
    out, rest = streamed(b"d", b"at", b"a", b"b: 1", b"\nda", b"te\n")
    assert out == [b"", b"", b"", b"datab: 1", b"\n", b"date\n"]
    assert rest == b""


def test_the_unfinished_event_at_the_end() -> None:
    assert streamed(b'data: {"model":"m"}')[1] == b'data: {"model":' + QUOTED + b"}"
    assert streamed(b'data: {"model":"m"}\r')[1] == b'data: {"model":' + QUOTED + b"}\r"
    assert streamed(b'data: {"model":\ndata: "m"}')[1] == (
        b'data: {"model":\ndata: ' + QUOTED + b"}"
    )
    assert streamed(b'data: {"model":"m"')[1] == b'data: {"model":"m"'
    assert streamed(b"dat")[1] == b"dat"


def test_what_is_held_of_a_stream_that_is_cut_off() -> None:
    answer = StreamedAnswer(NAME, AnswerFacts(CHAT))
    assert answer.feed(b'data: 1\n\ndata: {"model":"m"}\nda') == b"data: 1\n\n"
    assert answer.held() == b'data: {"model":"m"}\nda'


def test_positions_are_inside_the_part_that_was_asked_for() -> None:
    assert find_fields(b'x{"model":"m"}y', 1, 14) == [(b'"model"', 10, 13)]
    assert find_fields(b'x{"model":"m"}y', 1, 13) == []
