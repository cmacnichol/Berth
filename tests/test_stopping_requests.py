"""Stopping a running request by hand, over HTTP. The rules are in tests/test_loads.py, and a client
that leaves in the same moment is in tests/test_load_runner.py too. For the tasks of `mlx-serve` see
tests/test_mlx_serve_embeddings.py and tests/test_mlx_serve_images.py."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any

import pytest
from conftest import Files
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post, read_head
from fake_omlx import KEEPALIVE, TOKEN
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, quick_questions  # noqa: F401
from test_sessions import Browser

from berth.loads import NotPossible

HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
WHOLE = b'{"model":"coder"}'
BODY = b'{"model":"coding"}'

pytestmark = pytest.mark.usefixtures("quick_questions")


def engine_that_sends(*parts: bytes) -> FakeEngine:
    """These at once, and nothing more until the test says so. Then it answers like any other."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if len(engine.received) == 1:
            for part in parts:
                writer.write(part)
                await writer.drain()
            await engine.go_on.wait()
            return
        writer.write(HEAD + b"Content-Length: %d\r\n\r\n%s" % (len(WHOLE), WHOLE))
        await writer.drain()

    return FakeEngine(script)


async def running(berth: Door) -> list[dict[str, Any]]:
    """Of the only load."""
    [load] = (await berth.state())["loads"]
    return load["running_requests"]


async def until(
    berth: Door, wanted: Callable[[list[dict[str, Any]]], bool]
) -> list[dict[str, Any]]:
    async with asyncio.timeout(5):
        while not wanted(requests := await running(berth)):
            await asyncio.sleep(0.01)
    return requests


async def stop(berth: Door, request_id: str, headers: dict[str, str] = OPERATOR) -> Answer:
    return await berth.call("POST", f"/api/v1/requests/{request_id}/stop", headers=headers)


async def rest_of(answer: asyncio.StreamReader) -> bytes:
    """All that still comes until the connection is closed."""
    rest = b""
    with suppress(ConnectionError):
        async with asyncio.timeout(5):
            while data := await answer.read(65536):
                rest += data
    return rest


@asynccontextmanager
async def asked(berth: Door, body: bytes = BODY) -> AsyncIterator[asyncio.StreamReader]:
    """The answer to a request that its engine has."""
    received = len(berth.launcher.engine.received)
    async with post(berth.port, CHAT, body, USER) as answer:
        async with asyncio.timeout(5):
            while len(berth.launcher.engine.received) == received:
                await asyncio.sleep(0.01)
        yield answer


NOTHING_SENT = {
    "nothing yet": (),
    "half of an answer that is not streamed": (HEAD + b'Content-Length: 99\r\n\r\n{"mod',),
}
PART_SENT = {
    "only the status": (STREAM_HEAD,),
    "only pings": (STREAM_HEAD + chunk(b":\n\n") + chunk(KEEPALIVE),),
    "a part of a stream": (STREAM_HEAD + chunk(TOKEN),),
    "early spaces": (HEAD + b'Content-Length: 99\r\n\r\n  {"mod',),
}


@pytest.mark.parametrize("sent", NOTHING_SENT.values(), ids=NOTHING_SENT)
@run_async
async def test_a_request_without_any_answer_yet_gets_an_error(
    files: Files, sent: tuple[bytes, ...]
) -> None:
    async with (
        door(files, engine_that_sends(*sent)) as berth,
        asked(berth) as answer,
    ):
        [one] = await running(berth)
        assert one["stopped"] is False
        stopped = await stop(berth, one["id"])
        assert stopped.status == 202
        assert stopped.data.pop("age_s") >= one.pop("age_s")
        assert stopped.data == one | {"stopped": True}

        line, headers = await read_head(answer)
        assert line.split()[1] == "400"
        said = json.loads(await answer.readexactly(int(headers["content-length"])))
        assert set(said["error"]) == {"message", "type", "param", "code"}
        assert said["error"]["code"] == "request_stopped"
        assert "berth-alias" not in headers  # the engine did not answer
        await asyncio.wait_for(berth.launcher.engine.caller_left.wait(), 30)


