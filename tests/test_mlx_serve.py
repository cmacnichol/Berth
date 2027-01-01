"""`mlx-serve`: its support profile and command line, and a fake one behind the launcher and
the whole of Berth. Nothing here has met a real one."""

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import psutil
import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_catalog_serving import again
from test_front_door import CHAT, OPERATOR, USER, Door
from test_hooks import RELEASED, refused, release
from test_hooks import state as state_for_catalog
from test_launcher import FAKE as FAKE_LLAMA_SERVER
from test_launcher import free_ports
from test_management import Manager
from test_omlx import berth_with

from berth import launcher as launcher_module
from berth import load_runner as load_runner_module
from berth import mlx_serve_program
from berth.forward import new_engine_session
from berth.host_config import read_host_config
from berth.instance import EngineError, EngineInstance
from berth.launcher import OneModelLauncher
from berth.mlx_serve import KEY_VARIABLE, PROFILE, build_command, read_program
from berth.mlx_serve_program import HOME_NAME
from berth.problems import ConfigError
from berth.profile import EffectiveProfile

FAKE = Path(__file__).parent / "fake_mlx_serve.py"
SETTINGS = ["task", "context_length", "parallel", "idle_unload_s", "keep_loaded", "memory_gb"]


def add_engine(files: Files, how: str = "well", ports: int = 3, **changes: Any) -> dict[str, Any]:
    """An engine `quick` of this type that serves `small` and its workload `chat`."""
    first = free_ports(ports)
    engine = {
        "type": "mlx-serve",
        "program": f'"{sys.executable}" "{FAKE}" {how}',
        "ports": f"{first}-{first + ports - 1}",
        "formats": ["mlx"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "context_length": {"default": 4096, "max": 32768},
        "start_timeout_s": 20,
        **changes,
    }
    files.host["engines"]["quick"] = engine
    files.store["model_defaults"]["small"] = {"engine": "quick"}
    return engine


# --- The command line ---


def profile(**changes: object) -> EffectiveProfile:
    settings: dict[str, Any] = {
        "task": "chat",
        "context_length": 8192,
        "parallel": 4,
        "drafting": False,
        "draft": None,
        "gpu_layers": None,
        "idle_unload_s": 900,
        "keep_loaded": "no",
        "memory_gb": None,
    }
    return EffectiveProfile(**settings | changes)


def test_the_command_line() -> None:
    model = Path("a folder") / "small --lora x"
    built = build_command(
        ["mlx-serve"],
        port=9300,
        model=model,
        draft=None,
        profile=profile(),
        engine_options={"prefix-cache-mem": "2GB"},
    )
    assert built == [
        *("mlx-serve", "--host", "127.0.0.1", "--port", "9300", "--model", str(model)),
        *("--ctx-size", "8192"),  # of one request, whatever `parallel` is
        *("--log-file", "off"),
        *("--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"),
        *("--no-drafter", "--no-plugins", "--metrics"),
        *("--prefix-cache-mem", "2GB"),
    ]


def test_the_options_of_a_profile_come_over_those_of_the_engine() -> None:
    engine = {"log-level": "warn", "no-mtp": True, "kv-quant": 4}
    options = (("kv-quant", 8), ("no-mtp", False), ("no-pld", True))
    built = build_command(
        ["mlx-serve"],
        port=9300,
        model=Path("m"),
        draft=None,
        profile=profile(options=options),
        engine_options=engine,
    )
    assert built[built.index("--metrics") + 1 :] == [
        *("--log-level", "warn", "--kv-quant", "8", "--no-pld")
    ]


# --- The support profile ---


def test_each_option_says_what_a_form_needs() -> None:
    names = [option.name for option in PROFILE.options]
    assert len(names) == len(set(names))
    for option in PROFILE.options:
        assert option.help and option.when_left_out, option.name
        assert bool(option.choices) == (option.kind == "choice"), option.name
        assert option.name not in PROFILE.refused, option.name


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("log-level", "warn"), ("prefix-cache-mem", "2GB"), ("prefix-cache-mem", "512MB")),
        *(("prefix-cache-mem", 4), ("prefix-cache-entries", 0), ("kv-quant", 8)),
        *(("kv-quant", "off"), ("prefill-chunk", 1024), ("no-mtp", True), ("no-mtp", False)),
        *(("max-tokens", 4096), ("temp", 0), ("temp", 0.7), ("reasoning-budget", -1)),
        *(("no-w8a8", True), ("w8a8", True), ("temp", False)),
    ],
)
def test_values_that_are_taken(name: str, value: Any) -> None:
    assert PROFILE.problem(name, value) is None


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("log-level", "debug", "must be one of error, warn, info"),
        ("log-level", True, "must be one of"),
        ("prefix-cache-mem", "2 TB", "must be a size"),
        ("prefix-cache-mem", True, "must be a size"),
        ("prefix-cache-entries", -1, "must be a whole number, 0 or more"),
        ("prefill-chunk", 1.5, "must be a whole number, 1 or more"),
        ("kv-quant", 6, "must be one of off, 4, 8"),
        ("no-mtp", "yes", "must be true or false"),
        ("max-tokens", True, "must be a whole number"),
        ("temp", 3, "must be a number from 0 to 2"),
        ("temp", "warm", "must be a number"),
    ],
)
def test_values_that_are_refused(name: str, value: Any, expected: str) -> None:
    problem = PROFILE.problem(name, value)
    assert problem is not None and problem.startswith(expected)


