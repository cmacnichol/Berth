"""Splash: its support profile and command line, and a fake one behind the launcher and the whole
of Berth. Nothing here has met a real one."""

import asyncio
import contextlib
import json
import logging
import os
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import psutil
import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER
from test_host_config import EXAMPLE, read_example
from test_launcher import FAKE as FAKE_LLAMA_SERVER
from test_launcher import free_ports
from test_mlx_serve import chat, cleaned, get, launcher, loaded, running  # noqa: F401  fixtures
from test_omlx import berth_with

from berth import load_runner as load_runner_module
from berth import splash_program
from berth.host_config import SplashEngine, read_host_config
from berth.instance import EngineError
from berth.problems import ConfigError
from berth.profile import EffectiveProfile, EngineProfile
from berth.resolve import named_draft, with_files, with_recorded_draft
from berth.splash import (
    MODEL_NAME,
    PERSISTENT_STOP_TIMEOUT_S,
    PROFILE,
    build_command,
    failure_note,
    read_program,
)
from berth.splash_program import CACHE_NAME, HOME_NAME, KEY_VARIABLE
from berth.units import gb_to_bytes
from berth.workloads_file import ModelDefault, Workload

FAKE = Path(__file__).parent / "fake_splash.py"
SETTINGS = [
    *("task", "context_length", "parallel", "drafting", "idle_unload_s", "keep_loaded"),
    *("memory_gb", "prompt_cache", "options"),
]


