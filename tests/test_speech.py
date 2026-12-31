"""Speech on `mlx-serve` and oMLX: the configuration, and a fake of each engine behind the whole of
Berth. The fakes answer as the source of 26.12.6 and 0.8.9 says. Nothing here has met a real one."""

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientPayloadError
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from fake_speech import FAILED, PATH, PROGRESS, complete, wav
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Door
from test_management import Manager
from test_mlx_serve import cleaned, in_flight, loaded, profile
from test_mlx_serve_images import SETTINGS, add_pictures, seen, studio
from test_omlx import add_model, both, omlx, quick, until
from test_stopping_requests import stop

from berth.answer_facts import SPEECH_PATH, AnswerFacts
from berth.answer_model import PassedOn
from berth.cli import main
from berth.host_config import read_host_config
from berth.mlx_serve import build_command
from berth.problems import ConfigError

__all__ = ["cleaned", "omlx", "quick", "studio"]  # fixtures

TEXT = "PRIVATE words"
VOICE = "PRIVATE-voice"


def add_speaker(files: Files, **changes: Any) -> None:
    """The engine `pictures` of the tests for images is for speech here, with the model `speaker`
    and its workload `say`."""
    add_pictures(files, **{"tasks": ["speech"], "options": {}, **changes})
    del files.store["models"]["painter"], files.store["model_defaults"]["painter"]
    del files.store["workloads"]["draw"]
    add_model(files, "speaker")
    files.store["model_defaults"]["speaker"] = {
        "engine": "pictures",
        "profile": {"task": "speech", "memory_gb": 2},
    }
    files.store["workloads"]["say"] = {"alias": "speaker"}


@pytest.fixture
def on_mlx_serve(files: Files, studio: FakeOmlx) -> FakeOmlx:
    add_speaker(files)
    return studio


@pytest.fixture
def on_omlx(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """`say` is `speaker` there. The pool has room for it or for `other`, which is for chat."""
    add_model(files, "speaker")
    omlx.put(files.path("speaker-mlx"), "audio_tts")
    files.store["model_defaults"]["speaker"] = {"profile": {"task": "speech", "memory_gb": 2}}
    files.store["workloads"]["say"] = {"alias": "speaker"}
    return omlx


@pytest.fixture(params=["on_mlx_serve", "on_omlx"])
def either(request: pytest.FixtureRequest) -> FakeOmlx:
    """The same names on each of the two engines."""
    return request.getfixturevalue(request.param)


@dataclass
class Sound:
    status: int
    headers: dict[str, str]
    data: bytes


@asynccontextmanager
async def asked(berth: Door, model: str = "say", **more: Any) -> AsyncIterator[Any]:
    """The answer as it comes, which is no JSON."""
    body = {"model": model, "input": TEXT, "voice": VOICE, **more}
    url = f"http://127.0.0.1:{berth.port}{PATH}"
    async with berth.session.post(url, json=body, headers=USER) as answer:
        yield answer


async def speak(berth: Door, model: str = "say", **more: Any) -> Sound:
    async with asked(berth, model, **more) as answer:
        return Sound(answer.status, dict(answer.headers), await answer.read())


async def usage(berth: Door) -> dict[str, Any]:
    async with asyncio.timeout(5):
        while not (rows := await berth.usage("task,alias")):
            await asyncio.sleep(0.02)
    [row] = rows
    assert (row["task"], row["alias"]) == ("speech", "speaker")
    return row


# --- The configuration ---


def test_the_command_line() -> None:
    wanted = profile(task="speech", context_length=None, parallel=1)
    built = build_command(["mlx-serve"], port=9300, model=Path("voice"), draft=None, profile=wanted)
    assert built == [
        *("mlx-serve", "--host", "127.0.0.1", "--port", "9300", "--model", "voice"),
        *("--log-file", "off", "--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"),
        *("--no-drafter", "--no-plugins", "--metrics"),
    ]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"tasks": ["speech", "chat"]}, "engines.pictures.tasks: must be chat, embeddings or both"),
        ({"tasks": ["speech", "video"]}, "engines.pictures.tasks: must be chat, embeddings or bo"),
        (
            {"context_length": {"default": 4096, "max": 8192}},
            "engines.pictures.context_length: is not for an engine for speech, which",
        ),
        *(
            ({"settings": [*SETTINGS, name]}, f"an engine for speech has no {name}")
            for name in ("context_length", "parallel", "drafting")
        ),
        ({"settings": ["memory_gb"]}, "nothing can ask for speech"),
    ],
)
def test_a_bad_engine_for_speech(files: Files, changes: dict[str, Any], message: str) -> None:
    add_speaker(files, **changes)
    with pytest.raises(ConfigError) as problem:
        read_host_config(files.write())
    assert message in str(problem.value)