@pytest.mark.parametrize(
    "name",
    [
        *("host", "port", "model", "model-dir", "ctx-size", "log-file", "strict-model-ids"),
        "embedding-max-length",
        *("api-key", "api-key-env", "api-key-file", "api-key-strict", "ablation-key-file"),
        *("cache-transfer", "cache-transfer-key-file", "lan-share", "lan-discover", "lan-name"),
        *("dist", "dist-model", "dist-coordinator", "drafter", "no-drafter", "idle-evict-secs"),
        *("prefix-cache-disk", "recall", "recall-dir", "lora", "lora-module", "glp", "glp-alpha"),
    ],
)
def test_options_that_are_refused_with_a_reason(name: str) -> None:
    problem = PROFILE.problem(name, "a-given-value")
    assert problem is not None and problem.startswith("is not allowed: ")
    assert "a-given-value" not in problem


@pytest.mark.parametrize("name", ["max-concurrent", "pld", "an-option-of-a-later-version"])
def test_an_option_that_is_not_in_it_cannot_be_given(name: str) -> None:
    assert PROFILE.problem(name, True) == "is not an option that Berth offers for mlx-serve"


def test_nothing_is_started_for_rerank() -> None:
    wanted = profile(task="rerank")
    with pytest.raises(ValueError, match="has no rerank"):
        build_command(["mlx-serve"], port=1, model=Path("x"), draft=None, profile=wanted)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "is empty"),
        ("mlx-serve --api-key hunter2", "must be the program alone"),
        ("mlx-serve -v", "must be the program alone"),
        ("mlx-serve {model}", "must be the program alone"),
        ("mlx-serve serve", "without a command of mlx-serve"),
    ],
)
def test_what_is_no_program(text: str, expected: str) -> None:
    with pytest.raises(ValueError) as refused:
        read_program(text)
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)


# --- The configuration ---


def test_a_model_for_two_engines(files: Files) -> None:
    """The default for the format decides, unless the model or the workload names the other."""
    add_engine(files)
    del files.store["model_defaults"]["small"]
    checked = files.check()
    assert not checked.problems
    assert checked.names["chat"].engine == "omlx"
    files.store["workloads"]["chat"]["engine"] = "quick"
    checked = files.check()
    assert not checked.problems
    assert (checked.names["chat"].engine, checked.names["small"].engine) == ("quick", "omlx")
    files.store["workloads"]["chat"].pop("engine")
    files.host["models"]["default_engine"]["mlx"] = "quick"
    served = files.check().names["chat"]
    assert (served.engine, served.profile.context_length) == ("quick", 4096)


def test_options_of_a_profile(files: Files) -> None:
    add_engine(files, settings=[*SETTINGS, "options"])
    profile = files.store["workloads"]["chat"]["profile"] = {"options": {"kv-quant": 8}}
    checked = files.check()
    engine, names = checked.config.engines["quick"], checked.names
    assert names["chat"].profile.options == (("kv-quant", 8),)
    assert names["chat"].load_key(engine) != names["small"].load_key(engine)
    # What Berth counts for llama-server's cache of the same name does not concern this engine.
    profile["options"] = {"cache-ram": 4096, "lan-share": "all"}
    said = reasons(files.check())
    assert "options.lan-share (workload chat): is not allowed: it would let other programs" in said
    assert "options.cache-ram (workload chat): is not an option that Berth offers" in said


def test_options_of_the_engine(files: Files) -> None:
    add_engine(files, options={"log-level": "warn", "no-pld": True})
    checked = files.check()
    assert not checked.problems
    assert checked.config.engines["quick"].options == {"log-level": "warn", "no-pld": True}