def add_engine(files: Files, how: str = "well", ports: int = 3, **changes: Any) -> dict[str, Any]:
    """An engine `fast` of this type that serves `small` and its workload `chat`, with a draft."""
    first = free_ports(ports)
    engine = {
        "type": "splash",
        "program": f'"{sys.executable}" "{FAKE}" {how}',
        "ports": f"{first}-{first + ports - 1}",
        "formats": ["gguf", "mlx"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "context_length": {"default": 4096, "max": 32768},
        "start_timeout_s": 20,
        "overhead_gb": 0,  # the default is more than these tests have memory for
        **changes,
    }
    files.host["engines"]["fast"] = engine
    files.add_file("small-draft/config.json", 0)
    files.add_file("small-draft/model.safetensors", 500)
    if "small" in files.store["models"]:  # none with the catalog source
        files.store["models"]["small"]["drafts"] = {"small-draft": files.path("small-draft")}
    files.store["model_defaults"]["small"] = {"engine": "fast", "profile": {}}
    return engine


# --- The command line ---


def profile(**changes: object) -> EffectiveProfile:
    settings: dict[str, Any] = {
        "task": "chat",
        "context_length": 8192,
        "parallel": 3,
        "drafting": True,
        "draft": None,
        "gpu_layers": None,
        "idle_unload_s": 900,
        "keep_loaded": "no",
        "memory_gb": None,
    }
    return EffectiveProfile(**settings | changes)


def test_the_command_line() -> None:
    model, draft = Path("a folder") / "small --lora x", Path("draft")
    built = build_command(
        ["splash"],
        port=9300,
        model=model,
        projector=Path("eyes.gguf"),
        draft=draft,
        max_memory=5_000_000_000,
        profile=profile(),
    )
    assert built == [
        *("splash", "serve", "--host", "127.0.0.1", "--port", "9300", "--model", MODEL_NAME),
        *("--model-dir", str(model), "--draft-model", str(draft), "--mmproj", "eyes.gguf"),
        *("--offline", "--no-webui", "--allowed-origin", "*"),
        *("--max-context", "8192", "--max-concurrent-requests", "3"),
        *("--max-memory", "5000000000"),
        *("--max-cache-disk", "0", "--idle-release", "off"),
    ]


def test_without_a_context_length_it_is_given_none() -> None:
    built = build_command(
        ["splash"],
        port=1,
        model=Path("m"),
        projector=None,
        draft=Path("d"),
        max_memory=1,
        profile=profile(context_length=None),
    )
    assert "--max-context" not in built


@pytest.mark.parametrize(
    ("changes", "draft", "said"),
    [({"task": "embeddings"}, Path("d"), "chat only"), ({}, None, "needs a draft")],
)
def test_nothing_is_started_without_what_it_needs(
    changes: dict[str, Any], draft: Path | None, said: str
) -> None:
    with pytest.raises(ValueError, match=said):
        build_command(
            ["splash"],
            port=1,
            model=Path("m"),
            projector=None,
            draft=draft,
            max_memory=1,
            profile=profile(**changes),
        )


@pytest.mark.parametrize(
    "text",
    [
        "splash serve",
        "splash opencode",
        "splash --port 1",
        "splash --api-key hunter2",
        "splash {port}",
        "",
    ],
)
def test_the_program_is_given_alone(text: str) -> None:
    with pytest.raises(ValueError) as refused:
        read_program(text)
    assert "hunter2" not in str(refused.value)


def test_the_program_may_be_run_by_another() -> None:
    assert read_program('"/a b/python" /x/launcher.py') == ("/a b/python", "/x/launcher.py")


# --- The support profile ---


@pytest.mark.parametrize(
    "name",
    [
        *("host", "port", "model", "model-dir", "draft-model", "draft-revision", "mmproj"),
        *("revision", "api-key", "allowed-host", "allowed-origin", "no-webui", "offline"),
        *("max-memory", "max-context", "max-concurrent-requests"),
        *("idle-release", "max-cache-disk", "max-cache-disk-writes", "persistent-cache"),
        *("cache-dir", "lora", "loop-adapter", "served-model-name"),
    ],
)
def test_options_that_are_refused_with_a_reason(name: str) -> None:
    problem = PROFILE.problem(name, "a-given-value")
    assert problem is not None and problem.startswith("is not allowed: ")
    assert "a-given-value" not in problem


@pytest.mark.parametrize(
    "name", ["max-request-size", "shutdown-timeout", "an-option-of-a-later-version"]
)
def test_an_option_that_is_not_offered(name: str) -> None:
    assert PROFILE.problem(name, 4) == "is not an option that Berth offers for splash"


def test_every_option_is_explained() -> None:
    for option in PROFILE.options:
        assert option.help and option.when_left_out
        assert PROFILE.problem(option.name, False) is None
        assert option.name not in PROFILE.refused


def test_options_reach_the_command_line() -> None:
    built = build_command(
        ["splash"],
        port=1,
        model=Path("m"),
        projector=Path("eyes.gguf"),
        draft=Path("d"),
        max_memory=1,
        profile=profile(options=(("gpu-share", 60), ("language-only", True))),
        engine_options={"gpu-share": 80, "kv-format": "bf16", "disable-ane": False},
    )
    assert built[-5:] == ["--gpu-share", "60", "--kv-format", "bf16", "--language-only"]
    assert "--mmproj" not in built


# --- The configuration ---


def test_the_engine_in_the_example_is_valid(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    block = text.partition("  # splash:\n")[2].partition("\n\n")[0]
    lines = ["splash:", *(line.removeprefix("  # ") for line in block.splitlines())]
    whole = tmp_path / "whole.yml"
    whole.write_text(text + "".join(f"  {line}\n" for line in lines), encoding="utf-8")
    engine = read_example(whole, tmp_path).engines["splash"]
    assert isinstance(engine, SplashEngine)
    assert engine.settings == list(engine.known_settings)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"settings": ["gpu_layers", "drafting"]}, "this engine type has no gpu_layers"),
        ({"context_length": {}}, "context_length.default: is required"),
        ({"program": "splash serve --api-key hunter2"}, "fast.program: must be the program alone"),
        ({"command": "splash serve --api-key hunter2"}, "fast.command"),
        ({"options": {"max-cache-disk": "1G"}}, "max-cache-disk is not allowed"),
        ({"options": {"queue-size": 4}}, "queue-size is not allowed"),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], expected: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)
    assert "hunter2" not in str(refused.value)


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({"task": "embeddings"}, "engine fast cannot serve the task embeddings"),
        ({"task": "rerank"}, "engine fast cannot serve the task rerank"),
        ({"gpu_layers": 4}, "engine fast does not allow the setting gpu_layers"),
        ({"drafting": False}, "drafting is off, and Splash always drafts"),
        ({"parallel": 65}, "Splash takes at most 64"),
        ({"draft": "other"}, "the model has no draft other"),
        ({"options": {"gpu-share": 4}}, "must be a whole number from 50 to 100"),
    ],
)
def test_what_a_profile_may_not_ask(files: Files, setting: dict[str, Any], expected: str) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = setting
    checked = files.check()
    assert expected in reasons(checked)
    assert ("Qwen4-35B-A3B (draft" in reasons(checked)) is ("draft" in expected)
    assert "chat" not in checked.names


@pytest.mark.parametrize("settings", [SETTINGS, ["task", "parallel"]])
def test_drafting_is_on_without_being_asked_for(files: Files, settings: list[str]) -> None:
    add_engine(files, settings=settings)
    served = files.check().names["chat"]
    assert served.profile.drafting
    assert served.draft is not None and served.draft.alias == "small-draft"


def test_a_name_has_to_say_which_of_several_drafts(files: Files) -> None:
    add_engine(files)
    files.store["models"]["small"]["drafts"]["other"] = files.path("small-draft")
    assert "the model has several drafts" in reasons(files.check())
    files.store["workloads"]["chat"]["profile"] = {"draft": "other"}
    files.store["model_defaults"]["small"]["profile"] = {"draft": "small-draft"}
    served = files.check().names["chat"]
    assert served.draft is not None and served.draft.alias == "other"


