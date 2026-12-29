"""Rapid-MLX: its support profile, and a fake one behind the launcher and the whole of Berth.
Nothing here has met a real one."""

import asyncio
import base64
import json
import logging
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER
from test_host_config import commented_engine
from test_launcher import free_ports
from test_mlx_serve import get, in_flight, launcher, loaded, profile, running
from test_mlx_serve_images import GENERATE, add_pictures, draw, edit
from test_omlx import berth_with

from berth import load_runner as load_runner_module
from berth.forward import MAX_REQUEST_BYTES
from berth.host_config import RapidMlxEngine, read_host_config
from berth.instance import EngineError
from berth.problems import ConfigError
from berth.rapid_mlx import PROFILE, build_command, in_cache, option_problem, read_program
from berth.rapid_mlx_program import HOME_NAME, KEY_VARIABLE

FAKE = Path(__file__).parent / "fake_rapid_mlx.py"
MIB = 1024 * 1024
SETTINGS = [
    *("task", "context_length", "parallel", "idle_unload_s", "resident", "memory_gb", "options"),
]


def add_engine(files: Files, how: str = "well", ports: int = 3, **changes: Any) -> dict[str, Any]:
    """An engine `rapid` that serves `small` and its workload `chat`."""
    first = free_ports(ports)
    engine = {
        "type": "rapid-mlx",
        "program": f'"{sys.executable}" "{FAKE}" {how}',
        "options": {"cache-memory-mb": 1},
        "ports": f"{first}-{first + ports - 1}",
        "formats": ["mlx"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "context_length": {"default": 4096, "max": 32768},
        "start_timeout_s": 20,
        **changes,
    }
    files.host["engines"]["rapid"] = engine
    files.host["memory"]["budget_gb"] = 1
    files.store["model_defaults"]["small"] = {"engine": "rapid"}
    return engine


def add_painter(files: Files, commit: str = "a" * 40) -> None:
    """`pictures` and its model `painter`, on Rapid-MLX, in a cache."""
    program = f'"{sys.executable}" "{FAKE}" well'
    add_pictures(files, type="rapid-mlx", program=program, options=None)
    cached = f"hub/models--owner--painter/snapshots/{commit}"
    (files.models / cached).parent.mkdir(parents=True)
    shutil.move(files.models / "painter", files.models / cached)
    files.store["models"]["painter"]["files"]["model"] = files.path(cached)


# --- The command line and the support profile ---


CACHED = Path("/m/hub/models--owner--repo/snapshots/0123")


def command(model: Path = CACHED, **changes: Any) -> list[str]:
    engine = changes.pop("engine_options", {"cache-memory-mb": 1})
    wanted = profile(**changes)
    return build_command(["rapid"], port=9300, model=model, profile=wanted, engine_options=engine)


FIXED = [
    *("rapid", "serve", "owner/repo", "--host", "127.0.0.1", "--port", "9300"),
    *("--served-model-name", "berth-model", "--disable-model-downloads", "--disable-disk-caches"),
]


def test_the_command_line() -> None:
    assert command() == [*FIXED, "--context-length", "8192", "--cache-memory-mb", "1"]


def test_the_command_line_for_images() -> None:
    assert command(task="images", context_length=None, engine_options=None) == FIXED


def test_no_prompt_cache() -> None:
    given = command(options=(("cache-memory-mb", 0),))
    assert given == [*FIXED, "--context-length", "8192", "--disable-prefix-cache"]


def test_a_tool_parser_is_also_turned_on() -> None:
    given = command(options=(("tool-call-parser", "hermes"),))
    assert given[-3:] == ["--tool-call-parser", "hermes", "--enable-auto-tool-choice"]


@pytest.mark.parametrize("task", ["embeddings", "rerank"])
def test_other_tasks_are_not_started(task: str) -> None:
    with pytest.raises(ValueError, match=f"does not use Rapid-MLX for {task}"):
        command(task=task)


def test_only_a_model_in_a_cache_is_given_by_its_name() -> None:
    assert in_cache(CACHED) == ("owner/repo", Path("/m/hub"))
    for other in (
        "/m/hf/owner/repo",
        "/m/models--owner--repo/other/1",
        "/m/models--repo/snapshots/1",
    ):
        assert in_cache(Path(other)) is None
        assert command(Path(other))[2] == str(Path(other))
    odd = Path("/m/models----x--repo/snapshots/1")  # no name may look like an option
    assert in_cache(odd) is None
    with pytest.raises(ValueError, match="only with a model in a Hugging Face cache"):
        command(Path("/m/hf/owner/repo"), task="images", context_length=None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("cache-memory-mb", 0),
        ("kv-cache-dtype", "int8"),
        ("no-spec-decode", True),
        ("default-temperature", 0.7),
        ("reasoning-parser", "qwen3"),
    ],
)
def test_values_that_are_taken(name: str, value: Any) -> None:
    assert option_problem(name, value) is None


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("cache-memory-mb", False, "cannot be left out"),
        ("cache-memory-mb", -1, "must be a whole number"),
        ("kv-cache-dtype", "fp32", "must be one of"),
        ("tool-call-parser", "hunter2", "must be one of"),
        ("default-temperature", 3, "from 0 to 2"),
    ],
)
def test_values_that_are_refused(name: str, value: Any, expected: str) -> None:
    problem = option_problem(name, value)
    assert problem is not None and expected in problem


