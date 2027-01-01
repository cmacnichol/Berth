"""oMLX behind the whole of Berth: requests over HTTP, the scheduler, and a fake oMLX that is a
program of its own as far as Berth can tell. Nothing here has met a real one."""

import asyncio
import json
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientSession, web
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import ROLE, FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, set_key
from test_hooks import RELEASED, refused, release
from test_hooks import state as state_for_catalog
from test_resolve import link

from berth import hooks as hooks_module
from berth import load_runner as load_runner_module
from berth import omlx as omlx_module
from berth import stopping as stopping_module
from berth.engines import Engines
from berth.entries import Entries
from berth.forward import new_engine_session, new_runner
from berth.front_door import FrontDoor
from berth.hooks import Hooks
from berth.instance import EngineError
from berth.load_runner import LoadRunner
from berth.omlx_options import (
    _FOR_A_REQUEST,
    PROFILE,
    Change,
    Replaced,
    change_for,
    is_set,
    is_taken,
    option_problem,
    settings_of,
    used_at_load,
)
from berth.problems import ConfigError
from berth.serve import Stop, catalog_of, run
from berth.usage import Usage
from berth.usage_file import FILE_NAME as USAGE_FILE

EMBED = "/v1/embeddings"
NO_LIST = "engine omlx cannot list its models; a model folder with missing files can be the cause"
STRANGER = "engine omlx has a model in memory that Berth did not load"


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LOOK_EVERY_S", "LOOK_AWAY_EVERY_S", "LIST_AGAIN_S", "RETRY_S"):
        monkeypatch.setattr(omlx_module, name, 0.03, raising=False)
    monkeypatch.setattr(omlx_module, "FALLBACK_EVERY_S", 0.05)
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr(load_runner_module, "STOP_RETRY_S", 0.1)
    monkeypatch.setattr("berth.loads.SETTLE_S", 0.05)


@pytest.fixture
def omlx(files: Files) -> FakeOmlx:
    """Knows `small-mlx`, which is the model `small` and the workload `chat`, and `other-mlx`,
    which is `other`. Each takes 2 GB of a pool of 3, so only one fits."""
    (files.root / "omlx.key").write_text("omlx-key\n")
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    files.host["memory"]["budget_gb"] = 6
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    fake = FakeOmlx()
    fake.put(files.path("small-mlx"))
    add_model(files, "other")
    fake.put(files.path("other-mlx"))
    for alias in ("small", "other"):
        files.store["model_defaults"][alias] = {"profile": {"memory_gb": 2}}
    return fake


def add_model(files: Files, alias: str) -> None:
    files.add_file(f"{alias}-mlx/config.json", 1_000)
    files.add_file(f"{alias}-mlx/model.safetensors", 1_000)
    files.store["models"][alias] = {
        "format": "mlx",
        "files": {"model": files.path(f"{alias}-mlx")},
    }


@asynccontextmanager
async def berth_with(files: Files, omlx: FakeOmlx) -> AsyncIterator[Door]:
    """Berth, attached to an oMLX that has a port already."""
    files.host["engines"]["omlx"]["endpoint"] = omlx.url
    checked = files.check()
    assert not checked.problems
    keys = checked.keys.take_over(checked.config, "berth.yml")
    async with (
        new_engine_session() as session,
        catalog_of(checked.config, session, keys, checked.keys) as catalog,
        Engines(checked.config, session, checked.keys) as engines,
        LoadRunner(checked.config, checked.names, checked.rejected, engines, catalog) as loads,
        Usage(checked.config.data_dir / USAGE_FILE, checked.config.usage_keep_days) as usage,
        AsyncExitStack() as stack,
    ):
        entries = Entries(checked, loads.set_names, loads.names_with_a_load, loads)
        if catalog is not None:
            catalog.watch(entries.use_inventory)
        app = FrontDoor(entries, loads, keys, session, catalog, usage).app()
        runner = new_runner(app, shutdown_timeout=1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        door = Door(runner.addresses[0][1], None, loads)  # type: ignore[arg-type]
        if catalog is not None:
            address = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            door.hooks_port = address.getsockname()[1]
            await stack.enter_async_context(Hooks(entries, loads, catalog).listening(address))
        try:
            yield door
        finally:
            await door.session.close()
            await runner.cleanup()


@asynccontextmanager
async def both(files: Files, omlx: FakeOmlx) -> AsyncIterator[Door]:
    async with omlx.running(), berth_with(files, omlx) as berth:
        yield berth


async def until(true: Callable[[], bool], seconds: float = 8) -> None:
    async with asyncio.timeout(seconds):
        while not true():
            await asyncio.sleep(0.01)


async def engine_of(berth: Door) -> dict[str, Any]:
    [engine] = (await berth.state())["engines"]
    return engine


async def until_engine(berth: Door, **expected: Any) -> dict[str, Any]:
    # Longer than ANSWER_S: on Windows, asyncio leaves a connection that comes in just as the fake
    # stops listening open and unanswered.
    async with asyncio.timeout(15):
        while True:
            engine = await engine_of(berth)
            if all(engine[name] == value for name, value in expected.items()):
                return engine
            await asyncio.sleep(0.02)


async def embed(berth: Door, name: str) -> Answer:
    return await berth.call("POST", EMBED, json.dumps({"model": name}).encode())


# --- Load, forward, reuse ---


@run_async
async def test_a_cold_load_then_warm_reuse(files: Files, omlx: FakeOmlx) -> None:
    async with both(files, omlx) as berth:
        assert omlx.log == []
        answer = await berth.call(
            "POST", CHAT, b'{"model":"chat","n":1.50}', USER | {"X-Api-Key": "inference-key"}
        )
        assert (answer.status, answer.data["model"]) == (200, "chat")
        assert answer.headers["Berth-Alias"] == "small"
        assert (await berth.chat("small")).status == 200
        assert omlx.log == ["load small-mlx"]  # once, by Berth, for both names

        body, headers = omlx.received[0]
        assert body == {"model": "small-mlx", "n": 1.5}
        assert headers["Authorization"] == "Bearer omlx-key"
        assert "inference-key" not in str(headers)
        [load] = (await berth.state())["loads"]
        assert (load["alias"], load["engine"], load["phase"]) == ("small", "omlx", "loaded")
    # Berth unloads what it loaded, and leaves the process alone.
    assert omlx.log == ["load small-mlx", "unload small-mlx"]


@run_async
async def test_a_streamed_answer(files: Files, omlx: FakeOmlx) -> None:
    async with both(files, omlx) as berth:
        answer = await berth.session.post(
            f"http://127.0.0.1:{berth.port}{CHAT}",
            data=b'{"model":"chat","stream":true}',
            headers=USER,
        )
        assert (await answer.read()).endswith(b"data: [DONE]\n\n")
        [row] = await berth.usage("alias,engine")
        assert (row["alias"], row["engine"], row["answered"]) == ("small", "omlx", 1)
        # oMLX gives counts only to a client that asks for them, and Berth does not.
        assert (row["tokens_unknown"], row["input_tokens"]) == (1, 0)
        assert row["time_to_first_token_requests"] == 1


@run_async
async def test_berth_applies_the_parallel_limit(files: Files, omlx: FakeOmlx) -> None:
    files.store["workloads"]["chat"]["profile"] = {"parallel": 2}
    omlx.answer_s = 0.05
    async with both(files, omlx) as berth:
        answers = await asyncio.gather(*(berth.chat("chat") for _ in range(6)))
        assert {answer.status for answer in answers} == {200}
        assert omlx.most_active == 2


@run_async
async def test_resident_models_and_the_idle_time(files: Files, omlx: FakeOmlx) -> None:
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    files.store["model_defaults"]["other"]["profile"]["idle_unload_s"] = 1
    async with both(files, omlx) as berth:
        await until(lambda: omlx.in_memory() == ["small-mlx"])
        assert (await berth.chat("other")).status == 200
        await until(lambda: "unload other-mlx" in omlx.log)
        assert omlx.in_memory() == ["small-mlx"]


# --- Its pool ---


@run_async
async def test_an_idle_model_makes_room_and_a_busy_one_is_waited_for(
    files: Files, omlx: FakeOmlx
) -> None:
    async with both(files, omlx) as berth:
        await berth.chat("small")
        await berth.chat("other")
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load other-mlx"]

        omlx.hold = True
        running = asyncio.create_task(berth.chat("other"))
        await until(lambda: omlx.known["other-mlx"].active == 1)
        waiting = asyncio.create_task(berth.chat("small"))
        await berth.until_loads_are("loaded", "waiting")
        await asyncio.sleep(0.1)
        assert omlx.in_memory() == ["other-mlx"]
        omlx.go_on.set()
        assert (await running).status == (await waiting).status == 200
        assert omlx.aborted == 0
        assert omlx.most_loading == 1


@run_async
async def test_a_dropped_answer_keeps_the_model_until_omlx_has_stopped(
    files: Files, omlx: FakeOmlx
) -> None:
    async with both(files, omlx) as berth:
        omlx.hold = True
        asked = asyncio.create_task(berth.chat("small"))
        await until(lambda: omlx.known["small-mlx"].active == 1)
        omlx.known["small-mlx"].active += 1  # goes on, though its caller has left
        asked.cancel()
        waiting = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.4)
        assert omlx.in_memory() == ["small-mlx"]
        assert omlx.aborted == 0
        omlx.hold = False
        omlx.known["small-mlx"].active -= 1
        assert (await waiting).status == 200


@run_async
async def test_a_model_that_is_slow_to_leave_keeps_its_memory(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(omlx_module, "STOP_S", 0.05)
    async with both(files, omlx) as berth:
        await berth.chat("small")
        omlx.slow_to_unload = True
        waiting = asyncio.create_task(berth.chat("other"))
        await berth.until_loads_are("unloading", "waiting")
        await asyncio.sleep(0.6)  # several tries
        assert omlx.in_memory() == ["small-mlx"]
        assert [load["phase"] for load in (await berth.state())["loads"]] == [
            "unloading",
            "waiting",
        ]
        omlx.slow_to_unload = False
        assert (await waiting).status == 200
        assert omlx.in_memory() == ["other-mlx"]
    [told] = [one for one in caplog.records if one.levelno >= logging.WARNING]
    assert (told.levelno, told.exc_info) == (logging.WARNING, None)
    assert "engine omlx has not unloaded a model yet" in told.getMessage()


@run_async
async def test_a_client_that_leaves_while_the_prompt_is_read(files: Files, omlx: FakeOmlx) -> None:
    omlx.hold, omlx.notices_s = True, 0.5
    async with both(files, omlx) as berth:
        answer = await berth.session.post(
            f"http://127.0.0.1:{berth.port}{CHAT}",
            data=b'{"model":"small","stream":true}',
            headers=USER,
        )
        await answer.content.readuntil(ROLE.replace(b'"model":"m"', b'"model":"small"'))
        answer.close()
        omlx.hold = False
        waiting = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.2)
        assert omlx.known["small-mlx"].active == 1
        assert [load["in_flight"] for load in (await berth.state())["loads"]] == [1, 0]
        assert (await waiting).status == 200
        assert omlx.aborted == 0


# --- One model with other load settings ---