def test_a_name_without_a_draft_is_refused(files: Files) -> None:
    add_engine(files)
    del files.store["models"]["small"]["drafts"]
    assert "the model has no draft" in reasons(files.check())


def test_the_only_draft_is_written_into_a_saved_entry(files: Files) -> None:
    add_engine(files)
    checked = files.check()
    for entry in (Workload(alias="small"), ModelDefault(engine="fast")):
        assert with_recorded_draft(checked, "small", entry).profile.draft == "small-draft"
        off = entry.model_copy(update={"profile": EngineProfile(drafting=False)})
        assert with_recorded_draft(checked, "small", off).profile.draft is None


def test_the_named_draft_of_a_name_that_cannot_be_served(files: Files) -> None:
    add_engine(files)
    files.store["workloads"]["chat"]["profile"] = {"parallel": 65, "draft": "small-draft"}
    checked = files.check()
    assert "chat" not in checked.names
    assert named_draft(checked, checked.file.workloads["chat"]) == "small-draft"


def test_both_formats_take_a_folder_as_the_draft(files: Files) -> None:
    add_engine(files)
    files.store["models"]["coder"]["drafts"] = {"coder-draft": files.path("small-draft")}
    files.store["model_defaults"]["coder"] = {"engine": "fast"}
    checked = files.check()
    assert not checked.problems
    coding, chat = checked.names["coding"], checked.names["chat"]
    assert (coding.format, chat.format) == ("gguf", "mlx")
    assert coding.draft is not None and coding.draft.path == Path(files.path("small-draft"))
    # The full size of the files, with the engine's factor.
    assert coding.size.size == (1_000_000 + 500) * 12 // 10
    engine = checked.config.engines["fast"]
    wider = replace(chat, profile=replace(chat.profile, parallel=2))
    longer = replace(chat, profile=replace(chat.profile, context_length=1024))
    assert len({load.load_key(engine) for load in (chat, wider, longer)}) == 3


def test_a_gguf_draft_is_refused(files: Files) -> None:
    add_engine(files)
    files.store["models"]["coder"]["drafts"] = {"d": files.path("draft.gguf")}
    files.store["model_defaults"]["coder"] = {"engine": "fast", "profile": {"drafting": True}}
    assert "draft.gguf is not a folder" in reasons(files.check())


def with_the_catalog(files: Files, catalog: FakeCatalog) -> None:
    catalog.put("small", "small-mlx", format="mlx", bytes=500_000, engines=["omlx"])
    catalog.put("coder", "coder.gguf", engines=["llama-server"])
    catalog.put("small-draft", "small-draft", format="mlx", bytes=500, engines=["splash"])
    catalog.artifacts["small"].drafts = ["small-draft"]
    catalog.artifacts["coder"].drafts = ["small-draft"]
    files.use_catalog(catalog)
    files.store["model_defaults"] = {}
    for alias in ("small", "coder"):
        catalog.artifacts[alias].suggested = ["splash"]
        files.store["model_defaults"][alias] = {"profile": {"drafting": True}}
    files.cache_inventory(catalog)


def test_a_suggestion_of_the_catalog_picks_it(files: Files, catalog: FakeCatalog) -> None:
    add_engine(files)
    with_the_catalog(files, catalog)
    checked = files.check()
    assert not checked.problems and not checked.rejected
    for name in ("chat", "coding"):
        load = checked.names[name]
        assert load.engine == "fast"
        assert load.draft is not None and load.draft.alias == "small-draft"


def test_the_draft_the_catalog_prepares_is_a_folder_also_for_gguf(
    files: Files, catalog: FakeCatalog
) -> None:
    add_engine(files)
    with_the_catalog(files, catalog)
    load = files.check().names["coding"]
    paths = {"model": files.models / "coder.gguf", "draft": files.models / "small-draft"}
    assert load.format == "gguf"
    assert with_files(load, paths).draft is not None
    with pytest.raises(ValueError, match="not one of a mlx model"):
        with_files(load, paths | {"draft": files.models / "draft.gguf"})


@pytest.mark.parametrize("has_engine", [True, False])
def test_a_model_for_splash_only(files: Files, catalog: FakeCatalog, has_engine: bool) -> None:
    add_engine(files)
    with_the_catalog(files, catalog)
    if not has_engine:
        del files.host["engines"]["fast"]
    catalog.artifacts["small"].engines = ["splash"]
    catalog.artifacts["small"].suggested = []
    files.store["model_defaults"] = {}
    files.cache_inventory(catalog)
    said = reasons(files.check())
    wanted = "lists it for splash only, for which the settings have no engine"
    assert (wanted in said) is not has_engine