def test_parallel_is_no_load_setting(files: Files) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = {"parallel": 3}
    checked = files.check()
    engine = checked.config.engines["quick"]
    names = checked.names
    assert names["chat"].load_key(engine) == names["small"].load_key(engine)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"settings": ["gpu_layers"]}, "this engine type has no gpu_layers"),
        ({"formats": ["mlx", "gguf"]}, "engines.quick.formats[1]: input should be 'mlx'"),
        ({"command": "mlx-serve --api-key hunter2"}, "command is no setting of mlx-serve any more"),
        ({"program": "mlx-serve --api-key hunter2"}, "quick.program: must be the program alone"),
        ({"options": {"api-key": "hunter2"}}, "quick.options: api-key is not allowed"),
        ({"options": {"log-level": "debug"}}, "quick.options: log-level must be one of"),
        ({"context_length": None}, "engines.quick.context_length: is required"),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)


@pytest.mark.parametrize("section", ["model_defaults", "workloads"])
@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"task": "images"}, "engine quick cannot serve the task images"),
        ({"task": "rerank"}, "engine quick cannot serve the task rerank"),
        ({"gpu_layers": 4}, "engine quick does not allow the setting gpu_layers"),
        ({"drafting": True}, "engine quick does not allow the setting drafting"),
        ({"draft": "fast"}, "engine quick does not allow the setting draft"),
    ],
)
def test_what_a_profile_may_not_ask(
    files: Files, section: str, setting: dict[str, Any], expected: str
) -> None:
    """Also when the workload inherits it from the model."""
    add_engine(files)
    entry = files.store[section]["small" if section == "model_defaults" else "chat"]
    entry["profile"] = setting
    checked = files.check()
    origin = "default of model small" if section == "model_defaults" else "workload chat"
    assert f"workloads.chat: {expected} ({origin})" in reasons(checked)
    assert "chat" not in checked.names


def test_a_task_the_model_default_sets_for_another_engine(files: Files) -> None:
    add_engine(files)
    files.store["model_defaults"]["small"] = {"profile": {"task": "rerank"}}
    files.store["workloads"]["chat"]["engine"] = "quick"
    checked = files.check()
    assert "small" in checked.names
    said = "engine quick cannot serve the task rerank (default of model small), only chat and "
    assert said + "embeddings" in reasons(checked)


def test_a_model_of_the_catalog(files: Files, catalog: FakeCatalog) -> None:
    """The catalog's `engines` is a hint, so a model it lists for oMLX only can be used here too."""
    add_engine(files)
    files.cache_inventory(catalog)
    checked = files.check()
    assert not checked.problems and not checked.rejected
    chat = checked.names["chat"]
    assert (chat.engine, chat.model) == ("quick", Path(files.path("small-mlx")))
    assert catalog.artifacts["small"].engines == ["omlx"]

    files.store["workloads"]["coding"]["engine"] = "quick"
    files.store["workloads"]["chat"]["profile"] = {"drafting": True}
    said = reasons(files.check())
    assert "engine quick does not serve gguf" in said
    assert "engine quick does not allow the setting drafting" in said


# --- One engine instance ---


def running(files: Files) -> list[psutil.Process]:
    found = []
    psutil.process_iter.cache_clear()
    for process in psutil.process_iter(["cmdline"]):
        if str(files.root) in " ".join(process.info["cmdline"] or []):
            found.append(process)
    return found


@pytest.fixture
def cleaned(files: Files) -> Iterator[None]:
    yield
    left = running(files)
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@asynccontextmanager
async def launcher(files: Files) -> AsyncIterator[OneModelLauncher]:
    checked = files.check()
    assert not checked.problems
    async with (
        new_engine_session() as session,
        OneModelLauncher(checked.config, session) as opened,
    ):
        yield opened


async def get(url: str) -> Any:
    async with new_engine_session() as session, session.get(url) as answer:
        return json.loads(await answer.read())


