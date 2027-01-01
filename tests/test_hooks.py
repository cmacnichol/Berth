"""State and release over HTTP, as the catalog asks for them. Berth is whole except for its engines;
the decisions and the timing are in tests/test_releasing.py, the start and stop in test_serve.py."""

import asyncio
import json
import logging
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from conftest import Files
from fake_catalog import TOKEN, FakeCatalog
from fake_engine import FakeEngine
from serving import run_async
from test_catalog_serving import again, edit, start, until_cached
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, echo, set_key, stream

from berth import doubts as doubts_module
from berth import entries as entries_module
from berth import hooks as hooks_module
from berth import keys as keys_module
from berth import load_runner as load_runner_module
from berth.instance import EngineError, EngineStatus, OtherModel


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_runner_module, "RETRY_S", 0.05)


CATALOG = {"Authorization": f"Bearer {TOKEN}"}
A, B = "a" * 40, "b" * 40


async def state(berth: Door) -> Any:
    answer = await berth.call("GET", "/v1/state", headers=CATALOG, port=berth.hooks_port)
    assert answer.status == 200, answer.data
    assert answer.headers["Cache-Control"] == "no-store"
    data = answer.data
    # What the catalog cannot do without.
    for load in data["loaded"] + data["loading"]:
        assert load["id"] and load["revision"] and isinstance(load["names"], list)
        assert all(one["alias"] and one["revision"] for one in load["dependencies"])
    assert all(one["name"] and one["alias"] and "draft" in one for one in data["workloads"])
    return data


async def release(berth: Door, alias: str) -> tuple[int, Any]:
    body = json.dumps({"alias": alias}).encode()
    answer = await berth.call("POST", "/v1/release", body, CATALOG, berth.hooks_port)
    return answer.status, answer.data


RELEASED = (200, {"state": "released"})


def refused(reason: str) -> tuple[int, Any]:
    return 409, {"state": "refused", "reason": reason}


async def protected(berth: Door) -> set[str]:
    """What the catalog's in-use guard covers by this answer: the revisions of what is loaded, and
    the aliases that workloads name."""
    data = await state(berth)
    loads = data["loaded"] + data["loading"]
    parts = loads + [part for load in loads for part in load["dependencies"]]
    named = [one[key] for one in data["workloads"] for key in ("alias", "draft") if one[key]]
    return {part["revision"] for part in parts} | set(named)


def with_parts(files: Files, catalog: FakeCatalog) -> None:
    """`coder` with a projector, and with a draft as `coding` asks for it."""
    files.add_file("eyes.gguf", 1)
    catalog.put("fast", "draft.gguf", listed=False, bytes=200_000, commit=B)
    catalog.put("eyes", "eyes.gguf", listed=False, bytes=100_000)
    catalog.artifacts["coder"].drafts = ["fast"]
    catalog.artifacts["coder"].needs = [("mmproj", "eyes")]
    files.store["workloads"]["coding"]["profile"] = {"drafting": True, "draft": "fast"}


# --- State ---


