"""Images on `mlx-serve`: the configuration, and a fake engine behind the whole of Berth. Nothing
here has met a real one."""

import asyncio
import base64
import json
import logging
import shutil
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientPayloadError, FormData
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door
from test_hooks import RELEASED, refused, release
from test_hooks import state as state_for_catalog
from test_launcher import free_ports
from test_management import Manager
from test_mlx_serve import FAKE, add_engine, chat, get, in_flight, loaded, profile, running
from test_mlx_serve import SETTINGS as CHAT_SETTINGS
from test_omlx import berth_with

from berth import load_runner as load_runner_module
from berth.forward import MAX_REQUEST_BYTES
from berth.host_config import read_host_config
from berth.mlx_serve import PROFILE, build_command
from berth.model_files import FileProblem, ModelFolders
from berth.problems import ConfigError

SETTINGS = ["task", "idle_unload_s", "keep_loaded", "memory_gb"]
GENERATE = "/v1/images/generations"
EDIT = "/v1/images/edits"


def add_pictures(files: Files, **changes: Any) -> dict[str, Any]:
    """An engine `pictures` with the model `painter` and its workload `draw`."""
    first = free_ports(3)
    engine = {
        "type": "mlx-serve",
        "program": f'"{sys.executable}" "{FAKE}" well',
        "options": {"no-w8a8": True},
        "ports": f"{first}-{first + 2}",
        "formats": ["mlx"],
        "tasks": ["images"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "start_timeout_s": 20,
        **changes,
    }
    files.host["engines"]["pictures"] = engine
    for name in ("transformer/0.safetensors", "vae/0.safetensors", "model_index.json"):
        files.add_file(f"painter/{name}", 1_000)
    files.store["models"]["painter"] = {
        "format": "mlx",
        "files": {"model": files.path("painter")},
    }
    files.store["model_defaults"]["painter"] = {
        "engine": "pictures",
        "profile": {"task": "images", "memory_gb": 0.001},
    }
    files.store["workloads"]["draw"] = {"alias": "painter"}
    return engine


# --- The configuration ---


def test_the_command_line() -> None:
    model = Path("painter")
    wanted = profile(task="images", context_length=None, parallel=1)
    built = build_command(
        ["mlx-serve"],
        port=9300,
        model=model,
        draft=None,
        profile=wanted,
        engine_options={"no-w8a8": True},
    )
    assert built == [
        *("mlx-serve", "--host", "127.0.0.1", "--port", "9300", "--model", "painter"),
        *("--log-file", "off"),
        *("--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"),
        *("--no-drafter", "--no-plugins", "--metrics", "--no-w8a8"),
    ]


def test_an_engine_for_images_beside_one_for_chat(files: Files) -> None:
    add_engine(files)
    add_pictures(files)
    checked = files.check()
    assert not checked.problems
    assert checked.config.engines["quick"].tasks == ("chat", "embeddings")
    for name in ("draw", "painter"):
        served = checked.names[name]
        assert (served.engine, served.profile.task) == ("pictures", "images")
        assert (served.profile.context_length, served.profile.parallel) == (None, 1)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        *(
            ({"tasks": tasks}, "engines.pictures.tasks: must be chat, embeddings or both, or [im")
            for tasks in (["chat", "images"], [], ["rerank"], "images", None, ["images"] * 2)
        ),
        (
            {"context_length": {"default": 1, "max": 2}},
            "engines.pictures.context_length: is not for an engine for images",
        ),
        *(
            ({"settings": [*SETTINGS, name]}, f"an engine for images has no {name}")
            for name in ("context_length", "parallel", "drafting")
        ),
        ({"settings": ["memory_gb"]}, "engines.pictures.settings: must contain task"),
        ({"tasks": ["chat"]}, "engines.pictures.context_length: is required"),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_pictures(files, **changes)
    with pytest.raises(ConfigError) as problem:
        read_host_config(files.write())
    assert expected in str(problem.value)


def test_other_engine_types_have_no_choice_of_tasks(files: Files) -> None:
    files.host["engines"]["llama"]["tasks"] = ["images"]
    with pytest.raises(ConfigError, match="engines.llama.tasks: is not a known setting"):
        read_host_config(files.write())


@pytest.mark.parametrize("section", ["model_defaults", "workloads"])
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"task": "chat"}, "cannot serve the task chat"),
        ({"task": "embeddings"}, "cannot serve the task embeddings"),
        ({"context_length": 4096}, "does not allow the setting context_length"),
        ({"parallel": 2}, "does not allow the setting parallel"),
        ({"drafting": True}, "does not allow the setting drafting"),
    ],
)
def test_what_a_profile_may_not_ask(
    files: Files, section: str, setting: dict[str, Any], expected: str
) -> None:
    add_pictures(files)
    name = "painter" if section == "model_defaults" else "draw"
    files.store[section][name].setdefault("profile", {"task": "images"}).update(setting)
    origin = "default of model painter" if section == "model_defaults" else "workload draw"
    said = reasons(files.check())
    assert f"workloads.draw: engine pictures {expected} ({origin})" in said


