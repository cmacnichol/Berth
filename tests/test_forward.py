import asyncio
import gzip
import logging
from collections.abc import Awaitable
from contextlib import suppress

import aiohttp
import pytest
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post, read_head
from fake_omlx import KEEPALIVE, ROLE, TOKEN
from serving import run_async, serving

from berth.forward import is_ready, new_engine_session
from berth.open_files import raise_limit

CHAT = "/v1/chat/completions"
BODY = b'{"model":"workload","stream":true,"top_k":40}'


@run_async
async def test_the_first_chunk_arrives_before_the_answer_is_complete() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
        await writer.drain()
        await engine.go_on.wait()
        writer.write(chunk(b"data: 2\n\n") + LAST_CHUNK)
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        line, headers = await read_head(answer)
        assert line == "HTTP/1.1 200 OK"
        assert headers["content-type"] == "text/event-stream"
        await answer.readuntil(b"data: 1\n\n")
        assert not engine.go_on.is_set()  # the engine has not sent the rest yet
        engine.go_on.set()
        await answer.readuntil(b"data: 2\n\n")
        await answer.readuntil(LAST_CHUNK)


@run_async
async def test_no_status_is_sent_before_the_engine_answers() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await engine.go_on.wait()
        writer.write(STREAM_HEAD + LAST_CHUNK)
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        await engine.got_request.wait()
        first_byte = asyncio.create_task(answer.readexactly(1))
        done, _ = await asyncio.wait({first_byte}, timeout=0.3)
        assert not done
        engine.go_on.set()
        assert await first_byte == b"H"


@run_async
async def test_only_the_model_changes_and_connection_details_are_dropped() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        packed = gzip.compress(b"{}")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nX-Engine: yes\r\nX-Hop: 1\r\n"
            b"Connection: close, X-Hop\r\nContent-Length: %d\r\n\r\n%s" % (len(packed), packed)
        )
        await writer.drain()

    sent = {"X-Client": "yes", "Authorization": "Bearer inference-key", "Accept": "text/plain"}
    sent["accept-encoding"] = "gzip, br"
    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT + "?a=b", BODY, sent) as answer,
    ):
        _, headers = await read_head(answer)
        packed = await answer.readexactly(int(headers["content-length"]))
    assert gzip.decompress(packed) == b"{}"
    assert headers["content-encoding"] == "gzip"
    assert headers["x-engine"] == "yes"
    assert "x-hop" not in headers

    [received] = engine.received
    assert received.line == f"POST {CHAT}?a=b HTTP/1.1"
    assert received.body == b'{"model":"engine-name","stream":true,"top_k":40}'
    assert received.headers["x-client"] == "yes"
    assert received.headers["accept"] == "text/plain"
    assert received.headers["accept-encoding"] == "identity"
    assert not {"authorization", "user-agent"} & received.headers.keys()


@pytest.mark.parametrize(
    "sent",
    [
        {},
        {"Content-Type": "application/x-www-form-urlencoded"},
        {"content-type": "text/plain; charset=latin-1"},
        {"Content-Type": "application/json"},
    ],
    ids=["none", "form", "text", "json"],
)
@run_async
async def test_the_engine_is_always_told_that_the_body_is_json(sent: dict[str, str]) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY, sent) as answer,
    ):
        await read_head(answer)
    [received] = engine.received
    assert received.headers["content-type"] == "application/json"


@run_async
async def test_a_large_or_compressed_request_reaches_the_engine() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()

    image = b"A" * 5_000_000
    body = b'{"model":"workload","image":"%s"}' % image
    expected = b'{"model":"engine-name","image":"%s"}' % image
    async with FakeEngine(script).running() as engine, serving(engine.url) as port:
        async with post(port, CHAT, body) as answer:
            assert (await read_head(answer))[0] == "HTTP/1.1 200 OK"
        packed = gzip.compress(body)
        async with post(port, CHAT, packed, {"Content-Encoding": "gzip"}) as answer:
            assert (await read_head(answer))[0] == "HTTP/1.1 200 OK"
    assert [received.body == expected for received in engine.received] == [True, True]
    assert "content-encoding" not in engine.received[1].headers


