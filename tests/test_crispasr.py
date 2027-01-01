"""CrispASR: its support profile, and a fake one behind the launcher and the whole of Berth. Nothing
here has met a real one."""

import asyncio
import base64
import json
import logging
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from fake_speech import wav
from serving import run_async
from test_catalog_serving import start
from test_front_door import OPERATOR, Door
from test_hooks import RELEASED, A, release, state
from test_host_config import commented_engine
from test_launcher import free_ports
from test_management import Manager
from test_mlx_serve import cleaned, get, in_flight, launcher, loaded, profile, running
from test_omlx import both, omlx, quick, until
from test_resolve import link
from test_speech import TEXT, asked, speak
from test_transcription import RECORDING, form, send

from berth.cli import main
from berth.crispasr import PROFILE, build_command, needs_codec, option_problem, read_program
from berth.crispasr_program import HELPERS, HOME_NAME, KEY_VARIABLE
from berth.host_config import CrispasrEngine, read_host_config
from berth.instance import EngineError
from berth.problems import ConfigError
from berth.voices import FOLDER, LEADS_OUT, NOT_A_NAME, leads_out, make_folder, request_problem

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


def command(
    task: str, options: dict[str, Any] | None = None, codec: Path | None = None, **own: Any
) -> list[str]:
    return build_command(
        ["crispasr"],
        port=9300,
        model=Path("models/x.gguf"),
        codec=codec,
        helpers=Path("helpers"),
        voices=Path("voices"),
        profile=profile(task=task, context_length=None, parallel=1, options=tuple(own.items())),
        engine_options=options,
    )


def test_the_command_line() -> None:
    start = ["crispasr", "--server", "-m", str(Path("models/x.gguf")), *LISTEN]
    start += ["--cache-dir", "helpers", "--no-prints"]
    assert command("transcription") == start
    assert command("speech") == [*start, "--punc-model", "none", "--voice-dir", "voices"]


def test_a_codec_is_given_by_its_path() -> None:
    built = command("speech", codec=Path("elsewhere/codec.gguf"))
    at = built.index("--codec-model")
    assert built[at + 1] == str(Path("elsewhere/codec.gguf")) and "-m" in built[:at]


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
        *(("voice", one) for one in ("C:x", "C:/x", "a..b", "anna.wav", "anna.GGUF", "x:y")),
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
        "codec-model",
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
        (
            "unreadable",
            "the engine ended with exit code 1. CrispASR cannot read the model's file. It may be "
            "made for another program",
            20,
        ),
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


# --- The codec ---


def add_codec(files: Files, name: str = "codecs/tokenizer.gguf", size: int = 3_000) -> str:
    """In a folder of its own, for the model `voice`."""
    files.path(name)
    (files.models / name).parent.mkdir(parents=True, exist_ok=True)
    files.add_file(name, size)
    path = files.path(name)
    files.store["models"]["voice"]["files"]["codec"] = path
    return path


def test_a_registered_codec_counts_and_is_given(files: Files) -> None:
    add_engine(files)
    alone = files.check().names["say"].size.size
    path = add_codec(files)
    say = files.check().names["say"]
    assert say.needed_files == {"codec": Path(path)}
    assert (alone, say.size.size) == (1_200, 4_800)
    (files.models / "codecs/tokenizer.gguf").unlink()
    assert "files.codec: tokenizer.gguf not found" in reasons(files.check())


def test_only_crispasr_is_given_a_codec(files: Files) -> None:
    add_engine(files)
    add_codec(files)
    files.store["workloads"]["talk"] = {
        "alias": "voice",
        "engine": "llama",
        "profile": {"task": "chat"},
    }
    checked = files.check()
    assert "say" in checked.names
    [reason] = checked.rejected["talk"]
    assert reason == (
        "files.codec: it needs its codec as a file of its own, which Berth can give to crispasr "
        "only; engine llama is of type llama-server"
    )


