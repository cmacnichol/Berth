"""What each request counts as in the usage totals, over HTTP. How they are kept is in
tests/test_usage.py, Berth stopping in tests/test_serve.py and images in
tests/test_mlx_serve_images.py."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from conftest import Files
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post
from serving import run_async
from test_front_door import (  # noqa: F401
    CHAT,
    OPERATOR,
    USER,
    Door,
    door,
    only_these,
    quick_questions,
)
from test_stopping_requests import rest_of, stop

from berth import front_door as front_door_module
from berth.instance import EngineError

pytestmark = pytest.mark.usefixtures("quick_questions")

OUTCOMES = ("answered", "failed", "refused", "left")
STREAM = b'{"model":"coding","stream":true}'
TOKEN = b'data: {"model":"coder","choices":[{"delta":{"content":"hi"}}]}\n\n'
DONE = b"data: [DONE]\n\n"
COUNTS = b'"usage":{"prompt_tokens":100,"completion_tokens":20}'
USAGE = b'data: {"model":"coder","choices":[],%b}\n\n' % COUNTS
ERROR = b'data: {"error":{"message":"PRIVATE"}}\n\n'
LONG_ERROR = ERROR.replace(b"PRIVATE", b"PRIVATE" * 3000)

Script = Callable[[FakeEngine, asyncio.StreamWriter], Awaitable[None]]


def whole(body: bytes, status: str = "200 OK") -> Script:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        head = f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
        writer.write(head.encode() + b"Content-Length: %d\r\n\r\n%b" % (len(body), body))
        await writer.drain()

    return script


def events(*sent: bytes, ends: bool = True, pause_s: float = 0.01) -> Script:
    """Each in a piece of its own, with a pause after it. A clock of Windows moves on only every
    16 ms, so a test that needs a time above 0 needs a longer pause."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        for one in sent:
            writer.write(chunk(one))
            await writer.drain()
            await asyncio.sleep(pause_s)
        if ends:
            writer.write(LAST_CHUNK)
            await writer.drain()

    return script