@pytest.mark.parametrize("status", ["400 Bad Request", "500 Oops", "503 Service Unavailable"])
@run_async
async def test_an_engine_error_is_passed_on_as_it_is(status: str) -> None:
    body = b'{"error":{"message":"reason"}}'

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(
            f"HTTP/1.1 {status}\r\nRetry-After: 7\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        line, headers = await read_head(answer)
        assert line == f"HTTP/1.1 {status}"
        assert headers["retry-after"] == "7"
        assert await answer.readexactly(len(body)) == body


@run_async
async def test_an_engine_that_does_not_answer_gives_502_and_is_not_asked_twice() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.transport.abort()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        line, _ = await read_head(answer)
    assert line == "HTTP/1.1 502 Bad Gateway"
    assert len(engine.received) == 1


@run_async
async def test_an_answer_the_engine_cuts_off_does_not_look_complete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
        await writer.drain()
        await engine.go_on.wait()
        writer.transport.abort()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        await answer.readuntil(b"data: 1\n\n")
        engine.go_on.set()
        try:
            rest = await answer.read()
        except ConnectionError:
            rest = b""
    assert LAST_CHUNK not in rest
    [record] = caplog.records
    assert "engine stopped in the middle of an answer" in record.getMessage()


@pytest.mark.parametrize("answering", [False, True], ids=["before the answer", "while streaming"])
@run_async
async def test_a_client_that_leaves_closes_the_engine_request(answering: bool) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if answering:
            writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
            await writer.drain()
        await engine.go_on.wait()

    async with FakeEngine(script).running() as engine, serving(engine.url) as port:
        async with post(port, CHAT, BODY) as answer:
            await engine.got_request.wait()
            if answering:
                await answer.readuntil(b"data: 1\n\n")
            assert not engine.caller_left.is_set()
        await asyncio.wait_for(engine.caller_left.wait(), 30)


@pytest.mark.parametrize("answer_comes", [True, False], ids=["it answers", "it breaks off"])
@run_async
async def test_a_request_that_stays_open_without_its_client(answer_comes: bool) -> None:
    """For an engine that goes on and does not say so: its answer is what says that it is done."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await engine.go_on.wait()
        if answer_comes:  # not all of it: the work is done before the first byte
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n{")
            await writer.drain()
            await engine.caller_left.wait()

    left: asyncio.Queue[Awaitable[None]] = asyncio.Queue()
    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url, left=left.put_nowait) as port,
    ):
        async with post(port, CHAT, BODY):
            await engine.got_request.wait()
        done = asyncio.ensure_future(await asyncio.wait_for(left.get(), 5))
        await asyncio.sleep(0.2)
        assert not done.done()
        assert not engine.caller_left.is_set()
        engine.go_on.set()
        await asyncio.wait_for(done, 5)
        if answer_comes:
            await asyncio.wait_for(engine.caller_left.wait(), 30)
        assert left.empty()


@run_async
async def test_a_client_that_leaves_once_the_engine_has_answered() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
        await writer.drain()
        await engine.go_on.wait()

    left: list[Awaitable[None]] = []
    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url, left=left.append) as port,
    ):
        async with post(port, CHAT, BODY) as answer:
            await answer.readuntil(b"data: 1\n\n")
        await asyncio.wait_for(engine.caller_left.wait(), 30)
        assert left == []


COMPLETION = (
    b'data: {"id":"c-1","object":"text_completion","created":1,"model":"m",'
    b'"choices":[{"index":0,"text":"%s","logprobs":null,"finish_reason":null}]}\n\n'
)
LONG = b'data: {"type":"response.created","response":{"tools":["' + b"x" * 5_000
PROGRESS = b'"prompt_progress":{"total":530,"processed":14}'


@pytest.mark.parametrize(
    ("before", "first"),
    [
        ([b":\n\n", b": wai", b"ting\n", b"\n", b":\r\n\r\n"], b":\n\ndata: 1\n\n"),
        (
            [b'data: {"choices":[],' + PROGRESS + b"}\n\n"] * 2,
            # An answer that speaks of it is still an answer.
            b'data: {"choices":[{"delta":{"content":"\\"prompt_progress\\":"}}]}\n\n',
        ),
        (
            [
                b'event: response.created\ndata: {"type":"response.cre',
                b'ated","response":{}}\n\nevent: response.in_progress\n',
                b'data: {"type":"response.in_progress","response":{},' + PROGRESS + b"}\n\n",
            ],
            b'event: response.output_item.added\ndata: {"type":"response.output_item.added"}\n\n',
        ),
        # It repeats the client's tools, so it can be long and come in many pieces.
        ([LONG, b"y" * 5_000, b'"]}}\n\n'], b'data: {"type":"response.output_item.added"}\n\n'),
        ([KEEPALIVE[:90], KEEPALIVE[90:], ROLE[:-6], ROLE[-6:], KEEPALIVE], TOKEN),
        ([b": keep-alive\n\n", ROLE], ROLE.replace(b"}}]", b',"reasoning_content":"Hm"}}]')),
        ([ROLE], ROLE.replace(b"}}]", b',"tool_calls":[{"index":0}]}}]')),
        ([ROLE], ROLE.replace(b"}}]", b',"content":"Hi"}}]')),
        (
            [COMPLETION % b""] * 2,
            COMPLETION % b'\\"text\\":\\"\\"',
        ),
    ],
    ids=[
        "pings",
        "progress",
        "responses",
        "long responses",
        "oMLX chat",
        "oMLX chat with comments",
        "oMLX chat without keepalives",
        "role with content",
        "oMLX completions",
    ],
)
@run_async
async def test_a_streamed_answer_begins_with_its_first_output(
    before: list[bytes], first: bytes
) -> None:
    begun: list[bool] = []

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        for piece in before:
            writer.write(chunk(piece))
            await writer.drain()
            await asyncio.sleep(0.02)  # so that the pieces arrive one by one
        await engine.go_on.wait()
        writer.write(chunk(first) + LAST_CHUNK)
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url, output_came=lambda: begun.append(True)) as port,
        post(port, CHAT, BODY) as answer,
    ):
        passed_on = before[-1].replace(b'"model":"m"', b'"model":"workload"')
        await answer.readuntil(passed_on)
        assert begun == []
        engine.go_on.set()
        await answer.readuntil(LAST_CHUNK)
    assert begun == [True]


PING = b": ping\n\n"
QUIET = (
    *(PING, b":\r\n\r\n", b"event: message\n", b"\n", KEEPALIVE, ROLE, COMPLETION % b""),
    b'data: {"choices":[],' + PROGRESS + b"}\n\n",
)
"""What an engine may send at any time that is no output."""


@pytest.mark.parametrize(
    "pieces",
    [
        [(TOKEN, True), *((quiet, False) for quiet in QUIET), (TOKEN, True), (TOKEN * 2, True)],
        [
            *((TOKEN[:3], False), (TOKEN[3:40], False), (TOKEN[40:], True)),
            *((PING[:4], False), (PING[4:], False), (KEEPALIVE[:9], False), (KEEPALIVE[9:], False)),
            (PING + TOKEN + PING, True),
        ],
        [
            *((b'data: {"b64":"' + b"x" * 5_000, True), (b"x" * 9, False), (b"x" * 5_000, True)),
            *((b'"}\n\n', True), (PING, False)),
        ],
        [(TOKEN, True), (LONG, False), (b"x" * 5_000, False), (b'"]}}\n\n', False), (TOKEN, True)],
        [
            (TOKEN, True),
            (b": " + b"x" * 5_000, False),
            (b"x" * 5_000 + b"\n", False),
            (TOKEN, True),
        ],
    ],
    ids=["whole lines", "lines in pieces", "a long line", "a long status event", "a long comment"],
)
@run_async
async def test_only_output_counts_as_output_to_the_end_of_a_stream(
    pieces: list[tuple[bytes, bool]],
) -> None:
    came: list[bool] = []
    engine = answering(STREAM_HEAD, *(chunk(piece) for piece, _ in pieces), LAST_CHUNK)
    async with (
        engine.running(),
        new_engine_session() as client,
        serving(engine.url, output_came=lambda: came.append(True)) as port,
        client.post(f"http://127.0.0.1:{port}{CHAT}", data=BODY) as answer,
    ):
        for piece, is_output in pieces:
            came.clear()
            engine.go_on.set()
            async with asyncio.timeout(5):
                while is_output and not came:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.03)  # nothing says that a piece without output has arrived
            assert bool(came) == is_output, piece
        engine.go_on.set()
        sent = b"".join(piece for piece, _ in pieces)
        assert await answer.read() == sent.replace(b'"model":"m"', b'"model":"workload"')


@run_async
async def test_an_answer_that_is_not_streamed_has_no_output_on_the_way() -> None:
    came: list[bool] = []
    engine = answering(CHUNKED + chunk(b" "), chunk(b'{"data: ":1'), chunk(b"}\n") + LAST_CHUNK)
    async with (
        engine.running(),
        serving(engine.url, output_came=lambda: came.append(True)) as port,
        post(port, CHAT, BODY) as answer,
    ):
        for _ in range(2):
            engine.go_on.set()
            await asyncio.sleep(0.05)
        assert (await answer.readuntil(LAST_CHUNK)).endswith(b'{"data: ":1}\n\r\n' + LAST_CHUNK)
    assert came == []


@run_async
async def test_a_slow_client_slows_the_engine_and_can_still_leave() -> None:
    total = 200 * 1024 * 1024

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        data = chunk(b"x" * 65536)
        while engine.bytes_sent < total:
            writer.write(data)
            await writer.drain()
            engine.bytes_sent += 65536

    async with FakeEngine(script).running() as engine, serving(engine.url) as port:
        async with post(port, CHAT, BODY) as answer:
            await read_head(answer)
            before = -1
            while engine.bytes_sent != before:  # until the engine cannot send any more
                before = engine.bytes_sent
                await asyncio.sleep(0.3)
            assert engine.bytes_sent < total / 4
        await asyncio.wait_for(engine.caller_left.wait(), 30)


@run_async
async def test_more_requests_run_together_than_aiohttp_allows_by_default() -> None:
    raise_limit()  # as `berth serve` does: macOS gives 256 open files, and this takes about 500
    count = 120

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if len(engine.received) == count:
            engine.go_on.set()
        await engine.go_on.wait()
        writer.write(STREAM_HEAD + LAST_CHUNK)
        await writer.drain()

    async with FakeEngine(script).running() as engine, serving(engine.url) as port:

        async def one() -> None:
            async with post(port, CHAT, BODY) as answer:
                await answer.readuntil(LAST_CHUNK)

        await asyncio.wait_for(asyncio.gather(*(one() for _ in range(count))), 20)


# --- The model's name in the answer ---

HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
CHUNKED = HEAD + b"Transfer-Encoding: chunked\r\n\r\n"
EVENT = b'data: {"id":1,"model":"engine-name","text":"\\"model\\":\\"engine-name\\""}\n\n'
RENAMED = EVENT.replace(b'"model":"engine-name"', b'"model":"workload"')


def answering(*pieces: bytes, cut_off: bool = False) -> FakeEngine:
    """Writes each piece once the test has set `go_on` for it. The first needs no word."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        for number, piece in enumerate(pieces):
            if number:
                await engine.go_on.wait()
                engine.go_on.clear()
            writer.write(piece)
            await writer.drain()
        if cut_off:
            await engine.go_on.wait()
            writer.transport.abort()

    return FakeEngine(script)


async def nothing_comes(answer: asyncio.StreamReader) -> None:
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(answer.read(1), 0.2)


@run_async
async def test_an_event_goes_out_when_it_is_complete_and_not_before() -> None:
    begun: list[bool] = []
    engine = answering(
        STREAM_HEAD + chunk(EVENT[:20]), chunk(EVENT[20:]), chunk(b": ping"), LAST_CHUNK
    )
    async with (
        engine.running(),
        serving(engine.url, output_came=lambda: begun.append(True)) as port,
        post(port, CHAT, BODY) as answer,
    ):
        _, headers = await read_head(answer)
        assert "content-length" not in headers
        await nothing_comes(answer)
        assert begun == []
        engine.go_on.set()
        assert await answer.readexactly(len(chunk(RENAMED))) == chunk(RENAMED)
        assert begun == [True]
        engine.go_on.set()
        assert await answer.readexactly(len(chunk(b": ping"))) == chunk(b": ping")
        engine.go_on.set()
        assert await answer.read(len(LAST_CHUNK)) == LAST_CHUNK


@run_async
async def test_a_place_is_free_as_soon_as_output_has_come_even_while_its_event_is_held() -> None:
    begun = asyncio.Event()
    engine = answering(STREAM_HEAD + chunk(EVENT[:-1]), chunk(EVENT[-1:]) + LAST_CHUNK)
    async with (
        engine.running(),
        serving(engine.url, output_came=begun.set) as port,
        post(port, CHAT, BODY) as answer,
    ):
        await read_head(answer)
        await asyncio.wait_for(begun.wait(), 5)
        await nothing_comes(answer)
        engine.go_on.set()
        assert await answer.readuntil(LAST_CHUNK) == chunk(RENAMED) + LAST_CHUNK


@run_async
async def test_a_stream_that_comes_byte_by_byte() -> None:
    stream = b": ping\n\n" + EVENT + "data: {'日本'}\r\n\r\ndata: [DONE]\n\n".encode() + EVENT[:-2]
    engine = answering(STREAM_HEAD + b"".join(chunk(bytes([byte])) for byte in stream) + LAST_CHUNK)
    async with (
        engine.running(),
        new_engine_session() as client,
        serving(engine.url) as port,
        client.post(f"http://127.0.0.1:{port}{CHAT}", data=BODY) as answer,
    ):
        assert await answer.read() == stream.replace(EVENT[:-2], RENAMED[:-2])


@run_async
async def test_spaces_before_an_answer_go_out_at_once() -> None:
    body = b'{"id":1,"model":"engine-name"}'
    engine = answering(
        CHUNKED + chunk(b" "), chunk(b" "), chunk(body[:12]), chunk(body[12:]) + LAST_CHUNK
    )
    async with (
        engine.running(),
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        _, headers = await read_head(answer)
        assert "content-length" not in headers
        for _ in range(2):
            assert await answer.readexactly(6) == chunk(b" ")
            engine.go_on.set()
        await nothing_comes(answer)
        engine.go_on.set()
        whole = body.replace(b"engine-name", b"workload")
        assert await answer.readuntil(LAST_CHUNK) == chunk(whole) + LAST_CHUNK


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"a":1.0, "model":"engine-name"}\n', b'{"a":1.0, "model":"workload"}\n'),
        (b'{"a":1}', b'{"a":1}'),
        (b"", b""),
        (b"upstream failed", b"upstream failed"),
        (b" [1]", b" [1]"),
        (b'{"model":"engine-name", broken', b'{"model":"engine-name", broken'),
    ],
    ids=["renamed", "without the field", "empty", "text", "a list", "not JSON"],
)
@pytest.mark.parametrize("known", [True, False], ids=["with a length", "until it hangs up"])
@run_async
async def test_the_length_of_an_answer_is_right(body: bytes, expected: bytes, known: bool) -> None:
    length = b"Content-Length: %d\r\n" % len(body) if known else b""
    engine = answering(HEAD + length + b"\r\n" + body)
    async with (
        engine.running(),
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        line, headers = await read_head(answer)
        assert line == "HTTP/1.1 200 OK"
        if known or body[:1] in (b"{", b""):
            assert headers["content-length"] == str(len(expected))
            assert await answer.readexactly(len(expected)) == expected
        else:
            assert await answer.readuntil(LAST_CHUNK) == chunk(expected) + LAST_CHUNK


@pytest.mark.parametrize("kind", [b"application/json", b"text/event-stream"])
@run_async
async def test_an_answer_that_is_compressed_all_the_same_does_not_change(kind: bytes) -> None:
    packed = gzip.compress(b'data: {"model":"engine-name"}\n\n'[6 if b"json" in kind else 0 :])
    engine = answering(
        b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Encoding: gzip\r\n"
        b"Content-Length: %d\r\n\r\n%s" % (kind, len(packed), packed)
    )
    async with (
        engine.running(),
        serving(engine.url) as port,
        post(port, CHAT, BODY, {"Accept-Encoding": "gzip"}) as answer,
    ):
        _, headers = await read_head(answer)
        assert headers["content-length"] == str(len(packed))
        assert headers["content-encoding"] == "gzip"
        assert headers["berth-alias"] == "the-alias"
        assert await answer.readexactly(len(packed)) == packed


PART = b'{"model":"engine-name","te'


@pytest.mark.parametrize(
    ("sent", "expected", "length"),
    [
        (STREAM_HEAD + chunk(EVENT + EVENT[:-1]), chunk(RENAMED) + chunk(EVENT[:-1]), None),
        (CHUNKED + chunk(PART), chunk(PART), None),
        (HEAD + b"Content-Length: 500\r\n\r\n" + PART, PART, "500"),
        (HEAD + b"Content-Length: 500\r\n\r\n", b"", "500"),
    ],
    ids=["streamed", "in chunks", "with a length", "nothing yet"],
)
@run_async
async def test_an_answer_that_is_cut_off_while_it_is_held(
    sent: bytes, expected: bytes, length: str | None
) -> None:
    engine = answering(sent, cut_off=True)
    async with (
        engine.running(),
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        await engine.got_request.wait()
        await asyncio.sleep(0.2)  # so that Berth has it before the connection is cut
        engine.go_on.set()
        line, headers = await read_head(answer)
        assert line == "HTTP/1.1 200 OK"
        assert headers.get("content-length") == length
        rest = b""
        with suppress(ConnectionError):
            while data := await answer.read(65536):
                rest += data
    # As it came, and without the end that a whole answer has.
    assert rest == expected


@run_async
async def test_a_client_that_leaves_while_an_answer_is_held() -> None:
    engine = answering(CHUNKED + chunk(b'{"model":'), b"")
    async with engine.running(), serving(engine.url) as port:
        async with post(port, CHAT, BODY) as answer:
            await engine.got_request.wait()
            await nothing_comes(answer)
            assert not engine.caller_left.is_set()
        await asyncio.wait_for(engine.caller_left.wait(), 30)


@pytest.mark.parametrize(
    ("alias", "sent"),
    [
        ("owner/coder-7b:Q4_K_M@v1.2", "owner/coder-7b:Q4_K_M@v1.2"),
        ("my model", "my%20model"),
        ("mödel 100%", "m%C3%B6del%20100%25"),
        ("a\r\nX-Injected: yes\0", "a%0D%0AX-Injected:%20yes%00"),
        ("\ud800", "?"),
    ],
)
@pytest.mark.parametrize("status", [b"200 OK", b"400 Bad Request"])
@run_async
async def test_the_alias_is_in_a_header(alias: str, sent: str, status: bytes) -> None:
    engine = answering(
        b"HTTP/1.1 %s\r\nBERTH-ALIAS: engine\r\nberth-alias: 2\r\nContent-Length: 2\r\n\r\n{}"
        % status
    )
    async with (
        engine.running(),
        serving(engine.url, alias=alias) as port,
        post(port, CHAT, BODY) as answer,
    ):
        head = (await answer.readuntil(b"\r\n\r\n")).decode("ascii").lower()
        assert head.count("berth-alias:") == 1
        assert f"\r\nberth-alias: {sent.lower()}\r\n" in head
        assert "\r\nx-injected" not in head
        assert await answer.readexactly(2) == b"{}"


@run_async
async def test_berths_own_error_names_no_alias() -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.transport.abort()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url) as port,
        post(port, CHAT, BODY) as answer,
    ):
        line, headers = await read_head(answer)
    assert "502" in line
    assert "berth-alias" not in headers


