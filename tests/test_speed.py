"""Measuring how fast a name answers: the decisions alone, then how the answer is read, then over
HTTP with every kind of engine."""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from typing import Any

import fake_chat
import pytest
from aiohttp import ClientError
from conftest import Files
from fake_catalog import FakeCatalog
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk
from fake_omlx import KEEPALIVE, ROLE, TOKEN, FakeOmlx
from scheduling import GB, model
from serving import run_async
from test_catalog_serving import start as start_with_catalog
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, echo, quick_questions  # noqa: F401
from test_hooks import RELEASED, refused, release
from test_hooks import state as state_for_catalog
from test_load_command import command, until_loaded
from test_loads import NOON, Host
from test_mlx_serve import cleaned, engines  # noqa: F401
from test_mlx_serve_images import add_pictures
from test_omlx import berth_with
from test_reservation import RESERVATION, end, reserve, reserving
from test_sessions import Browser

from berth import omlx as omlx_module
from berth import speed
from berth.answer_facts import is_output
from berth.instance import Measured
from berth.loads import (
    HoldExpired,
    HostReserved,
    LoadFailed,
    OtherWork,
    Phase,
    Rejected,
    Request,
    UnknownName,
)
from berth.processes import LOCK_NAME
from berth.speed import AnswerReader, Speeds, request_body
from berth.usage_file import FILE_NAME as USAGE_FILE

MEASUREMENTS = "/api/v1/measurements"

# --- What it is for the scheduler ---


def measure(berth: Host, name: str) -> Request:
    request = berth.loads.arrive(name, berth.now, NOON, measurement=OtherWork())
    berth.decide()
    return request


def seen_beside(request: Request) -> tuple[bool, bool]:
    assert request.measurement is not None
    return request.measurement.in_load, request.measurement.on_host


def test_it_loads_the_model_and_is_no_request_of_a_client() -> None:
    berth = Host(model("a", revision="r1"))
    request = measure(berth, "a")
    berth.settle()
    assert berth.placed == [request]
    load = berth.load("a")
    assert (load.in_flight, load.last_request_at) == (1, None)
    assert [one.measurement for one in load.running_requests] == [True]
    berth.finish(request)
    assert berth.load("a").last_request_at is None
    assert berth.counts() == {}

    berth.serve("a")
    before = berth.load("a").last_request_at
    assert before is not None and berth.counts() == {"a@r1": 1}
    berth.now += 100
    berth.finish(measure(berth, "a"))
    assert berth.load("a").last_request_at == before
    assert berth.counts() == {"a@r1": 1}


def test_idle_unload_counts_from_its_end() -> None:
    berth = Host(model("a", idle_unload_s=60))
    berth.serve("a")
    berth.wait(50)
    request = measure(berth, "a")
    berth.wait(500)
    berth.finish(request)
    berth.wait(59)
    assert berth.log == ["start a"]
    berth.wait(1)
    assert berth.log == ["start a", "stop a"]


def test_it_waits_without_a_limit_and_requests_behind_it_do_not() -> None:
    berth = Host(model("a"))
    running = berth.ask("a")
    berth.settle()
    request = measure(berth, "a")
    behind = berth.ask("a")
    berth.wait(119)
    assert not berth.refused
    berth.wait(1)
    assert [type(error) for error in berth.refused.values()] == [HoldExpired]
    assert behind in berth.refused
    berth.wait(10_000)
    berth.finish(running)
    assert berth.placed == [running, request]


def test_an_idle_model_is_evicted_for_it_and_a_resident_or_busy_one_is_not() -> None:
    berth = Host(model("r", 2, resident=True), model("idle", 3), model("busy", 4), model("a", 5))
    berth.settle()
    berth.serve("idle")
    running = berth.ask("busy")
    berth.settle()
    request = measure(berth, "a")
    berth.wait(10_000)
    assert berth.log[3:] == ["stop idle"]
    assert berth.load("r").draining is None
    berth.settle()
    assert request not in berth.placed
    berth.finish(running)
    berth.settle()
    assert berth.log[4:] == ["stop busy", "start a"]
    assert berth.placed[-1] is request