@pytest.fixture
def linked(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """`again` is the folder of `small` by way of a link, which oMLX lists as a model too. The pool
    has room for two."""
    link(files.models / "linked-mlx", files.models / "small-mlx")
    omlx.put(files.path("linked-mlx"))
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.store["models"]["again"] = {
        "format": "mlx",
        "files": {"model": files.path("linked-mlx")},
    }
    files.store["model_defaults"]["again"] = {"profile": {"memory_gb": 2}}
    return omlx


@pytest.fixture
def two_tasks(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """A type Berth does not know is let through, so that this fake serves both tasks."""
    omlx.known["small-mlx"].type = "something-new"
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.store["workloads"]["embed"] = {"alias": "small", "profile": {"task": "embeddings"}}
    return omlx


@run_async
async def test_switching_when_idle(files: Files, two_tasks: FakeOmlx) -> None:
    async with both(files, two_tasks) as berth:
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert entries["workloads"]["embed"]["switches_with"] == ["chat"]
        for _ in range(2):
            assert (await berth.chat("chat")).status == 200
            assert (await embed(berth, "embed")).status == 200
        assert two_tasks.log == ["load small-mlx", "unload small-mlx"] * 3 + ["load small-mlx"]


@run_async
async def test_switching_drains_a_busy_load(files: Files, two_tasks: FakeOmlx) -> None:
    files.host["drain_after_s"] = 0.2
    two_tasks.hold = True
    async with both(files, two_tasks) as berth:
        running = asyncio.create_task(berth.chat("chat"))
        await until(lambda: two_tasks.known["small-mlx"].active == 1)
        waiting = asyncio.create_task(embed(berth, "embed"))
        async with asyncio.timeout(5):
            while [load["draining"] for load in (await berth.state())["loads"]] != ["room", None]:
                await asyncio.sleep(0.01)
        assert two_tasks.log == ["load small-mlx"]
        two_tasks.go_on.set()
        assert (await running).status == (await waiting).status == 200
        assert two_tasks.aborted == 0


@run_async
async def test_two_aliases_of_one_folder_take_turns(files: Files, linked: FakeOmlx) -> None:
    async with both(files, linked) as berth:
        for name in ("small", "again"):
            assert (await berth.chat(name)).status == 200
    assert linked.log == ["load small-mlx", "unload small-mlx"] * 2


@run_async
async def test_a_link_that_changes_while_its_model_is_loaded(
    files: Files, linked: FakeOmlx
) -> None:
    async with both(files, linked) as berth:
        await berth.chat("again")
        (files.models / "linked-mlx").unlink()
        link(files.models / "linked-mlx", files.models / "other-mlx")
        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        await berth.chat("again")  # the folder Berth has checked, until it looks again
        assert linked.in_memory() == ["small-mlx"]

        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        saved = await berth.call(
            "PUT",
            f"/api/v1/workloads/new?version={entries['version']}",
            b'{"alias":"other"}',
            OPERATOR,
        )
        assert saved.status == 200
        [load] = (await berth.state())["loads"]
        assert load["outdated"]
        await berth.chat("again")  # still answered by what is loaded
        await berth.chat("other")  # which is another folder, so there is room for both
        assert linked.in_memory() == ["small-mlx", "other-mlx"]
        await berth.chat("small")  # and this is the one that is loaded
        assert linked.log[-2:] == ["unload small-mlx", "load small-mlx"]
        assert linked.aborted == 0


# --- Drafting ---


@pytest.fixture
def drafts(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """`fast` is `small` with its DFlash draft, and `chat` is `small` without. The pool has room
    for two."""
    add_draft(files, "small-draft")
    omlx.put(files.path("small-draft"), dflash_draft=True)
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.host["engines"]["omlx"]["settings"].append("drafting")
    files.store["workloads"]["fast"] = {"alias": "small", "profile": {"drafting": True}}
    return omlx


def add_draft(files: Files, name: str) -> None:
    files.add_file(f"{name}/config.json", 1_000)
    files.add_file(f"{name}/model.safetensors", 100_000)
    files.store["models"]["small"].setdefault("drafts", {})[name] = files.path(name)


def vision(omlx: FakeOmlx) -> None:
    """`small` becomes a model that oMLX uses an MTP draft with."""
    omlx.known["small-mlx"].type = "vlm"
    omlx.known["small-mlx"].config_type = "gemma4"
    omlx.known["small-draft"].dflash_draft = False
    omlx.known["small-draft"].config_type = "gemma4_assistant"


@pytest.mark.parametrize("kind", ["dflash", "vlm_mtp"])
@run_async
async def test_drafting_and_plain_take_turns(files: Files, drafts: FakeOmlx, kind: str) -> None:
    if kind == "vlm_mtp":
        vision(drafts)
    async with both(files, drafts) as berth:
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert entries["workloads"]["fast"]["switches_with"] == ["chat"]
        for _ in range(2):
            for name, draft in (("chat", None), ("fast", "small-draft")):
                answer = await berth.chat(name)
                assert (answer.status, answer.data["model"]) == (200, name)
                assert drafts.known["small-mlx"].drafts_with == draft
                [load] = (await berth.state())["loads"]
                assert load["draft"] == draft
    assert (
        drafts.log
        == [
            "load small-mlx",
            "unload small-mlx",
            "load small-mlx with small-draft",
            "unload small-mlx",
        ]
        * 2
    )
    on = {f"{kind}_enabled": True, f"{kind}_draft_model": files.path("small-draft")}
    off = {f"{kind}_enabled": False}
    assert drafts.written == [  # only what differs, and never under a model in memory
        ("small-mlx", on, False),
        ("small-mlx", off, False),
        ("small-mlx", {f"{kind}_enabled": True}, False),
    ]


@run_async
async def test_a_plain_load_changes_nothing_in_omlx(files: Files, drafts: FakeOmlx) -> None:
    drafts.known["small-mlx"].set(dflash_draft_model="/private/parked", is_pinned=False)
    async with both(files, drafts) as berth:
        assert (await berth.chat("chat")).status == 200
        assert (await berth.chat("other")).status == 200
    assert drafts.written == []


@run_async
async def test_a_draft_set_by_hand_is_turned_off_for_a_plain_load(
    files: Files, drafts: FakeOmlx
) -> None:
    drafts.known["small-mlx"].set(
        dflash_enabled=True,
        dflash_draft_model=files.path("small-draft"),
        turboquant_kv_enabled=True,
    )
    async with both(files, drafts) as berth:
        assert (await berth.chat("chat")).status == 200
    assert drafts.log[0] == "load small-mlx"
    assert drafts.written == [("small-mlx", {"dflash_enabled": False}, False)]
    settings = drafts.known["small-mlx"].settings
    assert settings is not None and settings["turboquant_kv_enabled"]


@run_async
async def test_the_other_kind_of_draft_is_turned_off_at_once(
    files: Files, drafts: FakeOmlx
) -> None:
    drafts.known["small-mlx"].set(vlm_mtp_enabled=True, vlm_mtp_draft_model="/private/other")
    async with both(files, drafts) as berth:
        assert (await berth.chat("fast")).status == 200
    [(_, sent, _)] = drafts.written
    assert sent == {
        "vlm_mtp_enabled": False,
        "dflash_enabled": True,
        "dflash_draft_model": files.path("small-draft"),
    }


@run_async
async def test_the_draft_counts_in_memory(files: Files, drafts: FakeOmlx) -> None:
    del files.store["model_defaults"]["small"]
    async with both(files, drafts) as berth:
        sizes = {}
        for name in ("chat", "fast"):
            await berth.chat(name)
            [load] = (await berth.state())["loads"]
            sizes[name] = load["size_bytes"]
    assert sizes["fast"] - sizes["chat"] == round(101_000 * 1.2)


@pytest.mark.parametrize(("first", "then"), [("chat", "fast"), ("fast", "chat")])
@run_async
async def test_a_running_answer_is_not_cut_off_by_the_switch(
    files: Files, drafts: FakeOmlx, first: str, then: str
) -> None:
    files.host["drain_after_s"] = 0.2
    drafts.hold = True
    async with both(files, drafts) as berth:
        running = asyncio.create_task(berth.chat(first))
        await until(lambda: drafts.known["small-mlx"].active == 1)
        written = list(drafts.written)
        waiting = asyncio.create_task(berth.chat(then))
        async with asyncio.timeout(5):
            while [load["draining"] for load in (await berth.state())["loads"]] != ["room", None]:
                await asyncio.sleep(0.01)
        assert drafts.written == written
        drafts.go_on.set()
        assert (await running).status == (await waiting).status == 200
    assert drafts.aborted == 0


def test_a_resident_plain_model_is_not_unloaded_for_drafting(
    files: Files, drafts: FakeOmlx
) -> None:
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    files.host["engines"]["omlx"]["endpoint"] = "http://127.0.0.1:1"
    checked = files.check()
    assert "fast" not in checked.names
    assert "workloads.fast: its load settings differ from those of small/chat, which is" in reasons(
        checked
    )


@run_async
async def test_the_only_draft_is_written_into_a_saved_workload(
    files: Files, drafts: FakeOmlx
) -> None:
    async with both(files, drafts) as berth:
        version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data["version"]
        body = b'{"alias":"small","profile":{"drafting":true}}'
        saved = await berth.call(
            "PUT", f"/api/v1/workloads/faster?version={version}&confirm=true", body, OPERATOR
        )
        assert saved.status == 200
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert entries["workloads"]["faster"]["profile"]["draft"] == "small-draft"
        assert (await berth.chat("faster")).status == 200
        assert drafts.known["small-mlx"].drafts_with == "small-draft"


def broken_draft(files: Files, omlx: FakeOmlx) -> None:
    omlx.broken.add("small-draft")


def older_omlx(files: Files, omlx: FakeOmlx) -> None:
    omlx.tells_draft_failed = False


def ordinary_model(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-draft"].dflash_draft = False


def model_without_dflash(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-mlx"].config_type = "gemma4"


def mtp_draft_without_vision(files: Files, omlx: FakeOmlx) -> None:
    vision(omlx)
    omlx.known["small-mlx"].type = "llm"


def not_in_its_folders(files: Files, omlx: FakeOmlx) -> None:
    del omlx.known["small-draft"], omlx.on_disk["small-draft"]


def setting_in_the_way(files: Files, omlx: FakeOmlx) -> None:
    vision(omlx)
    omlx.known["small-mlx"].set(turboquant_kv_enabled=True)


def lightning_mtp(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-mlx"].set(mtp_enabled=True)


def specprefill(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-mlx"].set(specprefill_enabled=True, specprefill_draft_model="/private/x")


def another_program(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-mlx"].set(external_engine="splash")


def diffusion_model(files: Files, omlx: FakeOmlx) -> None:
    vision(omlx)
    omlx.known["small-mlx"].config_type = "diffusion"


def changed_meanwhile(files: Files, omlx: FakeOmlx) -> None:
    omlx.before_load = lambda model: model.set(dflash_enabled=False)


def specprefill_meanwhile(files: Files, omlx: FakeOmlx) -> None:
    omlx.before_load = lambda model: model.set(
        specprefill_enabled=True, specprefill_draft_model="/private/x"
    )


@pytest.mark.parametrize(
    ("wrong", "reason", "plain_answers"),
    [
        (broken_draft, "cannot use its draft and loaded it without", True),
        (older_omlx, "drafting needs oMLX 0.8.8 or newer", True),
        (ordinary_model, "neither a DFlash draft nor an MTP draft", True),
        (model_without_dflash, "cannot use a DFlash draft with this model", True),
        (mtp_draft_without_vision, "only for a model it runs as a vision model", True),
        (not_in_its_folders, "does not find its draft in its model folders", True),
        (setting_in_the_way, "another setting the model has there does not go with it", True),
        (lightning_mtp, "Lightning MTP is on for it in oMLX", True),
        (specprefill, "loads a second model that Berth does not count", False),
        (another_program, "outside its own process", True),
        (diffusion_model, "does not use a draft with this kind of model", True),
        (changed_meanwhile, "were changed while it was being loaded", True),
        (specprefill_meanwhile, "loads a second model that Berth does not count", False),
    ],
)
@run_async
async def test_a_draft_that_is_not_used_is_a_failed_load(
    files: Files,
    drafts: FakeOmlx,
    caplog: pytest.LogCaptureFixture,
    wrong: Callable[[Files, FakeOmlx], None],
    reason: str,
    plain_answers: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with drafts.running():
        wrong(files, drafts)
        async with berth_with(files, drafts) as berth:
            answer = await berth.chat("fast")
            assert answer.status == 502
            assert reason in answer.data["error"]["message"]
            assert drafts.received == []  # no plain answer instead
            assert drafts.in_memory() == []
            assert (await berth.chat("chat")).status == (200 if plain_answers else 502)
            assert drafts.known["small-mlx"].drafts_with is None
    shown = json.dumps(answer.data) + caplog.text
    assert str(files.models) not in shown and "/private" not in shown


@pytest.mark.parametrize("kind", ["dflash", "vlm_mtp"])
@run_async
async def test_a_vision_model_that_omlx_runs_as_text_without_its_draft(
    files: Files, drafts: FakeOmlx, kind: str
) -> None:
    """The load answers 200, and `drafter_error` stays empty."""
    vision(drafts)
    drafts.known["small-draft"].dflash_draft = kind == "dflash"
    small = drafts.known["small-mlx"]
    small.vision_fails = True
    async with both(files, drafts) as berth:
        for _ in range(2):
            answer = await berth.chat("fast")
            assert answer.status == 502
            assert "text only" in answer.data["error"]["message"]
            state = await berth.state()
            assert state["loads"] == [] and drafts.in_memory() == []
        assert drafts.received == []
        # oMLX remembers that it is text, so the second request loads nothing.
        assert drafts.log == ["load small-mlx", "unload small-mlx"]

        assert (await berth.chat("chat")).status == 200  # without a draft it goes on
        [load] = (await berth.state())["loads"]
        assert load["draft"] is None
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()

        small.vision_fails = False
        async with ClientSession(headers={"Authorization": "Bearer omlx-key"}) as page:
            assert (await page.post(f"{drafts.url}/admin/api/reload")).status == 200
        assert (await berth.chat("fast")).status == 200
        assert small.drafts_with == "small-draft"


@run_async
async def test_a_vision_model_that_drafts_as_text_too(files: Files, drafts: FakeOmlx) -> None:
    small = drafts.known["small-mlx"]
    small.type, small.config_type, small.vision_fails = "vlm", "qwen3_5", True
    async with both(files, drafts) as berth:
        assert (await berth.chat("fast")).status == 200
        assert (small.type, small.drafts_with) == ("llm", "small-draft")


@run_async
async def test_a_plain_vision_model_that_omlx_runs_as_text(files: Files, drafts: FakeOmlx) -> None:
    vision(drafts)
    drafts.known["small-mlx"].vision_fails = True
    async with both(files, drafts) as berth:
        assert (await berth.chat("chat")).status == 200
        assert (await berth.chat("fast")).status == 502
    assert drafts.log.count("load small-mlx") == 1  # not loaded in vain for the draft


@run_async
async def test_a_draft_put_there_after_the_last_scan(files: Files, drafts: FakeOmlx) -> None:
    del drafts.known["small-draft"]
    async with both(files, drafts) as berth:
        assert (await berth.chat("fast")).status == 200
        assert drafts.log == ["rescan", "load small-mlx with small-draft"]


@run_async
async def test_the_settings_of_a_model_in_memory_are_not_changed(
    files: Files, drafts: FakeOmlx
) -> None:
    """Something else loads it between Berth's look at the engine and its load."""
    small = drafts.known["small-mlx"]
    async with both(files, drafts) as berth:
        drafts.activity_s = 0.3  # what Berth knows is that old
        await asyncio.sleep(0.4)
        await drafts.load_from_outside("small-mlx")
        assert (await berth.chat("fast")).status == 200
        assert small.drafts_with == "small-draft"
    assert [in_memory for _, _, in_memory in drafts.written] == [False]
    assert drafts.log[:3] == [
        "load small-mlx",
        "unload small-mlx",
        "load small-mlx with small-draft",
    ]


@run_async
async def test_what_drafts_without_berth_is_shown(files: Files, drafts: FakeOmlx) -> None:
    small = drafts.known["small-mlx"]
    small.set(mtp_enabled=True)
    async with both(files, drafts) as berth:
        assert (await berth.chat("chat")).status == 200
        await until_problem(berth, "Lightning MTP is on for small-mlx in oMLX")
        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await until_engine(berth, problems=[])


@pytest.mark.parametrize(
    ("changed", "problem"),
    [
        (
            {"specprefill_enabled": True, "specprefill_draft_model": "/private/x"},
            "SpecPrefill is on for small-mlx",
        ),
        (
            {"vlm_mtp_enabled": True, "vlm_mtp_draft_model": "/private/x"},
            "the draft settings of small-mlx in oMLX were changed",
        ),
    ],
)
@run_async
async def test_a_draft_turned_on_by_hand_under_a_loaded_model_is_shown(
    files: Files,
    drafts: FakeOmlx,
    monkeypatch: pytest.MonkeyPatch,
    changed: dict[str, Any],
    problem: str,
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    async with both(files, drafts) as berth:
        assert (await berth.chat("chat")).status == 200
        drafts.known["small-mlx"].set(**changed)
        shown = await until_problem(berth, problem)
        assert "/private" not in shown
        assert drafts.written == []


async def until_problem(berth: Door, text: str) -> str:
    async with asyncio.timeout(5):
        while text not in (shown := "\n".join((await engine_of(berth))["problems"])):
            await asyncio.sleep(0.02)
    return shown


# --- Failed loads and new folders ---


# --- Engine options ---


@pytest.fixture
def options(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """`chat` is `small` with options of its own, all for the load, and `small` itself has none.
    Those for a request are in `test_omlx_profiles`."""
    files.host["engines"]["omlx"]["settings"].append("options")
    give(files, **{"max-context-window": 500, "turboquant-kv-enabled": True})
    return omlx


def give(files: Files, name: str = "chat", **given: Any) -> None:
    alias = {"alias": "small"}
    files.store["workloads"][name] = alias | {"profile": {"options": given}}


def saved(omlx: FakeOmlx, *names: str) -> list[Any]:
    settings = omlx.known["small-mlx"].settings
    assert settings is not None
    return [settings[name] for name in names]


def remembered(files: Files) -> Any:
    engines = json.loads((files.root / "data" / "omlx-settings.json").read_text())["engines"]
    return engines.get("omlx", {}).get(files.path("small-mlx"), {})


@run_async
async def test_options_are_written_for_a_load_and_put_back_for_the_next(
    files: Files, options: FakeOmlx
) -> None:
    options.known["small-mlx"].set(max_context_window=900, top_k=20)
    async with both(files, options) as berth:
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert entries["workloads"]["chat"]["switches_with"] == []  # only workloads are named
        given = {"max-context-window": 500, "turboquant-kv-enabled": True}
        assert entries["workloads"]["chat"]["served"]["options"] == given
        names = ("max_context_window", "turboquant_kv_enabled", "top_k")
        for _ in range(2):
            assert (await berth.chat("chat")).status == 200
            assert saved(options, *names) == [500, True, 20]
            assert (await berth.chat("small")).status == 200
            assert saved(options, *names) == [900, False, 20]
            assert remembered(files) == {}
    ours = {"max_context_window": 500, "turboquant_kv_enabled": True}
    back = {"max_context_window": 900, "turboquant_kv_enabled": False}
    assert options.written == [("small-mlx", ours, False), ("small-mlx", back, False)] * 2


@run_async
async def test_the_management_api_refuses_a_setting_that_is_not_offered(
    files: Files, options: FakeOmlx
) -> None:
    async with both(files, options) as berth:
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        answer = await berth.call(
            "PUT",
            f"/api/v1/workloads/chat?version={entries['version']}&confirm=true",
            json.dumps({"alias": "small", "profile": {"options": {"lora-adapter": "x"}}}),
            OPERATOR,
        )
        assert answer.status == 422 and "lora-adapter" in str(answer.data)


@run_async
async def test_what_was_there_outlives_berth(files: Files, options: FakeOmlx) -> None:
    options.known["small-mlx"].set(max_context_window=900)
    async with options.running():
        async with berth_with(files, options) as berth:
            assert (await berth.chat("chat")).status == 200
        assert remembered(files)["max_context_window"] == {"before": 900, "written": [500]}
        give(files, **{"max-context-window": 100})  # another value of its own is not what was there
        async with berth_with(files, options) as berth:
            assert (await berth.chat("chat")).status == 200
            assert saved(options, "max_context_window", "turboquant_kv_enabled") == [100, False]
        del files.store["workloads"]["chat"]
        async with berth_with(files, options) as berth:
            assert (await berth.chat("small")).status == 200
    assert saved(options, "max_context_window") == [900]


@run_async
async def test_a_model_without_saved_settings_is_asked_for_them_first(
    files: Files, options: FakeOmlx
) -> None:
    give(files, **{"turboquant-skip-last": False, "max-context-window": 500})
    async with both(files, options) as berth:
        assert options.known["small-mlx"].settings is None
        assert (await berth.chat("chat")).status == 200
        names = ("turboquant_skip_last", "max_context_window")
        assert options.written[0] == ("small-mlx", {}, False)
        assert saved(options, *names) == [False, 500]
        assert (await berth.chat("small")).status == 200
        assert saved(options, *names) == [True, None]  # its own defaults


@run_async
async def test_an_option_that_is_so_already_is_not_berths(files: Files, options: FakeOmlx) -> None:
    options.known["small-mlx"].set(max_context_window=500, turboquant_kv_enabled=True)
    async with both(files, options) as berth:
        assert (await berth.chat("chat")).status == 200
        assert (await berth.chat("small")).status == 200
    assert options.written == []


@run_async
async def test_a_setting_changed_by_hand_is_kept(files: Files, options: FakeOmlx) -> None:
    async with both(files, options) as berth:
        assert (await berth.chat("chat")).status == 200
        options.known["small-mlx"].set(max_context_window=700)
        problem = await until_problem(berth, "max-context-window")
        assert "was changed in oMLX after Berth had loaded it" in problem
        assert (await berth.chat("small")).status == 200
        assert saved(options, "max_context_window", "turboquant_kv_enabled") == [700, False]
        assert (await berth.chat("chat")).status == 200
        assert (await berth.chat("small")).status == 200
        assert saved(options, "max_context_window") == [700]


@run_async
async def test_options_beside_a_draft(files: Files, drafts: FakeOmlx) -> None:
    """Both in one change, so that oMLX does not refuse one because of what the other replaces."""
    vision(drafts)
    files.host["engines"]["omlx"]["settings"].append("options")
    drafts.known["small-mlx"].set(turboquant_kv_enabled=True, mtp_enabled=True)
    off = {"turboquant-kv-enabled": False, "mtp-enabled": False}
    files.store["workloads"]["fast"]["profile"]["options"] = off
    async with both(files, drafts) as berth:
        for _ in range(2):
            assert (await berth.chat("fast")).status == 200
            assert drafts.known["small-mlx"].drafts_with == "small-draft"
            assert (await berth.chat("chat")).status == 200
            assert saved(drafts, "turboquant_kv_enabled", "mtp_enabled") == [True, True]
    assert len(drafts.written) == 4


@run_async
async def test_own_heads_that_a_profile_asks_for_are_no_problem(
    files: Files, options: FakeOmlx
) -> None:
    give(files, **{"mtp-enabled": True})
    async with both(files, options) as berth:
        assert (await berth.chat("chat")).status == 200
        await until(lambda: options.asked > 5)
        assert (await engine_of(berth))["problems"] == []


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (
            {"a8-prefill-enabled": True},  # as an older oMLX
            "this oMLX does not know the option a8-prefill-enabled",
        ),
        (
            {"turboquant-kv-scheme": "affine4", "turboquant-kv-bits": 6},
            "oMLX refuses the change of turboquant-kv-bits, turboquant-kv-scheme: a value cannot "
            "be used",
        ),
        (
            {"qwen4-ple-ssd-offload": True, "top-k": 5},
            "oMLX does not use qwen4-ple-ssd-offload as given with this model",
        ),
    ],
)
@run_async
async def test_an_option_that_omlx_does_not_take(
    files: Files, options: FakeOmlx, given: dict[str, Any], expected: str
) -> None:
    give(files, **given)
    async with both(files, options) as berth:
        answer = await berth.chat("chat")
        assert answer.status == 502
        assert expected in answer.data["error"]["message"]
        assert "affine4" not in answer.data["error"]["message"]
        assert "load small-mlx" not in options.log
        assert (await berth.chat("small")).status == 200
        assert saved(options, "top_k", "max_context_window") == [None, None]


@run_async
async def test_an_option_changed_while_the_model_is_loaded(files: Files, options: FakeOmlx) -> None:
    options.before_load = lambda model: model.set(max_context_window=700)
    async with both(files, options) as berth:
        answer = await berth.chat("chat")
        assert answer.status == 502
        assert "max-context-window was changed in oMLX while" in answer.data["error"]["message"]
        assert options.in_memory() == []


@run_async
async def test_nothing_is_changed_when_it_cannot_be_remembered(
    files: Files, options: FakeOmlx
) -> None:
    options.known["small-mlx"].set(max_context_window=900)
    (files.root / "data" / "omlx-settings.json.new").mkdir()
    async with both(files, options) as berth:
        answer = await berth.chat("chat")
        assert answer.status == 502
        assert "the data folder cannot be written" in answer.data["error"]["message"]
    assert options.written == []


@pytest.mark.parametrize("text", ["{", "[]", '{"version": 2}', '{"version": 1, "engines": 3}'])
@run_async
async def test_a_file_of_changes_that_cannot_be_read(
    files: Files, options: FakeOmlx, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    (files.root / "data" / "omlx-settings.json").write_text(text)
    async with both(files, options) as berth:
        assert (await berth.chat("chat")).status == 200
    assert "omlx-settings.json in the data folder cannot be read" in caplog.text


@run_async
async def test_zero_is_a_value(files: Files, options: FakeOmlx) -> None:
    """oMLX keeps it for one setting, and saves nothing for another."""
    give(files, **{"max-context-window": 0, "max-tool-result-tokens": 0})
    options.known["small-mlx"].set(max_tool_result_tokens=100)
    async with both(files, options) as berth:
        for _ in range(2):
            assert (await berth.chat("chat")).status == 200
            assert saved(options, "max_context_window", "max_tool_result_tokens") == [0, None]
            assert (await berth.chat("small")).status == 200
            assert saved(options, "max_context_window", "max_tool_result_tokens") == [None, 100]


def test_a_crash_between_remembering_and_writing() -> None:
    """Whichever of the two values is there after it, neither is taken for the operator's."""
    first = change_for({"top_k": 1}, {"top_k": 2}, {})
    assert (first.settings, first.after) == ({"top_k": 2}, {"top_k": Replaced(1, (2,))})
    second = change_for({"top_k": 2}, {"top_k": 3}, first.after)
    for there in (2, 3):
        assert change_for({"top_k": there}, {}, second.during).settings == {"top_k": 1}
    assert change_for({"top_k": 1}, {}, first.during) == Change()  # it was not written yet
    assert change_for({"top_k": 9}, {}, second.during) == Change()  # by hand


@pytest.mark.parametrize(
    "name",
    [
        *("trust-remote-code", "external-engine", "model-type-override", "is-pinned"),
        *("dflash-enabled", "dflash-draft-model", "vlm-mtp-enabled", "vlm-mtp-draft-model"),
        *("specprefill-enabled", "specprefill-draft-model", "prefill-helper-node-id"),
        *("ttl-seconds", "model-alias", "additional-aliases", "is-default", "is-hidden"),
    ],
)
def test_options_a_profile_may_not_give(name: str) -> None:
    assert str(option_problem(name, False)).startswith("is not allowed: ")


@pytest.mark.parametrize(
    ("name", "value", "said"),
    [
        ("temperature", "warm", "must be a number, 0 or more"),
        ("temperature", False, "must be a number, 0 or more"),
        ("top-p", 1.5, "must be a number from 0 to 1"),
        ("max-tokens", 0, "must be a whole number, 1 or more"),
        ("max-context-window", 2.5, "must be a whole number, 0 or more"),
        ("force-sampling", "true", "must be true or false"),
        ("force-sampling", 1, "must be true or false"),
        ("reasoning-parser", 3, "must be text"),
        ("forced-ct-kwargs", "[1]", "must be a list of names in JSON, as text"),
        ("gpu-power-limit-w", 1, "must be 0 or from 2 to 1000"),
        ("gpu-power-limit-w", 1001, "must be a whole number from 0 to 1000"),
        ("turboquant-kv-bits", 5, "must be one of 2, 2.5, 3, 3.5, 4, 6, 8"),
        ("turboquant-kv-bits", "4", "must be one of 2, 2.5, 3, 3.5, 4, 6, 8"),
        ("turboquant-kv-scheme", "zip", "must be one of turboquant, affine4, affine8"),
        ("lora-adapter", "x", "is not allowed: the model would not answer as the one that is"),
        ("qwen35-ane-prefill-gdn", True, "is not allowed: Berth offers only the switch"),
        ("no-such-option", 1, "is not an option that Berth offers for omlx"),
    ],
)
def test_a_value_that_the_support_profile_refuses(name: str, value: Any, said: str) -> None:
    assert str(option_problem(name, value)).startswith(said)


def test_the_support_profile() -> None:
    names = [one.name for one in PROFILE.options]
    assert len(names) == len(set(names))
    assert set(names) >= _FOR_A_REQUEST
    assert all(one.help and one.when_left_out for one in PROFILE.options)
    assert [name for name in names if PROFILE.refused.get(name)] == []
    taken: dict[str, Any] = {
        "temperature": 0,
        "presence-penalty": -1.5,
        "force-sampling": False,
        "max-context-window": 0,
        "gpu-power-limit-w": 0,
        "turboquant-kv-bits": 2.5,
        "dflash-draft-quant-group-size": 128,
        "dflash-verify-mode": "off",
        "guided-grammar": "",
    }
    assert [option_problem(*one) for one in taken.items()] == [None] * len(taken)


def test_the_configuration_page_lists_the_support_profile() -> None:
    text = (Path(__file__).parents[1] / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = text.split("#### Engine options on oMLX")[1].split("### Which value applies")[0]
    missing = [one.name for one in PROFILE.options if f"\n| `{one.name}` | " not in section]
    assert missing == []


@run_async
async def test_what_an_earlier_berth_wrote_is_put_back_also_when_not_offered(
    files: Files, options: FakeOmlx
) -> None:
    """The file in the data folder is what counts, not the support profile."""
    path = options.known["small-mlx"].path
    options.known["small-mlx"].set(qwen4_ple_ssd_offload=True, external_engine="splash")
    replaced = {
        "external_engine": {"before": None, "written": ["splash"]},
        "qwen4_ple_ssd_offload": {"before": False, "written": [True]},
    }
    kept = {"version": 1, "engines": {"omlx": {path: replaced}}}
    (files.root / "data" / "omlx-settings.json").write_text(json.dumps(kept), encoding="utf-8")
    async with both(files, options) as berth:
        assert (await berth.chat("small")).status == 200
    assert saved(options, "external_engine", "qwen4_ple_ssd_offload") == [None, False]


def test_options_that_are_json() -> None:
    given = (("chat-template-kwargs", '{"a": 1}'), ("forced-ct-kwargs", '["a"]'), ("top-k", 3))
    assert [option_problem(*one) for one in given] == [None] * 3
    wanted = {"chat_template_kwargs": {"a": 1}, "forced_ct_kwargs": ["a"], "top_k": 3}
    assert settings_of(given) == wanted
    for value in ("[1]", "{", 3, True):
        assert option_problem("chat-template-kwargs", value) == "must be an object of JSON, as text"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("chat-template-kwargs", '{"a": NaN}'),
        ("chat-template-kwargs", '{"a": [-Infinity]}'),
        ("chat-template-kwargs", '{"a": 1e400}'),
        ("chat-template-kwargs", '{"a": "\\ud800"}'),
        ("chat-template-kwargs", '{"\\udfff": 1}'),
        ("forced-ct-kwargs", "[Infinity]"),
        ("forced-ct-kwargs", '["\\ud800"]'),
        ("guided-grammar", "\ud800"),
    ],
)
def test_a_value_that_omlx_could_save_and_not_show_again(name: str, value: str) -> None:
    """It could not answer its list then, for any model."""
    assert "which oMLX could not show again" in str(option_problem(name, value))


@pytest.mark.parametrize(
    ("there", "value", "expected"),
    [
        *((4, 4.0, True), (None, 0, False), (None, "", False), (" a ", "a", True)),
        *((None, False, False), (True, 1, False), (0, False, False), (None, 1, False)),
        *((False, None, False), ({"a": 1}, {"a": 1}, True), ("1", 1, False)),
    ],
)
def test_whether_a_setting_is_as_wanted(there: Any, value: Any, expected: bool) -> None:
    assert is_set(there, value) is expected
    nothing = there is None and value in (0, "") and value is not False
    assert is_taken(there, value) is (expected or nothing)


FAILS = "small on omlx could not be loaded: the engine could not load it"
FAILED_BEFORE = f"{FAILS} before, and can try again only while it has no other model in memory"


async def why_not(berth: Door, name: str) -> str:
    """The reason a client gets for a load that fails."""
    answer = await berth.chat(name)
    assert answer.error == (502, "load_failed")
    return answer.message


@run_async
async def test_a_failed_load_and_another_try(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        assert "could not load it" in (said := await why_not(berth, "small"))
        assert "before" not in said
        assert str(files.root) not in said + caplog.text  # oMLX's reason has a path
        assert "small" in (await berth.state())["failed"]
        # Berth cannot tell at first whether it had failed before, so it had oMLX rescan.
        assert omlx.log == ["fail small-mlx", "rescan", "fail small-mlx"]

        # oMLX refuses it from then on, until a rescan, which would unload the other model.
        omlx.broken.clear()
        omlx.hold = True
        files_in_use = asyncio.create_task(berth.chat("other"))
        await until(lambda: omlx.known["other-mlx"].active == 1)
        omlx.go_on.set()
        assert (await files_in_use).status == 200
        assert omlx.log.count("rescan") == 1
        assert (await berth.chat("small")).status == 200  # `other` is evicted first
        assert omlx.log[-2:] == ["rescan", "load small-mlx"]


@run_async
async def test_only_a_load_that_failed_before_is_said_to_have(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    """Beside another model, so that there is no rescan. oMLX gives the same status for both."""
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        assert (await berth.chat("other")).status == 200
        await why_not(berth, "small")
        assert omlx.log == ["load other-mlx", "fail small-mlx"]
        await why_not(berth, "small")
        assert omlx.log == ["load other-mlx", "fail small-mlx"]  # it has not tried again
        said = [one for one in caplog.messages if FAILS in one]
        assert [one.partition(", ")[2] for one in said] == [FAILS, FAILED_BEFORE]

        # With nothing else in memory it can try again, and what failed before that is over.
        for load in (await berth.state())["loads"]:
            await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        await why_not(berth, "small")
        assert omlx.log[2:] == ["unload other-mlx", "rescan", "fail small-mlx"]
        assert [one for one in caplog.messages if FAILS in one][-1].endswith(FAILS)


@run_async
async def test_a_failure_from_before_a_load_that_worked_is_over(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        assert (await berth.chat("other")).status == 200
        await why_not(berth, "small")
        omlx.known["small-mlx"].failed = False  # as after a rescan that somebody else asked for
        omlx.broken.clear()
        assert (await berth.chat("small")).status == 200
        omlx.unload_from_outside("small-mlx")
        await berth.until_loads_are("loaded")
        omlx.broken.add("small-mlx")
        await why_not(berth, "small")
        assert omlx.log[-1] == "fail small-mlx"
        assert [one.partition(", ")[2] for one in caplog.messages if FAILS in one] == [FAILS] * 2


@run_async
async def test_a_failure_with_other_settings_is_over(
    files: Files, options: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    """oMLX tries again once a setting that it loads with is changed, as Berth does for `chat`."""
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    options.broken.add("small-mlx")
    async with both(files, options) as berth:
        assert (await berth.chat("other")).status == 200
        for name in ("small", "chat"):
            await why_not(berth, name)
        assert options.log == ["load other-mlx", "fail small-mlx", "fail small-mlx"]
        assert [one.partition(", ")[2] for one in caplog.messages if FAILS in one] == [FAILS] * 2


@run_async
async def test_a_failure_is_not_over_with_other_settings_that_are_not_for_the_load(
    files: Files, options: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    """oMLX goes on refusing the model, because it would load it the same way again."""
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    give(files, "short", **{"max-context-window": 100})
    give(files, "long", **{"max-context-window": 900})
    options.broken.add("small-mlx")
    async with both(files, options) as berth:
        assert (await berth.chat("other")).status == 200
        for name in ("short", "long", "short"):
            await why_not(berth, name)
        written = [one["max_context_window"] for _, one, _ in options.written if one]
        assert written == [100, 900, 100]
        assert options.log == ["load other-mlx", "fail small-mlx"]
        said = [one.partition(", ")[2] for one in caplog.messages if FAILS in one]
        assert said == [FAILS, FAILED_BEFORE, FAILED_BEFORE]


def test_which_settings_omlx_uses_at_the_load() -> None:
    for name in ("dflash_enabled", "turboquant_kv_bits", "lora_adapter", "mtp_fixed_depth"):
        assert used_at_load([name]), name
        assert used_at_load(["temperature", name]), name
    # Its thinking budget and its other settings for the answer are used with each request.
    assert not used_at_load(["temperature", "top_k", "max_tokens", "thinking_budget_enabled"])
    assert not used_at_load([])


@run_async
async def test_a_failure_that_omlx_does_not_remember(files: Files, omlx: FakeOmlx) -> None:
    omlx.broken.add("small-mlx")
    omlx.fails_unremembered = True
    async with both(files, omlx) as berth:
        for _ in range(2):
            assert "could not load it; its own log says why" in await why_not(berth, "small")
        assert omlx.log == ["fail small-mlx"] * 2


@run_async
async def test_a_rescan_never_unloads_a_model(files: Files, omlx: FakeOmlx) -> None:
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    add_model(files, "new")
    omlx.put(files.path("new-mlx"), found=False)
    async with both(files, omlx) as berth:
        await berth.chat("small")
        answer = await berth.chat("new")
        assert answer.error == (502, "load_failed")
        assert "only while it has none in memory" in answer.message
        assert omlx.log == ["load small-mlx"]

        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        assert (await berth.chat("new")).status == 200
        assert omlx.log[-2:] == ["rescan", "load new-mlx"]


@run_async
async def test_a_model_omlx_cannot_use_for_the_task_or_does_not_have(
    files: Files, omlx: FakeOmlx
) -> None:
    add_model(files, "nowhere")
    omlx.known["small-mlx"].type = "embedding"
    async with both(files, omlx) as berth:
        answer = await berth.chat("small")
        assert "serves this model for embeddings, not for chat" in answer.message
        answer = await berth.chat("nowhere")
        assert "does not find the model in its model folders" in answer.message
        assert omlx.in_memory() == []


@run_async
async def test_the_same_folder_name_elsewhere_is_another_model(
    files: Files, omlx: FakeOmlx, tmp_path: Path
) -> None:
    omlx.known.clear()
    omlx.on_disk.clear()
    omlx.put(tmp_path / "elsewhere" / "small-mlx")
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).error == (502, "load_failed")
        assert "load small-mlx" not in omlx.log


@run_async
async def test_a_load_that_takes_too_long(files: Files, omlx: FakeOmlx) -> None:
    files.host["engines"]["omlx"]["start_timeout_s"] = 0.2
    files.host["hold_s"] = 5
    omlx.load_s = 1
    async with both(files, omlx) as berth:
        answer = await berth.chat("small")
        assert "was not ready after 0.2 s" in answer.message
        # oMLX loads on. What it has then is not counted, so nothing else is loaded beside it.
        assert "did not load" in (await engine_of(berth))["waits_for"]
        omlx.load_s = 0.02
        assert (await berth.chat("other")).status == 200
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load other-mlx"]


@run_async
async def test_what_a_failed_load_leaves_is_known_before_anything_else_starts(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 60)  # so only the failed start looks
    files.host["engines"]["omlx"]["start_timeout_s"] = 0.2
    omlx.load_s = 1
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True)
        assert (await berth.chat("small")).error == (502, "load_failed")
        assert "did not load" in (await engine_of(berth))["waits_for"]


@run_async
async def test_an_old_answer_about_memory_does_not_make_a_new_load_look_gone(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.activity_s = 0.3
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True)
        asked = omlx.asked
        await until(lambda: omlx.asked > asked)
        assert (await berth.chat("small")).status == 200  # loaded while the question is open
        [load] = (await berth.state())["loads"]
        await asyncio.sleep(0.5)
        assert [one["id"] for one in (await berth.state())["loads"]] == [load["id"]]
        assert omlx.log == ["load small-mlx"]


# --- Its list of models fails ---

LIST_FAILS = "cannot list its models"


@run_async
async def test_no_model_is_unloaded_while_the_list_fails(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        omlx.list_fails = True
        for _ in range(2):  # refused at once, and not held for the 120 s
            async with asyncio.timeout(5):
                answer = await berth.chat("other")
            assert answer.error == (503, "model_not_ready")
            assert NO_LIST in answer.message
            assert answer.headers["Retry-After"] == "10"
        await until_engine(berth, answers=True, waits_for=NO_LIST)
        assert (await berth.chat("small")).status == 200  # what is loaded goes on answering
        await asyncio.sleep(0.2)
        assert omlx.log == ["load small-mlx"]  # and no rescan, which would unload it

        omlx.list_fails = False
        await until_engine(berth, waits_for=None)
        assert (await berth.chat("other")).status == 200
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load other-mlx"]
    told = [one for one in caplog.records if LIST_FAILS in one.getMessage()]
    [once] = [one.getMessage() for one in told if one.name == "berth.omlx"]
    assert "a model folder with missing files" in once
    assert [one.name for one in told if one.name != "berth.omlx"] == ["berth.front_door"] * 2


@run_async
async def test_the_list_breaks_while_a_load_waits_for_a_busy_model(
    files: Files, omlx: FakeOmlx
) -> None:
    """Also when that model is being drained already: it takes new requests again."""
    files.host["drain_after_s"] = 0.1
    omlx.hold = True
    async with both(files, omlx) as berth:
        running = asyncio.create_task(berth.chat("small"))
        await until(lambda: omlx.known["small-mlx"].active == 1)
        waiting = asyncio.create_task(berth.chat("other"))
        async with asyncio.timeout(5):
            while (await berth.state())["loads"][0]["draining"] != "room":
                await asyncio.sleep(0.01)
        omlx.list_fails = True
        assert (await waiting).error == (503, "model_not_ready")
        await until_engine(berth, waits_for=NO_LIST)
        omlx.hold = False
        omlx.go_on.set()
        assert (await running).status == 200
        assert (await berth.chat("small")).status == 200
        assert omlx.log == ["load small-mlx"]


@run_async
async def test_a_list_that_does_not_come_counts_as_failing(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        usual_s = omlx_module.LIST_S
        monkeypatch.setattr(omlx_module, "LIST_S", 0.05)
        omlx.list_s = 0.5
        assert (await berth.chat("other")).error == (503, "model_not_ready")
        await until_engine(berth, answers=True, waits_for=NO_LIST)
        assert omlx.log == ["load small-mlx"]
        monkeypatch.setattr(omlx_module, "LIST_S", usual_s)  # a slow computer needs more
        omlx.list_s = 0
        # Two questions with the short limit can still be on their way. One that ends after a newer
        # one worked counts the list as failing again.
        await asyncio.sleep(0.2)
        await until_engine(berth, waits_for=None)
        assert (await berth.chat("other")).status == 200


@run_async
async def test_a_list_that_has_worked_meanwhile_is_asked_for_again(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A question that ends without an answer says nothing about oMLX once a later one had one."""
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        looking: list[omlx_module.Omlx] = []
        look_for = omlx_module.Omlx.look_for

        async def seen(engine: omlx_module.Omlx, load: Any, new_files: bool) -> None:
            looking.append(engine)
            await look_for(engine, load, new_files)

        monkeypatch.setattr(omlx_module.Omlx, "look_for", seen)
        usual_s, before = omlx_module.LIST_S, omlx.lists_asked
        monkeypatch.setattr(omlx_module, "LIST_S", 3)
        omlx.list_s = 30
        waiting = asyncio.create_task(berth.chat("other"))
        await until(lambda: bool(looking) and omlx.lists_asked > before)
        await asyncio.sleep(0.1)  # the question of the request's load has arrived too
        monkeypatch.setattr(omlx_module, "LIST_S", usual_s)
        omlx.list_s = 0
        # Ask here: every question of Berth's own can be one of those that hang.
        await looking[0]._list()
        assert not waiting.done()
        assert (await waiting).status == 200
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load other-mlx"]


@run_async
async def test_a_failing_list_is_shown_before_anybody_asks_for_a_model(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.list_fails = True
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True, waits_for=NO_LIST)
        omlx.list_fails = False
        await until_engine(berth, answers=True, waits_for=None)


@run_async
async def test_a_broken_folder_is_left_out_by_a_rescan(files: Files, omlx: FakeOmlx) -> None:
    omlx.put(files.path("broken-mlx"))
    omlx.lost_config.add("broken-mlx")
    omlx.reload_s = 0.3
    async with both(files, omlx) as berth:
        # Both wait for the one rescan, whoever asked for it.
        answers = await asyncio.gather(berth.chat("small"), berth.chat("chat"))
        assert [answer.status for answer in answers] == [200, 200]
        assert omlx.log == ["rescan", "load small-mlx"]
        assert (await engine_of(berth))["waits_for"] is None

        # Another folder breaks. There is no rescan before the loaded model has gone by itself.
        omlx.put(files.path("broken-too"))
        omlx.lost_config.add("broken-too")
        assert (await berth.chat("other")).error == (503, "model_not_ready")
        await asyncio.sleep(0.2)
        assert omlx.log == ["rescan", "load small-mlx"]
        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await until(lambda: omlx.log[2:] == ["unload small-mlx", "rescan"])
        assert (await berth.chat("other")).status == 200  # it waited for the rescan


@pytest.mark.parametrize("helps", [True, False], ids=["helps", "in vain"])
@pytest.mark.parametrize("by_hand", [True, False], ids=["by hand", "by something else"])
@run_async
async def test_requests_wait_for_the_rescan_as_soon_as_the_last_model_is_gone(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch, by_hand: bool, helps: bool
) -> None:
    """Not only once Berth has looked at the list again, which is up to 2 s later."""
    monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 1)
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        omlx.put(files.path("broken-mlx"))
        omlx.lost_config.add("broken-mlx")
        omlx.list_fails = not helps
        assert (await berth.chat("other")).error == (503, "model_not_ready")
        if by_hand:
            [load] = (await berth.state())["loads"]
            await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        else:
            omlx.unload_from_outside("small-mlx")
            await berth.loads._launcher._attached["omlx"].look()  # type: ignore[attr-defined]
        await berth.until_loads_are()

        answer = await berth.chat("other")
        before = ["load small-mlx", "unload small-mlx"]
        if helps:
            assert answer.status == 200
            assert omlx.log == [*before, "rescan", "load other-mlx"]
            return
        assert answer.error == (503, "model_not_ready")
        assert NO_LIST in answer.message
        async with asyncio.timeout(0.5):  # and from then on at once
            assert (await berth.chat("small")).error == (503, "model_not_ready")
        assert omlx.log == [*before, "rescan"]


@run_async
async def test_requests_do_not_wait_for_a_rescan_while_a_model_is_left(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 1)
    files.host["memory"]["budget_gb"] = 10
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    add_model(files, "third")
    files.store["model_defaults"]["third"] = {"profile": {"memory_gb": 2}}
    omlx.put(files.path("third-mlx"))
    async with both(files, omlx) as berth:
        for name in ("small", "other"):
            assert (await berth.chat(name)).status == 200
        omlx.list_fails = True
        assert (await berth.chat("third")).error == (503, "model_not_ready")
        load = (await berth.state())["loads"][0]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are("loaded")
        async with asyncio.timeout(0.5):
            assert (await berth.chat("third")).error == (503, "model_not_ready")
        assert "rescan" not in omlx.log


@pytest.mark.parametrize("helps", [True, False], ids=["helps", "in vain"])
@pytest.mark.parametrize("known", [False, True], ids=["new failure", "known failure"])
@run_async
async def test_many_requests_during_one_rescan(
    files: Files, omlx: FakeOmlx, helps: bool, known: bool
) -> None:
    """For several models. They wait for it, also when it is known already that the list fails."""
    files.host["memory"]["budget_gb"] = 10
    files.host["engines"]["omlx"]["memory_pool_gb"] = 7
    add_model(files, "third")
    files.store["model_defaults"]["third"] = {"profile": {"memory_gb": 2}}
    omlx.put(files.path("third-mlx"))
    omlx.reload_s = 0.6
    names = ["small", "other", "third", "chat"]
    async with both(files, omlx) as berth:
        before = []
        if known:
            assert (await berth.chat("small")).status == 200
            before = ["load small-mlx", "unload small-mlx"]
        omlx.put(files.path("broken-mlx"))
        omlx.lost_config.add("broken-mlx")
        omlx.list_fails = not helps
        if known:
            assert (await berth.chat("other")).error == (503, "model_not_ready")
            await asyncio.sleep(0.2)
            assert omlx.log == before[:1]  # nothing is unloaded to make a rescan possible
            [load] = (await berth.state())["loads"]
            await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
            await until(lambda: "rescan" in omlx.log)
        asked = [asyncio.create_task(berth.chat(name)) for name in names * 3]
        await until(lambda: "rescan" in omlx.log)
        asked += [asyncio.create_task(berth.chat(name)) for name in names * 3]
        await asyncio.sleep(0.2)
        assert not any(one.done() for one in asked)
        answers = await asyncio.gather(*asked)
        assert {answer.status for answer in answers} == ({200} if helps else {503})
        if not helps:
            assert (await berth.chat("small")).error == (503, "model_not_ready")
            await asyncio.sleep(0.2)
            assert omlx.log == [*before, "rescan"]
        assert omlx.log.count("rescan") == 1


@run_async
async def test_a_rescan_that_does_not_help_the_list_is_not_repeated(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.list_fails = True
    async with both(files, omlx) as berth:
        for _ in range(3):
            assert (await berth.chat("small")).error == (503, "model_not_ready")
            await asyncio.sleep(0.1)
        assert omlx.log == ["rescan"]
        omlx.list_fails = False
        await until_engine(berth, waits_for=None)
        omlx.list_fails = True  # this is another failure
        assert (await berth.chat("small")).error == (503, "model_not_ready")
        await asyncio.sleep(0.2)
        assert omlx.log == ["rescan"] * 2


@run_async
async def test_nothing_is_loaded_during_a_rescan_whose_asker_has_left(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.put(files.path("broken-mlx"))
    omlx.lost_config.add("broken-mlx")
    omlx.reload_s = 0.3
    async with omlx.running(), new_engine_session() as session:
        files.host["engines"]["omlx"]["endpoint"] = omlx.url
        checked = files.check()
        checked.keys.take_over(checked.config, "berth.yml")
        async with Engines(checked.config, session, checked.keys) as engines:
            asker = asyncio.create_task(engines.look_for(checked.names["small"], False))
            await until(lambda: omlx.log == ["rescan"])
            asker.cancel()
            await engines.new_instance(checked.names["small"]).start()
            assert omlx.log == ["rescan", "load small-mlx"]
            assert omlx.in_memory() == ["small-mlx"]


@run_async
async def test_a_start_that_comes_just_before_the_rescan(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither waits for the other: the start fails, and a later question has oMLX rescan."""
    omlx.put(files.path("broken-mlx"))
    omlx.lost_config.add("broken-mlx")
    rescan_alone = omlx_module.Omlx._rescan_alone
    starts: list[asyncio.Task[None]] = []

    async def after_a_start(engine: omlx_module.Omlx) -> bool:
        if not starts:
            instance = engine.new_instance(checked.names["small"])
            starts.append(asyncio.create_task(instance.start()))
            await asyncio.sleep(0)
        return await rescan_alone(engine)

    monkeypatch.setattr(omlx_module.Omlx, "_rescan_alone", after_a_start)
    async with omlx.running(), new_engine_session() as session:
        files.host["engines"]["omlx"]["endpoint"] = omlx.url
        checked = files.check()
        checked.keys.take_over(checked.config, "berth.yml")
        async with Engines(checked.config, session, checked.keys) as engines, asyncio.timeout(5):
            await engines.look_for(checked.names["small"], False)
            with pytest.raises(EngineError, match="cannot list its models"):
                await starts[0]
            assert omlx.log == []
            await engines.look_for(checked.names["small"], False)
            await engines.new_instance(checked.names["small"]).start()
            assert omlx.log == ["rescan", "load small-mlx"]


@run_async
async def test_no_rescan_for_the_list_beside_a_model_berth_did_not_load(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.list_fails = True
    async with omlx.running():
        await omlx.load_from_outside("other-mlx")
        omlx.known["other-mlx"].active = 1
        async with berth_with(files, omlx) as berth:
            assert (await berth.chat("small")).error == (503, "model_not_ready")
            await asyncio.sleep(0.2)
            assert omlx.log == ["load other-mlx"]
            omlx.known["other-mlx"].active = 0
            await until(lambda: omlx.log[1:] == ["unload other-mlx", "rescan"])


@run_async
async def test_no_rescan_for_the_list_while_a_model_is_being_loaded(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.load_s = 1
    async with both(files, omlx) as berth:
        loading = asyncio.create_task(berth.chat("small"))
        await until(lambda: omlx.known["small-mlx"].loading)
        omlx.list_fails = True
        assert (await berth.chat("other")).error == (503, "model_not_ready")
        await until_engine(berth, waits_for=NO_LIST)
        assert "rescan" not in omlx.log
        omlx.list_fails = False
        assert (await loading).status == 200
        assert omlx.log == ["load small-mlx"]


@run_async
async def test_a_resident_model_is_loaded_once_the_list_works(files: Files, omlx: FakeOmlx) -> None:
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    omlx.list_fails = True
    async with both(files, omlx) as berth:
        assert (await berth.chat("chat")).error == (503, "model_not_ready")
        omlx.list_fails = False
        await until(lambda: omlx.in_memory() == ["small-mlx"])


@run_async
async def test_no_reload_while_the_list_fails(files: Files, omlx: FakeOmlx) -> None:
    """It would unload the model and not get it back."""
    async with both(files, omlx) as berth:
        await berth.chat("small")
        omlx.list_fails = True
        await until_engine(berth, waits_for=NO_LIST)
        [load] = (await berth.state())["loads"]
        path = f"/api/v1/loads/{load['id']}/reload"
        answer = await berth.call("POST", path, headers=OPERATOR)
        assert answer.status == 409 and LIST_FAILS in answer.message
        assert (await berth.chat("small")).status == 200
        assert omlx.log == ["load small-mlx"]


# --- What others do to it ---


@run_async
async def test_models_that_were_there_before_berth(files: Files, omlx: FakeOmlx) -> None:
    files.host["hold_s"] = 0.5
    async with omlx.running():
        await omlx.load_from_outside("small-mlx")
        await omlx.load_from_outside("other-mlx")
        omlx.known["other-mlx"].active = 1
        async with berth_with(files, omlx) as berth:
            await until(lambda: omlx.in_memory() == ["other-mlx"])  # the idle one goes
            answer = await berth.chat("small")
            assert answer.error == (503, "model_not_ready")
            assert "has a model in memory that Berth did not load" in answer.message
            assert answer.headers["Retry-After"]
            omlx.known["other-mlx"].active = 0
            assert (await berth.chat("small")).status == 200
            assert omlx.aborted == 0
            assert omlx.in_memory() == ["small-mlx"]


@run_async
async def test_a_model_loaded_by_something_else_while_one_of_berths_answers(
    files: Files, omlx: FakeOmlx
) -> None:
    async with both(files, omlx) as berth:
        await berth.chat("small")
        await omlx.load_from_outside("other-mlx")
        await until(lambda: omlx.in_memory() == ["small-mlx"])
        assert (await berth.chat("small")).status == 200
        assert omlx.log.count("load small-mlx") == 1


@run_async
async def test_a_model_unloaded_by_something_else(files: Files, omlx: FakeOmlx) -> None:
    async with both(files, omlx) as berth:
        await berth.chat("small")
        omlx.unload_from_outside("small-mlx")
        await berth.until_loads_are()
        assert "no longer has it in memory" in (await berth.state())["failed"]["small"]
        assert (await berth.chat("small")).status == 200
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load small-mlx"]


# --- Away ---


@run_async
async def test_omlx_is_away_for_a_while(files: Files, omlx: FakeOmlx) -> None:
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    async with omlx.running():
        pass  # it has a port now, and does not run
    async with berth_with(files, omlx) as berth:
        waiting = asyncio.create_task(berth.chat("other"))
        await until_engine(berth, answers=False, waits_for="engine omlx does not answer")
        async with omlx.running():
            assert (await waiting).status == 200
            await until(lambda: len(omlx.in_memory()) == 2)
        await until_engine(berth, answers=False)
        assert [load["phase"] for load in (await berth.state())["loads"]] == ["unknown"] * 2

        omlx.log.clear()
        waiting = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.1)
        assert not waiting.done()  # held, not answered with an error
        async with omlx.running():
            assert (await waiting).status == 200
            await until(lambda: sorted(omlx.log) == ["load other-mlx", "load small-mlx"])


async def shown(berth: Door, name: str) -> str:
    """What `/v1/models` says of its load."""
    return (await berth.models())[name]["load"]


@run_async
async def test_what_is_reported_while_omlx_is_away_and_when_it_is_back_with_nothing(
    files: Files, omlx: FakeOmlx
) -> None:
    async with omlx.running():
        pass  # it has a port now
    async with berth_with(files, omlx) as berth:
        async with omlx.running():
            assert (await berth.chat("small")).status == 200
            before = await berth.state()
            assert before["loads"][0]["phase"] == await shown(berth, "small") == "loaded"
        await until_engine(berth, answers=False, waits_for="engine omlx does not answer")
        away = await berth.state()
        assert 800 < before["loads"][0]["unloads_in_s"] <= 900
        not_known = {"phase": "unknown", "measured": None, "unloads_in_s": None}
        assert away["loads"] == [before["loads"][0] | not_known]
        for part in (*away["memory"], *before["memory"]):
            del part["measured_bytes"]
        assert away["memory"] == before["memory"]  # it still counts
        assert away["memory"][1]["used_bytes"] == 2_000_000_000
        for name, load in (("small", "unknown"), ("chat", "unknown"), ("other", "unloaded")):
            assert await shown(berth, name) == load

        async with omlx.running():
            seen = set()
            async with asyncio.timeout(8):
                while loads := (await berth.state())["loads"]:
                    seen |= {load["phase"] for load in loads}
            assert seen <= {"unknown", "unloading"}
            assert (await engine_of(berth))["answers"]
            assert await shown(berth, "small") == "unloaded"


@run_async
async def test_a_short_silence_of_omlx_with_the_model_still_there(
    files: Files, omlx: FakeOmlx
) -> None:
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        before = (await until_measured(berth, 1_000))["loads"]
        omlx.silent = True
        await berth.until_loads_are("unknown")
        assert await shown(berth, "small") == "unknown"
        omlx.silent = False
        await berth.until_loads_are("loaded")
        after = (await until_measured(berth, 1_000))["loads"]
        # The time without a request goes on meanwhile. All the rest is as before.
        assert 800 < after[0].pop("unloads_in_s") < before[0].pop("unloads_in_s") <= 900
        assert after == before
        assert await shown(berth, "small") == "loaded"
        assert omlx.log == ["load small-mlx"]


@run_async
async def test_unload_reload_and_cancel_while_omlx_is_away(files: Files, omlx: FakeOmlx) -> None:
    """They are taken, as the UI offers them, and carried out once it is back."""
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        omlx.silent = True
        [load] = await berth.until_loads_are("unknown")
        for action, draining in (("unload", "unload"), ("cancel", None), ("reload", "reload")):
            path = f"/api/v1/loads/{load['id']}/{action}"
            answer = await berth.call("POST", path, headers=OPERATOR)
            assert answer.status == 202
            assert answer.data == load | {"draining": draining}
        assert omlx.log == ["load small-mlx"]
        omlx.silent = False
        await until(lambda: len(omlx.log) == 3)
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load small-mlx"]
        [again] = await berth.until_loads_are("loaded")
        assert again["id"] != load["id"]


@run_async
async def test_the_hold_ends_while_omlx_is_away(files: Files, omlx: FakeOmlx) -> None:
    files.host["hold_s"] = 0.3
    async with omlx.running():
        pass
    async with berth_with(files, omlx) as berth:
        await until_engine(berth, waits_for="engine omlx does not answer")
        answer = await berth.chat("small")
        assert answer.error == (503, "model_not_ready")
        assert "engine omlx does not answer" in answer.message


@run_async
async def test_a_key_that_omlx_does_not_accept(files: Files, omlx: FakeOmlx) -> None:
    (files.root / "omlx.key").write_text("old-key")
    async with both(files, omlx) as berth:
        await until_engine(berth, waits_for="engine omlx does not accept the key Berth has for it")
        waiting = asyncio.create_task(berth.chat("small"))
        await set_key(berth, "engines/omlx", "omlx-key")  # without a restart
        assert (await waiting).status == 200


@run_async
async def test_a_key_from_the_environment(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = files.host["engines"]["omlx"]
    del engine["admin_key_file"]
    engine["admin_key_env"] = "BERTH_TEST_OMLX_KEY"
    with pytest.raises(ConfigError, match="admin_key_env: there is no environment variable"):
        files.check()
    monkeypatch.setenv("BERTH_TEST_OMLX_KEY", "omlx-key")
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200


# --- What the operator sees ---


HARD = "engine omlx is so short of memory that it can abort requests"


async def texts(berth: Door) -> list[str]:
    return [event["text"] for event in (await berth.state())["events"]]


@run_async
async def test_state_has_the_level_while_omlx_is_short_of_memory(
    files: Files, omlx: FakeOmlx
) -> None:
    async with both(files, omlx) as berth:
        # Answered once: a level at the first answer would be no event.
        await until_engine(berth, answers=True, memory_pressure=None)
        for level in ("soft", "hard"):
            omlx.pressure_level = level
            engine = await until_engine(berth, memory_pressure=level)
            assert (engine["answers"], engine["waits_for"], engine["problems"]) == (True, None, [])
        omlx.pressure_level = "ok"
        await until_engine(berth, memory_pressure=None)
        assert await texts(berth) == [HARD]


@run_async
async def test_an_omlx_that_does_not_answer_has_no_level(files: Files, omlx: FakeOmlx) -> None:
    omlx.pressure_level = "hard"
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True, memory_pressure="hard")
        omlx.silent = True
        await until_engine(berth, answers=False, memory_pressure=None)
        omlx.silent = False


@run_async
async def test_a_level_at_the_first_look_is_shown_and_no_event(
    files: Files, omlx: FakeOmlx
) -> None:
    omlx.pressure_level = "hard"
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True, memory_pressure="hard")
        assert await texts(berth) == []


@pytest.mark.parametrize(
    "level", [None, "ok", "critical", 2], ids=["missing", "ok", "word", "number"]
)
@run_async
async def test_a_missing_or_unknown_level_is_none(files: Files, omlx: FakeOmlx, level: Any) -> None:
    omlx.pressure_level = level
    omlx.guard_from = 1_000_000_000  # read from the same answer, which shows that the rest still is
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        async with asyncio.timeout(5):
            while not (engine := await engine_of(berth))["problems"]:
                await asyncio.sleep(0.01)
        assert "memory guard" in engine["problems"][0]
        assert (
            engine["answers"],
            engine["waits_for"],
            engine["memory_pressure"],
        ) == (True, None, None)


@pytest.mark.parametrize("level", ["ok", "soft", "hard"])
@run_async
async def test_requests_and_loads_are_the_same_at_every_level(
    files: Files, omlx: FakeOmlx, level: str
) -> None:
    omlx.pressure_level = level
    async with both(files, omlx) as berth:
        await until_engine(berth, answers=True)
        assert (await berth.chat("small")).status == 200
        assert (await berth.chat("other")).status == 200  # only one fits the pool
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load other-mlx"]


@run_async
async def test_settings_of_omlx_that_act_beside_berth(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    omlx.idle_timeout, omlx.single_model_mode, omlx.guard_from = 600, True, 1_000_000_000
    omlx.known["other-mlx"].pinned = True
    async with omlx.running():
        await omlx.load_from_outside("other-mlx")
        # Busy, so that Berth does not unload it before its problem has been seen.
        omlx.known["other-mlx"].active = 1
        async with berth_with(files, omlx) as berth:
            seen: set[str] = set()
            async with asyncio.timeout(5):
                while len(seen) < 4:
                    seen |= set((await engine_of(berth))["problems"])
                    await asyncio.sleep(0.005)
            text = "\n".join(seen)
            for part in ("idle timeout is on", "single model mode", "is pinned", "memory guard"):
                assert part in text
            shown = json.dumps(await berth.state())
            await asyncio.sleep(0.2)
    for secret in ("omlx-key", "a-sub-key", str(files.root), "/private", f":{omlx.port}"):
        assert secret not in shown + caplog.text
    assert caplog.text.count("idle timeout is on") == 1  # not at every look


@pytest.mark.parametrize("guard_from", [4_000_000_000, None], ids=["guard on", "guard off"])
@run_async
async def test_an_omlx_that_is_set_up_well_has_no_problems(
    files: Files, omlx: FakeOmlx, guard_from: int | None
) -> None:
    omlx.guard_from = guard_from
    async with both(files, omlx) as berth:
        await berth.chat("small")
        assert await engine_of(berth) == {
            "name": "omlx",
            "answers": True,
            "waits_for": None,
            "memory_pressure": None,
            "problems": [],
            "others": [],
        }


# --- Start and stop ---


@run_async
async def test_a_load_that_berth_stops_waiting_for_is_unloaded(
    files: Files, omlx: FakeOmlx
) -> None:
    """oMLX says "not loaded" for a model that is still loading, which is not the same as gone."""
    omlx.load_s = 0.5
    async with omlx.running():
        async with berth_with(files, omlx) as berth:
            asked = asyncio.create_task(berth.chat("small"))
            await until(lambda: omlx.known["small-mlx"].loading)
            asked.cancel()
        assert omlx.log == ["load small-mlx", "unload small-mlx"]


@run_async
async def test_berth_serve_with_omlx(files: Files, omlx: FakeOmlx) -> None:
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    async with omlx.running():
        files.host["engines"]["omlx"]["endpoint"] = omlx.url
        files.host["listen"] = f"127.0.0.1:{free_port()}"
        stop, listening = Stop(), asyncio.Event()
        task = asyncio.create_task(run(files.check(), "berth.yml", stop, listening.set))
        await listening.wait()
        await until(lambda: omlx.in_memory() == ["small-mlx"])
        stop.ask()
        await task
        assert omlx.log == ["load small-mlx", "unload small-mlx"]


@run_async
async def test_an_omlx_that_does_not_unload_has_only_the_time_that_berth_has_to_stop(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stopping_module, "WHOLE_S", 2)
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    async with omlx.running():
        files.host["engines"]["omlx"]["endpoint"] = omlx.url
        files.host["listen"] = f"127.0.0.1:{free_port()}"
        stop, listening = Stop(), asyncio.Event()
        task = asyncio.create_task(run(files.check(), "berth.yml", stop, listening.set))
        await listening.wait()
        await until(lambda: omlx.in_memory() == ["small-mlx"])
        omlx.slow_to_unload = True
        began = time.monotonic()
        stop.ask()
        await task
        assert time.monotonic() - began < 5  # STOP_S is 10


@pytest.mark.parametrize("text", ["", "two words", "\u00e9"])
def test_a_key_file_without_a_usable_key(files: Files, text: str) -> None:
    (files.root / "omlx.key").write_text(text, encoding="utf-8")
    checked = files.check()
    with pytest.raises(ConfigError, match="engines.omlx.admin_key_file: ") as caught:
        checked.keys.take_over(checked.config, "berth.yml")
    assert not text or text not in str(caught.value)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(autouse=True)
def no_self_load(omlx: FakeOmlx) -> Iterator[None]:
    """oMLX loads a model by itself when a request names one it does not have in memory."""
    yield
    assert not [line for line in omlx.log if line.startswith(("self-load", "abort"))]


# --- With the catalog source ---


@pytest.fixture
def prepared(files: Files, omlx: FakeOmlx) -> FakeCatalog:
    """The catalog has `small` on the serving tier, with an MLX draft, and `other` not yet."""
    fake = FakeCatalog(files.models)
    more = {"format": "mlx", "bytes": 1_000, "engines": ["omlx"]}
    fake.put("small", "small-mlx", drafts=["small-draft"], **more)
    fake.put("small-draft", "small-draft", listed=False, **more)
    fake.put("other", "other-mlx", on_tier=False, **more)
    files.use_catalog(fake)
    files.cache_inventory(fake)
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.host["engines"]["omlx"]["settings"].append("drafting")
    files.store["workloads"] = {
        "chat": {"alias": "small"},
        "fast": {"alias": "small", "profile": {"drafting": True}},
    }
    files.add_file("small-draft/config.json", 1_000)
    omlx.put(files.path("small-draft"), dflash_draft=True)
    return fake


@asynccontextmanager
async def all_three(files: Files, omlx: FakeOmlx, catalog: FakeCatalog) -> AsyncIterator[Door]:
    async with catalog.running(), omlx.running():
        files.host["catalog"]["url"] = catalog.url
        async with berth_with(files, omlx) as berth:
            yield berth


@run_async
async def test_a_draft_of_the_catalog_is_used_and_turned_off_again(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("fast")).status == 200
        assert omlx.known["small-mlx"].drafts_with == "small-draft"
        [load] = (await berth.state())["loads"]
        assert set(load["revisions"]) == {"model", "draft"}
        assert (await berth.chat("chat")).status == 200
        assert omlx.known["small-mlx"].drafts_with is None
        assert prepared.prepared() == ["prepare small small-draft", "prepare small None"]


@run_async
async def test_a_model_that_prepare_has_just_put_there(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    """oMLX finds it with a rescan, which it is asked for only while it has nothing in memory."""
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"]
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("other")).status == 200
        assert omlx.log == ["rescan", "load other-mlx"]


@run_async
async def test_a_new_model_has_the_others_unloaded_so_that_omlx_can_look(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"]
    omlx.hold = True
    files.host["drain_after_s"] = 0.2
    async with all_three(files, omlx, prepared) as berth:
        running = asyncio.create_task(berth.chat("chat"))
        await until(lambda: omlx.known["small-mlx"].active == 1)
        new = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.5)
        assert not running.done() and "rescan" not in omlx.log
        omlx.hold = False
        omlx.go_on.set()
        assert (await running).status == 200  # it was not cut off
        assert (await new).status == 200
        assert omlx.log == ["load small-mlx", "unload small-mlx", "rescan", "load other-mlx"]
        assert omlx.aborted == 0
        assert (await berth.chat("chat")).status == 200
        assert omlx.in_memory() == ["small-mlx", "other-mlx"]


@run_async
async def test_a_model_omlx_does_not_find_has_the_others_unloaded_only_once(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    """Such as one in a folder oMLX does not look in. Asking for it again must not empty oMLX."""
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"], omlx.on_disk["other-mlx"]
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        answer = await berth.chat("other")
        assert answer.error == (502, "load_failed")
        assert "does not find the model in its model folders" in answer.message
        assert omlx.log == ["load small-mlx", "unload small-mlx", "rescan"]

        assert (await berth.chat("chat")).status == 200
        for _ in range(3):
            answer = await berth.chat("other")
            assert "does not find the model in its model folders" in answer.message
        assert omlx.in_memory() == ["small-mlx"]
        assert omlx.log.count("rescan") == 1

        # Once the catalog has another revision, it is worth another look.
        prepared.artifacts["other"].commit = "b" * 40
        omlx.put(files.path("other-mlx"), found=False)
        assert (await berth.chat("other")).status == 200


@run_async
async def test_a_new_model_beside_a_resident_one(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"]
    files.store["workloads"] = {"chat": {"alias": "small", "profile": {"resident": True}}}
    async with all_three(files, omlx, prepared) as berth:
        await berth.until_loads_are("loaded")
        answer = await berth.chat("other")
        assert answer.error == (502, "load_failed")
        assert "a resident model stays there" in answer.message
        assert omlx.log == ["load small-mlx"]


@run_async
async def test_a_new_revision_in_the_same_folder_is_loaded_afresh(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        prepared.artifacts["small"].commit = "b" * 40
        assert (await berth.chat("chat")).status == 200
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "small@" + "a" * 40}
        await berth.call("POST", f"/api/v1/loads/{load['id']}/reload", headers=OPERATOR)
        await berth.until_loads_are("loaded")
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "small@" + "b" * 40}
        assert omlx.log == ["load small-mlx", "unload small-mlx", "load small-mlx"]


@run_async
async def test_two_new_models_share_one_rescan(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    prepared.put("third", "third-mlx", format="mlx", bytes=1_000, engines=["omlx"])
    omlx.put(files.path("third-mlx"), found=False)
    del omlx.known["other-mlx"]
    omlx.hold = True
    files.host["drain_after_s"] = 0.2
    async with all_three(files, omlx, prepared) as berth:
        running = asyncio.create_task(berth.chat("chat"))
        await until(lambda: omlx.known["small-mlx"].active == 1)
        new = [asyncio.create_task(berth.chat(name)) for name in ("other", "third")]
        await asyncio.sleep(0.5)
        state = await berth.state()
        waiting = [load["waits_for"] for load in state["loads"] if load["phase"] == "waiting"]
        assert len(waiting) == 2 and all("others are unloaded" in reason for reason in waiting)
        omlx.hold = False
        omlx.go_on.set()
        assert [answer.status for answer in await asyncio.gather(running, *new)] == [200] * 3
        assert omlx.log.count("rescan") == 1
        assert [entry for entry in omlx.log if entry.startswith("unload")] == ["unload small-mlx"]


@run_async
async def test_no_model_is_unloaded_when_a_rescan_cannot_help(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    """Not to make room for it either."""
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"], omlx.on_disk["other-mlx"]
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3  # room for one of them
    async with all_three(files, omlx, prepared) as berth:
        assert "does not find the model" in (await berth.chat("other")).message
        assert omlx.log == ["rescan"]
        assert (await berth.chat("chat")).status == 200
        for _ in range(2):
            assert (await berth.chat("other")).error == (502, "load_failed")
        assert omlx.log == ["rescan", "load small-mlx"]


@run_async
async def test_it_looks_again_once_the_catalog_has_copied_the_files_again(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"], omlx.on_disk["other-mlx"]
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("other")).status == 502
        assert (await berth.chat("chat")).status == 200
        prepared.artifacts["other"].on_tier, prepared.retry_after_s = False, 0
        asked = len(prepared.prepared())
        again = asyncio.create_task(berth.chat("other"))
        await until(lambda: len(prepared.prepared()) > asked)
        omlx.put(files.path("other-mlx"), found=False)
        prepared.artifacts["other"].on_tier = True
        assert (await again).status == 200
        assert omlx.log.count("rescan") == 2


@run_async
async def test_a_draft_that_omlx_does_not_find_empties_it_only_once(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    del omlx.known["small-draft"], omlx.on_disk["small-draft"]
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("other")).status == 200
        assert "does not find its draft" in (await berth.chat("fast")).message
        assert (await berth.chat("other")).status == 200
        assert "does not find its draft" in (await berth.chat("fast")).message
        assert omlx.in_memory() == ["other-mlx"]
        assert omlx.log.count("rescan") == 1


@run_async
async def test_a_model_found_by_somebody_elses_rescan_is_loaded(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"], omlx.on_disk["other-mlx"]
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("other")).status == 502
        assert (await berth.chat("chat")).status == 200
        omlx.put(files.path("other-mlx"))
        assert (await berth.chat("other")).status == 200
        assert omlx.in_memory() == ["small-mlx", "other-mlx"]
        assert omlx.log.count("rescan") == 1


@run_async
async def test_a_failing_list_with_the_catalog_source(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["other"].on_tier = True
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        omlx.list_fails = True
        answer = await berth.chat("other")
        assert answer.error == (503, "model_not_ready") and NO_LIST in answer.message
        assert (await berth.chat("chat")).status == 200
        assert omlx.log == ["load small-mlx"]
        omlx.list_fails = False
        await until_engine(berth, waits_for=None)
        assert (await berth.chat("other")).status == 200


@run_async
async def test_the_catalog_is_told_that_the_models_of_an_omlx_that_is_away_are_in_use(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog
) -> None:
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("small")).status == 200
        before = await state_for_catalog(berth)
        assert [load["alias"] for load in before["loaded"]] == ["small"]
        omlx.silent = True
        await berth.until_loads_are("unknown")  # for the operator

        [engine] = [one for one in before["engines"] if one["name"] == "omlx"]
        engine |= {"reachable": False, "others": None}
        assert await state_for_catalog(berth) == before
        why = "small cannot be unloaded: engine omlx does not answer"
        assert await release(berth, "small") == refused(why)
        assert omlx.in_memory() == ["small-mlx"]

        omlx.silent = False
        await berth.until_loads_are("loaded")
        assert await release(berth, "small") == RELEASED
        assert omlx.in_memory() == []


# --- Models that Berth did not load, as the catalog is told of them ---


@pytest.fixture
def few_looks(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the one at the start, Berth looks at oMLX only when something asks for it."""
    monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 60)


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test that is not about the time state has."""
    monkeypatch.setattr(hooks_module, "WAIT_S", 30)


async def others_of(berth: Door, engine: str = "omlx") -> Any:
    [one] = [one for one in (await state_for_catalog(berth))["engines"] if one["name"] == engine]
    assert one["type"] == "omlx"
    return one["others"]


def other(files: Files, name: str) -> dict[str, Any]:
    return {"model": name, "path": files.path(name)}


@run_async
async def test_the_models_of_berth_are_no_others(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, patient: None
) -> None:
    async with all_three(files, omlx, prepared) as berth:
        assert await others_of(berth) == []
        assert (await berth.chat("chat")).status == 200
        data = await state_for_catalog(berth)
        assert [load["alias"] for load in data["loaded"]] == ["small"]
        assert [one["others"] for one in data["engines"]] == [[], []]


@run_async
async def test_a_model_that_something_else_loads_is_told_at_once(
    files: Files,
    omlx: FakeOmlx,
    prepared: FakeCatalog,
    few_looks: None,
    patient: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also while it is being loaded, and though Berth has not looked at oMLX since."""
    caplog.set_level(logging.DEBUG)
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200  # it has asked for the list by now
        omlx.load_s = 60
        loading = asyncio.create_task(omlx.load_from_outside("other-mlx"))
        await until(lambda: omlx.known["other-mlx"].loading)
        assert await others_of(berth) == [other(files, "other-mlx")]
        loading.cancel()
        await asyncio.gather(loading, return_exceptions=True)
        assert await others_of(berth) == []

        omlx.load_s = 0
        await omlx.load_from_outside("other-mlx")
        assert await others_of(berth) == [other(files, "other-mlx")]
        assert (await engine_of(berth))["others"] == []  # for the operator, from the last look
        assert await release(berth, "other") == RELEASED
        assert await others_of(berth) == [other(files, "other-mlx")]
        assert omlx.in_memory() == ["small-mlx", "other-mlx"]
    assert files.path("other-mlx") not in caplog.text
    assert "'others'" not in caplog.text and '"others"' not in caplog.text


@run_async
async def test_the_operator_gets_no_path_of_such_a_model(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, patient: None
) -> None:
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        await omlx.load_from_outside("other-mlx")
        omlx.known["other-mlx"].active = 1  # so it stays
        engine = await until_engine(berth, others=[{"model": "other-mlx", "measured_bytes": 1_000}])
        assert set(engine) == {
            "name",
            "answers",
            "waits_for",
            "memory_pressure",
            "problems",
            "others",
        }
        assert await others_of(berth) == [other(files, "other-mlx")]


@pytest.mark.parametrize(
    "answer",
    [
        "late",
        "none",
        "another key",
        (200, "PRIVATE {"),
        (200, '{"active_models": {"models": [{"id": "PRIVATE"}]}}'),
        (500, '{"detail": "PRIVATE"}'),
    ],
)
@run_async
async def test_what_is_in_an_omlx_that_does_not_say_is_not_known(
    files: Files,
    omlx: FakeOmlx,
    prepared: FakeCatalog,
    few_looks: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: str | tuple[int, str],
) -> None:
    caplog.set_level(logging.DEBUG)
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        before = await state_for_catalog(berth)
        match answer:
            case "late":
                omlx.activity_s = 40
                monkeypatch.setattr(hooks_module, "WAIT_S", 0.3)
            case "none":
                omlx.silent = True
            case "another key":
                omlx.key = "another"
            case _:
                omlx.activity_is = answer  # type: ignore[assignment]
        async with asyncio.timeout(20):  # the rest does not wait for it
            after = await state_for_catalog(berth)
        assert after["engines"].pop()["others"] is None
        assert before["engines"].pop()["others"] == []
        assert after == before
        assert [load["alias"] for load in after["loaded"]] == ["small"]
    assert "PRIVATE" not in caplog.text


@run_async
async def test_an_omlx_that_is_not_running_has_nothing_in_memory(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, few_looks: None, patient: None
) -> None:
    """What it had is of no use after that: the next one can know another folder by that name."""
    async with prepared.running(), AsyncExitStack() as stack:
        async with omlx.running():
            files.host["catalog"]["url"] = prepared.url
            berth = await stack.enter_async_context(berth_with(files, omlx))
            assert (await berth.chat("chat")).status == 200
            await omlx.load_from_outside("other-mlx")
            assert await others_of(berth) == [other(files, "other-mlx")]
        data = await state_for_catalog(berth)
        assert data["engines"][1]["others"] == []
        assert [load["alias"] for load in data["loaded"]] == ["small"]  # as long as Berth thinks so

        omlx.known["other-mlx"].path = "/another/other-mlx"
        async with omlx.running():
            await omlx.load_from_outside("other-mlx")
            assert await others_of(berth) == [{"model": "other-mlx", "path": None}]


@pytest.mark.parametrize("asked", ["before the load", "during the load"])
@run_async
async def test_a_load_that_fails_while_state_is_made_is_told(
    files: Files,
    omlx: FakeOmlx,
    prepared: FakeCatalog,
    few_looks: None,
    patient: None,
    asked: str,
) -> None:
    """State waits for an open question to prepare here. When that ends, oMLX's answer to state is
    from before the load, or from when it was still Berth's."""
    prepared.artifacts["other"].silent = True
    files.host["engines"]["omlx"]["start_timeout_s"] = 0.5
    omlx.load_s = 60
    async with all_three(files, omlx, prepared) as berth:
        open_question = asyncio.create_task(berth.chat("other"))
        await until(lambda: "prepare other None" in prepared.asked)
        if asked == "during the load":
            chat = asyncio.create_task(berth.chat("chat"))
            await until(lambda: omlx.in_memory() == ["small-mlx"])
        before = omlx.asked
        state = asyncio.create_task(state_for_catalog(berth))
        await until(lambda: omlx.asked > before)
        if asked == "before the load":
            chat = asyncio.create_task(berth.chat("chat"))
        assert (await chat).error == (502, "load_failed")
        assert not state.done()
        open_question.cancel()
        data = await state
        assert (data["loaded"], data["loading"]) == ([], [])
        assert data["engines"][1]["others"] == [other(files, "small-mlx")]
        assert omlx.in_memory() == ["small-mlx"]


@run_async
async def test_a_model_in_memory_is_told_at_every_moment(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, patient: None
) -> None:
    """From a load that takes too long for Berth until Berth has unloaded what oMLX made of it."""
    files.host["engines"]["omlx"]["start_timeout_s"] = 0.5
    omlx.load_s, omlx.activity_s = 2, 0.02
    seen = set()
    async with all_three(files, omlx, prepared) as berth:
        chat = asyncio.create_task(berth.chat("chat"))
        async with asyncio.timeout(30):
            while "unload small-mlx" not in omlx.log:
                there = omlx.in_memory() == ["small-mlx"]
                data = await state_for_catalog(berth)
                there = there and omlx.in_memory() == ["small-mlx"]
                [engine] = [one for one in data["engines"] if one["name"] == "omlx"]
                told = {
                    "loaded": bool(data["loaded"]),
                    "loading": bool(data["loading"]),
                    "others": engine["others"] == [other(files, "small-mlx")],
                }
                assert any(told.values()) or not there, data
                seen |= {place for place, is_there in told.items() if is_there and there}
        assert (await chat).error == (502, "load_failed")
        assert "others" in seen


@pytest.mark.parametrize("trouble", ["slow", "failing"])
@run_async
async def test_state_does_not_wait_for_the_list_of_models(
    files: Files,
    omlx: FakeOmlx,
    prepared: FakeCatalog,
    patient: None,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str,
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0)  # it asks for the list all the time
    async with all_three(files, omlx, prepared) as berth:
        assert (await berth.chat("chat")).status == 200
        if trouble == "slow":
            omlx.list_s = 40
            await asyncio.sleep(0.2)  # it is being asked for by now
        else:
            omlx.list_fails = True
            await until_engine(berth, waits_for=NO_LIST)
        omlx.put(files.path("new-mlx"))
        for name in ("other-mlx", "new-mlx"):
            omlx.known[name].active = 1  # so they stay
            await omlx.load_from_outside(name)
        async with asyncio.timeout(20):
            found = await others_of(berth)
        assert found == [other(files, "other-mlx"), {"model": "new-mlx", "path": None}]

        if trouble == "failing":
            omlx.list_fails = False
            await until_engine(berth, answers=True, waits_for=STRANGER)
            assert await others_of(berth) == [other(files, one) for one in ("other-mlx", "new-mlx")]


@run_async
async def test_a_path_from_before_a_rescan_is_not_told(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, few_looks: None, patient: None
) -> None:
    """By then a name can mean another folder. The list that says so is slow here."""
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"]
    omlx.reload_s = 1
    async with all_three(files, omlx, prepared) as berth:
        chat = asyncio.create_task(berth.chat("other"))
        await until(lambda: omlx.log == ["rescan"])
        omlx.list_s = 40
        await until(lambda: "other-mlx" in omlx.known)
        await omlx.load_from_outside("small-mlx")
        async with asyncio.timeout(10):
            while await others_of(berth) != [{"model": "small-mlx", "path": None}]:
                await asyncio.sleep(0.02)
        chat.cancel()


@run_async
async def test_a_path_is_not_told_after_a_rescan_whose_answer_is_lost(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, few_looks: None, patient: None
) -> None:
    """oMLX can have done it all the same."""
    prepared.artifacts["other"].on_tier = True
    del omlx.known["other-mlx"]
    omlx.reload_s = 40
    async with all_three(files, omlx, prepared) as berth:
        chat = asyncio.create_task(berth.chat("other"))
        await until(lambda: omlx.log == ["rescan"])
        await omlx.load_from_outside("small-mlx")
        assert await others_of(berth) == [{"model": "small-mlx", "path": None}]
        chat.cancel()


@run_async
async def test_a_list_from_before_a_rescan_gives_no_paths(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, few_looks: None
) -> None:
    """It was on its way while oMLX looked at its folders again."""
    async with all_three(files, omlx, prepared) as berth:
        engine = berth.loads._launcher._attached["omlx"]
        ask, arrives, sent = engine._call, asyncio.Event(), asyncio.Event()

        async def call(method: str, path: str, *more: Any, **named: Any) -> Any:
            answer = await ask(method, path, *more, **named)
            if path == "/admin/api/models":
                sent.set()
                await arrives.wait()
            return answer

        engine._call = call
        listing = asyncio.create_task(engine._ask_list())
        await sent.wait()
        assert await engine.rescan()
        arrives.set()
        assert await listing
        assert engine._paths == {}
        await engine._ask_list()
        assert engine._paths["small-mlx"] == files.path("small-mlx")


@run_async
async def test_two_omlx_of_which_one_does_not_answer(
    files: Files, omlx: FakeOmlx, prepared: FakeCatalog, few_looks: None
) -> None:
    """The first in the host config is the one that does not, and the other one has its answer in
    time all the same."""
    late = FakeOmlx()
    engines = files.host["engines"]
    engines["omlx"]["memory_pool_gb"] = 2
    async with late.running():
        files.host["engines"] = {"late": engines["omlx"] | {"endpoint": late.url}, **engines}
        async with all_three(files, omlx, prepared) as berth:
            assert (await berth.chat("chat")).status == 200
            await omlx.load_from_outside("other-mlx")
            assert await others_of(berth, "late") == []
            late.activity_s = 40
            async with asyncio.timeout(20):
                data = await state_for_catalog(berth)
            assert {one["name"]: one["others"] for one in data["engines"]} == {
                "late": None,
                "llama": [],
                "omlx": [other(files, "other-mlx")],
            }


# --- Measured memory ---


async def until_measured(berth: Door, bytes_: int) -> dict[str, Any]:
    """The state, once the only load has this size."""
    async with asyncio.timeout(5):
        while True:
            state = await berth.state()
            sizes = [load["measured"] for load in state["loads"]]
            if sizes == [{"bytes": bytes_, "when": "load"}]:
                return state
            await asyncio.sleep(0.01)


@run_async
async def test_the_sizes_omlx_gives_are_shown(files: Files, omlx: FakeOmlx) -> None:
    omlx.known["small-mlx"].takes = 2_400_000_000
    omlx.takes = 3_500_000_000  # more than its pool, which changes nothing
    omlx.load_s = 0.3
    async with both(files, omlx) as berth:
        waiting = asyncio.create_task(berth.chat("small"))
        [load] = await berth.until_loads_are("loading")
        await asyncio.sleep(0.1)  # looks at it meanwhile
        [load] = (await berth.state())["loads"]
        assert (load["phase"], load["measured"]) == ("loading", None)
        assert (await waiting).status == 200

        state = await until_measured(berth, 2_400_000_000)
        [pool] = [room for room in state["memory"] if room["engine"] == "omlx"]
        assert (pool["used_bytes"], pool["measured_bytes"]) == (2_000_000_000, 3_500_000_000)
        assert state["memory"][0]["measured_bytes"] == 0  # none of it is in the other part
        assert omlx.log == ["load small-mlx"]


@run_async
async def test_a_size_that_moves_is_not_a_change_of_the_engine(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with both(files, omlx) as berth:
        await berth.chat("small")
        await until_measured(berth, 1_000)
        changes: list[str] = []
        decide = berth.loads._loads.engine_is

        def engine_is(engine: str, *more: Any) -> None:
            changes.append(engine)
            decide(engine, *more)

        monkeypatch.setattr(berth.loads._loads, "engine_is", engine_is)
        for size in (6_000, 7_000, 8_000):
            omlx.takes = size
            async with asyncio.timeout(5):
                while (await berth.state())["memory"][1]["measured_bytes"] != size:
                    await asyncio.sleep(0.01)
        assert changes == []


@run_async
async def test_a_new_load_does_not_show_the_size_of_the_one_before(
    files: Files, omlx: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with both(files, omlx) as berth:
        await berth.chat("small")
        [load] = (await until_measured(berth, 1_000))["loads"]
        omlx.known["small-mlx"].takes = 2_000
        # From here on oMLX is looked at only when something asks for it.
        monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 60)
        await asyncio.sleep(0.1)
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        await berth.chat("small")
        [again] = (await berth.state())["loads"]
        assert again["measured"] != {"bytes": 1_000, "when": "load"}


@run_async
async def test_models_that_berth_did_not_load_are_named(files: Files, omlx: FakeOmlx) -> None:
    async with omlx.running():
        await omlx.load_from_outside("other-mlx")
        stranger = omlx.known["other-mlx"]
        stranger.active, stranger.takes = 1, 700_000_000  # busy, so it stays
        async with berth_with(files, omlx) as berth:
            engine = await until_engine(
                berth, others=[{"model": "other-mlx", "measured_bytes": 700_000_000}]
            )
            assert "did not load" in engine["waits_for"]
            stranger.active = 0
            await until_engine(berth, others=[], waits_for=None)
            await berth.chat("small")
            await until_measured(berth, 1_000)
            assert (await engine_of(berth))["others"] == []  # Berth's own is not one of them


@pytest.mark.parametrize("wrong", [0, None, "1.2 GB", -5, 1.5, True])
@run_async
async def test_a_size_that_cannot_be_used_is_not_known(
    files: Files, omlx: FakeOmlx, wrong: Any
) -> None:
    omlx.takes = omlx.known["small-mlx"].takes = wrong
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 200
        await asyncio.sleep(0.1)
        state = await berth.state()
        assert [load["measured"] for load in state["loads"]] == [None]
        assert state["memory"][1]["measured_bytes"] is None
        assert (await engine_of(berth))["answers"]


@run_async
async def test_nothing_is_known_while_omlx_is_away(files: Files, omlx: FakeOmlx) -> None:
    async with omlx.running():
        pass  # it has a port now
    async with berth_with(files, omlx) as berth:
        async with omlx.running():
            await berth.chat("small")
            await until_measured(berth, 1_000)
        await until_engine(berth, answers=False)
        state = await berth.state()
        assert [(load["phase"], load["measured"]) for load in state["loads"]] == [("unknown", None)]
        assert state["memory"][1]["measured_bytes"] is None
        assert state["memory"][1]["used_bytes"] == 2_000_000_000  # still reserved
