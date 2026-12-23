import asyncio
import gzip
import logging

import pytest
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post, read_head
from fake_omlx import KEEPALIVE, ROLE, TOKEN
from serving import run_async, serving

from berth.forward import is_ready, new_engine_session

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
    assert not {"authorization", "accept-encoding", "user-agent"} & received.headers.keys()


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
        await asyncio.wait_for(engine.caller_left.wait(), 5)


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
        writer.write(chunk(first) + chunk(first) + LAST_CHUNK)
        await writer.drain()

    async with (
        FakeEngine(script).running() as engine,
        serving(engine.url, streaming=lambda: begun.append(True)) as port,
        post(port, CHAT, BODY) as answer,
    ):
        await answer.readuntil(before[-1])  # they are passed on
        assert begun == []
        engine.go_on.set()
        await answer.readuntil(LAST_CHUNK)
    assert begun == [True]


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
        await asyncio.wait_for(engine.caller_left.wait(), 5)


@run_async
async def test_more_requests_run_together_than_aiohttp_allows_by_default() -> None:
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