# --- One engine instance ---


@run_async
async def test_a_key_of_its_own_and_none_of_berths_variables(
    files: Files,
    cleaned: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, "berth")
    secrets = ("SPLASH_API_KEY", "SPLASH_DATA_DIR", "SPLASH_CRASH_TRACE", "HF_TOKEN", "HF_HOME")
    for name in secrets:
        monkeypatch.setenv(name, "very-secret")
    add_engine(files)
    keys = []
    async with launcher(files) as opened:
        for _ in range(2):
            instance = opened.new_instance(files.check().names["chat"])
            await instance.start()
            seen = await get(instance.url + "/seen")
            key = seen["environment"][KEY_VARIABLE]
            keys.append(key)
            assert len(key) >= 32
            assert instance.headers == {"Authorization": f"Bearer {key}"}
            assert not [one for one in seen["arguments"] if key in one]
            assert "very-secret" not in seen["environment"].values()
            assert not (set(secrets) - {KEY_VARIABLE}) & set(seen["environment"])
            own = files.root / "data" / HOME_NAME
            assert seen["environment"]["HOME"] == str(own)
            assert seen["environment"]["SPLASH_APP_PID"] == str(os.getpid())
            if os.name == "posix":
                assert own.stat().st_mode & 0o777 == 0o700
            assert await instance.running_requests() == 0
            assert instance.model == MODEL_NAME
            await instance.stop()
            assert running(files) == []
    assert keys[0] != keys[1]
    assert not [key for key in keys if key in caplog.text]


@run_async
async def test_what_it_reserves_is_what_splash_may_take(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_engine(files, overhead_gb=0.0001)
    load = files.check().names["chat"]
    async with launcher(files) as opened:
        instance = opened.new_instance(load)
        await instance.start()
        arguments = (await get(instance.url + "/seen"))["arguments"]
    cap = int(arguments[arguments.index("--max-memory") + 1])
    assert cap == load.size.size - gb_to_bytes(0.0001)


@pytest.mark.parametrize(
    ("how", "draft", "why"),
    [
        ("fails", "small-draft", "Splash runs only these model families"),
        ("well", "other-draft", "Splash cannot use the draft. Splash runs only"),
    ],
)
@run_async
async def test_a_failed_start_gives_a_reason_without_a_path_or_key(
    files: Files,
    cleaned: None,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    how: str,
    draft: str,
    why: str,
) -> None:
    """The fake stands for a model it cannot run, and for a draft it does not take."""
    add_engine(files, how)
    files.add_file(f"{draft}/config.json", 0)
    files.add_file(f"{draft}/model.safetensors", 500)
    files.store["models"]["small"]["drafts"] = {draft: files.path(draft)}
    async with launcher(files) as opened:
        with pytest.raises(EngineError) as failed:
            await opened.new_instance(files.check().names["chat"]).start()
    assert str(failed.value).startswith(f"the engine ended with exit code 1. {why}")
    assert draft in caplog.text
    if how == "fails":
        assert "with ..." in caplog.text  # in place of the key
    for folder in (files.root, files.models):
        for written in (str(folder), json.dumps(str(folder))[1:-1]):
            assert written not in caplog.text


@run_async
async def test_one_that_reads_parts_from_the_ssd_is_used(
    files: Files,
    cleaned: None,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_engine(files, "streams")
    caplog.set_level("INFO")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["chat"])
        await instance.start()
    assert "from the SSD" in caplog.text


@run_async
async def test_one_with_a_context_cut_for_memory_is_not_used(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    """Splash starts all the same, with a shorter context."""
    add_engine(files, "context-cut-for-memory")
    files.store["model_defaults"]["small"]["profile"]["context_length"] = 32768
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="does not fit beside the model"):
            await opened.new_instance(files.check().names["chat"]).start()
        assert running(files) == []


@run_async
async def test_it_is_not_used_before_it_says_it_is_ready(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_engine(files, "never-ready", start_timeout_s=2)
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="not ready within 2 s"):
            await opened.new_instance(files.check().names["chat"]).start()


@run_async
async def test_an_old_status_does_not_say_it_is_idle(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_engine(files, "recovering")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["chat"])
        await instance.start()
        with pytest.raises(EngineError, match="did not say which requests"):
            await instance.running_requests()


@pytest.mark.parametrize("how", ["stopped", "killed"])
@run_async
async def test_neither_the_server_nor_its_engine_is_left(
    files: Files,
    cleaned: None,  # noqa: F811
    how: str,
) -> None:
    """Splash is for macOS. Windows gives no way to find what a process that is gone had started."""
    if how == "killed" and sys.platform == "win32":
        pytest.skip("not on Windows")
    add_engine(files, "with-engine")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["chat"])
        await instance.start()
        found = running(files)
        servers = [one for one in found if "fake_splash" in " ".join(one.cmdline())]
        assert servers and len(found) > len(servers)
        if how == "killed":
            # On Windows the Python of a virtual environment is two processes.
            for one in reversed(servers):
                with contextlib.suppress(psutil.NoSuchProcess):
                    one.kill()
        else:
            await instance.stop()
        async with asyncio.timeout(20):
            while running(files):
                await asyncio.sleep(0.1)