@pytest.mark.parametrize("engine", ["quick", "llama", "omlx"])
def test_no_other_engine_makes_images(files: Files, engine: str) -> None:
    add_engine(files)
    add_pictures(files)
    alias = "coder" if engine == "llama" else "small"
    files.store["workloads"]["draw"] = {
        "alias": alias,
        "engine": engine,
        "profile": {"task": "images"},
    }
    assert f"engine {engine} cannot serve the task images" in reasons(files.check())


def test_a_folder_without_a_config(files: Files) -> None:
    add_pictures(files)
    folders = ModelFolders([files.models])
    painter = files.models / "painter"
    assert len(folders.measure(painter, "mlx").sizes) == 3
    files.add_file("deep/parts/transformer/0.safetensors", 10)
    files.add_file("deep/parts/vae/0.safetensors", 10)
    shutil.rmtree(painter / "vae")
    files.add_file("painter/vae/config.txt", 10)
    for name in ("painter", "deep"):
        with pytest.raises(FileProblem, match="has no config.json"):
            folders.measure(files.models / name, "mlx")


# --- Behind the whole of Berth ---


@pytest.fixture
def cleaned(files: Files) -> Iterator[None]:
    yield
    left = running(files)
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@pytest.fixture
def studio(files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch) -> FakeOmlx:
    """`small` for chat and `painter` for images share 5 GB. oMLX is there and has nothing to do."""
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr("berth.loads.SETTLE_S", 0.05)
    (files.root / "omlx.key").write_text("omlx-key\n")
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    add_engine(files)
    add_pictures(files)
    files.host["memory"]["budget_gb"] = 8
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    files.host["drain_after_s"] = 0
    sizes(files, 2)
    return FakeOmlx()


def sizes(files: Files, gb: float) -> None:
    files.store["model_defaults"]["small"]["profile"] = {"memory_gb": gb}
    files.store["model_defaults"]["painter"]["profile"]["memory_gb"] = gb


@asynccontextmanager
async def opened(files: Files, omlx: FakeOmlx) -> AsyncIterator[Door]:
    async with omlx.running(), berth_with(files, omlx) as berth:
        yield berth


async def draw(berth: Door, name: str = "draw", path: str = GENERATE, **more: Any) -> Answer:
    body = json.dumps({"model": name, "prompt": "a cat", **more}).encode()
    return await berth.call("POST", path, body)


def picture(answer: Answer) -> bytes:
    assert answer.status == 200, answer.data
    assert set(answer.data) == {"created", "data"}  # no `model`: the engine gives none
    return base64.b64decode(answer.data["data"][0]["b64_json"])


async def seen(berth: Door) -> Any:
    """What the one engine instance for images has seen."""
    [url] = [
        instance.url
        for load_id, instance in berth.loads._instances.items()
        if berth.loads._loads.find(load_id).given.engine == "pictures"
    ]
    return await get(url + "/seen")


async def until_nothing_is_loaded(berth: Door) -> None:
    async with asyncio.timeout(8):
        while berth.loads.state().loads:
            await asyncio.sleep(0.02)


@run_async
async def test_a_picture_and_what_the_engine_got(files: Files, studio: FakeOmlx) -> None:
    body = b'{"prompt": "a \\"lora_path\\" cat",  "model" : "draw", "seed":1.0, "mode":"edit"}'
    async with opened(files, studio) as berth:
        first = await berth.call("POST", GENERATE, body)
        assert first.headers["Berth-Alias"] == "painter"
        assert picture(first) == picture(await draw(berth, "painter"))  # the same process
        assert await loaded(berth) == {"painter": "pictures"}
        got = await seen(berth)
        assert base64.b64decode(got["images"][0]["body"]) == body.replace(b"draw", b"painter")
        assert got["images"][0]["type"] == "application/json"
        assert "--ctx-size" not in got["arguments"]
        # Once for its version, and neither for its context nor for what it is running.
        assert got["asked"] == ["/props"]
        versions = {one["name"]: one["version"] for one in (await berth.state())["engine_versions"]}
        assert versions["pictures"] == "26.12.6"


