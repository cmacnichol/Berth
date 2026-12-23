"""oMLX behind the whole of Berth: requests over HTTP, the scheduler, and a fake oMLX that is a
program of its own as far as Berth can tell. Nothing here has met a real one."""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from conftest import Files, reasons
from fake_omlx import ROLE, FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door
from test_resolve import link

from berth import load_runner as load_runner_module
from berth import omlx as omlx_module
from berth.engines import Engines
from berth.entries import Entries
from berth.forward import new_engine_session, new_runner
from berth.front_door import FrontDoor
from berth.keys import KeyRing
from berth.load_runner import LoadRunner
from berth.problems import ConfigError
from berth.serve import Stop, run

EMBED = "/v1/embeddings"


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LOOK_EVERY_S", "LOOK_AWAY_EVERY_S", "RETRY_S"):
        monkeypatch.setattr(omlx_module, name, 0.03)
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
    async with (
        new_engine_session() as session,
        Engines(checked.config, session, "berth.yml") as engines,
        LoadRunner(checked.config, checked.names, checked.rejected, engines) as loads,
    ):
        keys = KeyRing(checked.config.keys, "berth.yml")
        app = FrontDoor(Entries(checked, loads.set_names), loads, keys, session).app()
        runner = new_runner(app, shutdown_timeout=1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        door = Door(runner.addresses[0][1], None, loads)  # type: ignore[arg-type]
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
    async with asyncio.timeout(8):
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
        assert (answer.status, answer.data["model"]) == (200, "small-mlx")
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
async def test_a_client_that_leaves_while_the_prompt_is_read(files: Files, omlx: FakeOmlx) -> None:
    omlx.hold, omlx.notices_s = True, 0.5
    async with both(files, omlx) as berth:
        answer = await berth.session.post(
            f"http://127.0.0.1:{berth.port}{CHAT}",
            data=b'{"model":"small","stream":true}',
            headers=USER,
        )
        await answer.content.readuntil(ROLE)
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


# --- Failed loads and new folders ---


@run_async
async def test_a_failed_load_and_another_try(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        answer = await berth.chat("small")
        assert answer.error == (502, "load_failed")
        assert "could not load it" in answer.message
        assert str(files.root) not in answer.message + caplog.text  # oMLX's reason has a path
        assert "small" in (await berth.state())["failed"]

        # oMLX refuses it from then on, until a rescan, which would unload the other model.
        omlx.broken.clear()
        omlx.hold = True
        files_in_use = asyncio.create_task(berth.chat("other"))
        await until(lambda: omlx.known["other-mlx"].active == 1)
        omlx.go_on.set()
        assert (await files_in_use).status == 200
        assert "rescan" not in omlx.log
        assert (await berth.chat("small")).status == 200  # `other` is evicted first
        assert omlx.log[-2:] == ["rescan", "load small-mlx"]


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
        assert "does not find it in its model folders" in answer.message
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
        assert [load["phase"] for load in (await berth.state())["loads"]] == ["loaded"] * 2

        omlx.log.clear()
        waiting = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.1)
        assert not waiting.done()  # held, not answered with an error
        async with omlx.running():
            assert (await waiting).status == 200
            await until(lambda: sorted(omlx.log) == ["load other-mlx", "load small-mlx"])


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
        (files.root / "omlx.key").write_text("omlx-key")  # without a restart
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


@run_async
async def test_settings_of_omlx_that_act_beside_berth(
    files: Files, omlx: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    omlx.idle_timeout, omlx.single_model_mode, omlx.guard_from = 600, True, 1_000_000_000
    omlx.known["other-mlx"].pinned = True
    async with omlx.running():
        await omlx.load_from_outside("other-mlx")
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
            "problems": [],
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


@pytest.mark.parametrize("text", ["", "two words", "\u00e9"])
@run_async
async def test_a_key_file_without_a_usable_key(files: Files, omlx: FakeOmlx, text: str) -> None:
    (files.root / "omlx.key").write_text(text, encoding="utf-8")
    checked = files.check()
    async with new_engine_session() as session:
        with pytest.raises(ConfigError, match="engines.omlx.admin_key_file: ") as caught:
            Engines(checked.config, session, "berth.yml")
    assert not text or text not in str(caught.value)


def test_drafting_is_refused_until_it_is_built(files: Files) -> None:
    files.host["engines"]["omlx"]["settings"].append("drafting")
    files.store["workloads"]["chat"]["profile"] = {"drafting": True}
    checked = files.check()
    assert "workloads.chat: drafting is not built yet for engine omlx" in reasons(checked)
    assert "small" in checked.names


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(autouse=True)
def no_self_load(omlx: FakeOmlx) -> Iterator[None]:
    """oMLX loads a model by itself when a request names one it does not have in memory."""
    yield
    assert not [line for line in omlx.log if line.startswith(("self-load", "abort"))]