# --- The whole of Berth ---


@pytest.fixture
def engines(
    files: Files,
    cleaned: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> FakeOmlx:
    """`coder` on `llama-server` and `small` on Splash share 5 GB beside oMLX's pool."""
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
        "options": {"cache-ram": 0},
    }
    files.host["memory"]["budget_gb"] = 8
    files.host["engines"]["omlx"]["memory_pool_gb"] = 3
    files.host["drain_after_s"] = 0
    sizes(files)
    return FakeOmlx()


def sizes(files: Files, **small: Any) -> None:
    files.store["model_defaults"] = {
        "coder": {"profile": {"memory_gb": 3}},
        "small": {"engine": "fast", "profile": {"drafting": True, "memory_gb": 3, **small}},
    }


@run_async
async def test_chat_is_held_until_it_is_ready_and_streamed(
    files: Files,
    engines: FakeOmlx,
) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        first = await chat(berth, "chat")
        assert first["model"] == "chat"
        assert (await chat(berth, "chat"))["choices"] == first["choices"]  # the same process
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        body = {"model": "chat", "stream": True}
        # The client's own keys do not reach the engine, which would refuse them.
        headers = USER | {"x-api-key": "inference-key"}
        async with berth.session.post(url, json=body, headers=headers) as answer:
            said = await answer.read()
        assert answer.status == 200
        assert said.endswith(b"data: [DONE]\n\n") and b'"model": "chat"' in said
        [load] = (await berth.state())["loads"]
        assert (load["engine"], load["context_length"], load["context_cut_to"]) == (
            "fast",
            4096,
            None,
        )
        unload = f"/api/v1/loads/{load['id']}/unload"
        assert (await berth.call("POST", unload, headers=OPERATOR)).status == 202
        await berth.until_loads_are()
        assert running(files) == []


@run_async
async def test_it_picks_the_context_length_when_nobody_set_one(
    files: Files, engines: FakeOmlx
) -> None:
    add_engine(files, context_length={"default": 4096})
    async with engines.running(), berth_with(files, engines) as berth:
        served = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        served = served["workloads"]["chat"]["served"]
        assert served["context_length"] is None
        assert (served["context"]["set_by"], served["context"]["picked_at_load"]) == ("load", True)

        async def listed() -> int | None:
            models = (await berth.call("GET", "/v1/models")).data["data"]
            return next(one["max_model_len"] for one in models if one["id"] == "chat")

        assert await listed() is None
        await chat(berth, "chat")
        [load] = (await berth.state())["loads"]
        assert (load["context_length"], load["context_cut_to"]) == (16384, None)
        assert await listed() == 16384


def test_it_may_reserve_less_than_the_files_take(files: Files) -> None:
    add_engine(files)
    profile = files.store["model_defaults"]["small"]["profile"]
    profile["memory_gb"] = 0.000001
    size = files.check().names["chat"].size
    assert (size.size, size.stated) == (gb_to_bytes(0.000001), True)


def test_it_has_to_reserve_more_than_its_server_takes(files: Files) -> None:
    add_engine(files, overhead_gb=2)
    files.store["model_defaults"]["small"]["profile"]["memory_gb"] = 1
    assert "memory_gb 1 is not above overhead_gb 2" in reasons(files.check())


@pytest.mark.parametrize(("of_workload", "of_model"), [(2, 3), (3, 2)])
@run_async
async def test_it_may_take_what_is_reserved_for_the_names_that_share_it(
    files: Files,
    engines: FakeOmlx,
    monkeypatch: pytest.MonkeyPatch,
    of_workload: int,
    of_model: int,
) -> None:
    sizes(files, memory_gb=of_model)
    files.store["workloads"]["chat"].setdefault("profile", {})["memory_gb"] = of_workload
    given: list[int] = []
    build = splash_program.build_command

    def built(*arguments: Any, **named: Any) -> list[str]:
        given.append(named["max_memory"])
        return build(*arguments, **named)

    monkeypatch.setattr(splash_program, "build_command", built)
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
    assert given == [gb_to_bytes(3)]