@run_async
async def test_the_engines_own_events(files: Files, studio: FakeOmlx) -> None:
    async with opened(files, studio) as berth:
        url = f"http://127.0.0.1:{berth.port}{GENERATE}"
        body = {"model": "draw", "stream": True, "wait": 0.5}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            assert answer.content_type == "text/event-stream"
            assert await answer.content.readuntil(b"\n\n") == b": keepalive\n\n"
            progress = await answer.content.readuntil(b"\n\n")
            assert progress == (
                b'data: {"type":"progress","stage":"denoise","step":1,"total":1}\n\n'
            )
            assert in_flight(berth) == [1]
            [one] = berth.loads.state().loads[0].running_requests
            assert (one.name, one.endpoint) == ("draw", f"POST {GENERATE}")
            assert one.last_output_s is None  # progress is no output
            assert (await answer.content.read()).startswith(b'data: {"type":"complete","data":[')


@run_async
async def test_each_endpoint_is_for_its_task(files: Files, studio: FakeOmlx) -> None:
    async with opened(files, studio) as berth:
        for name, path in (("chat", GENERATE), ("draw", CHAT), ("draw", "/v1/embeddings")):
            assert (await draw(berth, name, path)).error == (400, "wrong_task")
        answer = await edit(berth, "chat", b"pixels")
        assert answer.error == (400, "wrong_task")
        assert answer.message == "chat is for chat, and this endpoint is for images."
        assert not berth.loads.state().loads