@pytest.mark.parametrize("sent", PART_SENT.values(), ids=PART_SENT)
@run_async
async def test_an_answer_that_has_begun_is_cut_off(files: Files, sent: tuple[bytes, ...]) -> None:
    async with (
        door(files, engine_that_sends(*sent)) as berth,
        asked(berth) as answer,
    ):
        line, headers = await read_head(answer)
        assert line.split()[1] == "200"
        await asyncio.sleep(0.05)
        [one] = await running(berth)
        assert (await stop(berth, one["id"])).status == 202
        rest = await rest_of(answer)
        # Neither the last chunk nor all that the length says, so no client takes it for complete.
        assert LAST_CHUNK not in rest
        assert "content-length" not in headers or len(rest) < int(headers["content-length"])
        assert b"request_stopped" not in rest
        await asyncio.wait_for(berth.launcher.engine.caller_left.wait(), 30)


@pytest.mark.parametrize(
    ("sent", "at_once"),
    [
        *((parts, False) for parts in NOTHING_SENT.values()),
        *((parts, name == "a part of a stream") for name, parts in PART_SENT.items()),
    ],
    ids=[*NOTHING_SENT, *PART_SENT],
)
@run_async
async def test_the_next_in_the_queue_gets_the_place_when_the_engine_is_done(
    files: Files, sent: tuple[bytes, ...], at_once: bool
) -> None:
    """At once for a stream with output, as when a client leaves."""
    async with (
        door(files, engine_that_sends(*sent)) as berth,
        asked(berth),
    ):
        await asyncio.sleep(0.05)
        instance = berth.launcher.instances[0]
        instance.working_on = 1
        following = asyncio.create_task(berth.chat())
        async with asyncio.timeout(5):
            while not (await berth.state())["loads"][0]["queued"]:
                await asyncio.sleep(0.01)
        [one] = await running(berth)
        await stop(berth, one["id"])
        if not at_once:
            await until(berth, lambda now: now[0]["client_left"])
            await asyncio.sleep(0.2)  # the engine is asked every 0.05 s
            [still] = await running(berth)
            assert (still["id"], still["stopped"], still["client_left"]) == (one["id"], True, True)
            assert not following.done()
            instance.working_on = 0
        assert (await asyncio.wait_for(following, 5)).status == 200
        assert (instance.asked == 0) is at_once
        assert await until(berth, lambda now: now == []) == []


@run_async
async def test_other_requests_of_the_load_go_on(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"parallel": 3}}

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if b"stream" in engine.received[-1].body:
            writer.write(STREAM_HEAD + chunk(TOKEN))
            await writer.drain()
            await engine.go_on.wait()
            writer.write(chunk(TOKEN) + LAST_CHUNK)
        else:
            await engine.go_on.wait()
            writer.write(HEAD + b"Content-Length: %d\r\n\r\n%s" % (len(WHOLE), WHOLE))
        await writer.drain()

    streamed = b'{"model":"coding","stream":true}'
    async with (
        door(files, FakeEngine(script)) as berth,
        asked(berth, streamed) as ended,
        asked(berth, streamed) as other,
        asked(berth) as whole,
    ):
        for answer in (ended, other):
            await answer.readuntil(b"\n\n\r\n")
        first, second, third = await running(berth)
        assert (await stop(berth, first["id"])).status == 202
        assert await rest_of(ended) == b""
        assert [one["id"] for one in await running(berth)] == [second["id"], third["id"]]
        assert not any(one["stopped"] or one["client_left"] for one in await running(berth))
        berth.launcher.engine.go_on.set()
        assert (await other.readuntil(LAST_CHUNK)).count(b"data:") == 1
        assert (await whole.readuntil(b"}")).endswith(b'{"model":"coding"}')


@run_async
async def test_an_unload_that_waited_only_for_it_goes_on(files: Files) -> None:
    async with (
        door(files, engine_that_sends(STREAM_HEAD + chunk(TOKEN))) as berth,
        asked(berth) as answer,
    ):
        await answer.readuntil(b"\n\n\r\n")
        [load] = (await berth.state())["loads"]
        unload = f"/api/v1/loads/{load['id']}/unload"
        assert (await berth.call("POST", unload, headers=OPERATOR)).status == 202
        await asyncio.sleep(0.1)
        assert berth.launcher.alive() != []
        [one] = await running(berth)
        await stop(berth, one["id"])
        await berth.until_loads_are()
        assert berth.launcher.alive() == []