@run_async
async def test_it_shares_the_budget_and_is_evicted_for_another_engine(
    files: Files, engines: FakeOmlx
) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "fast"}
        await chat(berth, "coding")
        assert await loaded(berth) == {"coder": "llama"}
        await chat(berth, "chat")
        assert await loaded(berth) == {"small": "fast"}


@run_async
async def test_a_resident_one_is_loaded_at_the_start(files: Files, engines: FakeOmlx) -> None:
    sizes(files, resident=True, memory_gb=2)
    files.store["model_defaults"]["coder"]["profile"]["memory_gb"] = 2
    async with engines.running(), berth_with(files, engines) as berth:
        async with asyncio.timeout(10):
            while not await loaded(berth):
                await asyncio.sleep(0.05)
        assert await loaded(berth) == {"small": "fast"}


@run_async
async def test_an_idle_one_is_unloaded(files: Files, engines: FakeOmlx) -> None:
    sizes(files, idle_unload_s=1)
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        async with asyncio.timeout(10):
            while await loaded(berth):
                await asyncio.sleep(0.05)
        assert running(files) == []


@run_async
async def test_a_context_above_the_models_is_a_failed_start(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_engine(files)
    files.store["model_defaults"]["small"]["profile"]["context_length"] = 32768
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="longer than the model's family takes"):
            await opened.new_instance(files.check().names["chat"]).start()
        assert running(files) == []


@pytest.mark.parametrize(
    ("output", "note"),
    [
        ("Qwen4 serves at most 262144 tokens of context", "longer than the model's family takes"),
        ("--max-context 9 exceeds the 5 tokens the model and --max-memory allow", "do not fit"),
        ("no supported model has this architecture", "Splash runs only these model families"),
        (
            "error: runtime bootstrap failed [resource_assembly/memory_planning]: model weights",
            "do not fit",
        ),
        (
            "--kv-format q4_gs32_zpf16 is the KV format Muse-Glimmer-1.5-30B was trained with; "
            "Qwen4-35B-A3B takes int8, bf16 or nvfp4",
            "does not take this kv-format",
        ),
        ("error: draft is not a DFlash2 model", "Splash cannot use the draft"),
        ("only Muse Glimmer's fractional_q4 draft loads quantized weights", "cannot use the draft"),
        ("it needs 12345 bytes", "too small or the context too long"),
        ("", "too small or the context too long"),
    ],
)
def test_why_it_did_not_start(output: str, note: str) -> None:
    assert note in failure_note(output)


@run_async
async def test_the_management_api_knows_what_it_can_do(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data
        [fast] = [one for one in host["engines"] if one["name"] == "fast"]
        assert fast == {
            "name": "fast",
            "formats": ["gguf", "mlx"],
            "settings": SETTINGS,
            "tasks": ["chat"],
            "context_length": {"default": 4096, "max": 32768},
            "prompt_cache": "persistent",
            "drafting": True,
            "support_options": json.loads(json.dumps([asdict(one) for one in PROFILE.options])),
            "support_notes": PROFILE.notes,
        }
        assert HOME_NAME not in json.dumps(host)


@run_async
async def test_an_entry_is_saved_when_the_engine_does_not_list_drafting(
    files: Files, engines: FakeOmlx
) -> None:
    add_engine(files, settings=[one for one in SETTINGS if one != "drafting"])
    async with engines.running(), berth_with(files, engines) as berth:
        for path, body in (
            ("workloads/chat", b'{"alias":"small","profile":{}}'),
            ("model-defaults/small", b'{"engine":"fast","profile":{}}'),
        ):
            version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data["version"]
            saved = await berth.call(
                "PUT", f"/api/v1/{path}?version={version}&confirm=true", body, OPERATOR
            )
            assert saved.status == 200, saved.data
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        assert entries["workloads"]["chat"]["profile"]["draft"] == "small-draft"
        assert entries["model_defaults"]["small"]["profile"]["draft"] == "small-draft"


@run_async
async def test_an_engine_that_is_saved_without_drafting_still_allows_it(
    files: Files, engines: FakeOmlx
) -> None:
    add_engine(files)
    async with engines.running(), berth_with(files, engines) as berth:
        now = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR)).data
        kept = {name: now["settings"][name] for name in ("models", "engines")}
        kept["engines"]["fast"]["settings"].remove("drafting")
        body = json.dumps({**now["settings"], **kept}).encode()
        saved = await berth.call(
            "PUT", f"/api/v1/settings?version={now['version']}&confirm=true", body, OPERATOR
        )
        assert saved.status == 200, saved.data
        assert "drafting" in saved.data["settings"]["engines"]["fast"]["settings"]
        version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data["version"]
        entry = await berth.call(
            "PUT",
            f"/api/v1/workloads/chat?version={version}&confirm=true",
            b'{"alias":"small","profile":{}}',
            OPERATOR,
        )
        assert entry.status == 200, entry.data


