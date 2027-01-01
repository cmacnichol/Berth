"""Basalt: its support profile, and a fake one behind the launcher and the whole of Berth. Nothing
here has met a real one."""

import asyncio
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Door
from test_host_config import commented_engine
from test_launcher import free_ports
from test_mlx_serve import get, launcher, loaded, running
from test_omlx import berth_with

from berth import load_runner as load_runner_module
from berth.basalt import PROFILE, build_command, gave_up, option_problem, read_program
from berth.basalt_program import HOME_NAME, KEY_VARIABLE
from berth.forward import new_engine_session
from berth.host_config import BasaltEngine, read_host_config
from berth.instance import EngineError
from berth.problems import ConfigError
from berth.profile import EffectiveProfile

FAKE = Path(__file__).parent / "fake_basalt.py"
SETTINGS = ["task", "parallel", "idle_unload_s", "resident", "memory_gb", "options"]
MIB = 1024 * 1024


def add_engine(files: Files, how: str = "well", ports: int = 3, **changes: Any) -> dict[str, Any]:
    """An engine `basalt` that serves `small` and its workload `chat`. It has room for the model
    with a cache of 1 MiB."""
    first = free_ports(ports)
    engine = {
        "type": "basalt",
        "program": f'"{sys.executable}" "{FAKE}" {how}',
        "options": {"prompt-cache-mb": 1},
        "ports": f"{first}-{first + ports - 1}",
        "formats": ["mlx"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "start_timeout_s": 20,
        **changes,
    }
    files.host["engines"]["basalt"] = engine
    files.host["memory"]["budget_gb"] = 1
    files.store["model_defaults"]["small"] = {"engine": "basalt"}
    return engine


def profile(**changes: object) -> EffectiveProfile:
    settings: dict[str, Any] = {
        "task": "chat",
        "context_length": None,
        "parallel": 2,
        "drafting": False,
        "draft": None,
        "gpu_layers": None,
        "idle_unload_s": 900,
        "keep_loaded": "no",
        "memory_gb": None,
    }
    return EffectiveProfile(**settings | changes)


# --- The command line and the support profile ---


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            "\x1b[33m[warn]\x1b[0m no memory — running in stub mode.\n",
            "Basalt could not load the model",
        ),
        ("Loading model from somewhere\n", ""),
    ],
)
def test_it_says_when_it_goes_on_without_the_model(output: str, expected: str) -> None:
    assert gave_up(output) == expected


def test_the_command_line() -> None:
    model = Path("a folder") / "small --cloud-fallback x"
    given = build_command(
        ["basalt"],
        port=9300,
        model=model,
        profile=profile(),
        engine_options={"prompt-cache-mb": 1},
    )
    assert given == [
        *("basalt", "serve", "--rest", "--host", "127.0.0.1", "--port", "9300"),
        *("--model-path", str(model), "--pin-model", "--session-log", "off"),
        *("--no-default-config", "--no-cloud-fallback", "--no-mtp", "--max-concurrent", "2"),
        *("--prompt-cache-mb", "1"),
    ]


def test_the_options_of_a_profile_come_over_those_of_the_engine() -> None:
    options = (("max-tokens", 4096), ("no-wired-limit", False), ("prompt-cache-mb", 512))
    given = build_command(
        ["basalt"],
        port=1,
        model=Path("m"),
        profile=profile(options=options),
        engine_options={"prompt-cache-mb": 1, "no-wired-limit": True},
    )
    assert given[-4:] == ["--prompt-cache-mb", "512", "--max-tokens", "4096"]
    assert "--no-wired-limit" not in given


