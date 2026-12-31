"""CrispASR: its support profile, and a fake one behind the launcher and the whole of Berth. Nothing
here has met a real one."""

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from fake_speech import wav
from serving import run_async
from test_front_door import OPERATOR, Door
from test_host_config import commented_engine
from test_launcher import free_ports
from test_management import Manager
from test_mlx_serve import cleaned, get, in_flight, launcher, loaded, profile, running
from test_omlx import both, omlx, quick, until
from test_speech import TEXT, asked, speak
from test_transcription import RECORDING, form, send

from berth.cli import main
from berth.crispasr import PROFILE, build_command, option_problem, read_program
from berth.crispasr_program import HELPERS, HOME_NAME, KEY_VARIABLE
from berth.host_config import CrispasrEngine, read_host_config
from berth.instance import EngineError
from berth.problems import ConfigError

__all__ = ["cleaned", "omlx", "quick"]  # fixtures

FAKE = Path(__file__).parent / "fake_crispasr.py"
SETTINGS = ["task", "idle_unload_s", "resident", "memory_gb", "options"]
WORDS = "PRIVATE words"
LISTEN = ("--host", "127.0.0.1", "--port", "9300")


def add_engine(files: Files, how: str = "well", **changes: Any) -> None:
    """An engine `audio` with the model `voice` and its workload `say`, and the model `ear` and its
    workload `words`."""
    first = free_ports(3)
    files.host["engines"]["audio"] = {
        "type": "crispasr",
        "program": f'"{sys.executable}" "{FAKE}" {how}',
        "ports": f"{first}-{first + 2}",
        "formats": ["gguf"],
        "overhead_factor": 1.2,
        "settings": list(SETTINGS),
        "start_timeout_s": 20,
        **changes,
    }
    files.host["memory"]["budget_gb"] = 8
    for alias, name, task in (("voice", "say", "speech"), ("ear", "words", "transcription")):
        files.add_file(f"{alias}.gguf", 1_000)
        path = files.path(f"{alias}.gguf")
        files.store["models"][alias] = {"format": "gguf", "files": {"model": path}}
        files.store["model_defaults"][alias] = {"engine": "audio", "profile": {"task": task}}
        files.store["workloads"][name] = {"alias": alias}


@pytest.fixture
def audio(files: Files, omlx: FakeOmlx, cleaned: None) -> FakeOmlx:
    """The oMLX beside it has nothing to do."""
    add_engine(files)
    return omlx


async def ask(files: Files, path: str) -> Any:
    command = running(files)[0].cmdline()  # a venv on Windows starts two
    return await get(f"http://127.0.0.1:{command[command.index('--port') + 1]}{path}")


async def seen(files: Files) -> Any:
    return await ask(files, "/seen")


async def finish(files: Files) -> None:
    """The engine goes on with what it held."""
    await ask(files, "/finish")


# --- The command line and the support profile ---


def command(task: str, options: dict[str, Any] | None = None, **own: Any) -> list[str]:
    return build_command(
        ["crispasr"],
        port=9300,
        model=Path("models/x.gguf"),
        helpers=Path("helpers"),
        profile=profile(task=task, context_length=None, parallel=1, options=tuple(own.items())),
        engine_options=options,
    )


def test_the_command_line() -> None:
    start = ["crispasr", "--server", "-m", str(Path("models/x.gguf")), *LISTEN]
    start += ["--cache-dir", "helpers", "--no-prints"]
    assert command("transcription") == start
    assert command("speech") == [*start, "--punc-model", "none", "--voice-dir", "models"]


def test_the_options_of_a_profile_come_over_those_of_the_engine() -> None:
    built = command("speech", {"voice": "F1", "threads": 4}, voice="M2", threads=False)
    assert built[-2:] == ["--voice", "M2"] and "--threads" not in built


def test_no_watermark_goes_with_the_duty_that_it_brings() -> None:
    assert "--no-watermark" not in command("speech")
    built = command("speech", {"no-watermark": True})
    assert built[-2:] == ["--no-watermark", "--accept-marking-responsibility"]
    assert "accept-marking-responsibility" not in " ".join(
        command("speech", {"no-watermark": True}, **{"no-watermark": False})
    )
    assert "duty" in PROFILE.option("no-watermark").help