@pytest.mark.parametrize(
    ("backend", "names", "needed"),
    [
        *((False, [one], True) for one in ("Qwen3-TTS-0.6B.gguf", "orpheus-3b.gguf")),
        *((False, [one], True) for one in ("zonos-v0.1.gguf", "chatterbox-t3.gguf")),
        *((False, [one], False) for one in ("zonos3-mini.gguf", "kokoro.gguf", "talker.gguf")),
        (False, ["talker", "qwen3_tts.gguf"], True),
        ("orpheus", ["talker.gguf"], True),
        ("qwen3-tts-voicedesign", ["talker.gguf"], True),
        ("kokoro", ["orpheus.gguf"], False),
    ],
)
def test_which_models_are_known_to_need_a_codec(backend: Any, names: Any, needed: bool) -> None:
    assert needs_codec(backend, names) is needed


def test_a_model_without_the_codec_it_needs_is_unavailable(files: Files) -> None:
    add_engine(files)
    files.store["workloads"]["say"]["profile"] = {"options": {"backend": "orpheus"}}
    checked = files.check()
    [reason] = checked.rejected["say"]
    assert reason == (
        "this kind of speech model needs its codec, which is a file of its own; name it in "
        "files.codec"
    )
    assert "voice" in checked.names  # by its alias nothing says what kind it is
    add_codec(files)
    assert "say" in files.check().names


@run_async
async def test_a_codec_from_another_folder_reaches_the_engine(
    files: Files, audio: FakeOmlx
) -> None:
    path = add_codec(files)
    async with both(files, audio) as berth:
        assert (await speak(berth)).status == 200
        given = (await seen(files))["arguments"]
        assert given[given.index("--codec-model") + 1] == path
        assert Path(given[given.index("-m") + 1]).parent != Path(path).parent