@run_async
async def test_the_whole_answer(files: Files, catalog: FakeCatalog, stack: AsyncExitStack) -> None:
    with_parts(files, catalog)
    async with stack:
        berth = await start(stack, files, catalog)
        berth.launcher.others = {"omlx": [OtherModel("a", "/a"), OtherModel("b", None)]}
        assert (await berth.chat()).status == 200
        data = await state(berth)
        [load] = data["loaded"]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", load.pop("last_request_at"))
        assert load.pop("id") == (await berth.state())["loads"][0]["id"]
        assert load == {
            "names": ["coding"],
            "alias": "coder",
            "revision": f"coder@{A}",
            "engine": "llama",
            "dependencies": [
                {"alias": "eyes", "revision": f"eyes@{A}", "role": "mmproj"},
                {"alias": "fast", "revision": f"fast@{B}", "role": "draft"},
            ],
            "in_flight": 0,
            "queued": 0,
            "resident": False,
            "keep_loaded": "no",
        }
        assert isinstance(data.pop("host"), str)
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", data["requests"].pop("since"))
        assert data == {
            "memory": {"budget_bytes": 10_000_000, "used_bytes": 1_950_000},
            "engines": [
                {
                    "name": "llama",
                    "kind": "one-model",
                    "type": "llama-server",
                    "reachable": True,
                    "others": [],
                },
                {
                    "name": "omlx",
                    "kind": "multi-model",
                    "type": "omlx",
                    "reachable": True,
                    "others": [{"model": "a", "path": "/a"}, {"model": "b", "path": None}],
                },
            ],
            "workloads": [
                {"name": "coding", "alias": "coder", "draft": "fast", "engine": "llama"},
                {"name": "chat", "alias": "small", "draft": None, "engine": "omlx"},
            ],
            "loaded": data["loaded"],
            "loading": [],
            "rejected": [],
            "requests": {
                "counts": [
                    {"alias": "coder", "revision": f"coder@{A}", "count": 1},
                    {"alias": "eyes", "revision": f"eyes@{A}", "count": 1},
                    {"alias": "fast", "revision": f"fast@{B}", "count": 1},
                ]
            },
        }


