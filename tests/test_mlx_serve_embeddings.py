"""Embeddings on `mlx-serve`: the configuration, and a fake engine behind the whole of Berth.
Nothing here has met a real one."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door
from test_management import Manager
from test_mlx_serve import OPTIONS, SETTINGS, add_engine, chat, get, in_flight, loaded, profile
from test_mlx_serve import running as processes
from test_omlx import berth_with

from berth import load_runner as load_runner_module
from berth.command_template import split_command
from berth.host_config import read_host_config
from berth.mlx_serve import build_command
from berth.problems import ConfigError

EMBED = "/v1/embeddings"


def add_reader(files: Files, **settings: Any) -> None:
    """`reader` on the engine `quick`, and its workload `search`."""
    for name in ("config.json", "model.safetensors"):
        files.add_file(f"reader/{name}", 1_000)
    files.store["models"]["reader"] = {"format": "mlx", "files": {"model": files.path("reader")}}
    files.store["model_defaults"]["reader"] = {
        "engine": "quick",
        "profile": {"task": "embeddings", **settings},
    }
    files.store["workloads"]["search"] = {"alias": "reader"}


# --- The configuration ---


def test_the_command_line() -> None:
    """The context length of the template is no limit for embeddings, so they get it once more."""
    command = split_command(f"mlx-serve {OPTIONS} --embedding-max-length 1")
    chat_command = build_command(command, port=9300, model=Path("m"), draft=None, profile=profile())
    wanted = profile(task="embeddings", options=(("no-warmup-eager", True),))
    assert build_command(command, port=9300, model=Path("m"), draft=None, profile=wanted) == [
        *chat_command,
        *("--embedding-max-length", "8192", "--no-warmup-eager"),
    ]
    assert chat_command.count("--embedding-max-length") == 1  # what the template gave


def test_one_engine_for_both_tasks(files: Files) -> None:
    add_engine(files)
    add_reader(files, context_length=1024)
    checked = files.check()
    assert not checked.problems
    assert checked.config.engines["quick"].tasks == ("chat", "embeddings")
    for name in ("search", "reader"):
        served = checked.names[name]
        assert (served.engine, served.profile.task) == ("quick", "embeddings")
        assert served.profile.context_length == 1024
    assert checked.names["chat"].profile.task == "chat"


@pytest.mark.parametrize(
    ("tasks", "refused"),
    [
        (["chat", "embeddings"], None),
        (["embeddings", "chat"], None),
        (["chat"], "workloads.search: engine quick cannot serve the task embeddings"),
        (["embeddings"], "workloads.chat: engine quick cannot serve the task chat (the default)"),
    ],
)
def test_an_engine_can_be_for_one_of_them(
    files: Files, tasks: list[str], refused: str | None
) -> None:
    add_engine(files, tasks=tasks)
    add_reader(files)
    checked = files.check()
    assert checked.config.engines["quick"].tasks == tuple(tasks)
    if refused is None:
        assert not checked.problems
    else:
        assert refused in reasons(checked)
        assert f"only {tasks[0]}" in reasons(checked)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"tasks": ["rerank"]}, "engines.quick.tasks: must be chat, embeddings or both"),
        ({"tasks": ["chat", "rerank"]}, "mlx-serve has no rerank"),
        ({"tasks": ["embeddings", "embeddings"]}, "engines.quick.tasks: must be chat, embeddings"),
        ({"tasks": ["embeddings", "images"]}, "Images need an engine of their own"),
        (
            {"tasks": ["embeddings"], "settings": ["memory_gb"]},
            "engines.quick.settings: must contain task: without it nothing can ask for embeddings",
        ),
        ({"tasks": ["embeddings"], "context_length": None}, "engines.quick.context_length: is req"),
        (
            {"tasks": ["embeddings"], "settings": ["task", "drafting"]},
            "engines.quick.settings: an engine for embeddings has no drafting",
        ),
        (
            {
                "tasks": ["embeddings"],
                "command": f"mlx-serve {OPTIONS}".replace("--ctx-size {context_length}", ""),
            },
            "engines.quick.command: must contain {context_length}",
        ),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)


def test_the_other_task_is_another_load(files: Files) -> None:
    add_engine(files)
    add_reader(files, parallel=3)
    checked = files.check()
    engine, names = checked.config.engines["quick"], checked.names
    assert names["search"].profile.parallel == 3
    files.store["workloads"]["talk"] = {"alias": "reader", "profile": {"task": "chat"}}
    names = files.check().names
    assert names["talk"].load_key(engine) != names["search"].load_key(engine)


def test_no_drafting_for_them(files: Files) -> None:
    """Whoever says it, also on an engine that drafts for chat."""
    add_engine(files, settings=[*SETTINGS, "drafting"])
    add_reader(files, drafting=True)
    said = "drafting is for chat, not for embeddings; turn it off"
    assert f"workloads.search: {said}" in reasons(files.check())
    files.store["workloads"]["search"]["profile"] = {"drafting": False}
    assert files.check().names["search"].draft is None


# --- Behind the whole of Berth ---


@pytest.fixture
def cleaned(files: Files) -> Iterator[None]:
    yield
    left = processes(files)
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@pytest.fixture
def library(files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch) -> FakeOmlx:
    """`small` for chat and `reader` for embeddings share 5 GB. oMLX is there and has nothing to
    do."""
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr("berth.loads.SETTLE_S", 0.05)
    (files.root / "omlx.key").write_text("omlx-key\n")
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    add_engine(files)
    add_reader(files)
    files.host["memory"]["budget_gb"] = 8
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    files.host["drain_after_s"] = 0
    sizes(files, 2)
    return FakeOmlx()


def sizes(files: Files, gb: float) -> None:
    for alias in ("small", "reader"):
        files.store["model_defaults"][alias].setdefault("profile", {})["memory_gb"] = gb


@asynccontextmanager
async def opened(files: Files, omlx: FakeOmlx) -> AsyncIterator[Door]:
    async with omlx.running(), berth_with(files, omlx) as berth:
        yield berth


async def embed(berth: Door, name: str = "search", text: Any = "a cat", **more: Any) -> Answer:
    body = json.dumps({"model": name, "input": text, **more}).encode()
    return await berth.call("POST", EMBED, body)


def vectors(answer: Answer) -> list[Any]:
    """Each has the process ID of the engine instance in it."""
    assert answer.status == 200, answer.data
    return [one["embedding"] for one in answer.data["data"]]


async def until_nothing_is_loaded(berth: Door) -> None:
    async with asyncio.timeout(8):
        while berth.loads.state().loads:
            await asyncio.sleep(0.02)


async def seen(berth: Door) -> Any:
    """What the one engine instance for embeddings has seen."""
    [url] = [
        instance.url
        for load_id, instance in berth.loads._instances.items()
        if berth.loads._loads.find(load_id).given.alias == "reader"
    ]
    return await get(url + "/seen")


@run_async
async def test_an_answer_and_what_the_engine_got(files: Files, library: FakeOmlx) -> None:
    async with opened(files, library) as berth:
        first = await embed(berth, text=["one", "two words"])
        assert first.data["model"] == "search"  # the name the client asked for
        assert first.headers["Berth-Alias"] == "reader"
        assert len(vectors(first)) == 2
        assert vectors(await embed(berth, "reader")) == vectors(first)[:1]  # the same process
        got = await seen(berth)
        at = got["arguments"].index("--embedding-max-length")
        assert got["arguments"][at + 1] == "4096"  # the engine's default
        assert got["asked"] == ["/v1/models", "/props"]  # its limit and its version, once


@run_async
async def test_it_shares_the_budget_with_other_loads(files: Files, library: FakeOmlx) -> None:
    async with opened(files, library) as berth:
        await asyncio.gather(chat(berth, "chat"), embed(berth))
        assert await loaded(berth) == {"small": "quick", "reader": "quick"}
    sizes(files, 3)  # one of them fits in the 5 GB beside oMLX's pool
    async with opened(files, library) as berth:
        for _ in range(2):
            await chat(berth, "chat")
            assert await loaded(berth) == {"small": "quick"}
            assert (await embed(berth)).status == 200
            assert await loaded(berth) == {"reader": "quick"}


@run_async
async def test_each_endpoint_is_for_its_task(files: Files, library: FakeOmlx) -> None:
    """Berth says so itself, before it loads anything."""
    async with opened(files, library) as berth:
        for name, path, message in (
            ("search", CHAT, "search is for embeddings, and this endpoint is for chat."),
            ("chat", EMBED, "chat is for chat, and this endpoint is for embeddings."),
            ("search", "/v1/rerank", "search is for embeddings, and this endpoint is for rerank."),
        ):
            answer = await berth.chat(name, path)
            assert answer.error == (400, "wrong_task")
            assert answer.message == message
        assert not berth.loads.state().loads


@run_async
async def test_the_context_length_is_what_one_input_may_use(
    files: Files, library: FakeOmlx
) -> None:
    files.store["model_defaults"]["reader"]["profile"]["context_length"] = 5
    async with opened(files, library) as berth:
        assert len(vectors(await embed(berth, text=["a b c d e", "f g h i j"]))) == 2  # each
        answer = await embed(berth, text=["a", "a b c d e f"])
        assert answer.status == 400
        assert "index 1" in answer.message and "6 tokens given, 5 allowed" in answer.message
        [load] = (await berth.state())["loads"]
        assert (load["context_length"], load["context_cut_to"]) == (5, None)


@pytest.mark.parametrize("how", ["well", "for-embeddings"])
@run_async
async def test_a_length_above_the_models_own_is_reported(
    files: Files, library: FakeOmlx, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Also of a model that the engine does not say an `embedding_max_length` for: it was `null`
    for the one tried with a real engine."""
    add_engine(files, how)
    files.store["model_defaults"]["reader"]["profile"]["context_length"] = 32768
    async with opened(files, library) as berth:
        await embed(berth)
        [load] = (await berth.state())["loads"]
        assert (load["context_length"], load["context_cut_to"]) == (32768, 16384)
    assert "reader gets a context of 16384 tokens per request" in caplog.text