@run_async
async def test_a_codec_of_the_catalog_is_shown_and_let_go_with_its_model(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    add_engine(files)
    for part in ("models", "model_defaults", "workloads"):
        for name in ("voice", "ear", "say", "words"):
            files.store[part].pop(name, None)
    profile = {"task": "speech"}
    files.store["workloads"]["say"] = {"alias": "talker", "engine": "audio", "profile": profile}
    catalog.put("talker", "talker.gguf", needs=[("codec", "tokenizer")])
    catalog.put("tokenizer", "codecs/tokenizer.gguf", listed=False)
    async with stack:
        berth = await start(stack, files, catalog)
        assert (await berth.chat("say", "/v1/audio/speech")).status == 200
        given = berth.launcher.instances[0].load
        assert given.needed_files == {"codec": catalog.root / "codecs/tokenizer.gguf"}
        [load] = (await state(berth))["loaded"]
        codec = {"alias": "tokenizer", "revision": f"tokenizer@{A}", "role": "codec"}
        assert load["dependencies"] == [codec]
        # So the catalog has it let go before its files change, as those of the model.
        assert await release(berth, "tokenizer") == RELEASED
        assert berth.launcher.alive() == []


@run_async
async def test_a_codec_that_the_engine_cannot_use(
    files: Files, cleaned: None, caplog: pytest.LogCaptureFixture
) -> None:
    add_engine(files, "bad-codec")
    folder = Path(add_codec(files)).parent
    files.store["workloads"]["say"]["profile"] = {"options": {"voice": "Anna"}}
    async with launcher(files) as opened:
        with pytest.raises(EngineError, match="exit code 1. CrispASR cannot use the codec"):
            await opened.new_instance(files.check().names["say"]).start()
    # The output is logged, without the folders and the name of the recording.
    assert "failed to load codec" in caplog.text and "voice '...'" in caplog.text
    assert "Anna" not in caplog.text and str(folder) not in caplog.text


# --- The voice folder ---


@run_async
async def test_the_voice_folder_is_made_before_a_load_and_is_private(
    files: Files, audio: FakeOmlx
) -> None:
    async with both(files, audio) as berth:
        folder = files.root / "data" / FOLDER
        assert folder.is_dir() and not list(folder.iterdir())
        if os.name != "nt":
            assert folder.stat().st_mode & 0o777 == 0o700
        assert (await speak(berth)).status == 200
        given = (await seen(files))["arguments"]
        assert given[given.index("--voice-dir") + 1] == str(folder)


@pytest.mark.skipif(os.name == "nt", reason="there it is up to the data folder")
def test_a_voice_folder_that_others_could_read(tmp_path: Path) -> None:
    (tmp_path / FOLDER).mkdir(mode=0o755)
    assert make_folder(tmp_path).stat().st_mode & 0o777 == 0o700


def test_a_voice_folder_that_is_a_link_is_not_used(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    link(tmp_path / FOLDER, tmp_path / "other")
    with pytest.raises(OSError, match="it is a link"):
        make_folder(tmp_path)


def test_a_voice_that_is_a_link_to_elsewhere(tmp_path: Path) -> None:
    folder, other = make_folder(tmp_path), tmp_path / "other"
    other.mkdir()
    (folder / "Anna.wav").write_bytes(b"x")
    link(folder / "Boris", other)  # a folder, which every account on Windows can link
    assert not leads_out(folder, "anna") and not leads_out(folder, "bo")
    assert leads_out(folder, "Boris") and leads_out(folder, "boris")
    asked = json.dumps({"voice": "Boris", "input": "x"}).encode()
    assert request_problem(asked, folder) == LEADS_OUT


def test_a_recording_that_is_a_link_to_elsewhere(tmp_path: Path) -> None:
    folder = make_folder(tmp_path)
    (tmp_path / "secret.wav").write_bytes(b"x")
    link(folder / "Clara.wav", tmp_path / "secret.wav")
    (folder / "Dora.wav").write_bytes(b"x")
    link(folder / "Dora.txt", tmp_path / "secret.wav")
    assert leads_out(folder, "clara") and leads_out(folder, "Dora")


OUTSIDE = (
    *("../x", "..", "/etc/x", "~x", "a/b", "a\\b", "C:x", "C:/x", "C:\\x", "\\\\host\\x", "x.wav"),
)


@pytest.mark.parametrize("voice", OUTSIDE)
def test_a_request_for_a_voice_outside_the_folder(tmp_path: Path, voice: str) -> None:
    for body in ({"voice": voice}, {"input": "x", "voice": voice, "stream": True}):
        assert request_problem(json.dumps(body).encode(), tmp_path) == NOT_A_NAME
    twice = f'{{"voice": {json.dumps(voice)}, "voice": "F1"}}'.encode()
    assert request_problem(twice, tmp_path) == NOT_A_NAME


@pytest.mark.parametrize(
    "body", [{}, {"voice": "F1"}, {"voice": ""}, {"voice": None}, {"input": {"voice": "../x"}}]
)
def test_requests_whose_voice_is_passed_on(tmp_path: Path, body: Any) -> None:
    assert request_problem(json.dumps(body).encode(), tmp_path) is None


def test_a_number_too_long_to_convert_is_for_the_engine(tmp_path: Path) -> None:
    body = b'{"speed": ' + b"1" * 5000 + b', "voice": "%s"}'
    assert request_problem(body % b"F1", tmp_path) is None
    assert request_problem(body % b"../x", tmp_path) == NOT_A_NAME


@run_async
async def test_a_refused_voice_does_not_reach_the_engine_or_the_log(
    files: Files, audio: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with both(files, audio) as berth:
        consent = {"consent_attestation": "PRIVATE consent", "held": False}
        assert (await speak(berth, voice="Anna", **consent)).status == 200
        refused = await speak(berth, voice="../Anna")
        assert refused.status == 400 and b"must name one voice" in refused.data
        assert b"Anna" not in refused.data
        # Consent is passed on as it came, and never added.
        assert (await speak(berth, voice="Anna")).status == 200
        bodies = [json.loads(base64.b64decode(one)) for one in (await seen(files))["requests"]]
        assert [one.get("consent_attestation") for one in bodies] == ["PRIVATE consent", None]
    assert "Anna" not in caplog.text and "PRIVATE" not in caplog.text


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