@run_async
async def test_a_request_that_names_adapters_loads_nothing(
    files: Files, studio: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with opened(files, studio) as berth:
        for more in ({"lora_path": "/secret"}, {"a": [{"lora_paths": ["/secret"]}]}):
            answer = await draw(berth, **more)
            assert answer.error == (400, None)
            assert "adapter files" in answer.message
        for name in ("lora_path", "lora_paths", "lora_scale", "lora_scales"):
            answer = await edit(berth, "draw", b"pixels", **{name: "/secret"})
            assert answer.error == (400, None)
            assert "adapter files" in answer.message
        assert not berth.loads.state().loads
    assert "secret" not in caplog.text


@run_async
async def test_the_log_never_has_what_a_client_wrote(
    files: Files, studio: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with opened(files, studio) as berth:
        assert (await draw(berth, prompt="PRIVATE")).status == 200
        assert (await edit(berth, "draw", b"PRIVATE", prompt="PRIVATE")).status == 200
        assert (await edit(berth, "PRIVATE", b"PRIVATE")).error == (404, "model_not_found")
        assert (await edit(berth, "draw", b"PRIVATE", lora_path="PRIVATE")).status == 400
        assert (await berth.call("POST", EDIT, b"PRIVATE")).status == 400
    said = [one.getMessage() for one in caplog.records if one.name == "berth.front_door"]
    for path in (GENERATE, EDIT):
        assert any(
            f"answered: POST {path} for draw from client unnamed, 200" in one for one in said
        )
    unknown, adapters, no_form = [one for one in said if "failed" in one]
    assert "404 model_not_found" in unknown
    assert "adapter files" in adapters
    assert "takes a multipart form" in no_form
    assert "PRIVATE" not in caplog.text


@run_async
async def test_one_picture_at_a_time(files: Files, studio: FakeOmlx) -> None:
    async with opened(files, studio) as berth:
        await draw(berth)
        asked = [asyncio.create_task(draw(berth, wait=0.3)) for _ in range(3)]
        await asyncio.sleep(0.15)
        [load] = berth.loads.state().loads
        assert (load.in_flight, load.queued) == (1, 2)
        assert [one.last_output_s for one in load.running_requests] == [None]
        assert {answer.status for answer in await asyncio.gather(*asked)} == {200}
        assert (await seen(berth))["most_images_at_once"] == 1


@pytest.mark.parametrize("stream", [False, True])
@run_async
async def test_the_place_of_a_client_that_leaves_is_free_at_once(
    files: Files, studio: FakeOmlx, stream: bool
) -> None:
    async with opened(files, studio) as berth:
        await draw(berth)
        url = f"http://127.0.0.1:{berth.port}{GENERATE}"

        async def ask() -> None:
            body = {"model": "draw", "stream": stream, "wait": 1}
            async with berth.session.post(url, json=body, headers=USER) as answer:
                await answer.read()

        dropped = asyncio.create_task(ask())
        async with asyncio.timeout(5):
            while in_flight(berth) != [1]:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        dropped.cancel()
        await asyncio.sleep(0.2)
        assert in_flight(berth) == [0]
        assert (await seen(berth))["asked"] == ["/props"]  # its version, and no count


@pytest.mark.parametrize("stream", [False, True])
@run_async
async def test_the_place_of_a_stopped_request_is_free_at_once(
    files: Files, studio: FakeOmlx, stream: bool
) -> None:
    """The engine stops by itself when Berth closes the connection, as when a client leaves."""
    async with opened(files, studio) as berth:
        await draw(berth)
        url = f"http://127.0.0.1:{berth.port}{GENERATE}"
        body = {"model": "draw", "stream": stream, "wait": 1}

        async def ask() -> tuple[int, bytes]:
            async with berth.session.post(url, json=body, headers=USER) as answer:
                return answer.status, await answer.read()

        asked = asyncio.create_task(ask())
        async with asyncio.timeout(5):
            while in_flight(berth) != [1]:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        [running] = berth.loads.state().loads[0].running_requests
        stop = f"/api/v1/requests/{running.id}/stop"
        assert (await berth.call("POST", stop, headers=OPERATOR)).status == 202
        if stream:  # its progress has gone out
            with pytest.raises(ClientPayloadError):
                await asked
        else:
            status, said = await asked
            assert (status, json.loads(said)["error"]["code"]) == (400, "request_stopped")
        assert in_flight(berth) == [0]
        assert (await seen(berth))["asked"] == ["/props"]  # its version, and no count


@run_async
async def test_it_makes_room_and_is_unloaded_like_any_other(files: Files, studio: FakeOmlx) -> None:
    sizes(files, 3)  # one of them fits in the 5 GB beside oMLX's pool
    async with opened(files, studio) as berth:
        await chat(berth, "chat")
        slow = asyncio.create_task(chat(berth, "chat", wait=0.6))
        await asyncio.sleep(0.2)
        await draw(berth)  # waits for the answer to end
        assert slow.done()
        await slow
        assert await loaded(berth) == {"painter": "pictures"}
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "quick"}
        await draw(berth)
        [load] = berth.loads.state().loads
        unload = f"/api/v1/loads/{load.id}/unload"
        assert (await berth.call("POST", unload, headers=OPERATOR)).status == 202
        await until_nothing_is_loaded(berth)
        assert running(files) == []


@run_async
async def test_an_idle_one_is_unloaded_and_a_resident_one_stays(
    files: Files, studio: FakeOmlx
) -> None:
    settings = files.store["model_defaults"]["painter"]["profile"]
    settings["idle_unload_s"] = 1
    async with opened(files, studio) as berth:
        await draw(berth)
        await until_nothing_is_loaded(berth)
    settings["resident"] = True
    async with opened(files, studio) as berth:
        async with asyncio.timeout(10):
            while not await loaded(berth):
                await asyncio.sleep(0.05)
        await asyncio.sleep(1.2)
        assert await loaded(berth) == {"painter": "pictures"}


@run_async
async def test_what_berth_says_about_it(files: Files, studio: FakeOmlx) -> None:
    async with opened(files, studio) as berth:
        models = await berth.models()
        assert models["draw"] == {
            "kind": "workload",
            "task": "images",
            "ready": True,
            "load": "unloaded",
        }
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        [drawing] = [one for one in listed if one["id"] == "draw"]
        assert drawing["max_model_len"] is None
        assert drawing["context_length"] is None
        assert drawing["architecture"] == {"output_modalities": ["image"]}
        engines = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data["engines"]
        shown = {one["name"]: one for one in engines}
        assert shown["quick"]["settings"] == CHAT_SETTINGS
        assert shown["pictures"] == {
            "name": "pictures",
            "formats": ["mlx"],
            "settings": SETTINGS,
            "tasks": ["images"],
            "context_length": None,
            "support_options": [
                asdict(one) | {"choices": list(one.choices)} for one in PROFILE.options
            ],
        }
        await draw(berth)
        state = await berth.state()
        [load] = state["loads"]
        [workload] = [one for one in state["workloads"] if one["name"] == "draw"]
        assert load["context_length"] is None
        assert (workload["task"], workload["engine"]) == ("images", "pictures")

        manager = Manager(berth)
        entry = {"alias": "painter", "engine": "pictures"}
        for settings in ({"task": "chat"}, {"parallel": 2}, {"context_length": 10}):
            body = {**entry, "profile": settings}
            assert (await manager.edit("PUT", "workloads/new", body)).status == 422
        body = {**entry, "profile": {"task": "images"}}
        assert (await manager.edit("PUT", "workloads/new", body)).status == 200
        picture(await draw(berth, "new"))


# --- OpenAI's edit endpoint ---


async def edit(
    berth: Door, name: str | None, *images: bytes, prompt: str = "a hat", **more: str
) -> Answer:
    data = FormData(default_to_multipart=True)
    data.add_field("prompt", prompt)
    if name is not None:
        data.add_field("model", name)
    for image in images:
        field = "image" if len(images) == 1 else "image[]"
        data.add_field(field, image, filename="in.png", content_type="image/png")
    for field, value in more.items():
        data.add_field(field, value)
    url = f"http://127.0.0.1:{berth.port}{EDIT}"
    async with berth.session.post(url, data=data, headers=USER) as answer:
        return Answer(answer.status, dict(answer.headers), json.loads(await answer.read()))


@run_async
async def test_an_edit_reaches_the_engine_as_the_client_wrote_it(
    files: Files, studio: FakeOmlx
) -> None:
    pixels = bytes(range(256)) * 20
    body = (
        b'--b1\r\nContent-Disposition: form-data; name="model"\r\n\r\ndraw\r\n'
        b'--b1\r\ncontent-disposition: form-data; name="image"; filename="d\xc3\xa9j\xc3\xa0.png"'
        b"\r\nContent-Type: image/png\r\n\r\n" + pixels + b"\r\n"
        b'--b1\r\nContent-Disposition: form-data; name="prompt"\r\n\r\ndraw a hat\r\n--b1--\r\n'
    )
    kind = 'multipart/form-data; boundary="b1"'
    async with opened(files, studio) as berth:
        answer = await berth.call("POST", EDIT, body, USER | {"Content-Type": kind})
        assert answer.headers["Berth-Alias"] == "painter"
        picture(answer)
        picture(await edit(berth, "draw", pixels, b"more"))
        got = (await seen(berth))["images"]
        assert (got[0]["path"], got[0]["type"]) == (EDIT, kind)
        assert base64.b64decode(got[0]["body"]) == body.replace(b"\ndraw\r", b"\npainter\r")


@run_async
async def test_what_the_engine_refuses_is_its_own_error(files: Files, studio: FakeOmlx) -> None:
    refused = [{"n": "2"}, {"response_format": "url"}, {"output_format": "webp"}]
    async with opened(files, studio) as berth:
        for more in (*refused, {"mask": "x"}, {"stream": "true"}):
            answer = await edit(berth, "draw", b"pixels", **more)
            assert answer.status == 400
            assert "not supported" in answer.message
            assert answer.headers["Berth-Alias"] == "painter"


@run_async
async def test_an_edit_berth_cannot_use(
    files: Files, studio: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with opened(files, studio) as berth:
        answer = await edit(berth, None, b"pixels")
        assert answer.error == (400, None)
        assert "no part 'model'" in answer.message
        answer = await draw(berth, path=EDIT)
        assert answer.error == (400, None)
        assert "mode: edit to /v1/images/generations" in answer.message
        assert (await edit(berth, "nobody", b"pixels")).error == (404, "model_not_found")
        assert not berth.loads.state().loads
    monkeypatch.setattr("berth.forward.MAX_REQUEST_BYTES", 1000)
    assert MAX_REQUEST_BYTES > 1000
    async with opened(files, studio) as berth:
        assert (await edit(berth, "draw", b"x" * 2000)).error == (413, None)


# --- With the catalog source ---


@pytest.fixture
def catalog_studio(files: Files, studio: FakeOmlx) -> FakeCatalog:
    """The catalog has `painter`, which is not on the tier yet."""
    fake = FakeCatalog(files.models)
    fake.put("painter", "painter", format="mlx", bytes=3_000, on_tier=False, engines=["omlx"])
    fake.retry_after_s = 0
    files.use_catalog(fake)
    files.cache_inventory(fake)
    files.store["workloads"] = {"draw": {"alias": "painter"}}
    del files.store["model_defaults"]["small"]
    return fake


@run_async
async def test_a_model_of_the_catalog_from_prepare_to_release(
    files: Files, studio: FakeOmlx, catalog_studio: FakeCatalog
) -> None:
    async with catalog_studio.running():
        files.host["catalog"]["url"] = catalog_studio.url
        async with opened(files, studio) as berth:
            asked = asyncio.create_task(draw(berth, wait=0.6))
            await berth.until_loads_are("preparing")
            catalog_studio.artifacts["painter"].on_tier = True
            await berth.until_loads_are("loaded")
            async with asyncio.timeout(5):
                while in_flight(berth) != [1]:
                    await asyncio.sleep(0.01)
            assert await release(berth, "painter") == refused("painter has a request in flight")
            picture(await asked)

            data = await state_for_catalog(berth)
            [load] = data["loaded"]
            assert (load["alias"], load["engine"]) == ("painter", "pictures")
            assert load["names"] == ["painter", "draw"]
            assert load["revision"] == catalog_studio.artifacts["painter"].revision
            assert running(files)
            assert await release(berth, "painter") == RELEASED
            assert running(files) == []


@run_async
async def test_an_edit_that_berth_refuses_after_the_wait_is_not_counted(
    files: Files, studio: FakeOmlx, catalog_studio: FakeCatalog
) -> None:
    """The engine's name for the model is only known then, and cannot go into every form."""
    catalog_studio.put("one--b1", "painter", format="mlx", bytes=3_000, engines=["omlx"])
    files.store["model_defaults"]["one--b1"] = files.store["model_defaults"]["painter"]
    files.store["workloads"] = {"draw": {"alias": "one--b1"}}
    files.cache_inventory(catalog_studio)
    async with catalog_studio.running():
        files.host["catalog"]["url"] = catalog_studio.url
        async with opened(files, studio) as berth:
            form = (
                '--XX\r\nContent-Disposition: form-data; name="model"\r\n\r\ndraw\r\n'
                '--XX\r\nContent-Disposition: form-data; name="image"; filename="in.png"\r\n\r\n'
                'pixels\r\n--XX\r\nContent-Disposition: form-data; name="prompt"\r\n\r\nhi\r\n'
                "--XX--\r\n"
            )
            for boundary, status, count in (("b1", 400, []), ("b2", 200, [1])):
                headers = USER | {"Content-Type": f"multipart/form-data; boundary={boundary}"}
                body = form.replace("XX", boundary).encode()
                answer = await berth.call("POST", EDIT, body, headers)
                assert answer.status == status, answer.data
                assert status == 200 or "a part of the model's name" in answer.message
                data = await state_for_catalog(berth)
                assert [load["alias"] for load in data["loaded"]] == ["one--b1"]
                assert [one["count"] for one in data["requests"]["counts"]] == count
            # It is no use of the model, but a request that Berth refused.
            [row] = await berth.usage("alias,engine,task")
            assert (row["alias"], row["engine"], row["task"]) == ("one--b1", "pictures", "images")
            assert (row["answered"], row["refused"], row["placed"]) == (1, 1, 2)
            assert (row["tokens_unknown"], row["time_to_first_token_requests"]) == (0, 0)


@run_async
async def test_it_loads_from_the_last_inventory_while_the_catalog_is_down(
    files: Files, studio: FakeOmlx, catalog_studio: FakeCatalog
) -> None:
    catalog_studio.artifacts["painter"].on_tier = True
    files.cache_inventory(catalog_studio)
    catalog_studio.service_is_down = True
    async with catalog_studio.running():
        files.host["catalog"]["url"] = catalog_studio.url
        async with opened(files, studio) as berth:
            picture(await draw(berth))
            assert await loaded(berth) == {"painter": "pictures"}


@run_async
async def test_a_resident_one_of_the_catalog_is_not_released(
    files: Files, studio: FakeOmlx, catalog_studio: FakeCatalog
) -> None:
    catalog_studio.artifacts["painter"].on_tier = True
    files.store["workloads"]["draw"]["profile"] = {"resident": True}
    async with catalog_studio.running():
        files.host["catalog"]["url"] = catalog_studio.url
        async with opened(files, studio) as berth:
            await berth.until_loads_are("loaded")
            assert await release(berth, "painter") == refused("painter is resident")