def test_a_model_is_not_evicted_while_it_is_measured() -> None:
    berth = Host(model("a"), model("b"))
    request = measure(berth, "a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(100)
    assert berth.log == ["start a"]
    berth.finish(request)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed


def test_it_takes_its_turn_and_keeps_to_the_parallel_limit() -> None:
    berth = Host(model("a", parallel=2))
    first, second = berth.ask("a"), berth.ask("a")
    berth.settle()
    request, last = measure(berth, "a"), berth.ask("a")
    assert berth.placed == [first, second]
    berth.finish(second)
    assert berth.placed == [first, second, request]
    berth.finish(first)
    assert berth.placed == [first, second, request, last]


def test_it_learns_what_else_its_load_was_doing() -> None:
    berth = Host(model("a", parallel=2))
    alone = measure(berth, "a")
    berth.settle()
    berth.finish(alone)
    assert seen_beside(alone) == (False, False)

    before = berth.ask("a")
    berth.finish(before)
    after = measure(berth, "a")
    assert seen_beside(after) == (False, False)
    berth.finish(berth.ask("a"))  # however short
    berth.finish(after)
    assert seen_beside(after) == (True, False)
    assert seen_beside(alone) == (False, False)


@pytest.mark.parametrize("loading", [True, False])
def test_it_learns_whether_another_load_was_at_work(loading: bool) -> None:
    berth = Host(model("a", 3), model("b", 3), model("idle", 3))
    berth.serve("idle")
    berth.serve("b")
    if loading:
        berth.loads.unload(berth.load("b").id)
        berth.decide()
        berth.settle()
    request = measure(berth, "a")
    berth.settle()
    assert seen_beside(request) == (False, False)  # the others are loaded, and idle
    if loading:
        berth.command("b")
        assert berth.load("b").phase is Phase.LOADING
    else:
        berth.ask("b")
    assert seen_beside(request) == (False, True)


def test_a_name_that_a_request_is_refused_for_is_not_measured_either() -> None:
    models = model("r", 5, resident=True), model("big", 6), model("a", 5)
    berth = Host(*models, rejected={"broken": ["its file is missing"]})
    berth.loads.check("a", berth.now)
    for name, kind in (("nothing", UnknownName), ("broken", Rejected), ("big", Rejected)):
        with pytest.raises(kind):
            berth.loads.check(name, berth.now)
    assert berth.phases().keys() == {"r"}  # asking changes nothing


def test_none_begins_while_the_host_is_reserved_and_one_from_before_goes_on() -> None:
    berth = Host(model("a"), model("b", 11), rejected={"broken": ["its file is missing"]})
    before = measure(berth, "a")
    reserve(berth)
    with pytest.raises(HostReserved):
        berth.loads.check("a", berth.now)
    with pytest.raises(HostReserved):
        measure(berth, "a")
    for name in ("b", "broken"):  # trying these again is of no use
        with pytest.raises(Rejected):
            berth.loads.check(name, berth.now)
    berth.settle()
    assert berth.placed == [before]
    berth.finish(before)
    end(berth)
    berth.loads.check("a", berth.now)
    after = measure(berth, "a")
    berth.settle()
    assert berth.placed == [before, after]


def test_a_reservation_that_has_run_out_keeps_none_away() -> None:
    berth = Host(model("a"))
    reserve(berth, 5)
    berth.loads.check("a", berth.now + 5)  # also when nothing was decided since


def test_a_load_that_fails_ends_it_with_the_reason() -> None:
    berth = Host(model("a"))
    request = measure(berth, "a")
    berth.loads.failed(berth.starting.pop(), "it broke")
    berth.decide()
    assert isinstance(berth.refused[request], LoadFailed)
    again = measure(berth, "a")
    berth.settle()
    assert again in berth.placed


# --- What is asked ---


def test_the_prompt_is_the_same_except_for_its_beginning() -> None:
    first, second = (json.loads(request_body("m")) for _ in range(2))
    prompts = [body["messages"][0].pop("content") for body in (first, second)]
    assert first == second
    assert first["model"] == "m" and first["stream"] is True
    assert first["stream_options"] == {"include_usage": True}
    assert first["max_tokens"] == speed.ANSWER_TOKENS
    starts, texts = zip(*(prompt.split(". ", 1) for prompt in prompts), strict=True)
    assert starts[0] != starts[1] and texts[0] == texts[1]
    assert {len(start) for start in starts} == {len("Measurement 12345678")}
    # With the longest answer it fits even where a word takes two tokens.
    assert 700 < len(prompts[0].split()) < (speed.CONTEXT_NEEDED - speed.ANSWER_TOKENS) / 2


# --- How the answer is read ---


def usage(**counts: Any) -> bytes:
    return b"data: " + json.dumps({"choices": [], "usage": counts}).encode() + b"\n\n"


DONE = b"data: [DONE]\n\n"
LAST = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}\n\n'
COUNTED = usage(prompt_tokens=1000, completion_tokens=101)
NOTHING = Speeds(None, None, None, None, None, None)


def read(*pieces: tuple[float, bytes]) -> AnswerReader:
    reader = AnswerReader()
    for at, data in pieces:
        reader.feed(data, at)
    return reader


def test_the_times_and_the_counts_give_the_speeds() -> None:
    reader = read((10.1, ROLE), (12, TOKEN), (13, TOKEN), (14, TOKEN), (15, COUNTED + DONE))
    assert reader.complete and not reader.failed
    assert reader.speeds(sent=10) == Speeds(2, 1000, None, 500, 101, 50)


