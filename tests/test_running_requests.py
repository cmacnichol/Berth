"""The requests in flight of each load, as state lists them. The rules are in tests/test_loads.py,
and what counts as output of a stream in tests/test_forward.py."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from conftest import Files
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post, read_head
from fake_omlx import KEEPALIVE, TOKEN
from serving import run_async
from test_front_door import CHAT, OPERATOR, STATE, USER, Door, door, quick_questions  # noqa: F401

STREAMED = b'{"model":"coding","stream":true}'
PROGRESS = b'data: {"choices":[],"prompt_progress":{"total":530,"processed":14}}\n\n'


async def running(berth: Door) -> list[dict[str, Any]]:
    """Of the only load."""
    [load] = (await berth.state())["loads"]
    assert load["in_flight"] == len(load["running_requests"])
    return load["running_requests"]


async def until(
    berth: Door, wanted: Callable[[list[dict[str, Any]]], bool]
) -> list[dict[str, Any]]:
    async with asyncio.timeout(5):
        while not wanted(requests := await running(berth)):
            await asyncio.sleep(0.01)
    return requests


async def silent(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    """Nothing at all until the test says so, as for an answer that is not streamed."""
    await engine.go_on.wait()
    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    writer.write(head + b"Content-Length: 2\r\n\r\n{}")
    await writer.drain()


@asynccontextmanager
async def asking(berth: Door, *requests: tuple[str, str]) -> AsyncIterator[None]:
    """Each name at its path, one after the other, until the engine has them all."""
    received = len(berth.launcher.engine.received)
    tasks = []
    for name, path in requests:
        tasks.append(asyncio.create_task(berth.chat(name, path)))
        async with asyncio.timeout(5):
            while len(berth.launcher.engine.received) < received + len(tasks):
                await asyncio.sleep(0.01)
    try:
        yield
        berth.launcher.engine.go_on.set()
        assert {answer.status for answer in await asyncio.gather(*tasks)} == {200}
    finally:
        for task in tasks:
            task.cancel()


@run_async
async def test_two_names_of_one_load_are_told_apart_and_have_the_ids_of_the_log(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    files.store["model_defaults"]["coder"] = {"profile": {"parallel": 2}}
    async with (
        door(files, FakeEngine(silent)) as berth,
        asking(berth, ("coding", CHAT)),
    ):
        await asyncio.sleep(0.2)
        async with asking(berth, ("coder", "/v1/%63ompletions?user=PRIVATE")):
            queued = asyncio.create_task(berth.chat())
            async with asyncio.timeout(5):
                while not (await berth.state())["loads"][0]["queued"]:
                    await asyncio.sleep(0.01)
            first, second = await running(berth)  # not the one in the queue
            assert (first["name"], second["name"]) == ("coding", "coder")
            assert first["endpoint"] == f"POST {CHAT}"
            assert second["endpoint"] == "POST /v1/completions"  # not as it was sent
            assert 0 <= second["age_s"] < first["age_s"] < 10
            # They were asked 0.2 s apart. Windows' clock steps by 16 ms, so less can be measured.
            assert first["age_s"] - second["age_s"] >= 0.15
            for one in (first, second):
                assert one["last_output_s"] is None
                assert one["client_left"] is False
        assert (await queued).status == 200
        await until(berth, lambda now: now == [])
    for one, asked in ((first, f"POST {CHAT} for coding"), (second, "for coder")):
        said = [record.getMessage() for record in caplog.records if one["id"] in record.message]
        assert len(said) == 3  # it waits, has its place and is answered
        assert asked in said[0] and asked in said[2]


@run_async
async def test_the_last_output_moves_with_output_and_with_nothing_else(files: Files) -> None:
    pieces: asyncio.Queue[bytes] = asyncio.Queue()

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        await writer.drain()
        while piece := await pieces.get():
            writer.write(chunk(piece))
            await writer.drain()
        writer.write(LAST_CHUNK)
        await writer.drain()

    async with (
        door(files, FakeEngine(script)) as berth,
        post(berth.port, CHAT, STREAMED, USER) as answer,
    ):
        await read_head(answer)
        no_output = (b": ping\n\n", KEEPALIVE, PROGRESS)
        for piece in no_output:
            pieces.put_nowait(piece)
        await answer.readuntil(b"prompt_progress")
        [one] = await running(berth)
        assert one["last_output_s"] is None

        pieces.put_nowait(TOKEN)
        [one] = await until(berth, lambda now: now[0]["last_output_s"] is not None)
        assert one["last_output_s"] <= one["age_s"]

        began = asyncio.get_running_loop().time()
        await answer.readuntil(TOKEN)
        for _ in range(3):
            await asyncio.sleep(0.1)
            for piece in no_output:
                pieces.put_nowait(piece)
            await answer.readuntil(b"prompt_progress")
        silent_for = asyncio.get_running_loop().time() - began
        [one] = await running(berth)
        assert one["last_output_s"] >= silent_for - 0.05 >= 0.2

        pieces.put_nowait(TOKEN)
        await until(berth, lambda now: now[0]["last_output_s"] < 0.2)
        pieces.put_nowait(b"")
        await answer.readuntil(LAST_CHUNK)
        await until(berth, lambda now: now == [])


@pytest.mark.parametrize(("task", "path"), [("chat", CHAT), ("embeddings", "/v1/embeddings")])
@run_async
async def test_an_answer_that_is_not_streamed_has_no_last_output(
    files: Files, task: str, path: str
) -> None:
    """Also when the engine sends spaces early to keep the connection open, or its first half."""
    files.store["workloads"]["coding"]["profile"] = {"task": task}

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n")
        writer.write(b'Content-Length: 13\r\n\r\n  {"data":')
        await writer.drain()
        await engine.go_on.wait()
        writer.write(b"[]}")
        await writer.drain()

    async with (
        door(files, FakeEngine(script)) as berth,
        post(berth.port, path, b'{"model":"coding"}', USER) as answer,
    ):
        await answer.readuntil(b"\r\n  ")  # so Berth has what the engine has sent
        await asyncio.sleep(0.05)
        [one] = await running(berth)
        assert (one["endpoint"], one["last_output_s"]) == (f"POST {path}", None)
        berth.launcher.engine.go_on.set()
        assert (await answer.readuntil(b"]}")).endswith(b'{"data":[]}')


@pytest.mark.usefixtures("quick_questions")
@run_async
async def test_a_client_that_has_left_is_marked_until_the_engine_is_done(files: Files) -> None:
    async with door(files, FakeEngine(silent)) as berth:
        async with post(berth.port, CHAT, b'{"model":"coding"}', USER):
            await berth.launcher.engine.got_request.wait()
            berth.launcher.instances[0].working_on = 1
            [before] = await running(berth)
            assert before["client_left"] is False
        [one] = await until(berth, lambda now: now[0]["client_left"])
        assert one["id"] == before["id"]
        await asyncio.sleep(0.2)  # the engine is asked every 0.05 s
        assert [one["client_left"] for one in await running(berth)] == [True]
        berth.launcher.instances[0].working_on = 0
        await until(berth, lambda now: now == [])


@run_async
async def test_state_has_no_text_of_a_request_or_an_answer_nor_who_sent_it(files: Files) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if b"stream" in engine.received[-1].body:
            writer.write(STREAM_HEAD + chunk(TOKEN.replace(b"hi", b"PRIVATE")))
        else:
            writer.write(b"HTTP/1.1 200 PRIVATE\r\nPRIVATE: 1\r\n\r\n" + b'{"PRIVATE":')
        await writer.drain()
        await engine.go_on.wait()

    files.store["model_defaults"]["coder"] = {"profile": {"parallel": 2}}
    headers = USER | {"X-Forwarded-For": "192.0.2.77", "User-Agent": "PRIVATE", "PRIVATE": "1"}
    bodies = [
        json.dumps({"model": "coding", "user": "PRIVATE", "PRIVATE": 1, **more}).encode()
        for more in ({}, {"stream": True})
    ]
    async with (
        door(files, FakeEngine(script)) as berth,
        post(berth.port, CHAT + "?PRIVATE=PRIVATE", bodies[0], headers),
        post(berth.port, CHAT + "?PRIVATE=PRIVATE", bodies[1], headers) as answer,
    ):
        await answer.readuntil(b"PRIVATE")
        requests = await until(berth, lambda now: len(now) == 2)
        assert sorted(one["last_output_s"] is None for one in requests) == [False, True]
        assert {key for one in requests for key in one} == {
            *("id", "name", "endpoint", "age_s", "last_output_s", "client_left", "stopped"),
            "measurement",
        }
        url = f"http://127.0.0.1:{berth.port}{STATE}"
        async with berth.session.get(url, headers=OPERATOR) as state:
            shown = await state.text()
        assert '"running_requests"' in shown
        for private in ("PRIVATE", "192.0.2.77", "127.0.0.1", "inference-key"):
            assert private not in shown


@run_async
async def test_an_inference_key_does_not_see_the_list(files: Files) -> None:
    async with (
        door(files, FakeEngine(silent)) as berth,
        asking(berth, ("coding", CHAT)),
    ):
        [one] = await running(berth)
        refused = await berth.call("GET", STATE)
        assert refused.error == (401, "invalid_api_key")
        for answer in (refused, await berth.call("GET", "/v1/models")):
            assert one["id"] not in json.dumps(answer.data)
            assert "running_requests" not in json.dumps(answer.data)