@pytest.mark.parametrize(
    "name",
    [
        *("host", "port", "api-key", "served-model-name", "context-length", "cors-origins"),
        *("mcp-config", "adapter", "speculative-config", "embedding-model", "resident-model"),
        *("disable-disk-caches", "prefix-cache-disk-dir", "cache-memory-percent", "log-file"),
    ],
)
def test_options_that_are_refused_with_a_reason(name: str) -> None:
    problem = option_problem(name, "hunter2")
    assert problem is not None and problem.startswith("is not allowed: ")
    assert "hunter2" not in problem


def test_an_option_that_is_not_in_it_cannot_be_given() -> None:
    expected = "is not an option that Berth offers for rapid-mlx"
    assert option_problem("an-option-of-a-later-version", True) == expected


def test_each_option_says_what_a_form_needs() -> None:
    for one in PROFILE.options:
        assert one.help and one.when_left_out
        assert bool(one.choices) == (one.kind == "choice")
        assert one.name not in PROFILE.refused


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "is empty"),
        ("rapid-mlx serve", "without a command of Rapid-MLX"),
        ("rapid-mlx --no-telemetry", "must be the program alone"),
    ],
)
def test_what_is_no_program(text: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        read_program(text)


# --- The configuration ---


def test_the_cache_is_in_the_size_of_a_load(files: Files) -> None:
    add_engine(files)
    plain = files.check().names["chat"].size.size
    files.store["workloads"]["chat"]["profile"] = {"options": {"cache-memory-mb": 200}}
    assert files.check().names["chat"].size.size == plain + 199 * MIB


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"drafting": True}, "engine rapid does not allow the setting drafting"),
        ({"gpu_layers": 4}, "engine rapid does not allow the setting gpu_layers"),
        ({"task": "embeddings"}, "engine rapid cannot serve the task embeddings"),
        ({"task": "images"}, "engine rapid cannot serve the task images"),
        ({"options": {"adapter": "x"}}, "options.adapter"),
    ],
)
def test_what_a_profile_may_not_ask(files: Files, setting: dict[str, Any], expected: str) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = setting
    assert expected in reasons(files.check())


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"options": None}, "options: must give cache-memory-mb"),
        ({"context_length": None}, "context_length: is required"),
        ({"formats": ["gguf"]}, "input should be 'mlx'"),
        ({"settings": ["drafting"]}, "this engine type has no drafting"),
        ({"program": "rapid-mlx --api-key hunter2"}, "program: must be the program alone"),
        *(
            ({"tasks": tasks}, "tasks: must be [chat] or [images]")
            for tasks in (["chat", "images"], ["embeddings"], [], "chat")
        ),
        (
            {"tasks": ["images"], "context_length": None, "settings": ["task"]},
            "an engine for images takes none",
        ),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)


def test_an_option_for_a_model_that_makes_images(files: Files) -> None:
    add_painter(files)
    files.host["engines"]["pictures"]["settings"].append("options")
    files.store["workloads"]["draw"]["profile"] = {"options": {"no-thinking": True}}
    assert "an engine for images takes no options" in reasons(files.check())


@pytest.mark.parametrize(("name", "task"), [("rapid-mlx", "chat"), ("rapid-mlx-images", "images")])
def test_the_engines_in_the_example_are_valid_too(tmp_path: Path, name: str, task: str) -> None:
    engine = commented_engine(name, tmp_path)
    assert isinstance(engine, RapidMlxEngine)
    assert engine.tasks == (task,)


def test_a_model_of_the_catalog(files: Files, catalog: FakeCatalog) -> None:
    add_engine(files)
    files.store["model_defaults"].clear()
    small = catalog.artifacts["small"]
    small.engines = small.suggested = ["rapid-mlx"]
    files.cache_inventory(catalog)
    served = files.check().names["chat"]
    assert (served.engine, served.engine_from) == ("rapid", "catalog")
    del files.host["engines"]["rapid"]
    files.cache_inventory(catalog)
    assert "lists it for rapid-mlx only" in files.check().rejected["chat"][0]


# --- One engine instance ---