# --- The prompt cache ---


def cache_arguments(mode: str | None, **given: Any) -> list[str]:
    built = build_command(
        ["splash"],
        port=1,
        model=Path("m"),
        projector=None,
        draft=Path("d"),
        max_memory=1,
        profile=profile(prompt_cache=mode),
        cache_dir=Path("folder"),
        cache_bytes=1000,
        **given,
    )
    return built[built.index("--max-cache-disk") :]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("off", ["--max-cache-disk", "0"]),
        ("session", ["--max-cache-disk", "1000"]),
        ("persistent", ["--max-cache-disk", "1000", "--persistent-cache", "--cache-dir", "folder"]),
    ],
)
def test_the_command_line_of_each_prompt_cache(mode: str, expected: list[str]) -> None:
    assert cache_arguments(mode) == [*expected, "--idle-release", "off"]


@pytest.mark.parametrize("mode", ["off", "session", "persistent"])
def test_a_write_budget_is_given_only_with_a_cache(mode: str) -> None:
    built = cache_arguments(mode, cache_daily_writes=500)
    assert ("--max-cache-disk-writes" in built) is (mode != "off")


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"prompt_cache": "always"}, "fast.prompt_cache"),
        ({"prompt_cache": True}, "fast.prompt_cache"),
        ({"prompt_cache_gb": 0}, "fast.prompt_cache_gb"),
        ({"prompt_cache_daily_writes_gb": 0}, "fast.prompt_cache_daily_writes_gb"),
    ],
)
def test_a_prompt_cache_that_is_refused(
    files: Files, changes: dict[str, Any], expected: str
) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as refused:
        read_host_config(files.write())
    assert expected in str(refused.value)


def test_the_default_is_persistent_with_32_gib(files: Files) -> None:
    add_engine(files)
    engine = read_host_config(files.write()).engines["fast"]
    assert isinstance(engine, SplashEngine)
    assert engine.prompt_cache == "persistent"
    assert gb_to_bytes(engine.prompt_cache_gb) == 32 * 1024**3
    assert engine.prompt_cache_daily_writes_gb is None
    assert files.check().names["chat"].profile.prompt_cache == "persistent"


def test_a_bare_off_of_yaml_is_off(files: Files) -> None:
    add_engine(files, prompt_cache=False)  # what YAML makes of `off`
    assert files.check().names["chat"].profile.prompt_cache == "off"


@pytest.mark.parametrize(
    ("engine", "asked", "given"),
    [
        ("persistent", "session", "session"),
        ("persistent", "off", "off"),
        ("session", "off", "off"),
        ("session", "session", "session"),
        ("session", "persistent", None),
        ("off", "session", None),
        ("off", "persistent", None),
    ],
)
def test_a_profile_may_only_lower_the_prompt_cache(
    files: Files, engine: str, asked: str, given: str | None
) -> None:
    add_engine(files, prompt_cache=engine)
    files.store["workloads"]["chat"]["profile"] = {"prompt_cache": asked}
    checked = files.check()
    if given is None:
        assert "a profile may only lower it" in reasons(checked)
        assert "chat" not in checked.names
    else:
        assert checked.names["chat"].profile.prompt_cache == given


def test_a_profile_needs_the_engine_to_allow_the_setting(files: Files) -> None:
    add_engine(files, settings=[one for one in SETTINGS if one != "prompt_cache"])
    files.store["workloads"]["chat"]["profile"] = {"prompt_cache": "off"}
    assert "does not allow the setting prompt_cache" in reasons(files.check())


@pytest.mark.parametrize(("own", "default"), [("off", None), ("off", "persistent"), (None, "off")])
def test_off_is_no_problem_for_an_engine_without_a_prompt_cache(
    files: Files, own: str | None, default: str | None
) -> None:
    coding = files.store["workloads"]["coding"]  # on `llama-server`
    coding["profile"] = {"prompt_cache": own} if own else {}
    profile = {"prompt_cache": default} if default else {}
    files.store["model_defaults"] = {coding["alias"]: {"profile": profile}}
    assert files.check().names["coding"].profile.prompt_cache is None


@pytest.mark.parametrize("asked", ["persistent", "session"])
def test_an_engine_without_a_prompt_cache_is_not_asked_for_one(files: Files, asked: str) -> None:
    files.store["workloads"]["coding"]["profile"] = {"prompt_cache": asked}
    checked = files.check()
    assert "does not allow the setting prompt_cache (workload coding)" in reasons(checked)
    assert "coding" not in checked.names