def half(*sent: bytes) -> Script:
    """These, and then nothing until the test says so."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        for one in sent:
            writer.write(one)
            await writer.drain()
        await engine.go_on.wait()

    return script


async def outcome(berth: Door) -> dict[str, Any]:
    """The totals, of which there may be one request only. As a request ends a moment after its
    client has left, this waits for it."""
    async with asyncio.timeout(5):
        while not await berth.usage():
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    [row] = await berth.usage()
    assert sum(row[name] for name in OUTCOMES) == 1
    return row


def as_what(row: dict[str, Any]) -> tuple[str, bool]:
    """The outcome, and whether it had a place."""
    [found] = [name for name in OUTCOMES if row[name]]
    return found, bool(row["placed"])


async def read_all(berth: Door, body: bytes = STREAM) -> bytes:
    async with post(berth.port, CHAT, body, USER | {"Connection": "close"}) as answer:
        return await rest_of(answer)


# --- The four outcomes ---


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (whole(b'{"model":"coder",%b}' % COUNTS), "answered"),
        (whole(b"[1]"), "answered"),
        (whole(b'{"model":"coder","error":null}'), "answered"),
        (events(TOKEN, USAGE, DONE), "answered"),
        (whole(b'{"error":{"message":"PRIVATE"}}', "500 Oops"), "failed"),
        (whole(b'{"error":{"message":"PRIVATE"}}', "400 Bad Request"), "failed"),
        (whole(b'{"error":{"message":"PRIVATE"}}'), "failed"),
        (whole(b'{"response":{"error":{"message":"PRIVATE"}}}'), "failed"),
        (whole(b'{"type":"error","message":"PRIVATE"}'), "failed"),
        (events(TOKEN, ERROR), "failed"),
        (events(TOKEN, ERROR, DONE), "failed"),
        (events(ERROR), "failed"),
        (events(b'data: {"type":"response.failed","response":{"error":{}}}\n\n'), "failed"),
        (events(b'data: {"type":"error"}'), "failed"),
        (events(TOKEN, TOKEN, ends=False), "failed"),
        (events(TOKEN, DONE, ends=False), "failed"),
        (events(ends=False), "failed"),
    ],
    ids=[
        *("whole", "a list", "an error that is null", "a stream"),
        *("an error status", "a 400 of the engine"),
        *("an error with 200", "one in the response", "one by its type"),
        *("an error in a stream", "one before the end mark", "nothing but an error"),
        *("a response that failed", "an error by its type, without its last line"),
        *("a stream cut off", "one cut off behind its end mark", "one cut off at the start"),
    ],
)
@run_async
async def test_what_the_engine_answers(files: Files, script: Script, expected: str) -> None:
    async with door(files, FakeEngine(script)) as berth:
        await read_all(berth)
        assert as_what(await outcome(berth)) == (expected, True)


@run_async
async def test_an_engine_that_does_not_answer(files: Files) -> None:
    async def hang_up(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.transport.abort()

    async with door(files, FakeEngine(hang_up)) as berth:
        assert (await berth.chat()).status == 502
        row = await outcome(berth)
        assert as_what(row) == ("failed", True)
        assert (row["tokens_unknown"], row["total_s"]) == (1, 0)


@run_async
async def test_an_answer_that_is_not_streamed_and_is_cut_off(files: Files) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"model":"coder"')
        await writer.drain()

    async with door(files, FakeEngine(script)) as berth:
        assert b'{"model":"coder"' in await read_all(berth)
        assert as_what(await outcome(berth)) == ("failed", True)


@pytest.mark.parametrize("begun", [False, True])
@run_async
async def test_berth_itself_fails(
    files: Files, begun: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(request: Any, *_: Any) -> None:
        if begun:
            response = front_door_module.web.StreamResponse()
            await response.prepare(request)
            await response.write(b"half")
        raise KeyError("PRIVATE")

    monkeypatch.setattr(front_door_module, "forward", broken)
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        assert (b"500 Internal" in await read_all(berth)) is not begun
        assert as_what(await outcome(berth)) == ("failed", True)


@pytest.mark.parametrize("begun", [False, True], ids=["before its answer", "in its answer"])
@run_async
async def test_a_request_that_is_stopped_by_hand(files: Files, begun: bool) -> None:
    """An engine got it, its client was still there, and no whole answer came back."""
    script = half(STREAM_HEAD + chunk(TOKEN)) if begun else half()
    async with door(files, FakeEngine(script)) as berth:
        asked = asyncio.create_task(read_all(berth))
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        await asyncio.sleep(0.05)
        [load] = (await berth.state())["loads"]
        assert (await stop(berth, load["running_requests"][0]["id"])).status == 202
        assert (b"request_stopped" in await asked) is not begun
        assert as_what(await outcome(berth)) == ("failed", True)


@run_async
async def test_the_hold_limit(files: Files) -> None:
    files.host["hold_s"] = 0.1
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        berth.launcher.start_s = 0.4
        assert (await berth.chat()).error == (503, "model_not_ready")
        row = await outcome(berth)
        assert as_what(row) == ("refused", False)
        assert (row["wait_s"], row["total_s"], row["tokens_unknown"]) == (0, 0, 0)


@run_async
async def test_a_load_that_fails(files: Files) -> None:
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        berth.launcher.start_error = EngineError("the engine ended with exit code 3")
        assert (await berth.chat()).error == (502, "load_failed")
        assert as_what(await outcome(berth)) == ("refused", False)


@run_async
async def test_a_name_that_cannot_be_served(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "nothing"}
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        assert (await berth.chat("broken")).error == (503, "model_unavailable")
        assert as_what(await outcome(berth)) == ("refused", False)
        [row] = await berth.usage("requested_model,alias,revision,engine,task")
        assert row["requested_model"] == "broken"
        assert (row["alias"], row["revision"], row["engine"]) == (None, None, None)


@run_async
async def test_the_wrong_task_counts_under_the_endpoint_it_was_sent_to(files: Files) -> None:
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        assert (await berth.chat(path="/v1/rerank")).error == (400, "wrong_task")
        assert as_what(await outcome(berth)) == ("refused", False)
        [row] = await berth.usage("alias,engine,task")
        assert (row["alias"], row["engine"], row["task"]) == ("coder", "llama", "rerank")


@run_async
async def test_a_host_that_is_reserved(files: Files) -> None:
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        body = b'{"for": "a benchmark", "seconds": 60}'
        reserved = await berth.call("POST", "/api/v1/reservation", body, OPERATOR)
        assert reserved.status in (200, 201)
        assert (await berth.chat()).error == (503, "host_reserved")
        assert as_what(await outcome(berth)) == ("refused", False)


@run_async
async def test_a_client_that_leaves_while_its_model_loads(files: Files) -> None:
    async with door(files, FakeEngine(whole(b"{}"))) as berth:
        berth.launcher.start_s = 0.3
        async with post(berth.port, CHAT, STREAM, USER):
            await berth.until_loads_are("loading")
        row = await outcome(berth)
        assert as_what(row) == ("left", False)
        assert (row["wait_s"], row["tokens_unknown"]) == (0, 0)


@run_async
async def test_a_client_that_leaves_the_queue(files: Files) -> None:
    async with (
        door(files, FakeEngine(half(STREAM_HEAD + chunk(TOKEN)))) as berth,
        post(berth.port, CHAT, STREAM, USER),
    ):
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        async with post(berth.port, CHAT, b'{"model":"coder"}', USER):
            async with asyncio.timeout(5):
                while (await berth.state())["loads"][0]["queued"] == 0:
                    await asyncio.sleep(0.01)
        assert as_what(await outcome(berth)) == ("left", False)
        [row] = await berth.usage("requested_model,alias")
        assert (row["requested_model"], row["alias"]) == ("coder", "coder")


HALVES = {
    "before the engine answers": (),
    "during a stream": (STREAM_HEAD + chunk(TOKEN),),
    "during an answer that is not streamed": (
        b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n",
        b'{"mod',
    ),
}


@pytest.mark.parametrize("sent", HALVES.values(), ids=HALVES)
@run_async
async def test_a_client_that_leaves_with_a_place(files: Files, sent: tuple[bytes, ...]) -> None:
    async with door(files, FakeEngine(half(*sent))) as berth:
        async with post(berth.port, CHAT, STREAM, USER):
            await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
            await asyncio.sleep(0.05)
        row = await outcome(berth)
        assert as_what(row) == ("left", True)
        assert (row["tokens_unknown"], row["total_s"]) == (1, 0)


@run_async
async def test_a_client_that_left_right_before_berth_cuts_off_has_left(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its handler is cancelled and has not ended yet when Berth looks at what is left."""
    wait = asyncio.wait
    async with (
        door(files, FakeEngine(half(STREAM_HEAD + chunk(TOKEN)))) as berth,
        post(berth.port, CHAT, STREAM, USER),
    ):
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        assert berth.front is not None
        [handler] = berth.front._handlers

        async def and_the_client_leaves(tasks: Any, **options: Any) -> Any:
            monkeypatch.undo()
            waited = await wait(tasks, **options)
            handler.cancel()  # as aiohttp does
            return waited

        monkeypatch.setattr(asyncio, "wait", and_the_client_leaves)
        await berth.front.cut_off(0.01)
        assert as_what(await outcome(berth)) == ("left", True)