@pytest.fixture
def cleaned(files: Files) -> Iterator[None]:
    yield
    left = running(files)
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@run_async
async def test_how_it_is_started(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = ("HF_TOKEN", "HF_ENDPOINT", "RAPID_MLX_ADMIN_KEY", "PYTHONPATH", "OTHER_KEY")
    for name in (*secrets, KEY_VARIABLE):
        monkeypatch.setenv(name, "very-secret")
    add_engine(files)
    async with launcher(files) as opened:
        load = files.check().names["small"]
        first, second = opened.new_instance(load), opened.new_instance(load)
        await asyncio.gather(first.start(), second.start())
        seen, other = await get(first.url + "/seen"), await get(second.url + "/seen")
        environment = seen["environment"]
        assert environment["HOME"] == str(files.root / "data" / HOME_NAME)
        assert not set(secrets) & set(environment)
        assert "very-secret" not in environment.values()
        assert environment["RAPID_MLX_MAX_REQUEST_BYTES"] == str(MAX_REQUEST_BYTES)
        assert environment["RAPID_MLX_TELEMETRY"] == "0"
        assert environment["HF_HUB_OFFLINE"] == "1"

        key = environment[KEY_VARIABLE]
        assert len(key) >= 40 and key != other["environment"][KEY_VARIABLE]
        assert key not in " ".join(seen["arguments"])
        assert first.headers == {"Authorization": f"Bearer {key}"}

        assert seen["arguments"][:2] == ["serve", str(load.model)]
        assert "HF_HUB_CACHE" not in environment

        assert first.context_cut_to is None
        assert await first.running_requests() == 0
        async with asyncio.timeout(5):
            while opened.versions() != {"rapid": "1.2.4"}:
                await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("how", "expected", "timeout"),
    [
        ("never-ready", "the engine was not ready within 2 s", 2),
        ("too-long", "its model does not have the context length that was asked for", 20),
    ],
)
@run_async
async def test_a_failed_start_gives_a_reason(
    files: Files, cleaned: None, how: str, expected: str, timeout: int
) -> None:
    add_engine(files, how, start_timeout_s=timeout)
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match=expected):
            await opened.new_instance(files.check().names["small"]).start()


@run_async
async def test_one_that_gives_less_context_and_does_not_say_what_it_runs(
    files: Files, cleaned: None
) -> None:
    add_engine(files, "cuts")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        await instance.start()
        assert instance.context_cut_to == 1024
    add_engine(files, "older")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        await instance.start()
        with pytest.raises(EngineError, match="did not say which"):
            await instance.running_requests()


# --- Behind the whole of Berth ---


@pytest.fixture
def engines(files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch) -> FakeOmlx:
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr("berth.loads.SETTLE_S", 0.05)
    (files.root / "omlx.key").write_text("omlx-key\n")
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    add_engine(files)
    add_painter(files)
    return FakeOmlx()


@run_async
async def test_chat_and_a_picture(
    files: Files, engines: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with engines.running(), berth_with(files, engines) as berth:
        body = json.dumps({"model": "chat", "messages": [{"content": "PRIVATE"}]}).encode()
        answer = await berth.call("POST", CHAT, body)
        assert (answer.status, answer.data["model"]) == (200, "chat")
        drawn = await draw(berth)
        assert drawn.status == 200, drawn.data
        assert base64.b64decode(drawn.data["data"][0]["b64_json"]) == b"a picture"
        assert (await edit(berth, "draw", b"PRIVATE")).status == 200
        assert await loaded(berth) == {"small": "rapid", "painter": "pictures"}
        for process in running(files):
            key = process.environ()[KEY_VARIABLE]
            state = await berth.call("GET", "/api/v1/state", headers=OPERATOR)
            assert key not in caplog.text and key not in json.dumps(state.data)
    assert "PRIVATE" not in caplog.text
    assert running(files) == []


@run_async
async def test_the_place_of_a_client_that_leaves_is_kept_until_the_picture_is_made(
    files: Files, engines: FakeOmlx
) -> None:
    """The engine makes it to the end, and Berth must not unload it meanwhile."""
    async with engines.running(), berth_with(files, engines) as berth:
        await draw(berth)
        url = f"http://127.0.0.1:{berth.port}{GENERATE}"

        async def ask() -> None:
            body = {"model": "draw", "wait": 1.5}
            async with berth.session.post(url, json=body, headers=USER) as answer:
                await answer.read()

        dropped = asyncio.create_task(ask())
        await asyncio.sleep(0.4)
        dropped.cancel()
        await asyncio.sleep(0.4)
        assert in_flight(berth) == [1]
        async with asyncio.timeout(5):
            while in_flight(berth) != [0]:
                await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    ("in_the_cache", "expected"),
    [(True, "does not have the commit of this model"), (False, "only with a model in a Hugging")],
)
@run_async
async def test_an_image_model_that_it_cannot_find(
    files: Files, engines: FakeOmlx, in_the_cache: bool, expected: str
) -> None:
    cached = files.models / "hub/models--owner--painter/snapshots" / ("a" * 40)
    other = "hub/models--owner--painter/snapshots/" + "b" * 40 if in_the_cache else "painter"
    shutil.move(cached, files.models / other)
    files.store["models"]["painter"]["files"]["model"] = files.path(other)
    async with engines.running(), berth_with(files, engines) as berth:
        answer = await draw(berth)
        assert answer.error == (502, "load_failed")
        assert expected in answer.message