@run_async
async def test_a_rerank_profile_is_refused_when_it_is_saved(
    files: Files, library: FakeOmlx
) -> None:
    """Also one that the workload inherits, which is not dropped."""
    refused = "engine quick cannot serve the task rerank"
    async with opened(files, library) as berth:
        manager = Manager(berth)
        host = (await manager.call("GET", "host")).data
        [quick] = [one for one in host["engines"] if one["name"] == "quick"]
        assert quick["tasks"] == ["chat", "embeddings"]  # what the form offers
        body = {"alias": "small", "engine": "quick", "profile": {"task": "rerank"}}
        answer = await manager.edit("PUT", "workloads/sort", body)
        assert answer.status == 422
        said = json.dumps(answer.data)
        assert f"{refused} (workload sort), only chat and embeddings" in said

        sort = {"engine": "omlx", "profile": {"task": "rerank", "memory_gb": 2}}
        saved = await manager.edit("DELETE", "workloads/chat")
        assert saved.status == 200, saved.data
        saved = await manager.edit("PUT", "model-defaults/small", sort)
        assert saved.status == 200, saved.data
        answer = await manager.edit("PUT", "workloads/sort", {"alias": "small", "engine": "quick"})
        assert answer.status == 422
        assert f"{refused} (default of model small)" in json.dumps(answer.data)
        assert "sort" not in (await manager.entries())["workloads"]