@pytest.mark.parametrize("size", [1, 2, 7, 1000])
def test_a_piece_can_end_anywhere(size: int) -> None:
    whole = KEEPALIVE + b": ping\n\n" + TOKEN + LAST + COUNTED + DONE
    reader = read(*((1, whole[at : at + size]) for at in range(0, len(whole), size)))
    assert reader.complete
    said = reader.speeds(sent=0)
    assert (said.first_token_s, said.prompt_tokens, said.answer_tokens) == (1, 1000, 101)


def test_thinking_is_output_and_what_only_keeps_the_connection_open_is_not() -> None:
    thinking = b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"PRIVATE"}}]}\n\n'
    assert is_output(thinking.strip())
    reader = read((1, KEEPALIVE), (2, b": ping\n\n"), (3, thinking), (9, COUNTED), (9, DONE))
    assert reader.speeds(sent=0).first_token_s == 3


def closing(delta: dict[str, Any]) -> bytes:
    choice = {"index": 0, "delta": delta, "finish_reason": "length"}
    return b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"


@pytest.mark.parametrize("delta", [{}, {"content": ""}, {"role": "assistant", "content": None}])
def test_an_event_that_only_ends_the_answer_is_no_output(delta: dict[str, Any]) -> None:
    """Some engines send it a while after the last token."""
    end = closing(delta) + COUNTED + DONE
    reader = read((1, TOKEN), (2, TOKEN), (3, end))
    assert reader.complete
    assert reader.speeds(sent=0).answer_tokens_per_s == 100
    # The whole answer at once has no speed, however late its end comes.
    assert read((1, TOKEN * 9), (3, end)).speeds(sent=0).answer_tokens_per_s is None
    assert read((1, ROLE), (3, end)).speeds(sent=0).first_token_s is None


@pytest.mark.parametrize("field", ["content", "reasoning_content"])
def test_the_last_token_can_come_with_the_end(field: str) -> None:
    reader = read((1, TOKEN), (3, closing({field: "PRIVATE"}) + COUNTED + DONE))
    assert reader.complete
    assert reader.speeds(sent=0).answer_tokens_per_s == 50


def test_what_was_in_the_cache_is_not_counted_as_read() -> None:
    cached = usage(
        prompt_tokens=1000, completion_tokens=101, prompt_tokens_details={"cached_tokens": 400}
    )
    said = read((2, TOKEN), (4, TOKEN + cached + DONE)).speeds(sent=0)
    assert (said.prompt_tokens, said.cached_tokens, said.prompt_tokens_per_s) == (1000, 400, 300)


@pytest.mark.parametrize(
    "said",
    [
        b"",
        usage(),
        usage(prompt_tokens=0, completion_tokens=0),
        usage(prompt_tokens=None, completion_tokens="101"),
        usage(prompt_tokens=True, completion_tokens=1.5),
        b'data: {"choices":[],"usage":null}\n\n',
        b'data: {"choices":[],"usage":[1]}\n\n',
    ],
)
def test_a_count_that_the_engine_does_not_give_is_not_known(said: bytes) -> None:
    speeds = read((2, TOKEN), (4, TOKEN), (4, said + DONE)).speeds(sent=0)
    assert speeds == Speeds(2, None, None, None, None, None)


def test_a_speed_that_would_say_nothing_is_not_known() -> None:
    few = usage(prompt_tokens=8, completion_tokens=9)
    speeds = read((2, TOKEN), (4, TOKEN + few + DONE)).speeds(sent=0)
    assert speeds == Speeds(2, 8, None, None, 9, None)
    # The whole answer at once, as from an engine that does not send each token as it comes.
    speeds = read((2, TOKEN * 9 + COUNTED + DONE)).speeds(sent=0)
    assert (speeds.prompt_tokens_per_s, speeds.answer_tokens_per_s) == (500, None)
    assert read((2, DONE)).speeds(sent=0) == NOTHING


@pytest.mark.parametrize(
    ("pieces", "complete", "failed"),
    [
        ((TOKEN,), False, False),
        ((TOKEN, LAST), True, False),  # without a last line
        ((TOKEN, b'data: {"error":{"message":"PRIVATE"}}\n\n'), False, True),
        ((TOKEN, b"data: {broken\n\n", b"data: \xff\n\n", b"data: 1\n\n", DONE), True, False),
    ],
)
def test_how_an_answer_ends(pieces: tuple[bytes, ...], complete: bool, failed: bool) -> None:
    reader = read(*((1.0, piece) for piece in pieces))
    assert (reader.complete, reader.failed) == (complete, failed)


# --- Over HTTP ---


async def begin(berth: Door, name: str, headers: dict[str, str] = OPERATOR) -> Answer:
    return await berth.call("POST", MEASUREMENTS, json.dumps({"model": name}).encode(), headers)


async def cancel(berth: Door, measurement_id: str) -> Answer:
    return await berth.call("POST", f"{MEASUREMENTS}/{measurement_id}/cancel", headers=OPERATOR)


async def shown(berth: Door) -> dict[str, Any]:
    return (await berth.state())["measurements"]