@run_async
async def test_a_large_answer_with_embeddings() -> None:
    vector = b"[" + b",".join([b"-0.0123456789"] * 1024) + b"]"
    data = b",".join([b'{"index":0,"embedding":' + vector + b"}"] * 400)
    body = b'{"data":[' + data + b'],"model":"engine-name"}'
    engine = answering(HEAD + b"Content-Length: %d\r\n\r\n" % len(body) + body)
    async with (
        engine.running(),
        serving(engine.url) as port,
        post(port, "/v1/embeddings", BODY) as answer,
    ):
        _, headers = await read_head(answer)
        got = await answer.readexactly(int(headers["content-length"]))
        assert got == body.replace(b"engine-name", b"workload")


def test_bodies_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def garbage(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b"secret-answer\r\n\r\n")
        await writer.drain()

    async def cut_off(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(b"secret-answer") + b"secret-answer\r\n")
        await writer.drain()

    async def exchange() -> None:
        for script in (garbage, cut_off):
            async with FakeEngine(script).running() as engine, serving(engine.url) as port:
                for body in (b'{"model":"m","p":"secret-prompt"}', b'{"p":"secret-prompt"'):
                    async with post(port, CHAT, body) as answer:
                        await read_head(answer)

    asyncio.run(asyncio.wait_for(exchange(), 30))
    assert "engine" in caplog.text
    assert "secret" not in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize("cut_off", [False, True], ids=["complete", "cut off"])