def test_names_that_differ_in_the_prompt_cache_need_loads_of_their_own(files: Files) -> None:
    add_engine(files)
    chat = files.check().names["chat"]
    engine = files.check().config.engines["fast"]

    def key(mode: str) -> object:
        return replace(chat, profile=replace(chat.profile, prompt_cache=mode)).load_key(engine)

    assert key("persistent") == chat.load_key(engine)
    assert len({key(mode) for mode in ("persistent", "session", "off")}) == 3


@pytest.mark.parametrize("mode", ["persistent", "session", "off"])
@run_async
async def test_an_instance_is_started_with_its_prompt_cache(
    files: Files,
    cleaned: None,  # noqa: F811
    mode: str,
) -> None:
    add_engine(files, prompt_cache=mode, prompt_cache_gb=2, prompt_cache_daily_writes_gb=5)
    folder = files.root / "data" / CACHE_NAME
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["chat"])
        await instance.start()
        arguments = (await get(instance.url + "/seen"))["arguments"]
        cache = await instance.prompt_cache()
        await instance.stop()
        assert await instance.prompt_cache() is None
    assert arguments[arguments.index("--max-cache-disk") + 1] == (
        "0" if mode == "off" else "2000000000"
    )
    assert ("--max-cache-disk-writes" in arguments) is (mode != "off")
    assert ("--persistent-cache" in arguments) is (mode == "persistent")
    assert folder.exists() is (mode == "persistent")
    if mode == "persistent":
        assert arguments[arguments.index("--cache-dir") + 1] == str(folder)
    assert cache is not None and cache.setting == mode
    if mode != "off":
        assert (cache.used_bytes, cache.limit_bytes) == (1000, 2_000_000_000)
        assert cache.persistent is (mode == "persistent")


@pytest.mark.skipif(os.name != "posix", reason="rights of a folder")
@run_async
async def test_a_cache_folder_that_others_can_read_is_closed(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_engine(files)
    folder = files.root / "data" / CACHE_NAME
    folder.mkdir(parents=True)
    folder.chmod(0o755)
    async with launcher(files) as opened:
        await opened.new_instance(files.check().names["chat"]).start()
    assert folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("how", "said", "off_reason"),
    [
        ("cache-off", "keeps no prompt cache on disk", "its volume at ... has too little free"),
        ("cache-held", "does not keep this prompt cache after it stops", None),
    ],
)
@run_async
async def test_a_cache_that_splash_does_not_keep_is_reported(
    files: Files,
    cleaned: None,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    how: str,
    said: str,
    off_reason: str | None,
) -> None:
    add_engine(files, how)
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["chat"])
        await instance.start()
        cache = await instance.prompt_cache()
    assert said in caplog.text and "someone" not in caplog.text
    assert cache is not None and cache.persistent is False
    if off_reason is None:
        assert cache.off_reason is None
    else:
        assert cache.off_reason is not None and off_reason in cache.off_reason
        assert "someone" not in cache.off_reason


@pytest.mark.parametrize(("mode", "waits"), [("persistent", True), ("session", False)])
@run_async
async def test_only_a_persistent_cache_gets_longer_to_stop(
    files: Files,
    cleaned: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    waits: bool,
) -> None:
    add_engine(files, prompt_cache=mode)
    engine = read_host_config(files.write()).engines["fast"]
    assert isinstance(engine, SplashEngine)
    needed = engine.stop_timeout_s(profile(prompt_cache=mode))
    assert needed == (PERSISTENT_STOP_TIMEOUT_S if waits else None)


@pytest.mark.parametrize(
    ("mode", "left", "warned"),
    [
        ("off", True, True),
        ("session", True, True),
        ("off", False, False),
        ("persistent", True, False),
    ],
)
@run_async
async def test_a_cache_that_is_left_behind_is_said(
    files: Files,
    cleaned: None,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    mode: str,
    left: bool,
    warned: bool,
) -> None:
    add_engine(files, prompt_cache=mode)
    folder = files.root / "data" / CACHE_NAME
    if left:
        (folder / ("0" * 32)).mkdir(parents=True)
    async with launcher(files):
        pass
    assert ("still holds a prompt cache" in caplog.text) is warned
    assert str(files.root) not in caplog.text
    assert folder.exists() is left  # Berth deletes nothing


@run_async
async def test_state_shows_the_prompt_cache(files: Files, engines: FakeOmlx) -> None:
    async with engines.running(), berth_with(files, engines) as berth:
        await chat(berth, "chat")
        await chat(berth, "coding")
        await chat(berth, "chat")
        [load] = (await berth.state())["loads"]
        assert load["prompt_cache"] == {
            "setting": "persistent",
            "used_bytes": 1000,
            "limit_bytes": 32 * 1024**3,
            "persistent": True,
            "off_reason": None,
        }
        await chat(berth, "coding")
        [other] = (await berth.state())["loads"]
        assert other["prompt_cache"] is None