def test_only_chat_is_started() -> None:
    with pytest.raises(ValueError, match="does not use Basalt for embeddings"):
        build_command(["basalt"], port=1, model=Path("x"), profile=profile(task="embeddings"))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("prompt-cache-mb", 0),
        ("prompt-cache-mb", 8192),
        ("max-tokens", 2048),
        ("max-tokens", 128_000),
        ("max-tokens", False),
        ("no-wired-limit", True),
        ("no-wired-limit", False),
    ],
)
def test_values_that_are_taken(name: str, value: Any) -> None:
    assert option_problem(name, value) is None


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("prompt-cache-mb", -1, "must be a whole number from 0 to 1073741824"),
        ("prompt-cache-mb", 1.5, "must be a whole number"),
        ("prompt-cache-mb", True, "must be a whole number"),
        ("prompt-cache-mb", "much", "must be a whole number"),
        ("prompt-cache-mb", False, "cannot be left out"),
        ("max-tokens", 100, "from 2048 to 128000"),
        ("no-wired-limit", "yes", "must be true or false"),
    ],
)
def test_values_that_are_refused(name: str, value: Any, expected: str) -> None:
    problem = option_problem(name, value)
    assert problem is not None and expected in problem


@pytest.mark.parametrize(
    "name",
    [
        *("host", "port", "model", "model-path", "config", "api-key", "telemetry-key"),
        *("session-log", "session-log-dir", "prompt-cache-dir", "prompt-cache-disk-mb"),
        *("max-concurrent", "max-queue", "cloud-fallback", "decision-model", "mcp", "compose"),
        *("research-tools", "enable-publish-tools", "allow-origin", "tls-port", "mtp"),
        *("speculative", "experimental-mtp-draft-head", "split-serve", "adapter", "fwem-rank"),
    ],
)
def test_options_that_are_refused_with_a_reason(name: str) -> None:
    problem = option_problem(name, "hunter2")
    assert problem is not None and problem.startswith("is not allowed: ")
    assert "hunter2" not in problem


@pytest.mark.parametrize("name", ["kv-bits", "model-probe", "an-option-of-a-later-version"])
def test_an_option_that_is_not_in_it_cannot_be_given(name: str) -> None:
    assert option_problem(name, True) == "is not an option that Berth offers for basalt"


def test_each_option_says_what_a_form_needs() -> None:
    assert [one.name for one in PROFILE.options] == [
        "prompt-cache-mb",
        "max-tokens",
        "no-wired-limit",
    ]
    for one in PROFILE.options:
        assert one.help and one.when_left_out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "is empty"),
        ("basalt serve", "without a command of Basalt"),
        ("basalt --rest", "must be the program alone"),
        ("basalt {port}", "must be the program alone"),
    ],
)
def test_what_is_no_program(text: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        read_program(text)


# --- The configuration ---


def test_the_cache_is_in_the_size_of_a_load(files: Files) -> None:
    add_engine(files)
    plain = files.check().names["chat"].size
    files.host["engines"]["basalt"]["options"] = {"prompt-cache-mb": 100}
    assert files.check().names["chat"].size.size == plain.size + 99 * MIB
    files.store["workloads"]["chat"]["profile"] = {"options": {"prompt-cache-mb": 200}}
    checked = files.check()
    assert checked.names["chat"].size.size == plain.size + 199 * MIB
    assert checked.names["small"].size.size == plain.size + 99 * MIB


def test_parallel_is_a_load_setting(files: Files) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = {"parallel": 3}
    checked = files.check()
    engine, names = checked.config.engines["basalt"], checked.names
    assert names["chat"].load_key(engine) != names["small"].load_key(engine)


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"context_length": 4096}, "engine basalt does not allow the setting context_length"),
        ({"drafting": True}, "engine basalt does not allow the setting drafting"),
        ({"gpu_layers": 4}, "engine basalt does not allow the setting gpu_layers"),
        ({"task": "embeddings"}, "engine basalt cannot serve the task embeddings"),
        ({"task": "images"}, "engine basalt cannot serve the task images"),
        ({"options": {"session-log": "full"}}, "options.session-log"),
        ({"options": {"prompt-cache-mb": False}}, "cannot be left out"),
    ],
)
def test_what_a_profile_may_not_ask(files: Files, setting: dict[str, Any], expected: str) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = setting
    checked = files.check()
    assert expected in reasons(checked)
    assert "chat" not in checked.names


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"settings": ["context_length"]}, "this engine type has no context_length"),
        ({"settings": ["drafting"]}, "this engine type has no drafting"),
        ({"context_length": {"default": 1, "max": 2}}, "Basalt has no setting for a context"),
        ({"formats": ["gguf"]}, "engines.basalt.formats[0]: input should be 'mlx'"),
        ({"options": None}, "options: must give prompt-cache-mb"),
        ({"options": {"max-tokens": 4096}}, "options: must give prompt-cache-mb"),
        ({"options": {"prompt-cache-mb": False}}, "cannot be left out"),
        (
            {"options": {"prompt-cache-mb": 1, "api-key": "hunter2"}},
            "api-key is not allowed",
        ),
        ({"program": "basalt --api-key hunter2"}, "program: must be the program alone"),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)