@run_async
async def test_an_answer_that_cannot_be_read_is_not_logged(
    cut_off: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    bad = b'{"model":"secret-name","text":"secret-answer'
    event = b"data: " + bad + b"\n\n"
    for head, body in ((CHUNKED, bad), (STREAM_HEAD, event + event[:-1])):
        engine = answering(head + chunk(body), b"" if cut_off else LAST_CHUNK)
        engine.go_on.set()
        async with (
            engine.running(),
            new_engine_session() as client,
            serving(engine.url) as port,
            client.post(f"http://127.0.0.1:{port}{CHAT}", data=BODY) as answer,
        ):
            if cut_off:
                with pytest.raises(aiohttp.ClientPayloadError):
                    await answer.read()
            else:
                assert await answer.read() == body
    assert ("engine stopped" in caplog.text) == cut_off
    assert "secret" not in caplog.text


@run_async
async def test_ready_only_when_the_health_endpoint_says_200() -> None:
    status = b"503 Service Unavailable"

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if status == b"silent":
            await engine.go_on.wait()
        writer.write(b"HTTP/1.1 %s\r\nContent-Length: 0\r\n\r\n" % status)
        await writer.drain()

    async with new_engine_session() as session:
        async with FakeEngine(script).running() as engine:
            assert not await is_ready(engine.url, session)
            status = b"200 OK"
            assert await is_ready(engine.url, session)
            assert engine.received[0].line == "GET /health HTTP/1.1"
            status = b"silent"
            assert not await is_ready(engine.url, session)
        assert not await is_ready(engine.url, session)  # nothing listens any more