@run_async
async def test_the_log_never_has_an_input(
    files: Files, library: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    files.store["model_defaults"]["reader"]["profile"]["context_length"] = 5
    async with opened(files, library) as berth:
        assert (await embed(berth, text="PRIVATE")).status == 200
        assert (await embed(berth, text="PRIVATE " * 6)).status == 400
    assert "400" in caplog.text
    assert "PRIVATE" not in caplog.text


# --- A client that leaves. The engine computes to the end, and its count leaves embeddings out ---


async def drop(berth: Door, wait: float) -> None:
    """A request that takes `wait` seconds, whose client leaves early."""
    url = f"http://127.0.0.1:{berth.port}{EMBED}"

    async def ask() -> None:
        body = {"model": "search", "input": "a", "wait": wait}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            await answer.read()

    dropped = asyncio.create_task(ask())
    async with asyncio.timeout(5):
        while in_flight(berth) != [1]:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)
    dropped.cancel()


@run_async
async def test_a_dropped_request_keeps_its_place_until_the_engine_is_done(
    files: Files, library: FakeOmlx
) -> None:
    async with opened(files, library) as berth:
        first = vectors(await embed(berth))
        await drop(berth, 2.5)
        next_one = asyncio.create_task(embed(berth))
        await asyncio.sleep(1)  # the engine has counted its requests more than once
        [load] = berth.loads.state().loads
        assert (load.in_flight, load.queued) == (1, 1)
        [left] = load.running_requests
        assert (left.name, left.endpoint) == ("search", f"POST {EMBED}")
        assert left.client_left and left.last_output_s is None
        assert (await seen(berth))["embeddings_done"] == 1
        assert vectors(await asyncio.wait_for(next_one, 10)) == first  # the same process
        assert in_flight(berth) == [0]
        got = await seen(berth)
        assert got["embeddings_done"] == 3
        assert "/metrics.json" not in got["asked"]  # its count would say that it is idle