@run_async
async def test_it_gets_a_home_of_its_own_and_none_of_berths_variables(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = files.root / "account"
    (account / ".mlx-serve").mkdir(parents=True)
    (account / ".mlx-serve" / "plugins.json").write_text('{"enabled": true}')
    monkeypatch.setenv("HOME", str(account))
    monkeypatch.setenv("USERPROFILE", str(account))
    secrets = (
        *("MLX_SERVE_API_KEY", "MLX_SERVE_RAW_DUMP_FILE", "MLXSERVE_LOWMEM", "HF_TOKEN"),
        *("MLX_ENABLE_TF32", "OMLX_ADMIN_KEY"),
    )
    for name in secrets:
        monkeypatch.setenv(name, "very-secret")
    add_engine(files)
    files.add_file("small-mlx/drafter/model.safetensors", 1_000)
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        await instance.start()
        seen = await get(instance.url + "/seen")
        own = files.root / "data" / HOME_NAME
        assert seen["environment"]["HOME"] == str(own)
        assert not set(secrets) & set(seen["environment"])
        assert "very-secret" not in seen["environment"].values()
        assert str(account) not in seen["environment"].values()
        assert seen["home"] == []  # no log file either
        if os.name == "posix":
            assert own.stat().st_mode & 0o777 == 0o700
        assert seen["arguments"][-3:] == ["--no-drafter", "--no-plugins", "--metrics"]
        assert files.path("small-mlx") in seen["arguments"]

        assert instance.context_cut_to is None
        assert instance.model == "small"
        await instance.stop()
        assert running(files) == []

        # What is in it stays: Berth deletes nothing there.
        (own / "kept").write_text("x")
        again = opened.new_instance(files.check().names["small"])
        await again.start()
        assert (own / "kept").exists()


@run_async
async def test_each_instance_has_a_key_of_its_own(
    files: Files, cleaned: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    add_engine(files)
    keys = []
    async with launcher(files) as opened, new_engine_session() as session:
        for _ in range(2):
            instance = opened.new_instance(files.check().names["small"])
            await instance.start()
            seen = await get(instance.url + "/seen")
            keys.append(seen["environment"][KEY_VARIABLE])
            assert len(keys[-1]) >= 32
            assert instance.headers == {"Authorization": f"Bearer {keys[-1]}"}
            assert not [one for one in seen["arguments"] if keys[-1] in one]
            at = seen["arguments"].index("--api-key-env")
            assert seen["arguments"][at + 1 : at + 3] == [KEY_VARIABLE, "--api-key-strict"]
            assert await instance.running_requests() == 0
            for path, status in (("/health", 200), ("/props", 401), ("/metrics.json", 401)):
                async with session.get(instance.url + path) as answer:
                    assert answer.status == status
            async with session.post(instance.url + CHAT, json={"model": "small"}) as answer:
                assert answer.status == 401
            await instance.stop()
    assert keys[0] != keys[1]
    assert not [key for key in keys if key in caplog.text]


@run_async
async def test_a_failed_start_does_not_log_the_key(
    files: Files, cleaned: None, caplog: pytest.LogCaptureFixture
) -> None:
    add_engine(files, "fails")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        with pytest.raises(EngineError):
            await instance.start()
    assert "the key is ..." in caplog.text
    assert instance.headers["Authorization"].split()[1] not in caplog.text


@run_async
async def test_a_failed_start_gives_a_reason_without_a_path(
    files: Files, cleaned: None, caplog: pytest.LogCaptureFixture
) -> None:
    add_engine(files, "fails")
    async with launcher(files) as opened:
        with pytest.raises(EngineError) as failed:
            await opened.new_instance(files.check().names["small"]).start()
    assert str(failed.value) == "the engine ended with exit code 1"
    assert "small-mlx" in caplog.text
    assert f"{HOME_NAME}" in caplog.text
    for folder in (files.root, files.models):
        for written in (str(folder), json.dumps(str(folder))[1:-1]):
            assert written not in caplog.text


@run_async
async def test_it_is_not_used_before_it_says_it_is_ready(files: Files, cleaned: None) -> None:
    """It listens from the start, and answers 503 while it loads the model."""
    add_engine(files, "never-ready", start_timeout_s=2)
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="not ready within 2 s"):
            await opened.new_instance(files.check().names["small"]).start()


async def ask_slowly(instance: EngineInstance, wait: float) -> None:
    body = {"model": "x", "wait": wait}
    url = instance.url + CHAT
    async with (
        new_engine_session() as session,
        session.post(url, json=body, headers=instance.headers) as answer,
    ):
        await answer.read()


@run_async
async def test_which_requests_it_is_working_on(files: Files, cleaned: None) -> None:
    """The engine's own number is old for a while: it says idle when it is not, and the reverse.
    One of the two waits in the engine's queue, which it counts apart."""
    add_engine(files)
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        await instance.start()
        assert await instance.running_requests() == 0
        two = [asyncio.create_task(ask_slowly(instance, 1.5)) for _ in range(2)]
        await asyncio.sleep(0.1)
        assert await instance.running_requests() == 2
        await asyncio.gather(*two)
        assert await instance.running_requests() == 0


@pytest.mark.parametrize(
    ("how", "said"), [("frozen", "does not count"), ("ended", "did not say which")]
)
@run_async
async def test_one_that_does_not_say_is_not_idle(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch, how: str, said: str
) -> None:
    if how == "frozen":
        monkeypatch.setattr(mlx_serve_program, "COUNT_TIMEOUT_S", 1.0)
    add_engine(files, "frozen" if how == "frozen" else "well")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["small"])
        await instance.start()
        if how == "ended":
            await instance.stop()
        with pytest.raises(EngineError, match=said):
            await instance.running_requests()