async def until(berth: Door, wanted: Callable[[Any], bool], seconds: float = 30) -> Any:
    async with asyncio.timeout(seconds):
        while not wanted(state := await berth.state()):
            await asyncio.sleep(0.01)
    return state


def has_output(state: Any) -> bool:
    running = [one for load in state["loads"] for one in load["running_requests"]]
    return any(one["last_output_s"] is not None for one in running)


async def ended(berth: Door) -> dict[str, Any]:
    state = await until(berth, lambda state: state["measurements"]["running"] is None)
    return state["measurements"]


async def result_of(berth: Door, name: str) -> dict[str, Any]:
    """Measures it, which has to go well."""
    begun = await begin(berth, name)
    assert begun.status == 202, begun.data
    measurements = await ended(berth)
    assert name not in [one["name"] for one in measurements["failed"]], measurements["failed"]
    [result] = [one for one in measurements["results"] if one["name"] == name]
    return result


async def reason_of(berth: Door, name: str = "coding") -> str:
    """Measures it, which has to come to nothing."""
    assert (await begin(berth, name)).status == 202
    [failure] = (await ended(berth))["failed"]
    assert failure.keys() == {"name", "at", "reason"}
    assert failure["name"] == name
    return failure["reason"]


async def answers(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    """As a real engine does. A client that does not ask for the count gets its request back."""
    request = json.loads(engine.received[-1].body)
    if not fake_chat.wants_usage(request):
        return await echo(engine, writer)
    began = time.perf_counter()
    writer.write(STREAM_HEAD)
    for due, piece in fake_chat.answer(request):
        await asyncio.sleep(max(0, began + due - time.perf_counter()))
        writer.write(chunk(piece))
        await writer.drain()
    writer.write(LAST_CHUNK)
    await writer.drain()


def first(script: Callable[..., Awaitable[None]]) -> FakeEngine:
    """This for the first request, and the next ones are answered as they should be."""

    async def both(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await (script if len(engine.received) == 1 else answers)(engine, writer)

    return FakeEngine(both)


def sends(*parts: bytes) -> Callable[..., Awaitable[None]]:
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        for part in parts:
            writer.write(part)
            await writer.drain()

    return script


async def sticks(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    """Some output, and then nothing more until the test says so."""
    await sends(STREAM_HEAD, chunk(TOKEN))(engine, writer)
    await engine.go_on.wait()


NAMES = {"llama": "coding", "quick": "chat", "omlx": "other"}


@pytest.mark.parametrize("engine", NAMES)
@run_async
async def test_each_kind_of_engine_loaded_and_not_loaded(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
    engine: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 0.03)  # its answer has the memory
    slow_down(files, engines)
    name = NAMES[engine]
    async with engines.running(), berth_with(files, engines) as berth:
        cold = await result_of(berth, name)
        assert (cold["was_loaded"], cold["engine"], cold["draft"]) == (False, engine, None)
        # The fakes that are processes say they are ready 0.4 s after they have started.
        assert cold["loading_s"] >= (0.001 if engine == "omlx" else 0.4)
        [load] = (await berth.state())["loads"]
        assert load["times"]["loading_s"] == pytest.approx(cold["loading_s"], abs=0.001)
        assert (load["in_flight"], load["last_request_at"]) == (0, None)

        warm = await result_of(berth, name)
        assert (warm["was_loaded"], warm["loading_s"]) == (True, None)
        assert warm["alias"] == load["alias"] and warm["size_bytes"] == load["size_bytes"] == 2 * GB
        assert warm["context_length"] == (None if engine == "omlx" else 4096)
        assert warm["measured"]["when"] == ("load" if engine == "omlx" else "now")
        assert warm["measured"]["bytes"] > 0
        assert warm["other_work"] == {"in_load": False, "on_host": False}
        for result in (cold, warm):
            assert result["answer_tokens"] == speed.ANSWER_TOKENS
            assert (result["prompt_tokens"] > 700, result["cached_tokens"]) == (True, 0)
            assert 0 < result["first_token_s"] < 5
            assert result["prompt_tokens_per_s"] == pytest.approx(
                result["prompt_tokens"] / result["first_token_s"], rel=0.01
            )
            assert result["answer_tokens_per_s"] == pytest.approx(250, rel=0.3)
        await nothing_is_kept(files, berth, caplog)


async def nothing_is_kept(files: Files, berth: Door, caplog: pytest.LogCaptureFixture) -> None:
    """Of the prompt or the answer, in what Berth shows, logs and writes."""
    # Berth holds these, so Windows refuses them: the lock, and for a moment SQLite's journal, which
    # has only what the usage file had before.
    held = {LOCK_NAME, f"{USAGE_FILE}-journal"}
    kept = [caplog.text, json.dumps(await berth.state())]
    kept += [
        path.read_text(encoding="utf-8", errors="replace")
        for path in files.root.rglob("*")
        if path.name not in held and path.is_file()
    ]
    for text in kept:
        for private in (fake_chat.SECRET, "harbour", "PRIVATE"):
            assert private not in text


STATED = {"first": 0.05, "speed": 0.05}
"""How well the values agree with what a client sees: seconds, and a share. The page says so."""


@pytest.mark.parametrize("engine", NAMES)
@run_async
async def test_a_client_outside_sees_the_same(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
    engine: str,
) -> None:
    slow_down(files, engines)
    name = NAMES[engine]
    async with engines.running(), berth_with(files, engines) as berth:
        await until_loaded(berth, (await command(berth, name)).data["id"])
        # On a busy computer the first token can come late, by another time for each request, while
        # the last one is in time. It never comes early, so the answer that began first is the one
        # to compare.
        berths, clients = [], []
        for _ in range(8):
            result = await result_of(berth, name)
            berths.append((result["first_token_s"], result["answer_tokens_per_s"]))
            clients.append(await seen_by_a_client(berth, name))
            (first_s, per_s), (client_first_s, client_per_s) = min(berths), min(clients)
            close = first_s == pytest.approx(client_first_s, abs=STATED["first"])
            close &= per_s == pytest.approx(client_per_s, rel=STATED["speed"])
            if close:
                return
        pytest.fail(f"Berth says {berths}, the client {clients}")


def slow_down(files: Files, omlx: FakeOmlx) -> None:
    omlx.speeds = fake_chat.SLOW
    for engine in ("llama", "quick"):
        given = files.host["engines"][engine]
        assert given["program"].endswith(" well")
        given["program"] = given["program"].removesuffix(" well") + " slow"


async def seen_by_a_client(berth: Door, name: str) -> tuple[float, float]:
    """The time to the first token, and the tokens after it per second, by the client's clock."""
    came = []
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    began = time.perf_counter()
    async with berth.session.post(url, data=request_body(name), headers=USER) as answer:
        async for line in answer.content:
            if fake_chat.SECRET.encode() in line:
                came.append(time.perf_counter())
    assert len(came) == speed.ANSWER_TOKENS
    return came[0] - began, (len(came) - 1) / (came[-1] - came[0])


@run_async
async def test_state_shows_that_it_runs_and_there_is_one_at_a_time(
    files: Files,
    quick_questions: None,  # noqa: F811
) -> None:
    engine = first(sticks)
    async with door(files, engine) as berth:
        assert await shown(berth) == {"running": None, "results": [], "failed": []}
        begun = await begin(berth, "coding")
        assert begun.status == 202 and begun.data.keys() == {"id", "name", "age_s"}
        for name in ("coding", "coder"):
            other = await begin(berth, name)
            assert other.error == (409, "already_measuring")
            assert "that is coding now" in other.message
        state = await until(berth, has_output)
        running = state["measurements"]["running"]
        assert (running["id"], running["name"]) == (begun.data["id"], "coding")
        assert running["age_s"] >= begun.data["age_s"]
        [load] = state["loads"]
        [request] = load["running_requests"]
        assert (request["id"], request["name"]) == (begun.data["id"], "coding")
        assert request["measurement"] is True
        assert request["endpoint"] == f"POST {CHAT}"

        assert (await cancel(berth, begun.data["id"])).status == 202
        berth.launcher.instances[0].working_on = 0
        [failure] = (await ended(berth))["failed"]
        assert failure["reason"] == "it was cancelled"
        assert (await cancel(berth, begun.data["id"])).error == (404, "measurement_not_found")

        await result_of(berth, "coding")
        assert (await shown(berth))["failed"] == []


@run_async
async def test_it_can_be_cancelled_while_it_waits_for_its_load(files: Files) -> None:
    async with door(files, FakeEngine(answers)) as berth:
        berth.launcher.start_s = 0.5
        begun = await begin(berth, "coding")
        await berth.until_loads_are("loading")
        assert (await cancel(berth, begun.data["id"])).status == 202
        [failure] = (await ended(berth))["failed"]
        assert failure["reason"] == "it was cancelled"
        assert berth.launcher.engine.received == []
        await berth.until_loads_are("loaded")  # its load goes on, as when a client leaves
        assert (await result_of(berth, "coding"))["was_loaded"]


@run_async
async def test_it_can_be_stopped_like_any_running_request(
    files: Files,
    quick_questions: None,  # noqa: F811
) -> None:
    async with door(files, first(sticks)) as berth:
        begun = await begin(berth, "coding")
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        path = f"/api/v1/requests/{begun.data['id']}/stop"
        assert (await berth.call("POST", path, headers=OPERATOR)).status == 202
        [failure] = (await ended(berth))["failed"]
        assert failure["reason"] == "its request was stopped by hand"
        await result_of(berth, "coding")


HEAD = b"HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n%s"
FAILURES = {
    "silent": (sends(), "the engine did not answer"),
    "status": (
        sends(HEAD % (b"500 PRIVATE", b"application/json", 9, b"PRIVATE-1")),
        "the engine answered with status 500",
    ),
    "not streamed": (
        sends(HEAD % (b"200 OK", b"application/json", 9, b"PRIVATE-1")),
        "the engine did not stream its answer",
    ),
    "cut off": (
        sends(STREAM_HEAD, chunk(TOKEN)),
        "the engine stopped in the middle of its answer",
    ),
    "ends early": (
        sends(STREAM_HEAD, chunk(TOKEN), LAST_CHUNK),
        "the engine stopped in the middle of its answer",
    ),
    "error event": (
        sends(STREAM_HEAD, chunk(TOKEN), chunk(b'data: {"error":"PRIVATE"}\n\n'), LAST_CHUNK),
        "the engine reported an error in the middle of its answer",
    ),
    "endless line": (
        sends(STREAM_HEAD, *[chunk(b"x" * 300_000)] * 4),
        "the engine's answer cannot be read",
    ),
}


@pytest.mark.parametrize("how", FAILURES)
@run_async
async def test_an_engine_that_fails_ends_it_with_a_reason_and_the_next_one_works(
    files: Files,
    how: str,
    caplog: pytest.LogCaptureFixture,
    quick_questions: None,  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    script, reason = FAILURES[how]
    async with door(files, first(script)) as berth:
        assert await reason_of(berth) == reason
        assert f"came to no result: {reason}" in caplog.text
        assert (await result_of(berth, "coding"))["answer_tokens"] == speed.ANSWER_TOKENS
        assert (await shown(berth))["failed"] == []
        await nothing_is_kept(files, berth, caplog)


async def says_nothing(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    await engine.go_on.wait()


async def only_pings(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    writer.write(STREAM_HEAD)
    while not engine.caller_left.is_set():
        writer.write(chunk(b": ping\n\n") + chunk(KEEPALIVE) + chunk(ROLE))
        await writer.drain()
        await asyncio.sleep(0.02)


SILENT = {"nothing": says_nothing, "only pings": only_pings, "stops in the middle": sticks}


@pytest.mark.parametrize("how", SILENT)
@run_async
async def test_an_engine_that_sends_no_output_for_too_long_ends_it(
    files: Files,
    how: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    quick_questions: None,  # noqa: F811
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(speed, "SILENT_S", 0.3)
    async with door(files, first(SILENT[how])) as berth:
        began = time.monotonic()
        reason = await reason_of(berth)
        assert time.monotonic() - began >= 0.3
        assert reason == "the engine sent no output for 10 minutes"  # as it is without a test
        assert f"came to no result: {reason}" in caplog.text
        await asyncio.wait_for(berth.launcher.engine.caller_left.wait(), 30)
        monkeypatch.setattr(speed, "SILENT_S", 600)
        await result_of(berth, "coding")
        assert (await shown(berth))["failed"] == []


@run_async
async def test_a_slow_answer_may_take_longer_than_that(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speed, "SILENT_S", 1)

    async def slow(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD)
        for _ in range(8):
            await asyncio.sleep(0.2)
            await sends(chunk(TOKEN))(engine, writer)
        await sends(chunk(LAST + COUNTED + DONE), LAST_CHUNK)(engine, writer)

    async with door(files, FakeEngine(slow)) as berth:
        began = time.monotonic()
        assert (await result_of(berth, "coding"))["answer_tokens"] == 101
        assert time.monotonic() - began > 1.5


@run_async
async def test_waiting_for_the_load_and_in_the_queue_has_no_such_limit(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speed, "SILENT_S", 0.5)

    async def late(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.7)
        await echo(engine, writer)

    async with door(files, first(late)) as berth:
        berth.launcher.start_s = 0.7
        client = asyncio.create_task(berth.chat())
        await berth.until_loads_are("loading")
        result = await result_of(berth, "coding")
        assert (await client).status == 200
        assert not result["was_loaded"] and result["other_work"]["in_load"] is False


@pytest.mark.parametrize("answers_at_all", [True, False])
@run_async
async def test_an_engine_that_goes_on_with_it_keeps_the_place_as_for_a_client_that_left(
    files: Files,
    answers_at_all: bool,
    monkeypatch: pytest.MonkeyPatch,
    quick_questions: None,  # noqa: F811
) -> None:
    """Without any output nobody knows that the engine has stopped, unless it says so."""
    files.add_file("second.gguf", 1_000)
    files.store["models"]["second"] = {
        "format": "gguf",
        "files": {"model": files.path("second.gguf")},
    }
    async with door(files, first(says_nothing)) as berth:
        load = await until_loaded(berth, (await command(berth, "coding")).data["id"])
        [instance] = berth.launcher.instances
        instance.working_on = 1 if answers_at_all else -1
        monkeypatch.setattr(speed, "SILENT_S", 0.2)
        await reason_of(berth)
        monkeypatch.setattr(speed, "SILENT_S", 600)
        await until(berth, lambda _: instance.asked > 1)
        [left] = (await berth.state())["loads"][0]["running_requests"]
        assert (left["measurement"], left["client_left"], left["stopped"]) == (True, True, False)

        await result_of(berth, "second")  # another name can be measured meanwhile
        [kept] = [one for one in (await berth.state())["loads"] if one["id"] == load["id"]]
        assert kept["in_flight"] == 1

        assert (await begin(berth, "coding")).status == 202
        state = await until(berth, lambda state: any(one["queued"] for one in state["loads"]))
        assert state["measurements"]["running"]["name"] == "coding"
        instance.working_on = 0
        assert "coding" in [one["name"] for one in (await ended(berth))["results"]]


@run_async
async def test_an_engine_that_has_sent_output_does_not_keep_the_place(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speed, "SILENT_S", 0.2)
    async with door(files, first(sticks)) as berth:
        await until_loaded(berth, (await command(berth, "coding")).data["id"])
        [instance] = berth.launcher.instances
        instance.working_on = 1
        await reason_of(berth)
        [load] = (await berth.state())["loads"]
        assert (load["in_flight"], instance.asked) == (0, 0)


@run_async
async def test_a_failed_one_leaves_the_result_of_before(files: Files) -> None:
    async with door(files, FakeEngine(answers)) as berth:
        before = await result_of(berth, "coding")
        berth.launcher.engine.script = sends(HEAD % (b"500 No", b"text/plain", 2, b"no"))
        await reason_of(berth)
        assert (await shown(berth))["results"] == [before]


@run_async
async def test_a_model_that_does_not_load(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    llama = files.host["engines"]["llama"]
    llama["program"] = llama["program"].removesuffix(" well") + " fails"
    async with engines.running(), berth_with(files, engines) as berth:
        assert await reason_of(berth) == (
            "the model could not be loaded, or its engine stopped: the engine ended with exit "
            "code 3"
        )
        assert (await result_of(berth, "chat"))["engine"] == "quick"


@run_async
async def test_an_engine_that_dies_in_the_middle(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    slow_down(files, engines)
    async with engines.running(), berth_with(files, engines) as berth:
        assert (await begin(berth, "coding")).status == 202
        state = await until(berth, has_output)
        instance = berth.loads._instances[state["loads"][0]["id"]]
        with suppress(ClientError):
            async with berth.session.get(f"{instance.url}/exit?7") as answer:
                await answer.read()
        [failure] = (await ended(berth))["failed"]
        assert failure["reason"] == "the engine stopped in the middle of its answer"
        # The answer ends a moment before Berth sees that the process is gone.
        await until(berth, lambda state: not state["loads"])
        assert not (await result_of(berth, "coding"))["was_loaded"]


@run_async
async def test_what_the_engine_does_not_say_is_null(files: Files) -> None:
    async with door(
        files, FakeEngine(sends(STREAM_HEAD, chunk(TOKEN + DONE), LAST_CHUNK))
    ) as berth:
        result = await result_of(berth, "coding")
        unknown = (
            *("prompt_tokens", "cached_tokens", "prompt_tokens_per_s"),
            *("answer_tokens", "answer_tokens_per_s", "measured"),
        )
        assert {result[name] for name in unknown} == {None}
        assert result["first_token_s"] > 0


@run_async
async def test_the_most_memory_it_had_meanwhile(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speed, "MEMORY_EVERY_S", 0.01)
    async with door(files, first(sticks)) as berth:
        load = await until_loaded(berth, (await command(berth, "coding")).data["id"])
        assert load["measured"] is None
        [instance] = berth.launcher.instances
        looked = [Measured(1 * GB, "now"), Measured(3 * GB, "now"), Measured(2 * GB, "now")]

        async def takes() -> Measured | None:
            if len(looked) == 1:
                berth.launcher.engine.go_on.set()
                return looked[0]
            return looked.pop(0)

        instance.measure = takes  # type: ignore[method-assign]
        berth.launcher.engine.script = sticks_then_ends
        assert (await begin(berth, "coding")).status == 202
        # Not a look at the state before that: it measures too, and would take one of these.
        await berth.launcher.engine.go_on.wait()
        [result] = (await ended(berth))["results"]
        assert result["measured"] == {"bytes": 3 * GB, "when": "now"}


async def sticks_then_ends(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    await sticks(engine, writer)
    await sends(chunk(LAST + DONE), LAST_CHUNK)(engine, writer)


@pytest.mark.parametrize("task", ["embeddings", "rerank"])
@run_async
async def test_a_name_that_is_not_for_chat_is_refused(files: Files, task: str) -> None:
    files.store["workloads"]["coding"]["profile"] = {"task": task}
    async with door(files, FakeEngine(answers)) as berth:
        answer = await begin(berth, "coding")
        assert answer.error == (400, "wrong_task")
        assert answer.message == f"Only a name for chat can be measured, and coding is for {task}."
        assert (await berth.state())["loads"] == []


@run_async
async def test_a_name_for_images_is_refused(files: Files) -> None:
    add_pictures(files)
    async with door(files, FakeEngine(answers)) as berth:
        assert (await begin(berth, "draw")).error == (400, "wrong_task")
        assert (await berth.state())["loads"] == []


@run_async
async def test_a_reserved_host_is_not_measured(files: Files) -> None:
    async with door(files, FakeEngine(answers)) as berth:
        assert (await reserving(berth)).status == 201
        refused = await begin(berth, "coding")
        assert refused.error == (503, "host_reserved")
        assert refused.message == (
            "The host is reserved for ModelKnots, and no other requests are taken meanwhile."
        )
        assert 50 < int(refused.headers["Retry-After"]) <= 60
        assert await shown(berth) == {"running": None, "results": [], "failed": []}
        assert (await berth.call("DELETE", RESERVATION, b"", OPERATOR)).status == 200
        await result_of(berth, "coding")


@run_async
async def test_what_else_is_refused(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "gone"}
    files.store["workloads"]["short"] = {"alias": "coder", "profile": {"context_length": 2047}}
    async with door(files, FakeEngine(answers)) as berth:
        assert (await begin(berth, "nobody")).error == (404, "model_not_found")
        assert (await begin(berth, "broken")).error == (503, "model_unavailable")
        short = await begin(berth, "short")
        assert short.error == (409, "not_possible")
        assert "needs a context length of 2,048 tokens, and this name has 2,047" in short.message
        for body in (b"", b"{}", b'{"model": 1}', b'{"model": "coding", "prompt": "x"}'):
            answer = await berth.call("POST", MEASUREMENTS, body, OPERATOR)
            assert (answer.status, answer.data["error"]["code"]) == (400, "invalid_body")
            assert answer.message.startswith("Not measured: ")
        assert await shown(berth) == {"running": None, "results": [], "failed": []}
        berth.loads.refuse_waiting()
        assert (await begin(berth, "coding")).error == (503, "shutting_down")


@run_async
async def test_an_engine_that_cuts_the_context_too_short_is_not_asked(files: Files) -> None:
    async with door(files, FakeEngine(answers)) as berth:
        berth.launcher.context_cut_to = 1024
        assert "and this name has 1,024" in await reason_of(berth)
        assert berth.launcher.engine.received == []


@run_async
async def test_only_the_admin_key_or_berths_own_page_begins_one(files: Files) -> None:
    async with door(files, FakeEngine(answers)) as berth:
        for headers in ({}, USER, {"Authorization": "Bearer guess"}):
            assert (await begin(berth, "coding", headers)).error == (401, "invalid_api_key")
            path = f"{MEASUREMENTS}/x/cancel"
            answer = await berth.call("POST", path, headers=headers)
            assert answer.error == (401, "invalid_api_key")
        browser = Browser(berth)
        assert await browser.sign_in() == 200
        for path in (MEASUREMENTS, f"{MEASUREMENTS}/x/cancel"):
            assert await browser.call("POST", path, Origin="http://evil.example.lan") == (
                403,
                "cross_site",
            )
        assert (await shown(berth))["running"] is None


@run_async
async def test_a_request_beside_it_is_answered_and_the_result_says_so(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"parallel": 2}}
    async with door(files, FakeEngine(answers)) as berth:
        assert (await begin(berth, "coding")).status == 202
        await until(berth, lambda state: state["loads"] and state["loads"][0]["in_flight"] == 1)
        assert (await berth.chat()).status == 200
        [result] = (await ended(berth))["results"]
        assert result["other_work"] == {"in_load": True, "on_host": False}


@run_async
async def test_what_the_catalog_is_told(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    """No request, and no use of the model by anybody. But its files are in use while it runs."""
    async with stack:
        berth = await start_with_catalog(stack, files, catalog)
        berth.launcher.engine.script = sticks_then_ends
        assert (await begin(berth, "coding")).status == 202
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        [there] = (await state_for_catalog(berth))["loaded"]
        assert (there["alias"], there["last_request_at"]) == ("coder", None)
        assert await release(berth, "coder") == refused("coder has a request in flight")
        berth.launcher.engine.go_on.set()
        assert len((await ended(berth))["results"]) == 1
        told = await state_for_catalog(berth)
        assert told["requests"]["counts"] == []
        assert told["loaded"][0]["last_request_at"] is None
        assert await release(berth, "coder") == RELEASED


@run_async
async def test_berth_ends_while_it_runs(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    async with door(files, FakeEngine(sticks)) as berth:
        assert (await begin(berth, "coding")).status == 202
        await asyncio.wait_for(berth.launcher.engine.got_request.wait(), 5)
        berth.launcher.instances[0].working_on = 0
        began = time.monotonic()
    assert time.monotonic() - began < 5
    assert "came to no result: Berth is stopping" in caplog.text
    assert [one for one in caplog.records if one.levelno >= logging.ERROR] == []
