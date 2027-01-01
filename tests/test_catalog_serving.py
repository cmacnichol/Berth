"""The catalog source behind the whole of Berth: requests and the management API over HTTP, a
catalog that answers as ModelHarbor's agent does, and one fake engine."""

import asyncio
import json
import logging
from contextlib import AsyncExitStack, suppress
from typing import Any

import pytest
from aiohttp import web
from conftest import Files, has_number
from fake_catalog import TOKEN, FakeCatalog
from fake_engine import FakeEngine
from serving import run_async
from test_catalog import LEAKS, PRIVATE
from test_front_door import OPERATOR, Answer, Door, door, echo, stream

from berth import load_runner as load_runner_module


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_runner_module, "RETRY_S", 0.05)


async def start(stack: AsyncExitStack, files: Files, catalog: FakeCatalog, **settings: Any) -> Door:
    """Berth with a catalog that answers, once it has given its models."""
    await stack.enter_async_context(catalog.running())
    files.host["catalog"]["url"] = catalog.url
    files.host |= settings
    berth = await stack.enter_async_context(door(files, FakeEngine(echo)))
    await until_listed(berth)
    return berth


async def until_listed(berth: Door, at: str | None = None) -> str:
    """Until an inventory other than the one of `at` is in use. Gives its time."""
    async with asyncio.timeout(5):
        while True:
            catalog = (await berth.state())["catalog"]
            if catalog["answers"] and catalog["inventory_at"] not in (None, at):
                return catalog["inventory_at"]
            await asyncio.sleep(0.01)


async def until_cached(files: Files, catalog: FakeCatalog) -> bytes:
    """Until what is in use, which is what the catalog has now, is on disk too."""
    revisions = {catalog.artifacts[alias].revision for alias in catalog.listed}
    async with asyncio.timeout(5):
        while True:
            # On Windows it cannot be opened in the moment it is being replaced.
            with suppress(FileNotFoundError, PermissionError):
                data = files.cache.read_bytes()
                if {one["revision"] for one in json.loads(data)["models"]} == revisions:
                    return data
            await asyncio.sleep(0.01)


async def again(berth: Door) -> None:
    """Have Berth ask for the inventory once more, as its timer would."""
    before = (await berth.state())["catalog"]["inventory_at"]
    catalog = berth.loads._catalog
    assert catalog is not None
    await catalog.refresh()
    await until_listed(berth, before)