@pytest.mark.parametrize(("asked", "cut_to"), [(32768, 16384), (16384, None)])
@run_async
async def test_a_context_the_engine_cuts(
    files: Files,
    engines: FakeOmlx,
    caplog: pytest.LogCaptureFixture,
    asked: int,
    cut_to: int | None,
) -> None:
    files.store["model_defaults"]["small"]["profile"] = {"context_length": asked}
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        await chat(berth, "chat")
        state = (await berth.call("GET", "/api/v1/state", headers=OPERATOR)).data
        [load] = state["loads"]
        assert (load["context_length"], load["context_cut_to"]) == (asked, cut_to)
    said = [one.getMessage() for one in caplog.records if "context" in one.getMessage()]
    assert len(said) == (cut_to is not None)


@run_async
async def test_a_home_that_cannot_be_made(files: Files, cleaned: None) -> None:
    add_engine(files, ports=1)
    (files.root / "data" / HOME_NAME).write_text("a file")
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="the data folder cannot be written"):
            await opened.new_instance(files.check().names["small"]).start()
        (files.root / "data" / HOME_NAME).unlink()
        await opened.new_instance(files.check().names["small"]).start()  # the port is free again


@pytest.mark.skipif(sys.platform == "win32", reason="Windows ends a process at once")
@run_async
async def test_one_that_does_not_stop_is_killed(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 0.3)
    add_engine(files, "stubborn")
    async with launcher(files) as opened:
        await opened.new_instance(files.check().names["small"]).start()
    assert running(files) == []


# --- Behind the whole of Berth ---


@pytest.fixture
def engines(files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch) -> FakeOmlx:
    """`coder` on `llama-server` and `small` on `mlx-serve` share 5 GB; `other` is on oMLX."""
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr("berth.loads.SETTLE_S", 0.05)
    (files.root / "omlx.key").write_text("omlx-key\n")
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    add_engine(files)
    llama = files.host["engines"]["llama"]
    first = free_ports(3)
    llama |= {
        "ports": f"{first}-{first + 2}",
        "program": f'"{sys.executable}" "{FAKE_LLAMA_SERVER}" well',
    }
    files.host["memory"]["budget_gb"] = 8
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    files.host["drain_after_s"] = 0
    for name in ("config.json", "model.safetensors"):
        files.add_file(f"other-mlx/{name}", 1_000)
    files.store["models"]["other"] = {
        "format": "mlx",
        "files": {"model": files.path("other-mlx")},
    }
    sizes(files, 2)
    omlx = FakeOmlx()
    omlx.put(files.path("other-mlx"))
    return omlx


def sizes(files: Files, gb: float) -> None:
    given = {"profile": {"memory_gb": gb}}
    files.store["model_defaults"] = {
        "coder": given,
        "small": {"engine": "quick", **given},
        "other": given,
    }


async def loaded(berth: Door) -> dict[str, str]:
    state = (await berth.call("GET", "/api/v1/state", headers=OPERATOR)).data
    return {load["alias"]: load["engine"] for load in state["loads"] if load["phase"] == "loaded"}


async def chat(berth: Door, name: str, **more: Any) -> Any:
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    async with berth.session.post(url, json={"model": name, **more}, headers=USER) as answer:
        text = await answer.text()
        assert answer.status == 200, text
        return json.loads(text)


@run_async
async def test_three_engines_answer_at_the_same_time(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        first = await asyncio.gather(
            chat(berth, "coding"), chat(berth, "chat", wait=0.5), chat(berth, "other")
        )
        assert first[1]["model"] == "chat"  # the name the client asked for
        assert await loaded(berth) == {"coder": "llama", "small": "quick", "other": "omlx"}
        second = await chat(berth, "chat")
        assert second["choices"] == first[1]["choices"]  # the same process
        slow = asyncio.create_task(chat(berth, "chat", wait=1))
        await asyncio.sleep(0.1)
        await asyncio.gather(chat(berth, "coding"), chat(berth, "other"))
        assert not slow.done()
        await slow


@run_async
async def test_llama_server_and_mlx_serve_make_room_for_each_other(
    files: Files, engines: FakeOmlx
) -> None:
    sizes(files, 3)  # one of them fits in the 5 GB beside oMLX's pool
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "other")
        for name, there in (("coding", "coder"), ("chat", "small"), ("coding", "coder")):
            await chat(berth, name)
            engine = "llama" if there == "coder" else "quick"
            assert await loaded(berth) == {there: engine, "other": "omlx"}