@run_async
async def test_a_client_that_stops_reading_and_leaves(files: Files) -> None:
    """Berth is writing to it then, and does not wait for the engine."""

    async def flood(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        while not engine.go_on.is_set():
            writer.write(chunk(TOKEN * 1000))
            await writer.drain()

    async with door(files, FakeEngine(flood)) as berth:
        async with post(berth.port, CHAT, STREAM, USER) as answer:
            await answer.readexactly(1000)
            await asyncio.sleep(0.2)
        assert as_what(await outcome(berth)) == ("left", True)


@pytest.mark.parametrize(
    ("sent", "expected"),
    [(TOKEN + USAGE + DONE, "answered"), (TOKEN + ERROR, "failed"), (TOKEN + USAGE, "left")],
    ids=["after the end mark", "after an error", "before the end mark"],
)
@run_async
async def test_a_client_that_leaves_as_soon_as_it_has_what_it_wants(
    files: Files, sent: bytes, expected: str
) -> None:
    """Some client libraries close the connection at the end mark, before the engine has."""
    async with door(files, FakeEngine(half(STREAM_HEAD + chunk(sent)))) as berth:
        async with post(berth.port, CHAT, STREAM, USER) as answer:
            await answer.readuntil(sent[-10:])
        row = await outcome(berth)
        assert as_what(row) == (expected, True)
        assert (row["output_tokens"], row["tokens_unknown"]) == (
            (0, 1) if expected == "failed" else (20, 0)
        )


@run_async
async def test_what_does_not_count(files: Files) -> None:
    async with door(files, FakeEngine(whole(b'{"model":"coder"}'))) as berth:
        await berth.models()
        await berth.chat("PRIVATE")
        await berth.call("POST", CHAT, b"no json")
        await berth.call("POST", CHAT, b'{"model":7}')
        await berth.call("POST", CHAT, b'{"model":"coding"}', {})
        await berth.call("POST", CHAT, b'{"model":"coding"}', {"Authorization": "Bearer PRIVATE"})
        await berth.call("POST", CHAT, b'{"model":"coding"}', OPERATOR)
        await berth.call("GET", CHAT)
        await berth.call("POST", "/v1/nothing", b'{"model":"coding"}')
        adapter = b'{"model":"coding","lora_path":"PRIVATE"}'
        assert (await berth.call("POST", "/v1/images/generations", adapter)).status == 400
        assert await berth.usage() == []


@run_async
async def test_a_measurement_does_not_count(files: Files) -> None:
    """It is Berth's own, and came to no endpoint for inference."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await events(TOKEN, USAGE, DONE)(engine, writer)

    async with door(files, FakeEngine(script)) as berth:
        asked = await berth.call("POST", "/api/v1/measurements", b'{"model":"coding"}', OPERATOR)
        assert asked.status == 202, asked.data
        async with asyncio.timeout(10):
            while (await berth.state())["measurements"]["running"]:
                await asyncio.sleep(0.02)
        assert berth.launcher.engine.received
        assert await berth.usage() == []


# --- Names ---


@run_async
async def test_by_client_workload_and_model(files: Files) -> None:
    files.store["workloads"]["second"] = {"alias": "coder"}
    async with door(files, FakeEngine(whole(b'{"model":"coder",%b}' % COUNTS))) as berth:
        await only_these(berth, "inference-key", "key-of-a client=app-a", "key-of-b client=app-b")
        for key, names in {
            "key-of-a": ("coding", "coding", "second"),
            "key-of-b": ("second", "coder"),
            "inference-key": ("coding",),
        }.items():
            headers = {"Authorization": f"Bearer {key}"}
            for name in names:
                body = json.dumps({"model": name}).encode()
                assert (await berth.call("POST", CHAT, body, headers)).status == 200

        async def answered(by: str) -> dict[str | None, tuple[int, int]]:
            return {
                row[by]: (row["answered"], row["input_tokens"]) for row in await berth.usage(by)
            }

        for _ in range(2):
            assert await answered("client") == {
                **{"app-a": (3, 300), "app-b": (2, 200), "unnamed": (1, 100)}
            }
            assert await answered("requested_model") == {
                **{"coding": (3, 300), "second": (2, 200), "coder": (1, 100)}
            }
            assert await answered("alias") == {"coder": (6, 600)}
            assert await answered("engine") == {"llama": (6, 600)}
            assert await answered("revision") == {None: (6, 600)}
            assert await answered("task") == {"chat": (6, 600)}


@run_async
async def test_the_load_that_got_the_request_counts_and_not_what_the_workload_became(
    files: Files,
) -> None:
    files.add_file("second.gguf", 1_000_000)
    model = {"format": "gguf", "files": {"model": files.path("second.gguf")}}
    files.store["models"]["second"] = model

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await engine.go_on.wait()
        await whole(b"{}")(engine, writer)

    async with door(files, FakeEngine(script)) as berth:
        asked = asyncio.create_task(berth.chat())
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data["version"]
        url = f"/api/v1/workloads/coding?version={version}&confirm=true"
        assert (await berth.call("PUT", url, b'{"alias":"second"}', OPERATOR)).status == 200
        berth.launcher.engine.go_on.set()
        assert (await asked).status == 200
        [row] = await berth.usage("alias")
        assert (row["alias"], row["answered"]) == ("coder", 1)


# --- Tokens and times ---


@pytest.mark.parametrize(
    ("path", "task", "answer", "tokens"),
    [
        (CHAT, "chat", COUNTS, (100, 0, 20)),
        ("/v1/completions", "chat", COUNTS, (100, 0, 20)),
        (
            "/v1/responses",
            "chat",
            b'"usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":60},'
            b'"output_tokens":20}',
            (100, 60, 20),
        ),
        (
            "/v1/embeddings",
            "embeddings",
            b'"usage":{"prompt_tokens":7,"total_tokens":7}',
            (7, 0, 0),
        ),
        ("/v1/rerank", "rerank", b'"usage":{"total_tokens":9}', (9, 0, 0)),
        (CHAT, "chat", b'"text":"\\"usage\\":{\\"prompt_tokens\\":9}"', None),
    ],
)
@run_async
async def test_tokens_by_endpoint(
    files: Files, path: str, task: str, answer: bytes, tokens: tuple[int, int, int] | None
) -> None:
    files.store["workloads"]["coding"]["profile"] = {"task": task}
    async with door(files, FakeEngine(whole(b'{"model":"coder",%b}' % answer))) as berth:
        for _ in range(2):
            assert (await berth.chat(path=path)).status == 200
        [row] = await berth.usage("task")
    assert (row["task"], row["answered"], row["placed"]) == (task, 2, 2)
    assert row["tokens_unknown"] == (0 if tokens else 2)
    assert (row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == tuple(
        2 * count for count in tokens or (0, 0, 0)
    )


@run_async
async def test_the_timings_of_a_stream_from_llama_server(files: Files) -> None:
    timed = b'data: {"choices":[],"timings":{"prompt_n":40,"cache_n":60,"predicted_n":20}}\n\n'
    async with door(files, FakeEngine(events(TOKEN, timed, DONE))) as berth:
        await read_all(berth)
        row = await outcome(berth)
    assert (row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == (100, 60, 20)


@run_async
async def test_a_compressed_answer_has_no_counts(files: Files) -> None:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        body = b'{"error":"as it stands here it would be one",%b}' % COUNTS
        head = b"HTTP/1.1 200 OK\r\nContent-Encoding: x-odd\r\nContent-Length: %d\r\n\r\n"
        writer.write(head % len(body) + body)
        await writer.drain()

    async with door(files, FakeEngine(script)) as berth:
        await read_all(berth)
        row = await outcome(berth)
    assert (row["answered"], row["tokens_unknown"], row["input_tokens"]) == (1, 1, 0)


@run_async
async def test_the_times(files: Files) -> None:
    """The load takes 0.2 s, the first output 0.2 s more, and the rest another 0.2 s."""

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(b": a sign of life\n\n"))
        await asyncio.sleep(0.2)
        writer.write(chunk(TOKEN))
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.write(chunk(TOKEN) + LAST_CHUNK)
        await writer.drain()

    async with door(files, FakeEngine(script)) as berth:
        berth.launcher.start_s = 0.2
        began = time.monotonic()
        await read_all(berth)
        took = time.monotonic() - began
        row = await outcome(berth)
    assert row["time_to_first_token_requests"] == 1
    assert 0.15 < row["wait_s"] < took - 0.35
    assert 0.15 < row["time_to_first_token_s"] < took - 0.35
    assert 0.55 < row["total_s"] < took + 0.02


@pytest.mark.parametrize(
    ("script", "requests"),
    [
        (events(ERROR, DONE), 0),
        (events(TOKEN, ERROR, DONE), 1),
        (events(TOKEN + ERROR + DONE), 1),
        (events(ERROR + TOKEN + DONE), 0),
        (events(*(LONG_ERROR[at : at + 5000] for at in range(0, len(LONG_ERROR), 5000))), 0),
        (events(TOKEN, ends=False), 1),
        (events(b": nothing\n\n", ends=False), 0),
        (whole(b'{"model":"coder"}'), 0),
    ],
    ids=[
        *("only an error", "an error later", "an error in the same piece", "an error first"),
        *("an error in several pieces", "cut off later", "no output", "not streamed"),
    ],
)
@run_async
async def test_an_error_is_no_first_token(files: Files, script: Script, requests: int) -> None:
    async with door(files, FakeEngine(script)) as berth:
        await read_all(berth)
        assert (await outcome(berth))["time_to_first_token_requests"] == requests


# --- Around them ---


@run_async
async def test_requests_are_answered_while_the_file_cannot_be_used(files: Files) -> None:
    folder = files.root / "data" / "usage.sqlite3"
    folder.mkdir()  # which is no file, and cannot be one
    async with door(files, FakeEngine(whole(b'{"model":"coder"}'))) as berth:
        for _ in range(3):
            assert (await berth.chat()).status == 200
        answer = await berth.call("GET", "/api/v1/usage", headers=OPERATOR)
        assert (answer.status, answer.data["state"]) == (200, "not_written")
        assert [row["answered"] for row in answer.data["rows"]] == [3]


@run_async
async def test_nothing_private_is_kept_logged_or_answered(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    said = b'{"model":"coder","choices":[{"text":"PRIVATE"}],"id":"PRIVATE",%b}'
    async with door(files, FakeEngine(whole(said % COUNTS))) as berth:
        for name in ("coding", "PRIVATE"):
            body = json.dumps({"model": name, "prompt": "PRIVATE", "user": "PRIVATE"}).encode()
            await berth.call("POST", f"{CHAT}?key=PRIVATE", body, USER | {"X-Name": "PRIVATE"})
        columns = "client,requested_model,alias,revision,engine,task"
        rows = json.dumps(await berth.usage(columns))
    kept = (files.root / "data" / "usage.sqlite3").read_bytes()
    assert b"coding" in kept and "coding" in rows
    for private in ("PRIVATE", "inference-key", "admin-key", "127.0.0.1", str(files.root)):
        assert private.encode() not in kept
        assert private not in rows
        assert private not in caplog.text


# --- The endpoint ---


@run_async
async def test_what_the_api_answers(files: Files) -> None:
    async with door(files, FakeEngine(whole(b'{"model":"coder",%b}' % COUNTS))) as berth:
        assert (await berth.chat()).status == 200

        async def ask(query: str, headers: dict[str, str] = OPERATOR) -> Any:
            return await berth.call("GET", f"/api/v1/usage{query}", headers=headers)

        answer = await ask(
            "?from=2026-12-01T00:30:00.254Z&to=2126-01-01T00:00:00Z&by=client,revision"
        )
        assert answer.status == 200
        assert answer.headers["Cache-Control"] == "no-store"
        [row] = answer.data.pop("rows")
        since = answer.data.pop("since")
        assert since.endswith(":00:00Z")
        assert answer.data == {
            "state": "ok",
            "from": "2026-12-01T00:00:00Z",
            "to": "2126-01-01T00:00:00Z",
            "step": "day",
        }
        assert row["start"] == f"{since[:10]}T00:00:00Z"
        assert list(row) == [
            *("start", "client", "revision", "answered", "failed", "refused", "left", "placed"),
            *("input_tokens", "cached_tokens", "output_tokens", "tokens_unknown", "wait_s"),
            *("time_to_first_token_s", "time_to_first_token_requests", "total_s"),
        ]
        assert (row["client"], row["revision"], row["input_tokens"]) == ("unnamed", None, 100)

        for query, name in (
            ("?from=yesterday", "'from'"),
            ("?to=2026-12-01", "'to'"),
            ("?step=week", "'step'"),
            ("?by=name", "'by'"),
            ("?by=client&by=task", "'by'"),
            ("?since=1", "'since'"),
        ):
            refused = await ask(query)
            assert refused.error == (400, None)
            assert name in refused.message

        for headers in ({}, USER):
            assert (await ask("", headers)).error == (401, "invalid_api_key")


@run_async
async def test_totals_that_are_turned_off(files: Files) -> None:
    files.host["usage_keep_days"] = 0
    async with door(files, FakeEngine(whole(b'{"model":"coder"}'))) as berth:
        assert (await berth.chat()).status == 200
        answer = await berth.call("GET", "/api/v1/usage?by=client", headers=OPERATOR)
        assert (answer.data["state"], answer.data["since"], answer.data["rows"]) == (
            "off",
            None,
            [],
        )
        assert (await berth.call("GET", "/api/v1/usage?by=x", headers=OPERATOR)).status == 400
    assert not (files.root / "data" / "usage.sqlite3").exists()