@run_async
async def test_a_stopped_request_keeps_its_place_until_the_engine_is_done(
    files: Files, library: FakeOmlx
) -> None:
    """The client has its answer at once."""
    async with opened(files, library) as berth:
        first = vectors(await embed(berth))
        asked = asyncio.create_task(embed(berth, wait=2.5))
        async with asyncio.timeout(5):
            while in_flight(berth) != [1]:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        [running] = berth.loads.state().loads[0].running_requests
        stop = f"/api/v1/requests/{running.id}/stop"
        assert (await berth.call("POST", stop, headers=OPERATOR)).status == 202
        assert (await asyncio.wait_for(asked, 1)).error == (400, "request_stopped")
        next_one = asyncio.create_task(embed(berth))
        await asyncio.sleep(1)
        [load] = berth.loads.state().loads
        assert (load.in_flight, load.queued) == (1, 1)
        [left] = load.running_requests
        assert (left.id, left.stopped, left.client_left) == (running.id, True, True)
        again = await berth.call("POST", stop, headers=OPERATOR)
        assert again.error == (409, "not_possible")
        assert vectors(await asyncio.wait_for(next_one, 10)) == first  # the same process
        assert in_flight(berth) == [0]
        got = await seen(berth)
        assert got["embeddings_done"] == 3
        assert "/metrics.json" not in got["asked"]


@run_async
async def test_a_model_that_still_works_for_nobody_is_not_evicted(
    files: Files, library: FakeOmlx
) -> None:
    sizes(files, 3)  # one of them fits in the 5 GB beside oMLX's pool
    async with opened(files, library) as berth:
        await embed(berth)
        await drop(berth, 2.5)
        other = asyncio.create_task(chat(berth, "chat"))
        await asyncio.sleep(1)
        assert not other.done()
        assert await loaded(berth) == {"reader": "quick"}
        await asyncio.wait_for(other, 10)
        assert await loaded(berth) == {"small": "quick"}


@run_async
async def test_an_engine_that_ends_meanwhile(files: Files, library: FakeOmlx) -> None:
    async with opened(files, library) as berth:
        before = vectors(await embed(berth))
        await drop(berth, 30)
        [process] = [one for one in processes(files) if [float(one.pid)] in before]
        process.kill()
        await until_nothing_is_loaded(berth)
        after = vectors(await asyncio.wait_for(embed(berth), 10))
        assert after != before
        assert in_flight(berth) == [0]


@run_async
async def test_berth_does_not_wait_for_it_when_it_stops(files: Files, library: FakeOmlx) -> None:
    async with opened(files, library) as berth:
        await embed(berth)
        await drop(berth, 30)
        await asyncio.sleep(0.2)
        began = time.monotonic()
        unload = f"/api/v1/loads/{berth.loads.state().loads[0].id}/unload"
        assert (await berth.call("POST", unload, headers=OPERATOR)).status == 202
        await asyncio.sleep(0.5)
        assert in_flight(berth) == [1]  # an unload does
    assert time.monotonic() - began < 13  # 10 s for an engine that does not end by itself
    assert processes(files) == []