async def entries(berth: Door) -> Any:
    return (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data


async def edit(berth: Door, method: str, path: str, body: Any = None, more: str = "") -> Answer:
    version = (await entries(berth))["version"]
    data = json.dumps(body).encode() if body is not None else b""
    return await berth.call(
        method, f"/api/v1/{path}?version={version}{more}", data, headers=OPERATOR
    )


async def unload(berth: Door) -> None:
    for load in (await berth.state())["loads"]:
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
    await berth.until_loads_are()


# --- From nothing ---


@run_async
async def test_the_first_start_cold_and_warm_requests(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        await until_cached(files, catalog)
        assert (await berth.models())["coding"] == {
            "kind": "workload",
            "task": "chat",
            "ready": True,
            "load": "unloaded",
        }
        answers = await asyncio.gather(*(berth.chat() for _ in range(4)))
        assert [answer.status for answer in answers] == [200] * 4
        assert catalog.prepared() == ["prepare coder None"]
        assert len(berth.launcher.instances) == 1
        given = berth.launcher.instances[0].load
        assert given.model == catalog.root / "coder.gguf"
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "coder@" + "a" * 40}
        assert catalog.bodies[0]["request_id"] == load["id"]

        before = len(catalog.asked)
        assert (await berth.chat("coder")).status == 200
        assert len(catalog.asked) <= before + 1  # an inventory at most
        assert catalog.prepared() == ["prepare coder None"]


@run_async
async def test_before_the_first_inventory_nothing_can_be_served(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        catalog.service_is_down = True
        await stack.enter_async_context(catalog.running())
        files.host["catalog"]["url"] = catalog.url
        berth = await stack.enter_async_context(door(files, FakeEngine(echo)))
        answer = await berth.chat()
        assert answer.error == (503, "model_unavailable")
        assert "the catalog has not given Berth its models yet" in answer.message
        catalog.service_is_down = False
        assert berth.loads._catalog is not None
        await berth.loads._catalog.refresh()
        assert (await berth.chat()).status == 200


# --- An outage ---


@run_async
async def test_a_restart_and_requests_while_the_catalog_is_away(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    """From the copy on disk: what was on the serving tier loads, and what was not is refused."""
    catalog.put("far", "far.gguf", on_tier=False)
    files.store["workloads"]["far-one"] = {"alias": "far"}
    async with stack:
        await start(stack, files, catalog)
        kept = await until_cached(files, catalog)
    catalog.asked.clear()

    async with AsyncExitStack() as later:
        catalog.service_is_down = True
        files.host["hold_s"] = 1
        await later.enter_async_context(catalog.running())
        berth = await later.enter_async_context(door(files, FakeEngine(echo)))
        assert (await berth.chat()).status == 200  # cold
        assert (await berth.chat()).status == 200  # warm
        assert catalog.prepared() == ["prepare coder None"]
        answer = await berth.chat("far-one")
        assert answer.error == (503, "model_not_ready")
        assert "status 502" in answer.message
        assert answer.headers["Retry-After"] == "10"
        assert len(berth.launcher.instances) == 1
        state = await berth.state()
        assert not state["catalog"]["answers"]
        assert state["loads"][0]["revisions"] == {"model": "coder@" + "a" * 40}
    assert files.cache.read_bytes() == kept


@run_async
async def test_a_split_build_while_the_catalog_is_away(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.artifacts["coder"].table = ("table.gguf", 200_000)
    async with stack:
        await start(stack, files, catalog)
        await until_cached(files, catalog)
    catalog.service_is_down = True
    async with AsyncExitStack() as later:
        await later.enter_async_context(catalog.running())
        berth = await later.enter_async_context(door(files, FakeEngine(echo)))
        assert (await berth.chat()).status == 200
        given = berth.launcher.instances[0].load
        assert given.needed_files == {"ple": catalog.root / "table.gguf"}


@run_async
async def test_a_catalog_from_before_the_roles_answers_and_lists_no_split_build(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.reads_roles = False
    catalog.put("split", "split.gguf", table=("table.gguf", 200_000))
    async with stack:
        berth = await start(stack, files, catalog)
        assert "split" not in (await entries(berth))["models"]
        assert (await berth.chat()).status == 200


@pytest.mark.parametrize("change", ["moved", "copying"])
@run_async
async def test_a_file_the_catalog_was_replacing_is_not_loaded_after_a_restart(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, change: str
) -> None:
    """The catalog goes away in the middle of an update that the inventory does not show yet."""
    coder = catalog.artifacts["coder"]
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        await until_cached(files, catalog)
        before = catalog.inventory()
        catalog.answers["inventory"] = web.Response(status=503)
        if change == "moved":
            coder.commit = "b" * 40
        else:
            coder.on_tier = False
        assert (await berth.chat()).error == (503, "model_not_ready")
        catalog.service_is_down = True
        assert (await berth.chat()).error == (503, "model_not_ready")  # a load of its own
        assert berth.launcher.instances == []
    assert json.loads(files.cache.read_bytes())["models"] == before["models"]

    async with AsyncExitStack() as later:
        await later.enter_async_context(catalog.running())
        berth = await later.enter_async_context(door(files, FakeEngine(echo)))
        assert (await berth.chat()).error == (503, "model_not_ready")
        assert berth.launcher.instances == []
        catalog.service_is_down = False
        catalog.answers.clear()
        coder.on_tier = True
        # The hold is short for the refusals above, and a slow computer can need more than one.
        for _ in range(20):
            if (answer := await berth.chat()).status == 200:
                break
            assert answer.error == (503, "model_not_ready")
        assert answer.status == 200


@run_async
async def test_a_cached_model_without_its_draft_is_not_loaded_in_an_outage(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.put("quick", "quick.gguf", listed=False, on_tier=False)
    catalog.artifacts["coder"].drafts.append("quick")
    files.store["workloads"]["fast"] = {"alias": "coder", "profile": {"drafting": True}}
    async with stack:
        berth = await start(stack, files, catalog, hold_s=1)
        catalog.service_is_down = True
        assert (await berth.chat("fast")).error == (503, "model_not_ready")
        assert berth.launcher.instances == []
        assert (await berth.chat()).status == 200  # the plain profile needs no draft
        assert catalog.prepared()[-1] == "prepare coder None"


@run_async
async def test_an_answer_that_runs_and_the_next_one_do_not_need_the_catalog(
    files: Files, catalog: FakeCatalog
) -> None:
    files.store["workloads"]["coding"]["profile"] = {"parallel": 2}
    engine = FakeEngine(stream)
    async with AsyncExitStack() as life, AsyncExitStack() as stack:
        await life.enter_async_context(catalog.running())
        files.host["catalog"]["url"] = catalog.url
        berth = await stack.enter_async_context(door(files, engine))
        await until_listed(berth)
        first = asyncio.create_task(_text(berth))
        await asyncio.wait_for(engine.got_request.wait(), 5)
        await life.aclose()
        second = asyncio.create_task(_text(berth))
        await asyncio.sleep(0.1)
        engine.go_on.set()
        assert await asyncio.gather(first, second) == [b"data: 1\n\ndata: 2\n\n"] * 2
        assert catalog.prepared() == ["prepare coder None"]


async def _text(berth: Door) -> bytes:
    url = f"http://127.0.0.1:{berth.port}/v1/chat/completions"
    headers = {"Authorization": "Bearer inference-key"}
    async with berth.session.post(url, data=b'{"model":"coding"}', headers=headers) as answer:
        assert answer.status == 200
        return await answer.read()


# --- Copies and refusals ---


@run_async
async def test_a_copy_longer_than_the_hold(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    coder = catalog.artifacts["coder"]
    coder.on_tier, coder.copied, catalog.retry_after_s = False, 250_000, 7
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        waiting = asyncio.create_task(berth.chat())
        [load] = await berth.until_loads_are("preparing")
        assert (await berth.models())["coding"]["load"] == "preparing"
        answer = await waiting
        assert answer.error == (503, "model_not_ready")
        assert "making the model's files ready, 0.00025 GB of 0.001 GB so far" in answer.message
        assert answer.headers["Retry-After"] == "7"
        assert load["size_bytes"] == 1_500_000
        assert (await berth.state())["memory"][0]["used_bytes"] == 0
        coder.on_tier = True
        assert (await berth.chat()).status == 200


@run_async
async def test_a_copy_that_ends_inside_the_hold(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    coder = catalog.artifacts["coder"]
    coder.on_tier, coder.copied, catalog.retry_after_s = False, 250_000, 0
    async with stack:
        berth = await start(stack, files, catalog)
        waiting = asyncio.create_task(berth.chat())
        async with asyncio.timeout(5):
            while True:
                [load] = await berth.until_loads_are("preparing")
                if load["preparing"]["done_bytes"] is not None:
                    break
        assert load["preparing"] == {
            "done_bytes": 250_000,
            "total_bytes": 1_000_000,
            "problem": None,
        }
        coder.on_tier = True
        assert (await waiting).status == 200


@run_async
async def test_a_wait_for_the_catalog_that_ends_by_itself(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    coder = catalog.artifacts["coder"]
    catalog.retry_after_s = 0
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        coder.commit, coder.on_tier, coder.copied = "b" * 40, False, 0
        await again(berth)
        await unload(berth)
        waiting = asyncio.create_task(berth.chat())
        async with asyncio.timeout(5):
            while True:
                [load] = await berth.until_loads_are("preparing")
                if load["preparing"]["done_bytes"] is not None:
                    break
        assert load["preparing"]["done_bytes"] == 0
        assert not waiting.done()
        coder.on_tier = True
        assert (await waiting).status == 200
        [load] = await berth.until_loads_are("loaded")
        assert load["revisions"]["model"] == coder.revision
        assert not (await berth.state())["failed"]


@run_async
async def test_a_refusal_reaches_the_client_and_evicts_nothing(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.put("other", "other.gguf", refusal="no room on /srv/models for it")
    files.host["memory"]["budget_gb"] = 0.0065  # beside the pool, for one of them
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        answer = await berth.chat("other")
        assert answer.error == (503, "model_unavailable")
        assert answer.message == "The model cannot be served: no room on ... for it."
        assert "Retry-After" not in answer.headers
        assert [load["phase"] for load in (await berth.state())["loads"]] == ["loaded"]
        assert (await berth.state())["failed"] == {"other": "no room on ... for it"}
        assert len(berth.launcher.instances) == 1


@pytest.mark.parametrize(("reason", "shown"), LEAKS)
@run_async
async def test_nothing_private_in_a_refusal_reaches_the_client_state_or_the_log(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    shown: str,
) -> None:
    catalog.put("other", "other.gguf", refusal=reason)
    async with stack:
        berth = await start(stack, files, catalog, log_level="debug")
        caplog.clear()
        answer = await berth.chat("other")
        assert answer.error == (503, "model_unavailable")
        assert answer.message == f"The model cannot be served: {shown}."
        assert (await berth.state())["failed"] == {"other": shown}
        said = [one.getMessage() for one in caplog.records if one.name.startswith("berth")]
        assert f"the catalog refuses: {shown}" in "\n".join(said)
        for line in (answer.message, *said):
            assert not PRIVATE.search(line), line


@run_async
async def test_an_answer_that_cannot_be_used_is_not_quoted_anywhere(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, caplog: pytest.LogCaptureFixture
) -> None:
    private = "/srv/models/x.gguf"
    catalog.put("far", "far.gguf", on_tier=False)
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.5)
        bad = json.dumps({"state": "ready", "files": {private: "x"}, "revisions": {}})
        catalog.answers["prepare"] = web.Response(body=bad.encode())
        waiting = asyncio.create_task(berth.chat("far"))
        async with asyncio.timeout(5):
            while not (loads := (await berth.state())["loads"]) or (
                loads[0]["preparing"]["problem"] is None
            ):
                await asyncio.sleep(0.01)
        state = await berth.state()
        answer = await waiting
        assert answer.error == (503, "model_not_ready")
        expected = "the catalog's answer cannot be used: prepare: files: "
        assert state["loads"][0]["preparing"]["problem"].startswith(expected)
        assert state["catalog"]["problem"].startswith(expected)
        assert expected in answer.message and expected in caplog.text
        assert private not in json.dumps(state) + answer.message + caplog.text


# --- The catalog changes ---


@run_async
async def test_an_alias_that_moves_while_its_older_revision_is_loaded(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        catalog.artifacts["coder"].commit = "b" * 40
        catalog.artifacts["coder"].bytes = 2_000_000
        await again(berth)
        assert (await berth.chat()).status == 200
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "coder@" + "a" * 40}
        assert load["outdated"] and load["size_bytes"] == 1_500_000

        await unload(berth)
        assert (await berth.chat()).status == 200
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "coder@" + "b" * 40}
        assert not load["outdated"] and load["size_bytes"] == 3_000_000

        # Each request counts for the revision that answered it. One without a load counts for
        # what the name stands for now.
        assert (await berth.chat(path="/v1/rerank")).status == 400
        assert {
            row["revision"]: (row["answered"], row["refused"])
            for row in await berth.usage("revision")
        } == {"coder@" + "a" * 40: (2, 0), "coder@" + "b" * 40: (1, 1)}


@run_async
async def test_a_move_that_berth_hears_of_from_prepare(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        catalog.artifacts["coder"].commit = "b" * 40
        catalog.artifacts["coder"].bytes = 2_000_000
        assert (await berth.chat()).status == 200
        [load] = (await berth.state())["loads"]
        assert load["revisions"] == {"model": "coder@" + "b" * 40}
        assert load["size_bytes"] == 3_000_000
        assert not load["outdated"]


@pytest.mark.parametrize("change", ["gone", "too large"])
@run_async
async def test_a_loaded_model_answers_though_its_next_load_could_not_be_served(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, change: str
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat()).status == 200
        if change == "gone":
            catalog.listed.remove("coder")
            del catalog.artifacts["coder"]
        else:
            catalog.artifacts["coder"].bytes = 50_000_000
            catalog.artifacts["coder"].commit = "b" * 40
        await again(berth)
        assert (await berth.chat()).status == 200
        assert (await berth.chat("coder")).status == 200
        [reason] = (await entries(berth))["workloads"]["coding"]["reasons"]
        assert ("lists no model" if change == "gone" else "needs 0.075 GB") in reason
        assert len(catalog.prepared()) == 1

        await unload(berth)
        await again(berth)
        assert (await berth.chat()).error == (503, "model_unavailable")
        assert ("coder" in await berth.models()) == (change != "gone")
        assert len(berth.launcher.instances) == 1


@run_async
async def test_a_bad_inventory_changes_nothing(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        berth = await start(stack, files, catalog)
        kept = await until_cached(files, catalog)
        source = berth.loads._catalog
        assert source is not None
        good = catalog.inventory

        def without_a_revision(known: frozenset[str] | None = None) -> dict[str, Any]:
            whole = good(known)
            whole["models"] = whole["models"][:1]
            del whole["models"][0]["revision"]
            return whole

        catalog.inventory = without_a_revision  # type: ignore[method-assign]
        await source.refresh()
        state = await berth.state()
        assert "models[0].revision: is required" in state["catalog"]["problem"]
        assert set(await berth.models()) == {"coding", "chat", "coder", "small"}
        assert files.cache.read_bytes() == kept


@run_async
async def test_models_that_do_not_fit_together_as_residents_are_not_used(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, caplog: pytest.LogCaptureFixture
) -> None:
    """Else Berth could not start again. Taking one of them away makes the latest list usable."""
    catalog.put("other", "other.gguf")
    files.host["memory"]["budget_gb"] = 0.015  # 0.011 beside the pool
    for name, alias in (("coding", "coder"), ("second", "other")):
        files.store["workloads"][name] = {"alias": alias, "profile": {"resident": True}}
    async with stack:
        berth = await start(stack, files, catalog)
        await berth.until_loads_are("loaded", "loaded")
        kept = await until_cached(files, catalog)
        catalog.artifacts["coder"].bytes = 7_000_000  # 0.0105 GB in memory
        catalog.artifacts["coder"].commit = "b" * 40
        assert berth.loads._catalog is not None
        for _ in range(2):
            await berth.loads._catalog.refresh()
        shown = await entries(berth)
        assert shown["models"]["coder"]["size_bytes"] == 1_000_000
        [problem] = shown["problems"]
        assert "the catalog's latest models are not used: " in problem
        assert caplog.text.count("latest models are not used") == 1
        assert files.cache.read_bytes() == kept
        assert (await berth.chat()).status == 200

        # An edit that has nothing to do with it still works, and the trouble stays shown.
        new = await edit(berth, "PUT", "workloads/third", {"alias": "small"})
        assert new.status == 200 and new.data["problems"] == [problem]
        assert files.cache.read_bytes() == kept
        # This one solves it.
        saved = await edit(berth, "DELETE", "workloads/second", more="&confirm=true")
        assert saved.status == 200 and saved.data["problems"] == []
        assert saved.data["models"]["coder"]["size_bytes"] == 7_000_000
        assert await until_cached(files, catalog) != kept


@run_async
async def test_the_copy_on_disk_cannot_be_written(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr("berth.entries.write_cache", full)
        async with stack:
            berth = await start(stack, files, catalog)
            assert (await berth.chat()).status == 200
            problems = (await entries(berth))["problems"]
            assert problems == [
                "the catalog's models cannot be kept on disk: No space left on device"
            ]
            patch.undo()
            await again(berth)
            assert (await entries(berth))["problems"] == []
            await until_cached(files, catalog)


# --- What the operator sees and edits ---


@run_async
async def test_the_management_api_shows_the_catalogs_models(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.put("eyes", "eyes.gguf", listed=False, bytes=5)
    catalog.put("quick", "quick.gguf", listed=False, bytes=6, on_tier=False)
    catalog.artifacts["coder"].needs.append(("mmproj", "eyes"))
    catalog.artifacts["coder"].drafts.append("quick")
    catalog.artifacts["coder"].ruled_out = ["basalt"]
    catalog.artifacts["coder"].context_length = 131072
    catalog.artifacts["quick"].ruled_out = ["omlx", "lm-studio"]
    async with stack:
        berth = await start(stack, files, catalog)
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data
        assert host["model_source"] == "catalog"
        shown = (await entries(berth))["models"]
        assert set(shown) == {"coder", "small"}
        coder = shown["coder"]
        assert coder["served"]["engine"] == "llama"
        assert shown["small"]["incompatible_engines"] == []  # the catalog did not send it
        assert shown["small"]["context_length"] is None  # nor this
        del coder["served"]
        revision = "a" * 40
        assert coder == {
            "format": "gguf",
            "revision": f"coder@{revision}",
            "size_bytes": 1_000_000,
            "on_demand_bytes": None,
            "context_length": 131072,
            "context_bytes_per_token": None,
            "on_serving_tier": True,
            "engines": ["llama-server"],
            "suggested_engines": [],
            "incompatible_engines": ["basalt"],
            "engine_by_default": dict.fromkeys(
                ("chat", "embeddings", "rerank", "images", "video", "speech", "transcription"),
                {"engine": "llama", "engine_from": "host"},
            ),
            "dependencies": {
                "mmproj": {
                    "alias": "eyes",
                    "revision": f"eyes@{revision}",
                    "size_bytes": 5,
                    "on_demand_bytes": None,
                }
            },
            "drafts": {
                "quick": {
                    "revision": f"quick@{revision}",
                    "size_bytes": 6,
                    "on_demand_bytes": None,
                    "context_bytes_per_token": None,
                    "on_serving_tier": False,
                    "engines": ["llama-server"],
                    "incompatible_engines": ["omlx", "lm-studio"],
                }
            },
            "reasons": [],
        }
        for method, path, body in (
            ("PUT", "models/new", {"format": "gguf", "files": {"model": files.path("x.gguf")}}),
            ("DELETE", "models/coder", None),
            ("GET", "files", None),
        ):
            answer = await edit(berth, method, path, body)
            assert answer.error == (409, "models_from_catalog")


@run_async
async def test_a_workload_and_its_draft_are_saved_as_with_registered_models(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    """The only draft that works with the engine is written into the workload, so one that is
    matched later changes nothing. When it goes, nothing takes its place."""
    catalog.put("quick", "quick.gguf", listed=False)
    catalog.put("other", "other", listed=False, engines=["omlx"])
    catalog.artifacts["coder"].drafts = ["quick", "other"]
    async with stack:
        berth = await start(stack, files, catalog)
        body = {"alias": "coder", "profile": {"drafting": True}}
        saved = await edit(berth, "PUT", "workloads/fast", body)
        assert saved.data["workloads"]["fast"]["profile"] == {"drafting": True, "draft": "quick"}
        stored = json.loads(files.store_path.read_text())["workloads"]["fast"]
        assert stored["profile"]["draft"] == "quick"

        catalog.put("later", "later.gguf", listed=False)
        catalog.artifacts["coder"].drafts.append("later")
        await again(berth)
        assert (await berth.chat("fast")).status == 200
        assert catalog.prepared() == ["prepare coder quick"]
        [load] = (await berth.state())["loads"]
        assert load["draft"] == "quick"
        assert set(load["revisions"]) == {"model", "draft"}
        assert load["size_bytes"] == 3_000_000

        catalog.artifacts["coder"].drafts = ["later"]
        await again(berth)
        assert (await berth.chat("fast")).status == 200  # loaded, so it still answers
        await unload(berth)
        await again(berth)
        answer = await berth.chat("fast")
        assert answer.error == (503, "model_unavailable")
        assert "the model has no draft quick" in answer.message
        stored = json.loads(files.store_path.read_text())["workloads"]["fast"]
        assert stored["profile"]["draft"] == "quick"  # Berth changes no entry by itself

        refused = await edit(berth, "PUT", "workloads/coder", {"alias": "small"})
        assert refused.status == 422
        assert refused.data["reasons"] == [
            "coder is the alias of a model; give the workload another"
        ]


@run_async
async def test_registered_models_are_kept_and_not_used(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    mine = {"format": "gguf", "files": {"model": files.path("coder.gguf")}, "drafts": {}}
    files.store["models"] = {"mine": mine}
    files.store["workloads"]["own"] = {"alias": "mine"}
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.models())["own"]["ready"] is False
        assert "mine" not in await berth.models()
        answer = await berth.chat("own")
        assert "the catalog lists no model with the alias mine" in answer.message
        exported = (await berth.call("GET", "/api/v1/export", headers=OPERATOR)).data
        assert exported["models"] == {"mine": mine}
        assert (await edit(berth, "POST", "import", exported)).status == 200
        assert json.loads(files.store_path.read_text())["models"] == {"mine": mine}
        assert catalog.prepared() == []


@run_async
async def test_no_answer_and_no_log_holds_the_token_a_path_or_the_catalogs_address(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with stack:
        berth = await start(stack, files, catalog, hold_s=0.3)
        answers = [await berth.chat()]
        catalog.artifacts["small"].on_tier = False
        answers.append(await berth.chat("small"))
        catalog.service_is_down = True
        answers.append(await berth.chat("small"))
        for path in ("host", "state", "entries", "export"):
            answers.append(await berth.call("GET", f"/api/v1/{path}", headers=OPERATOR))
    shown = json.dumps([answer.data for answer in answers]) + caplog.text
    for private in (TOKEN, "hook.token", json.dumps(str(files.root))[1:-1]):
        assert private not in shown
    assert not has_number(shown, catalog.port)


@pytest.mark.parametrize(
    ("per_token", "context"), [(1000, 3_596_000), (100, 0), (None, 0), ("many", 0)]
)
@run_async
async def test_the_context_of_llama_server_counts_from_the_load(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, per_token: object, context: int
) -> None:
    """4,096 tokens, less the 500,000 bytes that `overhead_factor` has for them already."""
    catalog.artifacts["coder"].context_bytes_per_token = per_token
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat("coder")).status == 200
        [load] = (await berth.state())["loads"]
        assert (load["size_bytes"], load["context_bytes"]) == (1_500_000 + context, context)
        assert load["task"] == "chat"