def test_the_engine_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("basalt", tmp_path)
    assert isinstance(engine, BasaltEngine)
    assert engine.settings == list(engine.known_settings)


def test_a_model_of_the_catalog(files: Files, catalog: FakeCatalog) -> None:
    add_engine(files)
    files.store["model_defaults"].clear()
    small = catalog.artifacts["small"]
    small.engines = small.suggested = ["basalt"]
    files.cache_inventory(catalog)
    served = files.check().names["chat"]
    assert (served.engine, served.engine_from) == ("basalt", "catalog")
    small.suggested = []  # listed for it only, and the host has one: the default, as for others
    files.cache_inventory(catalog)
    assert files.check().names["chat"].engine == "omlx"
    del files.host["engines"]["basalt"]
    files.cache_inventory(catalog)
    assert files.check().rejected["chat"] == [
        "no engine: the catalog lists it for basalt only, for which the settings have no engine"
    ]


# --- One engine instance ---


@pytest.fixture
def cleaned(files: Files) -> Iterator[None]:
    yield
    left = running(files)
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@run_async
async def test_it_gets_a_home_and_a_key_and_none_of_berths_variables(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = ("BASALT_STRICT_AUTH", "BASALT_MODEL_DIRS", "HF_TOKEN", "HF_ENDPOINT", "OTHER_KEY")
    for name in (*secrets, KEY_VARIABLE, "CFFIXED_USER_HOME"):
        monkeypatch.setenv(name, "very-secret")
    add_engine(files)
    async with launcher(files) as opened:
        first = opened.new_instance(files.check().names["small"])
        second = opened.new_instance(files.check().names["small"])
        await asyncio.gather(first.start(), second.start())
        seen, other = await get(first.url + "/seen"), await get(second.url + "/seen")
        own = str(files.root / "data" / HOME_NAME)
        assert seen["environment"]["CFFIXED_USER_HOME"] == own == seen["environment"]["HOME"]
        assert not set(secrets) & set(seen["environment"])
        assert "very-secret" not in seen["environment"].values()

        key = seen["environment"][KEY_VARIABLE]
        assert len(key) >= 40 and key != other["environment"][KEY_VARIABLE]
        assert key not in " ".join(seen["arguments"])
        assert first.headers == {"Authorization": f"Bearer {key}"}
        assert first.context_cut_to is None
        assert await first.running_requests() == 0

        async with asyncio.timeout(5):
            # Not only what the program says.
            while ("basalt", "0.25.0") not in opened._running_versions.values():
                await asyncio.sleep(0.01)
        async with (
            new_engine_session() as session,
            session.post(first.url + CHAT, json={"model": "x"}) as answer,
        ):
            assert answer.status == 401  # without the key


@pytest.mark.parametrize(
    ("how", "expected", "timeout"),
    [
        ("fails", "the engine ended with exit code 1", 20),
        ("stub", "Basalt could not load the model", 40),
        ("stub-split", "Basalt could not load the model", 40),
        ("stub-chatty", "Basalt could not load the model", 40),
        ("never-ready", "the engine was not ready within 2 s", 2),
    ],
)
@run_async
async def test_a_failed_start_gives_a_reason_without_a_path_or_key(
    files: Files,
    cleaned: None,
    caplog: pytest.LogCaptureFixture,
    how: str,
    expected: str,
    timeout: int,
) -> None:
    caplog.set_level(logging.DEBUG)
    add_engine(files, how, start_timeout_s=timeout)
    began = asyncio.get_running_loop().time()
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        key = instance.headers["Authorization"].split()[1]
        with pytest.raises(EngineError) as failed:
            await instance.start()
    assert asyncio.get_running_loop().time() - began < 15
    assert str(failed.value) == expected
    assert "small-mlx" in caplog.text
    assert key not in caplog.text
    for folder in (files.root, files.models):
        for written in (str(folder), json.dumps(str(folder))[1:-1]):
            assert written not in caplog.text


@run_async
async def test_one_that_does_not_say_is_not_idle(files: Files, cleaned: None) -> None:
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
    return FakeOmlx()


async def post(berth: Door, body: dict[str, Any], headers: dict[str, str] = USER) -> str:
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    async with berth.session.post(url, json=body, headers=headers) as answer:
        text = await answer.text()
        assert answer.status == 200, text
        return text


async def seen_by_engine(files: Files) -> Any:
    process = running(files)[0]  # a venv on Windows starts two
    command = process.cmdline()
    port = command[command.index("--port") + 1]
    return await get(f"http://127.0.0.1:{port}/seen")


@run_async
async def test_a_chat_request_loads_the_model_and_the_next_one_uses_it(
    files: Files, engines: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with engines.running(), berth_with(files, engines) as berth:
        first = json.loads(await post(berth, {"model": "chat"}))
        second = json.loads(await post(berth, {"model": "chat"}))
        assert first["model"] == "chat" and first["choices"] == second["choices"]
        streamed = await post(berth, {"model": "chat", "stream": True})
        assert '"model": "chat"' in streamed and streamed.endswith("data: [DONE]\n\n")

        key = running(files)[0].environ()[KEY_VARIABLE]
        for path in ("/api/v1/state", "/api/v1/entries", "/api/v1/host"):
            said = await berth.call("GET", path, headers=OPERATOR)
            assert said.status == 200 and key not in json.dumps(said.data)
        assert key not in caplog.text

        [load] = (await berth.state())["loads"]
        assert load["engine"] == "basalt"
        berth.loads.unload(load["id"])
        await berth.until_loads_are()
        assert running(files) == []


@run_async
async def test_a_browsers_origin_does_not_reach_it(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        browser = {**USER, "Origin": "https://app.example.lan", "X-Api-Key": "the-clients"}
        await post(berth, {"model": "chat"}, browser)
        seen = await seen_by_engine(files)
        assert (seen["origins"], seen["api_keys"]) == ([None], [None])


@run_async
async def test_an_endpoint_it_does_not_have_loads_nothing(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        url = f"http://127.0.0.1:{berth.port}/v1/completions"
        body = {"model": "chat", "prompt": "x"}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            said = await answer.json()
        assert (answer.status, said["error"]["code"]) == (400, "no_such_endpoint")
        assert await loaded(berth) == {}


@run_async
async def test_two_requests_run_at_once_with_parallel_two(files: Files, engines: FakeOmlx) -> None:
    files.store["workloads"]["chat"]["profile"] = {"parallel": 2}
    async with engines.running(), berth_with(files, engines) as berth:
        asked = {"model": "chat", "wait": 1}
        await asyncio.gather(*(post(berth, asked) for _ in range(3)))  # the third waits in Berth
        assert (await seen_by_engine(files))["most_at_once"] == 2


@run_async
async def test_resident_idle_unload_and_no_text_of_a_request_in_the_log(
    files: Files, engines: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    files.store["model_defaults"]["big"] = {"engine": "basalt", "profile": {"idle_unload_s": 1}}
    files.store["models"]["big"] = {"format": "mlx", "files": {"model": files.path("small-mlx")}}
    async with engines.running(), berth_with(files, engines) as berth:
        await berth.until_loads_are("loaded")  # resident: loaded with no request
        asked = {"model": "big", "messages": [{"role": "user", "content": "PRIVATE-PROMPT"}]}
        await post(berth, asked)
        assert len((await berth.state())["loads"]) == 2
        [left] = await berth.until_loads_are("loaded")  # the idle one went
        assert left["resident"] is True
    assert "PRIVATE-PROMPT" not in caplog.text
    assert running(files) == []  # an orderly stop ends every instance