@run_async
async def test_what_cannot_be_stopped(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with door(files, engine_that_sends()) as berth:
        async with asked(berth):
            instance = berth.launcher.instances[0]
            instance.working_on = 1
            queued = asyncio.create_task(berth.chat())
            async with asyncio.timeout(5):
                while not (await berth.state())["loads"][0]["queued"]:
                    await asyncio.sleep(0.01)
            waits = [one for one in caplog.messages if "waits for a place" in one][-1].split()[1]
            [one] = await running(berth)
            for request_id in ("nobody", "PRIVATE%0Aline", waits, one["id"].upper() + "0"):
                refused = await stop(berth, request_id)
                assert refused.error == (404, "request_not_found")
            [same] = await running(berth)
            assert not same["stopped"]

        await until(berth, lambda now: now[0]["client_left"])
        refused = await stop(berth, one["id"])
        assert refused.error == (409, "not_possible")
        assert refused.message == "Its client has left already, so there is nothing to stop."
        [left] = await running(berth)
        assert (left["id"], left["stopped"]) == (one["id"], False)

        instance.working_on = 0
        assert (await asyncio.wait_for(queued, 5)).status == 200
        await until(berth, lambda now: now == [])
        for request_id in (one["id"], waits):  # they are over
            assert (await stop(berth, request_id)).error == (404, "request_not_found")
    assert "stopped by hand" not in caplog.text
    assert "PRIVATE" not in caplog.text


@run_async
async def test_a_second_stop_while_the_engine_goes_on(files: Files) -> None:
    async with door(files, engine_that_sends()) as berth, asked(berth):
        berth.launcher.instances[0].working_on = 1
        [one] = await running(berth)
        first, second = await asyncio.gather(*(stop(berth, one["id"]) for _ in range(2)))
        assert sorted((first.status, second.status)) == [202, 409]
        third = await stop(berth, one["id"])
        assert third.error == (409, "not_possible")
        assert third.message == "This request has been stopped already."


@run_async
async def test_only_the_admin_key_or_berths_own_page_stops_one(files: Files) -> None:
    async with (
        door(files, engine_that_sends(STREAM_HEAD + chunk(TOKEN))) as berth,
        asked(berth) as answer,
    ):
        await answer.readuntil(b"\n\n\r\n")
        [one] = await running(berth)
        path = f"/api/v1/requests/{one['id']}/stop"
        for headers in ({}, USER, {"Authorization": "Bearer guess"}):
            assert (await stop(berth, one["id"], headers)).error == (401, "invalid_api_key")
        browser = Browser(berth)
        assert await browser.call("POST", path) == (401, "invalid_api_key")
        assert await browser.sign_in() == 200
        for origin in ("http://evil.example.lan", "null", ""):
            assert await browser.call("POST", path, Origin=origin) == (403, "cross_site")
        [same] = await running(berth)
        assert not same["stopped"]
        assert await browser.call("POST", path) == (202, None)
        assert await rest_of(answer) == b""


@pytest.mark.parametrize("sent", [(), (STREAM_HEAD + chunk(TOKEN),)], ids=["error", "cut off"])
@run_async
async def test_the_log_says_that_it_was_stopped_by_hand_and_nothing_else(
    files: Files, sent: tuple[bytes, ...], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with door(files, engine_that_sends(*sent)) as berth, asked(berth) as answer:
        if sent:
            await answer.readuntil(b"\n\n\r\n")
        [load] = (await berth.state())["loads"]
        [one] = load["running_requests"]
        caplog.clear()
        await stop(berth, one["id"])
        await rest_of(answer) if sent else await read_head(answer)
        await until(berth, lambda now: now == [])
    records = [record for record in caplog.records if one["id"] in record.getMessage()]
    assert {record.levelno for record in records} == {logging.INFO}
    by_hand, ended = (record.getMessage() for record in records)
    assert by_hand == (
        f"request {one['id']} is stopped by hand: load {load['id'][:8]}, coder on llama"
    )
    what = "ended before its whole answer was sent" if sent else "failed"
    assert ended.startswith(
        f"request {one['id']} {what}: POST {CHAT} for coding from client unnamed, "
    )
    assert ended.endswith(" s: stopped by hand")
    assert ("400 request_stopped" in ended) == (not sent)
    assert [one for one in caplog.records if one.levelno >= logging.WARNING] == []
    assert "engine stopped" not in caplog.text


@run_async
async def test_the_connection_of_a_stopped_request_is_good_for_the_next(files: Files) -> None:
    """Nothing of the stop is left behind for the client's next request on it."""
    async with door(files, engine_that_sends()) as berth:
        reader, writer = await asyncio.open_connection("127.0.0.1", berth.port)
        key = USER["Authorization"]
        head = f"POST {CHAT} HTTP/1.1\r\nHost: a\r\nAuthorization: {key}\r\nContent-Length: "
        for status in ("400", "200"):
            writer.write(f"{head}{len(BODY)}\r\n\r\n".encode() + BODY)
            if status == "400":
                await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
                [one] = await running(berth)
                await stop(berth, one["id"])
            line, headers = await asyncio.wait_for(read_head(reader), 5)
            assert line.split()[1] == status
            await reader.readexactly(int(headers["content-length"]))
        writer.close()


async def turns(number: int) -> None:
    """Let Berth do a little, so that what comes next falls into another moment each time."""
    for _ in range(number):
        await asyncio.sleep(0)


@pytest.mark.parametrize("stop_first", [True, False])
@run_async
async def test_a_client_that_leaves_at_about_the_same_time(
    files: Files, stop_first: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(TOKEN))
        await writer.drain()
        await engine.go_on.wait()

    async with door(files, FakeEngine(script)) as berth:
        for number in range(12):
            async with asked(berth) as answer:
                await answer.readuntil(b"\n\n\r\n")
                [one] = await running(berth)
                if stop_first:
                    berth.loads.stop_request(one["id"])
                    await turns(number)
            if not stop_first:
                await turns(number)
                with suppress(NotPossible):
                    berth.loads.stop_request(one["id"])
            await until(berth, lambda now: now == [])
        assert berth.launcher.instances[0].asked == 0
    assert [one for one in caplog.records if one.levelno >= logging.WARNING] == []


@run_async
async def test_a_stop_as_the_answer_comes(files: Files) -> None:
    """Either it is stopped and the client is told, or the answer is whole and it is too late."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await engine.go_on.wait()
        writer.write(HEAD + b"Content-Length: %d\r\n\r\n%s" % (len(WHOLE), WHOLE))
        await writer.drain()

    seen = set()
    async with door(files, FakeEngine(script)) as berth:
        engine = berth.launcher.engine
        for number in range(30):
            engine.go_on.clear()
            asking = asyncio.create_task(berth.chat())
            while len(engine.received) <= number:
                await asyncio.sleep(0.01)
            [one] = await running(berth)
            engine.go_on.set()
            await turns(number)
            try:
                berth.loads.stop_request(one["id"])
                stopped = True
            except NotPossible:
                stopped = False
            answer = await asyncio.wait_for(asking, 5)
            assert answer.status == (400 if stopped else 200)
            assert stopped or answer.data == {"model": "coding"}
            seen.add(stopped)
            await until(berth, lambda now: now == [])
    assert seen == {True, False}


@run_async
async def test_a_request_whose_client_does_not_read(files: Files) -> None:
    """It holds the engine back, so stopping it is the only way to end it."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        while True:
            writer.write(chunk(b'data: {"choices":[{"text":"' + b"x" * 65536 + b'"}]}\n\n'))
            await writer.drain()
            engine.bytes_sent += 65536

    engine = FakeEngine(script)
    async with door(files, engine) as berth, asked(berth) as answer:
        await read_head(answer)
        before = -1
        while engine.bytes_sent != before:  # until the engine cannot send any more
            before = engine.bytes_sent
            await asyncio.sleep(0.3)
        [one] = await running(berth)
        assert (await stop(berth, one["id"])).status == 202
        assert await until(berth, lambda now: now == []) == []
        await asyncio.wait_for(engine.caller_left.wait(), 30)
        assert LAST_CHUNK not in await rest_of(answer)