@pytest.mark.parametrize("task", ["chat", "embeddings", "images"])
def test_only_audio_is_started(task: str) -> None:
    with pytest.raises(ValueError, match="does not use CrispASR"):
        command(task)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("voice", one) for one in ("F1", "af_heart", "Ana María", False)),
        *(("backend", one) for one in ("qwen3-tts", "firered_asr")),
        *(("language", one) for one in ("en", "auto", "pt-BR")),
        *(("tts-steps", one) for one in (1, 100)),
        *(("threads", 8), ("tts-max-input-chars", 0), ("no-watermark", True)),
    ],
)
def test_values_that_are_taken(name: str, value: Any) -> None:
    assert option_problem(name, value) is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("voice", one) for one in ("", True, 3, "../x", "/x", "~x", "a\\b", "a/b", "a\nb")),
        *(("backend", one) for one in ("", "a b", "a/b", True)),
        *(("language", one) for one in ("english please", "../x")),
        *(("tts-steps", one) for one in (0, 101, "5")),
        *(("threads", 0), ("tts-max-input-chars", -1), ("no-watermark", "yes")),
    ],
)
def test_values_that_are_refused(name: str, value: Any) -> None:
    assert (option_problem(name, value) or "").startswith("must be")


@pytest.mark.parametrize(
    "name",
    [
        *("host", "port", "api-keys", "cors-origin", "model", "auto-download", "cache-dir"),
        *("punc-model", "vad-model", "lid-model", "diarize-embedder", "voice-dir", "ws-port"),
        *("no-c2pa", "accept-marking-responsibility", "i-have-rights", "server-workers"),
        *("chat-model", "separate-model", "verbose", "accept-license", "consent-log"),
    ],
)
def test_options_that_are_refused_with_a_reason(name: str) -> None:
    assert (option_problem(name, True) or "").startswith("is not allowed: ")


@pytest.mark.parametrize("text", ["", "crispasr --server", "crispasr -m x", "crispasr {port}"])
def test_what_is_no_program(text: str) -> None:
    with pytest.raises(ValueError, match="is empty|must be the program alone"):
        read_program(text)


# --- The configuration ---


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"formats": ["mlx"]}, "engines.audio.formats"),
        ({"context_length": {"default": 4096, "max": 8192}}, "engines.audio.context_length: is no"),
        ({"settings": ["memory_gb"]}, "must contain task"),
        ({"settings": [*SETTINGS, "parallel"]}, "this engine type has no parallel"),
        ({"options": {"auto-download": True}}, "auto-download is not allowed"),
        ({"tasks": ["speech"]}, "engines.audio.tasks"),
    ],
)
def test_an_engine_that_is_refused(files: Files, changes: dict[str, Any], message: str) -> None:
    add_engine(files, **changes)
    with pytest.raises(ConfigError) as problem:
        read_host_config(files.write())
    assert message in str(problem.value)


def test_it_does_nothing_but_audio(files: Files) -> None:
    add_engine(files)
    files.store["workloads"]["say"]["profile"] = {"task": "chat"}
    assert "engine audio cannot serve the task chat" in reasons(files.check())


def test_the_engine_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("crispasr", tmp_path)
    assert isinstance(engine, CrispasrEngine) and engine.settings == list(engine.known_settings)


def test_check_names_both_tasks(files: Files, capsys: pytest.CaptureFixture[str]) -> None:
    add_engine(files)
    assert main(["check", "--config", str(files.write())]) == 0
    lines = capsys.readouterr().out.splitlines()
    for name, task in (("say", "speech"), ("words", "transcription")):
        [line] = [one for one in lines if one.startswith(f"{name}: ")]
        assert f", {task}, " in line and "context" not in line


# --- One engine instance ---


@run_async
async def test_it_gets_a_home_and_a_key_and_no_settings_of_others(
    files: Files, cleaned: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = ("HF_TOKEN", "HF_ENDPOINT", "CRISPASR_NO_WATERMARK", "CRISPASR_MODELS_DIR", "OTHER")
    for name in (*secrets, KEY_VARIABLE):
        monkeypatch.setenv(name, "very-secret")
    add_engine(files)
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["voice"])
        await instance.start()
        got = await get(instance.url + "/seen")
        kept = {name.upper(): value for name, value in got["environment"].items()}
        home = files.root / "data" / HOME_NAME
        assert kept["HOME"] == str(home)
        assert (home / HELPERS).is_dir() and str(home / HELPERS) in got["arguments"]
        assert "very-secret" not in kept.values()
        key = kept[KEY_VARIABLE]
        assert len(key) >= 40 and key not in " ".join(got["arguments"])
        assert instance.headers == {"Authorization": f"Bearer {key}"}
        assert await instance.running_requests() == 0


@pytest.mark.parametrize(
    ("how", "expected", "timeout"),
    [
        ("fails", "the engine ended with exit code 1", 20),
        ("never-ready", "the engine was not ready within 2 s", 2),
    ],
)
@run_async
async def test_a_failed_start_gives_a_reason(
    files: Files, cleaned: None, how: str, expected: str, timeout: int
) -> None:
    add_engine(files, how, start_timeout_s=timeout)
    async with launcher(files) as opened:
        with pytest.raises(EngineError) as failed:
            await opened.new_instance(files.check().names["ear"]).start()
    assert str(failed.value) == expected