def test_omlx_has_no_context_length_for_speech_either(files: Files, on_omlx: FakeOmlx) -> None:
    files.store["workloads"]["say"]["profile"] = {"context_length": 4096}
    assert "context_length" in reasons(files.check())


def test_an_engine_for_images_does_not_speak(files: Files) -> None:
    add_speaker(files, tasks=["images"])
    assert "engine pictures cannot serve the task speech" in reasons(files.check())


def test_check_names_the_task(
    files: Files, either: FakeOmlx, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check", "--config", str(files.write())]) == 0
    [line] = [one for one in capsys.readouterr().out.splitlines() if one.startswith("say: ")]
    assert ", speech, " in line
    assert "context" not in line


# --- Requests ---


@run_async
async def test_the_model_is_loaded_and_the_sound_is_the_engines(
    files: Files, either: FakeOmlx
) -> None:
    async with both(files, either) as berth:
        sound = await speak(berth)
        assert (sound.status, sound.headers["Content-Type"]) == (200, "audio/wav")
        assert sound.data == wav(TEXT)
        assert sound.headers["Content-Length"] == str(len(wav(TEXT)))
        assert sound.headers["Berth-Alias"] == "speaker"
        assert set(await loaded(berth)) == {"speaker"}
        assert (await speak(berth, "speaker")).data == wav(TEXT)  # by its alias too
        assert in_flight(berth) == [0]


@run_async
async def test_other_formats_keep_their_type(files: Files, on_omlx: FakeOmlx) -> None:
    async with both(files, on_omlx) as berth:
        for name, kind in (("mp3", "audio/mpeg"), ("opus", "audio/ogg"), ("pcm", "audio/pcm")):
            sound = await speak(berth, response_format=name)
            assert (sound.headers["Content-Type"], sound.data) == (kind, wav(TEXT))


@run_async
async def test_samples_without_a_header(files: Files, on_mlx_serve: FakeOmlx) -> None:
    async with both(files, on_mlx_serve) as berth:
        sound = await speak(berth, response_format="pcm")
        assert (sound.headers["Content-Type"], sound.data) == ("audio/pcm", wav(TEXT)[44:])


@run_async
async def test_the_request_goes_to_the_engine_unread(files: Files, either: FakeOmlx) -> None:
    more = {"speed": 1.5, "ref_audio": "UklGRg==", "response_format": "wav", "unknown": [1]}
    async with both(files, either) as berth:
        await speak(berth, **more)
        if either.received:
            body = either.received[0][0]
        else:
            got = await seen(berth)
            body = json.loads(base64.b64decode(got["images"][0]["body"]))
            assert got["asked"] == ["/props"]  # for the version: nothing about a context
            assert "--ctx-size" not in got["arguments"]
        assert body.pop("model") != "say"
        assert body == {"input": TEXT, "voice": VOICE, **more}


@run_async
async def test_the_engines_refusal_goes_to_the_client(files: Files, either: FakeOmlx) -> None:
    async with both(files, either) as berth:
        sound = await speak(berth, stream=True, response_format="pcm")
        assert (sound.status, sound.headers["Content-Type"].split(";")[0]) == (
            400,
            "application/json",
        )
        assert set(json.loads(sound.data)) <= {"error", "detail"}
        row = await usage(berth)
        assert (row["answered"], row["failed"], row["placed"]) == (0, 1, 1)


@run_async
async def test_only_names_for_speech_and_only_there(files: Files, either: FakeOmlx) -> None:
    async with both(files, either) as berth:
        refused = await speak(berth, "small")
        assert (refused.status, json.loads(refused.data)["error"]["code"]) == (400, "wrong_task")
        assert (await berth.chat("say")).error == (400, "wrong_task")
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        [entry] = [one for one in listed if one["id"] == "say"]
        assert entry["architecture"] == {"output_modalities": ["speech"]}
        assert (entry["max_model_len"], entry["context_length"]) == (None, None)
        assert (entry["berth"]["task"], entry["berth"]["ready"]) == ("speech", True)
        assert not berth.loads.state().loads


@run_async
async def test_a_request_that_names_adapters_loads_nothing(files: Files, either: FakeOmlx) -> None:
    async with both(files, either) as berth:
        for more in ({"lora_path": "/secret"}, {"a": [{"lora_paths": ["/secret"]}]}):
            sound = await speak(berth, **more)
            assert sound.status == 400
            assert "adapter files" in json.loads(sound.data)["error"]["message"]
        assert (await speak(berth, input='say "lora_path"')).status == 200


# --- A streamed answer ---


@run_async
async def test_the_events_of_mlx_serve_come_as_they_are_made(
    files: Files, on_mlx_serve: FakeOmlx
) -> None:
    async with both(files, on_mlx_serve) as berth:
        async with asked(berth, stream=True, wait=1) as answer:
            assert answer.headers["Content-Type"] == "text/event-stream"
            assert await answer.content.readuntil(PROGRESS) == b": keepalive\n\n" + PROGRESS
            assert in_flight(berth) == [1]  # the rest is still to be made
            [load] = (await berth.state())["loads"]
            [running] = load["running_requests"]
            assert running["last_output_s"] is None
            assert await answer.read() == complete(TEXT)
        row = await usage(berth)
        assert (row["answered"], row["time_to_first_token_requests"]) == (1, 0)


@run_async
async def test_the_pieces_of_omlx_come_as_they_are_made(files: Files, on_omlx: FakeOmlx) -> None:
    on_omlx.hold = True
    async with both(files, on_omlx) as berth:
        async with asked(berth, stream=True) as answer:
            assert answer.headers["Content-Type"] == "audio/wav"
            async with asyncio.timeout(5):
                assert await answer.content.readexactly(1000) == wav(TEXT)[:1000]
            assert on_omlx.known["speaker-mlx"].active == 1
            on_omlx.go_on.set()
            assert await answer.read() == wav(TEXT)[1000:]
        assert (await usage(berth))["answered"] == 1


@run_async
async def test_an_error_among_the_events_is_a_failure(files: Files, on_mlx_serve: FakeOmlx) -> None:
    async with both(files, on_mlx_serve) as berth:
        sound = await speak(berth, stream=True, fails=True)
        assert sound.data.endswith(FAILED)
        row = await usage(berth)
        assert (row["answered"], row["failed"]) == (0, 1)


@run_async
async def test_a_sound_that_is_cut_off_is_a_failure(files: Files, on_omlx: FakeOmlx) -> None:
    async with both(files, on_omlx) as berth:
        with pytest.raises(ClientPayloadError):  # the client can see that it is not whole
            await speak(berth, stream=True, cuts=True)
        row = await usage(berth)
        assert (row["answered"], row["failed"]) == (0, 1)


# --- A client that leaves ---


@run_async
@pytest.mark.parametrize("stream", [True, False])
async def test_mlx_serve_gives_the_place_back_at_once(
    files: Files, on_mlx_serve: FakeOmlx, stream: bool
) -> None:
    """It counts no speech, so there is nothing to ask."""
    async with both(files, on_mlx_serve) as berth:
        await speak(berth)
        leaving = asyncio.create_task(speak(berth, stream=stream, wait=4))
        await until(lambda: in_flight(berth) == [1])
        await asyncio.sleep(0.2)
        leaving.cancel()
        await until(lambda: in_flight(berth) == [0], 2)
        got = await seen(berth)
        assert "/metrics.json" not in got["asked"]


@run_async
@pytest.mark.parametrize("stream", [True, False])
async def test_omlx_keeps_the_place_until_it_is_done(
    files: Files, on_omlx: FakeOmlx, stream: bool
) -> None:
    """It goes on when nobody listens, and counts that. A model that needs the room waits, where an
    unload would cut the work off."""
    on_omlx.hold, on_omlx.notices_s = True, 0.6
    async with both(files, on_omlx) as berth:
        speaker = on_omlx.known["speaker-mlx"]
        leaving = asyncio.create_task(speak(berth, stream=stream))
        await until(lambda: speaker.active == 1)
        await asyncio.sleep(0.1)
        leaving.cancel()
        on_omlx.hold = False
        waiting = asyncio.create_task(berth.chat("other"))
        await asyncio.sleep(0.2)
        assert (speaker.active, on_omlx.in_memory()) == (1, ["speaker-mlx"])
        [first, _] = (await berth.state())["loads"]
        assert [one["client_left"] for one in first["running_requests"]] == [True]
        assert (await waiting).status == 200
        assert on_omlx.aborted == 0


@run_async
async def test_a_request_stopped_by_hand(files: Files, either: FakeOmlx) -> None:
    either.hold, either.notices_s = True, 0.3
    async with both(files, either) as berth:
        speaking = asyncio.create_task(speak(berth, wait=3))
        await until(lambda: in_flight(berth) == [1])
        async with asyncio.timeout(5):
            while not (running := (await berth.state())["loads"][0]["running_requests"]):
                await asyncio.sleep(0.02)
        assert (await stop(berth, running[0]["id"])).status == 202
        sound = await speaking
        assert (sound.status, json.loads(sound.data)["error"]["code"]) == (400, "request_stopped")
        await until(lambda: in_flight(berth) == [0])


# --- What is known and kept ---


@run_async
async def test_the_management_api_knows_the_task(files: Files, either: FakeOmlx) -> None:
    async with both(files, either) as berth:
        manager = Manager(berth)
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data
        name = "pictures" if "pictures" in files.host["engines"] else "omlx"
        [engine] = [one for one in host["engines"] if one["name"] == name]
        assert "speech" in engine["tasks"]
        assert engine["context_length"] is None
        body = {"alias": "speaker", "profile": {"task": "speech", "idle_unload_s": 60}}
        assert (await manager.edit("PUT", "workloads/talk", body)).status == 200
        for workload in ("say", "talk"):
            served = (await manager.entries())["workloads"][workload]["served"]
            assert (served["engine"], served["task"]) == (name, "speech")
        assert (await speak(berth, "talk")).data == wav(TEXT)


@run_async
async def test_usage_counts_the_request_without_tokens(files: Files, either: FakeOmlx) -> None:
    async with both(files, either) as berth:
        assert (await speak(berth)).status == 200
        row = await usage(berth)
        assert (row["answered"], row["placed"], row["tokens_unknown"]) == (1, 1, 0)
        assert (row["input_tokens"], row["output_tokens"]) == (0, 0)
        assert row["time_to_first_token_requests"] == 0
        [kept] = (await berth.call("GET", "/api/v1/requests", headers=OPERATOR)).data["requests"]
        assert (kept["task"], kept["alias"], kept["outcome"]) == ("speech", "speaker", "answered")
        assert (kept["input_tokens"], kept["output_tokens"]) == (None, None)
        assert (kept["time_to_first_token_s"], kept["output_tokens_per_s"]) == (None, None)


@run_async
async def test_nothing_of_a_request_is_logged_or_kept(
    files: Files, either: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    spoken = base64.b64encode(wav(TEXT))[80:120].decode()
    async with both(files, either) as berth:
        for more in ({}, {"stream": True}, {"stream": True, "response_format": "pcm"}):
            await speak(berth, ref_audio="PRIVATE-sound", **more)
        await speak(berth, lora_path="PRIVATE")
        assert "PRIVATE" not in json.dumps(await berth.state())
    said = [one.getMessage() for one in caplog.records if one.name == "berth.front_door"]
    assert any(f"answered: POST {PATH} for say from client unnamed, 200" in one for one in said)
    kept = [one.read_bytes() for one in (files.root / "data").rglob("*") if one.is_file()]
    assert kept
    for text in (caplog.text, *(one.decode("latin-1") for one in kept)):
        assert "PRIVATE" not in text
        assert spoken not in text
        assert "RIFF" not in text


# --- The answer goes through as it comes ---


def test_no_sound_is_held_or_read_as_an_error() -> None:
    facts = AnswerFacts(SPEECH_PATH)
    answer = PassedOn(facts, streamed=False)
    for sound in (wav("short"), wav("long" * 1000)):
        assert answer.feed(sound) == sound
        assert (answer.held(), answer.end()) == (b"", b"")
    assert not facts.error


def test_chat_and_speech_have_paths_of_their_own() -> None:
    assert SPEECH_PATH == PATH != CHAT