@run_async
async def test_a_workload_protects_its_files_with_nothing_loaded(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    with_parts(files, catalog)
    async with stack:
        berth = await start(stack, files, catalog)
        data = await state(berth)
        assert (data["loaded"], data["loading"]) == ([], [])
        assert await protected(berth) == {"coder", "fast", "small"}
        assert (await edit(berth, "DELETE", "workloads/coding")).status == 200
        assert await protected(berth) == {"small"}


@run_async
async def test_a_workload_that_cannot_be_served_is_listed_with_the_draft_it_names(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    with_parts(files, catalog)
    files.store["model_defaults"]["gone"] = {"profile": {"drafting": True, "draft": "fast"}}
    files.store["workloads"] |= {
        "lost": {"alias": "gone"},
        "plain": {"alias": "gone", "profile": {"drafting": False}},
        "undecided": {"alias": "small", "profile": {"drafting": True}},
    }
    async with stack:
        berth = await start(stack, files, catalog)
        data = await state(berth)
        drafts = {one["name"]: (one["alias"], one["draft"]) for one in data["workloads"]}
        assert drafts == {
            "coding": ("coder", "fast"),
            "chat": ("small", None),
            "lost": ("gone", "fast"),
            "plain": ("gone", None),
            "undecided": ("small", None),
        }
        reasons = {one["name"]: one["reason"] for one in data["rejected"]}
        assert set(reasons) == {"lost", "plain", "undecided"}
        assert reasons["lost"] == "the catalog lists no model with the alias gone"


@run_async
async def test_a_load_is_listed_from_its_paths_until_its_files_are_closed(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.artifacts["coder"].on_tier = False
    catalog.retry_after_s = 0
    async with stack:
        berth = await start(stack, files, catalog)
        berth.launcher.start_s, berth.launcher.stop_s = 0.5, 0.5
        asked = asyncio.create_task(berth.chat())
        await berth.until_loads_are("preparing")
        data = await state(berth)
        assert (data["loaded"], data["loading"]) == ([], [])

        catalog.artifacts["coder"].on_tier = True
        await berth.until_loads_are("loading")
        data = await state(berth)
        [loading] = data["loading"]
        assert (data["loaded"], loading["queued"]) == ([], 1)
        assert await release(berth, "coder") == refused("coder is loading")
        assert (await asked).status == 200
        [loaded] = (await state(berth))["loaded"]
        assert loaded["id"] == loading["id"]

        path = f"/api/v1/loads/{loaded['id']}/unload"
        assert (await berth.call("POST", path, headers=OPERATOR)).status == 202
        await berth.until_loads_are("unloading")
        assert [one["id"] for one in (await state(berth))["loaded"]] == [loaded["id"]]
        await berth.until_loads_are()
        assert (await state(berth))["loaded"] == []


@run_async
async def test_a_load_keeps_its_revision_and_goes_on_without_a_name(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        catalog.artifacts["coder"].commit = B
        await again(berth)
        assert await protected(berth) == {f"coder@{A}", "coder", "small"}

        catalog.listed.discard("coder")
        assert (await edit(berth, "DELETE", "workloads/coding")).status == 200
        await again(berth)
        [load] = (await state(berth))["loaded"]
        assert load["revision"] == f"coder@{A}"
        assert await release(berth, "coder") == RELEASED
        assert await protected(berth) == {"small"}


@run_async
async def test_state_in_an_outage_shows_what_came_from_the_cached_paths(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    with_parts(files, catalog)
    async with stack:
        berth = await start(stack, files, catalog)
        await until_cached(files, catalog)
        catalog.service_is_down = True
        assert (await berth.chat()).status == 200
        [load] = (await state(berth))["loaded"]
        assert {one["revision"] for one in [load, *load["dependencies"]]} == {
            f"coder@{A}",
            f"eyes@{A}",
            f"fast@{B}",
        }
        assert await release(berth, "eyes") == RELEASED


@run_async
async def test_state_gives_no_answer_while_it_does_not_know(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hooks_module, "WAIT_S", 0.2)
    async with stack:
        berth = await start(stack, files, catalog)
        catalog.answers["prepare"] = None
        asked = asyncio.create_task(berth.chat())
        await berth.until_loads_are("preparing")
        answer = await berth.call("GET", "/v1/state", headers=CATALOG, port=berth.hooks_port)
        assert answer.error == (503, None)
        asked.cancel()
        await berth.until_loads_are()
        assert (await state(berth))["loading"] == []


@run_async
async def test_an_engine_that_is_away_keeps_its_models_protected(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat("chat")).status == 200
        [instance] = berth.launcher.instances
        berth.launcher.changed("omlx", EngineStatus(away="engine omlx does not answer"), ())
        data = await state(berth)
        assert data["engines"][1]["reachable"] is False
        assert data["engines"][1]["others"] is None
        assert [one["revision"] for one in data["loaded"]] == [f"small@{A}"]
        why = "small cannot be unloaded: engine omlx does not answer"
        assert await release(berth, "small") == refused(why)

        instance.state = "gone"  # it was started again and has nothing in memory
        berth.launcher.changed("omlx", EngineStatus(), [instance])
        await berth.until_loads_are()
        assert await release(berth, "small") == RELEASED
        assert (await state(berth))["loaded"] == []


# --- The count of requests ---


async def counts(berth: Door) -> dict[str, int]:
    """By revision, which has the alias in it here."""
    found = (await state(berth))["requests"]["counts"]
    assert all(one.keys() == {"alias", "revision", "count"} for one in found)
    assert all(one["revision"].startswith(f"{one['alias']}@") for one in found)
    by_revision = {one["revision"]: one["count"] for one in found}
    assert len(by_revision) == len(found)
    return by_revision


async def broken(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    writer.write(
        b"HTTP/1.1 500 Oh\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
    )
    await writer.drain()


async def silent(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    """Closes the connection without an answer."""


@run_async
async def test_a_request_counts_whatever_the_engine_answers(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    with_parts(files, catalog)
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await state(berth))["requests"]["counts"] == []
        for script, status in ((echo, 200), (broken, 500), (silent, 502)):
            berth.launcher.engine.script = script
            assert (await berth.chat()).status == status
        assert len(berth.launcher.engine.received) == 3
        assert await counts(berth) == {f"coder@{A}": 3, f"eyes@{A}": 3, f"fast@{B}": 3}

        # Without the draft it is another load, of the same model.
        berth.launcher.engine.script = echo
        assert (await berth.chat("coder")).status == 200
        assert await counts(berth) == {f"coder@{A}": 4, f"eyes@{A}": 4, f"fast@{B}": 3}


@run_async
async def test_a_request_that_no_engine_got_is_not_counted(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog, hold_s=2)
        engine = berth.launcher.engine
        assert (await berth.chat("nobody")).status == 404
        assert (await berth.chat("coding", "/v1/embeddings")).error == (400, "wrong_task")
        berth.launcher.start_error = EngineError("the engine ended with exit code 3")
        assert (await berth.chat()).error == (502, "load_failed")
        berth.launcher.start_error = None
        assert await counts(berth) == {}

        engine.script = stream
        body = b'{"model": "coding", "stream": true}'
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        async with berth.session.post(url, data=body, headers=USER) as answer:
            await answer.content.readany()
            assert await counts(berth) == {f"coder@{A}": 1}  # from when the engine has it
            gone = asyncio.create_task(berth.chat())
            async with asyncio.timeout(5):
                while (await state(berth))["loaded"][0]["queued"] != 1:
                    await asyncio.sleep(0.01)
            gone.cancel()
            await asyncio.gather(gone, return_exceptions=True)
            assert (await berth.chat()).status == 503  # it waited too long
            engine.go_on.set()
            await answer.content.read()
        assert len(engine.received) == 1
        assert await counts(berth) == {f"coder@{A}": 1}


@run_async
async def test_the_counts_stay_when_loads_and_workloads_go_and_revisions_change(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        since = (await state(berth))["requests"]["since"]
        assert (await berth.chat()).status == 200
        catalog.artifacts["coder"].commit = B
        await again(berth)
        assert (await berth.chat()).status == 200
        assert await counts(berth) == {f"coder@{A}": 2}  # still the load it had

        assert await release(berth, "coder") == RELEASED
        assert await counts(berth) == {f"coder@{A}": 2}
        assert (await berth.chat()).status == 200
        assert await counts(berth) == {f"coder@{A}": 2, f"coder@{B}": 1}

        assert (await edit(berth, "DELETE", "workloads/coding")).status == 200
        assert await release(berth, "coder") == RELEASED
        data = await state(berth)
        assert (data["loaded"], data["requests"]["since"]) == ([], since)
        assert await counts(berth) == {f"coder@{A}": 2, f"coder@{B}": 1}


@run_async
async def test_a_restart_counts_from_0(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        assert await counts(berth) == {f"coder@{A}": 1}
        before = (await state(berth))["requests"]["since"]
        await asyncio.sleep(1.1)  # `since` is in whole seconds
        async with door(files, FakeEngine(echo)) as later:
            now = (await state(later))["requests"]
            assert now["counts"] == []
            assert now["since"] > before
            await asyncio.sleep(1.1)
            assert (await later.chat()).status == 200
            assert (await state(later))["requests"]["since"] == now["since"]
            assert await counts(later) == {f"coder@{A}": 1}


# --- Release ---


@run_async
async def test_an_update_waits_until_every_load_is_released(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    """Two loads of one alias, one of them busy, and a third that has it as a dependency."""
    with_parts(files, catalog)
    catalog.put("other", "coder.gguf", bytes=500_000, needs=[("mmproj", "eyes")])
    files.store["workloads"]["wide"] = {"alias": "coder", "profile": {"context_length": 8192}}
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat("wide")).status == 200
        assert (await berth.chat("other")).status == 200
        berth.launcher.engine.script = stream
        body = b'{"model": "coding", "stream": true}'
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        async with berth.session.post(url, data=body, headers=USER) as answer:
            await answer.content.readany()
            before = {one["id"]: one for one in (await state(berth))["loaded"]}
            assert len(before) == 3
            assert [one["in_flight"] for one in before.values()] == [0, 0, 1]
            for alias in ("coder", "eyes", "fast"):
                assert await release(berth, alias) == refused("coder has a request in flight")
            assert {one["id"] for one in (await state(berth))["loaded"]} == set(before)
            berth.launcher.engine.go_on.set()
            await answer.content.read()
        assert await release(berth, "eyes") == RELEASED
        assert berth.launcher.alive() == []
        # The workloads are as they were, and what they point to is still protected.
        assert await protected(berth) == {"coder", "fast", "small"}


@run_async
async def test_the_table_of_a_split_build_is_shown_and_let_go_with_its_model(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.artifacts["coder"].table = ("table.gguf", 200_000)
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        given = berth.launcher.instances[0].load
        assert given.needed_files == {"ple": catalog.root / "table.gguf"}
        [load] = (await state(berth))["loaded"]
        assert load["dependencies"] == [{"alias": "coder", "revision": f"coder@{A}", "role": "ple"}]
        assert await release(berth, "coder") == RELEASED
        assert berth.launcher.alive() == []


@run_async
async def test_a_resident_model_is_not_released(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    files.store["workloads"]["coding"]["profile"] = {"resident": True}
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.until_loads_are("loaded")
        assert await release(berth, "coder") == refused("coder is resident")
        assert len(berth.launcher.alive()) == 1


@run_async
async def test_there_is_nothing_to_release(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        for alias in ("small", "coding", "no such alias", "x" * 200):
            assert await release(berth, alias) == RELEASED
        await berth.until_loads_are("loaded")
    said = [one for one in caplog.messages if one.startswith("released to the catalog")]
    unknown = "released to the catalog: an alias Berth does not know"
    assert said == ["released to the catalog: small", *[unknown] * 3]
    assert "no such alias" not in caplog.text  # it could be anything


@run_async
async def test_the_log_names_a_released_load_that_the_catalog_no_longer_lists(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        catalog.listed.remove("coder")
        del catalog.artifacts["coder"]
        await again(berth)
        assert await release(berth, "coder") == RELEASED
    assert "released to the catalog: coder" in caplog.messages


@run_async
async def test_a_request_during_a_release_asks_the_catalog(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        berth.launcher.stop_s = 0.5
        going = asyncio.create_task(release(berth, "coder"))
        await berth.until_loads_are("unloading")
        catalog.artifacts["coder"].refusal = "it is being replaced"
        answer = await berth.chat()
        assert answer.error == (503, "model_unavailable")
        assert "it is being replaced" in answer.message.lower()
        assert await going == RELEASED
        catalog.artifacts["coder"].refusal = None
        assert (await berth.chat()).status == 200


@pytest.mark.parametrize("released", [False, True])
@run_async
async def test_a_released_draft_that_nothing_used_is_not_loaded_from_the_inventory(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, released: bool
) -> None:
    """The catalog has it released, begins to replace it and goes away. Then drafting is put on."""
    catalog.put("quick", "draft.gguf", listed=False)
    catalog.artifacts["coder"].drafts = ["quick"]
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        if released:
            assert await release(berth, "quick") == RELEASED
        catalog.service_is_down = True
        body = {"alias": "coder", "profile": {"drafting": True}}
        assert (await edit(berth, "PUT", "workloads/drafted", body)).status == 200
        answer = await berth.chat("drafted")
        assert (answer.status == 200) is not released, answer.data
        assert len(berth.launcher.instances) == (0 if released else 1)
        assert (await berth.chat()).status == 200  # its files are not in doubt
        if released:
            catalog.service_is_down = False
            assert (await berth.chat("drafted")).status == 200


@pytest.mark.parametrize("released", [False, True])
@run_async
async def test_a_release_with_nothing_loaded_holds_in_an_outage_and_after_a_restart(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, released: bool
) -> None:
    """The catalog has it released, begins to change its files and goes away."""

    async def is_served_only_without_the_release(berth: Door) -> None:
        answer = await berth.chat()
        if released:
            assert answer.error == (503, "model_not_ready")
        else:
            assert answer.status == 200, answer.data
        assert len(berth.launcher.instances) == (0 if released else 1)

    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        kept = await until_cached(files, catalog)
        assert (await state(berth))["loaded"] == []
        if released:
            assert await release(berth, "coder") == RELEASED
        catalog.service_is_down = True
        await is_served_only_without_the_release(berth)
    assert files.cache.read_bytes() == kept  # it still lists the path

    async with AsyncExitStack() as later:
        await later.enter_async_context(catalog.running())
        berth = await later.enter_async_context(door(files, FakeEngine(echo)))
        await is_served_only_without_the_release(berth)
        catalog.service_is_down = False
        assert (await berth.chat()).status == 200


async def does_not_load_after_a_crash(files: Files, catalog: FakeCatalog) -> None:
    """A second Berth on the data folder as it is now, with the catalog away and then back. The
    first is not asked to stop, so it writes nothing more for this."""
    catalog.service_is_down = True
    async with door(files, FakeEngine(echo)) as later:
        assert (await later.chat()).error == (503, "model_not_ready")
        assert later.launcher.instances == []
        catalog.service_is_down = False
        assert (await later.chat()).status == 200


@run_async
async def test_a_crash_right_after_a_release_does_not_forget_it(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = doubts_module.replace_file

    def slowly(path: Path, text: str) -> None:
        time.sleep(0.5)
        write(path, text)

    monkeypatch.setattr(doubts_module, "replace_file", slowly)
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        await berth.chat()
        await until_cached(files, catalog)
        assert await release(berth, "coder") == RELEASED
        await does_not_load_after_a_crash(files, catalog)


@pytest.mark.parametrize("listed_with_a_path", [True, False])
@run_async
async def test_a_release_covers_an_older_inventory_that_is_still_on_disk(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
    listed_with_a_path: bool,
) -> None:
    """Berth starts with that one again. The catalog may have taken the path out of its own already,
    as the contract asks."""

    def fail(*_: object) -> None:
        raise OSError(28, "No space left on device")

    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        kept = await until_cached(files, catalog)
        monkeypatch.setattr(entries_module, "write_cache", fail)
        catalog.artifacts["coder"].commit = B
        catalog.artifacts["coder"].on_tier = listed_with_a_path
        await again(berth)
        assert await release(berth, "coder") == RELEASED
        assert files.cache.read_bytes() == kept
        catalog.artifacts["coder"].commit = A
        catalog.artifacts["coder"].on_tier = True
        await does_not_load_after_a_crash(files, catalog)


@run_async
async def test_a_release_that_cannot_be_kept_is_refused(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = doubts_module.replace_file

    def fail(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(doubts_module, "replace_file", fail)
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        await berth.chat()
        assert await release(berth, "coder") == refused(
            "Berth cannot write catalog-doubts.json in its data folder: No space left on device"
        )
        assert berth.launcher.alive() == []  # it was unloaded all the same
        catalog.service_is_down = True
        assert (await berth.chat()).error == (503, "model_not_ready")
        catalog.service_is_down = False
        monkeypatch.setattr(doubts_module, "replace_file", write)
        assert await release(berth, "coder") == RELEASED
        await does_not_load_after_a_crash(files, catalog)


@run_async
async def test_a_restart_has_new_ids_and_the_same_workloads(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    ids = []
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        await until_cached(files, catalog)
        data = await state(berth)
        ids += [one["id"] for one in data["loaded"]]
        assert await release(berth, "coder") == RELEASED
        await berth.chat()
        ids += [one["id"] for one in (await state(berth))["loaded"]]
        async with asyncio.timeout(30):  # the load has ended the release's doubt, but on disk later
            while json.loads((files.root / "data" / doubts_module.FILE_NAME).read_bytes()) != {}:
                await asyncio.sleep(0.01)
        catalog.service_is_down = True
        async with door(files, FakeEngine(echo)) as later:
            now = await state(later)
            assert (now["loaded"], now["workloads"]) == ([], data["workloads"])
            assert (await later.chat()).status == 200
            ids += [one["id"] for one in (await state(later))["loaded"]]
    assert len(ids) == len(set(ids)) == 3


# --- Who may ask, and what ---


@run_async
async def test_only_the_token_opens_the_hooks_and_it_opens_nothing_else(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()

        async def ask(headers: dict[str, str], *question: Any) -> Answer:
            return await berth.call(*question, headers=headers, port=berth.hooks_port)

        questions = [("GET", "/v1/state"), ("POST", "/v1/release", b'{"alias": "coder"}')]
        wrong = [USER, OPERATOR, {}, {"Authorization": TOKEN}, {"X-Api-Key": TOKEN}]
        for headers in [*wrong, {"Authorization": f"Bearer {TOKEN}x"}]:
            for question in [*questions, ("GET", "/nothing")]:
                assert (await ask(headers, *question)).error == (401, "invalid_token")
        await berth.until_loads_are("loaded")

        for path in ("/v1/models", "/api/v1/state", "/v1/state", "/v1/release"):
            assert (await berth.call("GET", path, headers=CATALOG)).status == 401
        assert (await berth.call("POST", CHAT, b"{}", CATALOG)).status == 401
        assert (await berth.call("GET", "/v1/state", headers=OPERATOR)).status == 404
        for path in ("/v1/models", "/api/v1/state", "/", CHAT):
            assert (await ask(CATALOG, "GET", path)).status == 404
        assert (await ask(CATALOG, "GET", "/v1/release")).status == 405
        assert (await ask(CATALOG, "HEAD", "/v1/state")).status == 405
    assert TOKEN not in caplog.text
    assert "refused, 401: it did not have the catalog's token" in caplog.text


@run_async
async def test_a_new_token_counts_at_once_and_the_old_one_no_longer(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keys_module, "RECHECK_S", 0)
    async with stack:
        berth = await start(stack, files, catalog)

        async def status(token: str) -> int:
            headers = {"Authorization": f"Bearer {token}"}
            port = berth.hooks_port
            return (await berth.call("GET", "/v1/state", headers=headers, port=port)).status

        assert (await set_key(berth, "catalog", "another-token")).status == 200
        assert [await status(TOKEN), await status("another-token")] == [401, 200]
        for own in ("admin-key", "inference-key"):
            assert (await set_key(berth, "catalog", own)).status == 400
            assert [await status(own), await status("another-token")] == [401, 200]
        # And the other way round: the operator's file is given the token.
        (files.root / "admin.key").write_text("admin-key\nanother-token\n")
        assert await status("another-token") == 401
        (files.root / "admin.key").write_text("admin-key\n")
        assert await status("another-token") == 200
        assert (await set_key(berth, "catalog", None)).status == 200
        assert await status("another-token") == 401


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"", 400),
        (b"PRIVATE", 400),
        (b"[]", 400),
        (b"{}", 400),
        (b'{"alias": ""}', 400),
        (b'{"alias": ["PRIVATE"]}', 400),
        (b'{"alias": "PRIVATE", "alias": "coder"}', 400),
        (b'{"alias": "PRIVATE' + b"x" * 5000 + b'"}', 413),
        (b'{"alias": "coder", "why": "PRIVATE"}', 200),
    ],
)
@run_async
async def test_a_question_that_is_not_understood(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    body: bytes,
    status: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        answer = await berth.call("POST", "/v1/release", body, CATALOG, berth.hooks_port)
        assert answer.status == status
        assert "PRIVATE" not in str(answer.data)
        await berth.until_loads_are(*(["loaded"] if status != 200 else []))
    assert "PRIVATE" not in caplog.text


@run_async
async def test_a_mistake_in_berth_is_no_answer(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    private = "PRIVATE"

    def fail(*_: object) -> None:
        raise ValueError(private)

    monkeypatch.setattr(hooks_module, "state_answer", fail)
    async with stack:
        berth = await start(stack, files, catalog)
        answer = await berth.call("GET", "/v1/state", headers=CATALOG, port=berth.hooks_port)
        assert answer.error == (500, None)
    assert "a hook failed: ValueError" in caplog.text
    assert "PRIVATE" not in caplog.text


@run_async
async def test_the_state_holds_no_path_of_a_load_and_no_address_or_command(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.chat()
        said = json.dumps(await state(berth))
        assert not re.search(r"\.gguf|127\.0\.0\.1|\\\\|python", said)
        assert str(files.root.name) not in said