@run_async
async def test_one_that_does_not_say_is_not_idle(files: Files, cleaned: None) -> None:
    add_engine(files, "older")
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names["ear"])
        await instance.start()
        with pytest.raises(EngineError, match="did not say"):
            await instance.running_requests()


# --- Behind the whole of Berth ---


@run_async
async def test_speech_and_transcripts_from_one_engine(files: Files, audio: FakeOmlx) -> None:
    async with both(files, audio) as berth:
        sound = await speak(berth)
        assert (sound.status, sound.headers["Content-Type"]) == (200, "audio/wav")
        assert sound.data == wav(TEXT)
        mp3 = await speak(berth, response_format="mp3")
        assert mp3.headers["Content-Type"] == "audio/mpeg"
        assert set(await loaded(berth)) == {"voice"}

        status, kind, text = await send(berth, form())
        assert (status, kind.split(";")[0]) == (200, "application/json")
        assert json.loads(text)["text"] == WORDS
        status, kind, text = await send(berth, form(response_format="srt"))
        assert (status, kind) == (200, "application/x-subrip; charset=utf-8")
        assert text.endswith(f"{WORDS}\n\n".encode())
        assert set(await loaded(berth)) == {"voice", "ear"}


@run_async
async def test_a_streamed_sound_comes_as_it_is_made(files: Files, audio: FakeOmlx) -> None:
    async with both(files, audio) as berth, asked(berth, stream=True, held=True) as answer:
        assert answer.headers["Content-Type"] == "audio/pcm"
        piece = wav(TEXT)[44:]
        assert await answer.content.readexactly(len(piece)) == piece
        assert (await seen(files))["done"] == 0  # the rest is still to be made
        await finish(files)
        assert await answer.read() == piece * 2


async def until_left(berth: Door) -> None:
    async with asyncio.timeout(8):
        while True:
            [load] = (await berth.state())["loads"]
            if [one["client_left"] for one in load["running_requests"]] == [True]:
                return
            await asyncio.sleep(0.02)


@run_async
async def test_speech_keeps_its_place_until_the_engine_is_done(
    files: Files, audio: FakeOmlx
) -> None:
    """It goes on when the client has left, and does not say so."""
    async with both(files, audio) as berth:
        await speak(berth)
        leaving = asyncio.create_task(speak(berth, held=True))
        async with asyncio.timeout(8):
            while len((await seen(files))["requests"]) < 2:
                await asyncio.sleep(0.02)
        leaving.cancel()
        await until_left(berth)
        await asyncio.sleep(0.4)  # in which nothing may free the place
        assert in_flight(berth) == [1]
        assert (await seen(files))["done"] == 1
        await finish(files)
        await until(lambda: in_flight(berth) == [0])
        assert (await seen(files))["done"] == 2


@run_async
async def test_a_transcription_keeps_its_place_while_the_engine_is_busy(
    files: Files, audio: FakeOmlx
) -> None:
    async with both(files, audio) as berth:
        await send(berth, form())
        leaving = asyncio.create_task(send(berth, form(prompt="slowly")))
        async with asyncio.timeout(8):
            while not (await seen(files))["busy"]:
                await asyncio.sleep(0.02)
        leaving.cancel()
        await until_left(berth)
        await asyncio.sleep(0.4)  # in which Berth asks the engine
        assert in_flight(berth) == [1]
        await finish(files)
        await until(lambda: in_flight(berth) == [0])


@run_async
async def test_the_management_api_knows_the_type(files: Files, audio: FakeOmlx) -> None:
    async with both(files, audio) as berth:
        manager = Manager(berth)
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data
        [engine] = [one for one in host["engines"] if one["name"] == "audio"]
        assert "crispasr" in host["engine_types"]
        assert engine["tasks"] == ["speech", "transcription"]
        assert engine["context_length"] is None
        body = {"alias": "voice", "profile": {"task": "speech", "options": {"voice": "F2"}}}
        assert (await manager.edit("PUT", "workloads/talk", body)).status == 200
        assert (await speak(berth, "talk")).status == 200
        assert (await seen(files))["arguments"][-2:] == ["--voice", "F2"]
        assert (await berth.chat("say")).error == (400, "wrong_task")


@run_async
async def test_nothing_of_a_request_is_logged_or_kept(
    files: Files, audio: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with both(files, audio) as berth:
        await speak(berth)
        await send(berth, form(prompt="PRIVATE"))
        key = running(files)[0].environ()[KEY_VARIABLE]
        assert key not in caplog.text and key not in json.dumps(await berth.state())
    kept = [one.read_bytes() for one in (files.root / "data").rglob("*") if one.is_file()]
    for text in (caplog.text, *(one.decode("latin-1") for one in kept)):
        assert "PRIVATE" not in text and RECORDING.decode("latin-1") not in text