@run_async
async def test_a_busy_one_is_drained_and_finishes_its_answer(
    files: Files, engines: FakeOmlx
) -> None:
    sizes(files, 3)
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        running_one = asyncio.create_task(chat(berth, "chat", wait=0.8))
        await asyncio.sleep(0.2)
        await chat(berth, "coding")  # waits for the answer to end
        assert running_one.done()
        await running_one
        assert await loaded(berth) == {"coder": "llama"}


@run_async
async def test_streaming_queueing_and_unloading(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        body = {"model": "chat", "stream": True, "wait": 0.5}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            events = [await answer.content.readuntil(b"\n\n")]
            assert b'"role":"assistant"' in events[0]
            assert b'"model":"chat"' in events[0]
            # `parallel` is 1, so this one queues in Berth.
            waiting = asyncio.create_task(chat(berth, "small"))
            await asyncio.sleep(0.2)
            [load] = berth.loads.state().loads
            assert (load.in_flight, load.queued) == (1, 1)
            events += (await answer.content.read()).split(b"\n\n")
            assert events[-2] == b"data: [DONE]"
        await waiting
        # The stream says how many tokens it took, and the other answer does not.
        [row] = await berth.usage("engine")
        assert (row["engine"], row["answered"], row["tokens_unknown"]) == ("quick", 2, 1)
        assert (row["input_tokens"], row["cached_tokens"], row["output_tokens"]) == (10, 4, 3)

        unload = f"/api/v1/loads/{load.id}/unload"
        assert (await berth.call("POST", unload, headers=OPERATOR)).status == 202
        async with asyncio.timeout(5):
            while berth.loads.state().loads:
                await asyncio.sleep(0.02)
        assert running(files) == []


@run_async
async def test_a_resident_one_is_loaded_at_the_start_and_an_idle_one_is_unloaded(
    files: Files, engines: FakeOmlx
) -> None:
    files.store["model_defaults"]["small"]["profile"] = {"memory_gb": 2, "idle_unload_s": 1}
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        async with asyncio.timeout(5):
            while await loaded(berth):
                await asyncio.sleep(0.05)
    files.store["model_defaults"]["small"]["profile"]["resident"] = True
    async with engines.running(), berth_with(files, engines) as berth:
        async with asyncio.timeout(10):
            while not await loaded(berth):
                await asyncio.sleep(0.05)
        await asyncio.sleep(1.2)
        assert await loaded(berth) == {"small": "quick"}


def in_flight(berth: Door) -> list[int]:
    return [load.in_flight for load in berth.loads.state().loads]


@run_async
async def test_a_streamed_answer_the_client_leaves(files: Files, engines: FakeOmlx) -> None:
    """One that has begun gives its place back at once."""
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        body = {"model": "chat", "stream": True}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            await answer.content.readuntil(b"\n\n")
            assert b'"content":"0"' in await answer.content.readuntil(b"\n\n")
        await asyncio.sleep(0.3)
        assert in_flight(berth) == [0]


@pytest.mark.parametrize("stream", [False, True])
@run_async
async def test_a_dropped_request_keeps_its_place_until_the_engine_is_done(
    files: Files, engines: FakeOmlx, stream: bool
) -> None:
    """Also a streamed one whose answer has not begun. Nothing is evicted for another model
    before."""
    sizes(files, 3)  # one of them fits in the 5 GB beside oMLX's pool
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        body = {"model": "chat", "stream": stream, "wait": 2}

        async def ask() -> None:
            async with berth.session.post(url, json=body, headers=USER) as answer:
                await answer.read()

        dropped = asyncio.create_task(ask())
        await asyncio.sleep(0.2)
        dropped.cancel()
        other = asyncio.create_task(chat(berth, "coding"))
        await asyncio.sleep(1.2)  # the engine has counted more than once
        assert not other.done()
        assert await loaded(berth) == {"small": "quick"}
        await asyncio.wait_for(other, 10)
        assert await loaded(berth) == {"coder": "llama"}


@run_async
async def test_the_place_of_a_dropped_request_is_free_again(
    files: Files, engines: FakeOmlx
) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        first = await chat(berth, "chat")
        dropped = asyncio.create_task(chat(berth, "chat", wait=0.5))
        await asyncio.sleep(0.2)
        dropped.cancel()
        await asyncio.sleep(0.1)
        assert in_flight(berth) == [1]
        again = await asyncio.wait_for(chat(berth, "chat"), 10)
        assert again["choices"] == first["choices"]  # the same process
        assert in_flight(berth) == [0]


@run_async
async def test_the_management_api_knows_what_it_can_do(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data
        [quick] = [one for one in host["engines"] if one["name"] == "quick"]
        assert quick == {
            "name": "quick",
            "formats": ["mlx"],
            "settings": SETTINGS,
            "tasks": ["chat", "embeddings"],
            "context_length": {"default": 4096, "max": 32768},
            "support_options": [
                asdict(one) | {"choices": list(one.choices)} for one in PROFILE.options
            ],
        }
        assert HOME_NAME not in json.dumps(host)

        manager = Manager(berth)

        async def save(settings: dict[str, Any]) -> Any:
            body = {"alias": "small", "engine": "quick", "profile": settings}
            return await manager.edit("PUT", "workloads/new", body)

        for unknown in ({"task": "rerank"}, {"gpu_layers": 1}, {"drafting": True}):
            answer = await save(unknown)
            assert answer.status == 422, answer.data
        assert "drafting" in json.dumps(answer.data)
        saved = await save({"context_length": 1024, "parallel": 2})
        assert saved.status == 200, saved.data
        await chat(berth, "new")


# --- With the catalog source ---


@pytest.fixture
def prepared(files: Files, engines: FakeOmlx) -> FakeCatalog:
    """The catalog has `small` for `mlx-serve` and `other` for oMLX, neither on the tier yet."""
    fake = FakeCatalog(files.models)
    more = {"format": "mlx", "bytes": 1_000, "on_tier": False, "engines": ["omlx"]}
    fake.put("small", "small-mlx", **more)
    fake.put("other", "other-mlx", **more)
    fake.retry_after_s = 0
    files.use_catalog(fake)
    files.cache_inventory(fake)
    files.store["workloads"] = {"chat": {"alias": "small"}, "rest": {"alias": "other"}}
    del files.store["model_defaults"]["coder"]
    return fake


@asynccontextmanager
async def with_catalog(files: Files, omlx: FakeOmlx, catalog: FakeCatalog) -> AsyncIterator[Door]:
    async with catalog.running(), omlx.running():
        files.host["catalog"]["url"] = catalog.url
        async with berth_with(files, omlx) as berth:
            yield berth


@run_async
async def test_a_model_of_the_catalog_from_prepare_to_release(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    async with with_catalog(files, engines, prepared) as berth:
        asked = asyncio.create_task(chat(berth, "chat", wait=0.6))
        await berth.until_loads_are("preparing")
        assert (await state_for_catalog(berth))["loading"] == []
        for one in prepared.artifacts.values():
            one.on_tier = True
        await berth.until_loads_are("loaded")
        while in_flight(berth) != [1]:
            await asyncio.sleep(0.01)
        assert await release(berth, "small") == refused("small has a request in flight")
        await asked

        await chat(berth, "rest")
        data = await state_for_catalog(berth)
        [quick] = [engine for engine in data["engines"] if engine["name"] == "quick"]
        assert (quick["type"], quick["others"]) == ("mlx-serve", [])
        [small] = [load for load in data["loaded"] if load["alias"] == "small"]
        assert (small["engine"], small["names"]) == ("quick", ["small", "chat"])
        assert small["revision"] == prepared.artifacts["small"].revision
        assert {"name": "chat", "alias": "small", "draft": None, "engine": "quick"} in data[
            "workloads"
        ]

        # The answer comes once the process, which had the files open, is gone.
        assert running(files)
        assert await release(berth, "small") == RELEASED
        assert running(files) == []
        assert await loaded(berth) == {"other": "omlx"}


@run_async
async def test_a_changed_suggestion_counts_once_the_model_is_unloaded(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    del files.store["model_defaults"]["small"]
    small = prepared.artifacts["small"]
    for one in prepared.artifacts.values():
        one.on_tier = True
    engines.put(files.path("small-mlx"))

    async def served(berth: Door) -> tuple[str, str, str | None]:
        data = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert data["workloads"]["chat"]["reasons"] == []
        what = data["workloads"]["chat"]["served"]
        return what["engine"], what["engine_from"], what["next_engine"]

    async with with_catalog(files, engines, prepared) as berth:
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "omlx"}
        small.engines, small.suggested = ["mlx-serve", "omlx"], ["mlx-serve"]
        await again(berth)
        assert await served(berth) == ("omlx", "host", "quick")
        await chat(berth, "chat")
        await chat(berth, "small")
        assert await loaded(berth) == {"small": "omlx"}

        # An edit of another entry changes nothing for it either.
        saved = await Manager(berth).edit("PUT", "workloads/more", {"alias": "other"})
        assert saved.status == 200, saved.data
        assert await served(berth) == ("omlx", "host", "quick")

        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        await again(berth)  # the catalog's list is the same as before
        assert await served(berth) == ("quick", "catalog", None)
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "quick"}


@run_async
async def test_a_loaded_model_answers_after_the_user_rules_its_engine_out(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    """Until it is unloaded. Then it is unavailable, although the catalog lists oMLX for it."""
    del files.store["model_defaults"]["small"]
    files.host["models"]["default_engine"]["mlx"] = "quick"
    small = prepared.artifacts["small"]
    small.on_tier = True

    async def entries(berth: Door) -> Any:
        return (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data

    async with with_catalog(files, engines, prepared) as berth:
        first = await chat(berth, "chat")
        started = {process.pid for process in running(files)}
        small.engines, small.ruled_out = ["omlx"], ["mlx-serve"]
        await again(berth)
        data = await entries(berth)
        assert data["workloads"]["chat"]["served"]["engine"] == "quick"
        [reason] = data["workloads"]["chat"]["reasons"]
        assert "mlx-serve" in reason and "in the catalog" in reason
        assert data["models"]["small"]["incompatible_engines"] == ["mlx-serve"]
        assert set(data["models"]["small"]["engine_by_default"].values()) == {None}
        for name in ("chat", "small"):
            assert (await chat(berth, name))["choices"] == first["choices"]
        assert {process.pid for process in running(files)} == started

        [load] = (await berth.state())["loads"]
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        await again(berth)  # the catalog's list is the same as before
        answer = await berth.chat("chat")
        assert answer.error == (503, "model_unavailable")
        assert "its type mlx-serve is set to Denied" in answer.message
        assert (await entries(berth))["workloads"]["chat"]["served"] is None
        told = {one["name"]: one["engine"] for one in (await state_for_catalog(berth))["workloads"]}
        assert told["chat"] is None
        assert running(files) == []


@run_async
async def test_an_engine_named_in_berth_counts_at_once(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    """Unlike a suggestion, which waits for the unload."""
    del files.store["model_defaults"]["small"]
    for one in prepared.artifacts.values():
        one.on_tier = True
    engines.put(files.path("small-mlx"))
    async with with_catalog(files, engines, prepared) as berth:
        await chat(berth, "chat")
        prepared.artifacts["small"].suggested = ["mlx-serve"]
        await again(berth)
        body = {"alias": "small", "engine": "quick"}
        saved = await Manager(berth).edit("PUT", "workloads/chat", body)
        what = saved.data["workloads"]["chat"]["served"]
        assert (what["engine"], what["engine_from"]) == ("quick", "workload")
        await chat(berth, "chat")
        assert (await loaded(berth))["small"] == "quick"


@run_async
async def test_it_loads_from_the_last_inventory_while_the_catalog_is_down(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["small"].on_tier = True
    files.cache_inventory(prepared)
    prepared.service_is_down = True
    async with with_catalog(files, engines, prepared) as berth:
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "quick"}


@run_async
async def test_a_resident_one_of_the_catalog_is_not_released(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    prepared.artifacts["small"].on_tier = True
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    async with with_catalog(files, engines, prepared) as berth:
        await berth.until_loads_are("loaded")
        assert await release(berth, "small") == refused("small is resident")


@run_async
async def test_a_model_that_comes_later_unloads_nothing(
    files: Files, engines: FakeOmlx, prepared: FakeCatalog
) -> None:
    """The engine gets the path, so nothing has to look for new models first."""
    for one in prepared.artifacts.values():
        one.on_tier = True
    more = {"format": "mlx", "bytes": 1_000, "engines": ["omlx"]}
    async with with_catalog(files, engines, prepared) as berth:
        first = await chat(berth, "chat")
        before = {load["id"] for load in (await state_for_catalog(berth))["loaded"]}
        for name in ("config.json", "model.safetensors"):
            files.add_file(f"new/build-4bit/{name}", 1_000)
        prepared.put("new", "new/build-4bit", **more)
        await again(berth)
        manager = Manager(berth)
        body = {"alias": "new", "engine": "quick", "profile": {"memory_gb": 2}}
        saved = await manager.edit("PUT", "workloads/later", body)
        assert saved.status == 200, saved.data
        await chat(berth, "later")
        assert before < {load["id"] for load in (await state_for_catalog(berth))["loaded"]}
        assert (await chat(berth, "chat"))["choices"] == first["choices"]  # the same process
