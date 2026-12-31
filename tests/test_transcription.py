"""Recordings to text, on `mlx-serve` and on oMLX: the configuration, and fake engines behind the
whole of Berth. Nothing here has met a real one."""

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from serving import run_async
from test_answer_facts import of_stream
from test_engine_settings import with_engine
from test_front_door import CHAT, OPERATOR, USER, Answer, Door
from test_management import Manager
from test_mlx_serve import cleaned, get, in_flight, loaded, profile
from test_mlx_serve_images import EDIT, GENERATE, add_pictures, draw, opened, seen, studio
from test_omlx import omlx, quick, until
from test_settings import shown
from test_web_ui import SCRIPTS

from berth.answer_facts import TRANSCRIPTIONS_PATH
from berth.mlx_serve import build_command

__all__ = ["cleaned", "omlx", "quick", "studio"]  # fixtures

RECORDING = (
    b'RIFF\r\n\r\n--\r\nContent-Disposition: form-data; name="model"\r\n\r\nother\r\n--x--\r\n\n'
    + bytes(range(256)) * 20
    + b"\r\n"
)
"""With line ends, and with what looks like a part of the form."""

CURL = "------------------------BAE9HXxkf58vkYEdjVdJzV"
SDK = "a31e71b6f56403f957022fd573ab2a4d"
FROM_CURL = (
    b'--%b\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
    b"Content-Type: application/octet-stream\r\n\r\n%b\r\n"
    b'--%b\r\nContent-Disposition: form-data; name="model"\r\n\r\nwords\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="timestamp_granularities[]"\r\n\r\nword\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="response_format"\r\n\r\njson\r\n--%b--\r\n'
) % (CURL.encode(), RECORDING, *[CURL.encode()] * 4)
"""As `curl` 8.23.0 wrote it, for `-F file=@a.wav -F model=words` and two more fields."""
FROM_SDK = (
    b'--%b\r\nContent-Disposition: form-data; name="model"\r\n\r\nwords\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="language"\r\n\r\nen\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="response_format"\r\n\r\njson\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="temperature"\r\n\r\n0.2\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="timestamp_granularities[]"\r\n\r\nword\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="timestamp_granularities[]"\r\n\r\nsegment\r\n'
    b'--%b\r\nContent-Disposition: form-data; name="file"; filename="a b\xc3\xa9%%22.wav"\r\n'
    b"Content-Type: audio/wav\r\n\r\n%b\r\n--%b--\r\n"
) % (*[SDK.encode()] * 7, RECORDING, SDK.encode())
"""As the `openai` package 3.77.0 wrote it with httpx 0.29.0."""


def typed(boundary: str) -> dict[str, str]:
    return USER | {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def form(model: str | None = "words", recording: bytes = RECORDING, **more: str) -> bytes:
    """With the boundary of `curl`."""
    fields = ({} if model is None else {"model": model}) | more
    parts = [
        f'--{CURL}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    head = f'--{CURL}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
    return b"".join([*parts, head.encode(), recording, f"\r\n--{CURL}--\r\n".encode()])


async def send(berth: Door, body: bytes) -> tuple[int, str, bytes]:
    """The status, content type and body of an answer that need not be JSON."""
    url = f"http://127.0.0.1:{berth.port}{TRANSCRIPTIONS_PATH}"
    async with berth.session.post(url, data=body, headers=typed(CURL)) as answer:
        return answer.status, answer.headers["Content-Type"], await answer.read()


async def transcribe(berth: Door, body: bytes, boundary: str = CURL) -> Answer:
    return await berth.call("POST", TRANSCRIPTIONS_PATH, body, typed(boundary))


@pytest.fixture
def on_mlx_serve(files: Files, studio: FakeOmlx) -> FakeOmlx:
    """The engine `pictures` is for transcription, with the model `painter`, which is `words`. The
    oMLX beside it has nothing to do."""
    files.host["engines"]["pictures"]["tasks"] = ["transcription"]
    files.store["model_defaults"]["painter"]["profile"]["task"] = "transcription"
    files.store["workloads"]["words"] = files.store["workloads"].pop("draw")
    return studio


@pytest.fixture
def on_omlx(files: Files, omlx: FakeOmlx) -> FakeOmlx:
    """The model `other` of oMLX is for transcription, and is `words`."""
    omlx.known["other-mlx"].type = "audio_stt"
    files.store["model_defaults"]["other"]["profile"]["task"] = "transcription"
    files.store["workloads"]["words"] = {"alias": "other"}
    return omlx


Received = Callable[[Door], Awaitable[list[tuple[bytes, str]]]]


@pytest.fixture(params=["mlx-serve", "omlx"])
def engine(request: pytest.FixtureRequest) -> tuple[FakeOmlx, str, str, Received]:
    """The oMLX that runs, the alias of `words`, the engine's own name for it, and what that engine
    got: each form with its content type."""
    if request.param == "omlx":
        fake = request.getfixturevalue("on_omlx")

        async def from_omlx(berth: Door) -> list[tuple[bytes, str]]:
            return fake.recordings

        return fake, "other", "other-mlx", from_omlx

    async def from_mlx_serve(berth: Door) -> list[tuple[bytes, str]]:
        got = (await seen(berth))["recordings"]
        return [(base64.b64decode(one["body"]), one["type"]) for one in got]

    return request.getfixturevalue("on_mlx_serve"), "painter", "painter", from_mlx_serve


# --- The configuration ---


def test_the_command_line() -> None:
    wanted = profile(task="transcription", context_length=None, parallel=1)
    built = build_command(["mlx-serve"], port=9300, model=Path("ear"), draft=None, profile=wanted)
    assert built == [
        *("mlx-serve", "--host", "127.0.0.1", "--port", "9300", "--model", "ear"),
        *("--log-file", "off", "--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"),
        *("--no-drafter", "--no-plugins", "--metrics"),
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"tasks": ["chat", "transcription"]}, "needs an engine of its own"),
        ({"tasks": ["images", "transcription"]}, "needs an engine of its own"),
        (
            {"context_length": {"default": 4096, "max": 8192}},
            "engines.pictures.context_length: is not for an engine for transcription",
        ),
        ({"settings": ["task", "context_length"]}, "transcription has no context_length"),
        ({"settings": ["task", "parallel"]}, "an engine for transcription has no parallel"),
        ({"settings": ["task", "drafting"]}, "an engine for transcription has no drafting"),
        ({"settings": ["memory_gb"]}, "nothing can ask for transcription"),
    ],
)
def test_a_bad_engine_for_transcription(files: Files, change: dict[str, Any], message: str) -> None:
    add_pictures(files, **{"tasks": ["transcription"], **change})
    files.store["model_defaults"]["painter"]["profile"] = {"task": "transcription"}
    with pytest.raises(Exception, match=message):
        files.check()


@pytest.mark.parametrize("engine", ["mlx-serve", "omlx"], indirect=True)
def test_a_good_one_has_no_context_and_one_request_at_a_time(
    files: Files, engine: tuple[FakeOmlx, str, str, Received]
) -> None:
    files.host["engines"]["omlx"]["endpoint"] = "http://127.0.0.1:8001"
    checked = files.check()
    assert not checked.problems
    wanted = checked.names["words"].profile
    assert (wanted.task, wanted.context_length, wanted.parallel) == ("transcription", None, 1)


@pytest.mark.parametrize("asked", ["quick", "llama", "pictures"])
def test_an_engine_without_the_task(files: Files, studio: FakeOmlx, asked: str) -> None:
    files.store["workloads"]["words"] = {
        "alias": "coder" if asked == "llama" else "small",
        "engine": asked,
        "profile": {"task": "transcription"},
    }
    assert f"engine {asked} cannot serve the task transcription" in reasons(files.check())


@run_async
async def test_a_model_that_omlx_uses_for_something_else(files: Files, on_omlx: FakeOmlx) -> None:
    on_omlx.known["other-mlx"].type = "llm"
    async with opened(files, on_omlx) as berth:
        answer = await transcribe(berth, form())
        assert answer.status >= 400
        assert "transcription" in answer.message
        assert on_omlx.log == []


# --- Requests ---


@pytest.mark.parametrize(
    ("body", "boundary"), [(FROM_CURL, CURL), (FROM_SDK, SDK)], ids=["curl", "openai"]
)
@run_async
async def test_a_form_of_a_usual_client(
    files: Files, engine: tuple[FakeOmlx, str, str, Received], body: bytes, boundary: str
) -> None:
    fake, alias, own_name, received = engine
    async with opened(files, fake) as berth:
        answer = await transcribe(berth, body, boundary)
        assert answer.status == 200, answer.data
        assert answer.data["text"].startswith("hello")
        assert answer.headers["Berth-Alias"] == alias
        [(got, kind)] = await received(berth)
        assert kind == typed(boundary)["Content-Type"]
        assert RECORDING in got
        assert got == body.replace(b"\r\nwords\r\n", f"\r\n{own_name}\r\n".encode())


@run_async
async def test_a_form_berth_cannot_use_loads_nothing(
    files: Files, engine: tuple[FakeOmlx, str, str, Received]
) -> None:
    whole = form()
    twice = whole[: whole.index(CURL.encode(), 40) - 2] + whole
    bad = {
        "no part 'model'": [form(None)],
        "more than one part 'model'": [twice],
        "for certain": [form()[:-10], form()[:300], b"before" + form(), b"", b'{"model":"words"}'],
        "adapter files": [form(lora_path="/secret")],
    }
    async with opened(files, engine[0]) as berth:
        for reason, bodies in bad.items():
            for body in bodies:
                answer = await transcribe(berth, body)
                assert answer.error == (400, None)
                assert reason in answer.message
                assert "image" not in answer.message
        answer = await berth.call("POST", TRANSCRIPTIONS_PATH, b'{"model":"words"}')
        assert (answer.error, answer.message) == (
            (400, None),
            "This endpoint takes a multipart form.",
        )
        assert (await transcribe(berth, form("nobody"))).error == (404, "model_not_found")
        assert not berth.loads.state().loads


@run_async
async def test_each_endpoint_is_for_its_task(
    files: Files, engine: tuple[FakeOmlx, str, str, Received]
) -> None:
    async with opened(files, engine[0]) as berth:
        answer = await transcribe(berth, form("chat"))
        assert answer.error == (400, "wrong_task")
        assert answer.message == "chat is for chat, and this endpoint is for transcription."
        for path in (CHAT, "/v1/embeddings", "/v1/rerank", GENERATE, "/v1/video/generations"):
            assert (await draw(berth, "words", path)).error == (400, "wrong_task")
        assert (await berth.call("POST", EDIT, form(), typed(CURL))).error == (400, "wrong_task")
        assert not berth.loads.state().loads


@run_async
async def test_a_recording_that_is_too_large(
    files: Files, engine: tuple[FakeOmlx, str, str, Received], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("berth.forward.MAX_REQUEST_BYTES", 10_000)
    async with opened(files, engine[0]) as berth:
        large = await transcribe(berth, form(recording=b"x" * 20_000))
        other = await berth.call("POST", CHAT, b"x" * 20_000)
        assert (large.error, large.message) == (other.error, other.message)
        assert large.error == (413, None)
        assert not berth.loads.state().loads


# --- Answers ---


@pytest.mark.parametrize("heard", ["hello", '{"model": "painter"}', '[{"model":"painter"', ""])
@run_async
async def test_plain_text_is_not_touched(files: Files, on_mlx_serve: FakeOmlx, heard: str) -> None:
    async with opened(files, on_mlx_serve) as berth:
        status, kind, text = await send(berth, form(response_format="text", heard=heard))
        assert (status, kind) == (200, "text/plain; charset=utf-8")
        assert text == heard.encode() + b"\n"


@run_async
async def test_the_other_formats_of_mlx_serve(files: Files, on_mlx_serve: FakeOmlx) -> None:
    async with opened(files, on_mlx_serve) as berth:
        assert await send(berth, form()) == (200, "application/json", b'{"text": "hello"}')
        answer = await transcribe(berth, form(response_format="verbose_json"))
        assert answer.data == {
            **{"task": "transcribe", "language": "en", "duration": 1.0, "text": "hello"},
        }
        # What it refuses is its own error.
        for more in ({"response_format": "srt"}, {"stream": "true"}):
            answer = await transcribe(berth, form(**more))
            assert answer.status == 400
            assert answer.headers["Berth-Alias"] == "painter"
        answer = await transcribe(berth, form(recording=b"ID3"))
        assert answer.message == "only WAV is supported"

    engine = files.host["engines"]["pictures"]
    engine["program"] = engine["program"].removesuffix("well") + "has-times"
    async with opened(files, on_mlx_serve) as berth:
        status, kind, text = await send(berth, form(response_format="srt"))
        assert (status, kind) == (200, "text/plain; charset=utf-8")
        assert text == b"1\n00:00:00,000 --> 00:00:01,000\nhello\n\n"


@pytest.mark.parametrize("names_model", [False, True])
@run_async
async def test_a_stream_and_the_name_of_the_model(
    files: Files, on_omlx: FakeOmlx, names_model: bool
) -> None:
    on_omlx.names_model = names_model
    named = {"model": "words"} if names_model else {}
    async with opened(files, on_omlx) as berth:
        whole = await transcribe(berth, form())
        assert whole.data == named | {
            **{"text": "hello you", "language": "en", "duration": 1.0, "segments": []},
        }
        status, kind, body = await send(berth, form(stream="true"))
        assert (status, kind) == (200, "text/event-stream")
        assert body.endswith(b"}\n\n")
        events = [json.loads(line.removeprefix(b"data: ")) for line in body.split(b"\n\n")[:-1]]
        assert [one["type"] for one in events] == [
            *["transcript.text.delta"] * 2,
            "transcript.text.done",
        ]
        assert "".join(one["delta"] for one in events[:2]) == events[2]["text"] == "hello you"
        assert all(("model" in one) == names_model for one in events)
        assert all(one.get("model", "words") == "words" for one in events)


def test_the_last_event_of_a_stream() -> None:
    delta = {"type": "transcript.text.delta", "delta": "transcript.text.done"}
    assert not of_stream(TRANSCRIPTIONS_PATH, delta).finished
    assert of_stream(TRANSCRIPTIONS_PATH, delta, {"type": "transcript.text.done"}).finished


# --- Places ---


def test_neither_engine_is_left_before_it_is_asked(files: Files, on_mlx_serve: FakeOmlx) -> None:
    """Both count a transcription. An image is in no count of `mlx-serve`."""
    files.host["engines"]["omlx"]["endpoint"] = "http://127.0.0.1:8001"
    engines = files.check().config.engines
    assert not engines["pictures"].is_left_at_once("transcription")
    assert not engines["omlx"].is_left_at_once("transcription")
    assert engines["pictures"].is_left_at_once("images")


@run_async
async def test_one_at_a_time_on_mlx_serve(files: Files, on_mlx_serve: FakeOmlx) -> None:
    async with opened(files, on_mlx_serve) as berth:
        await transcribe(berth, form())
        asked = [asyncio.create_task(transcribe(berth, form(wait="0.3"))) for _ in range(3)]
        await asyncio.sleep(0.15)
        [load] = berth.loads.state().loads
        assert (load.in_flight, load.queued) == (1, 2)
        assert {answer.status for answer in await asyncio.gather(*asked)} == {200}
        assert (await seen(berth))["most_requests_at_once"] == 1


@run_async
async def test_one_at_a_time_on_omlx(files: Files, on_omlx: FakeOmlx) -> None:
    on_omlx.answer_s = 0.05
    async with opened(files, on_omlx) as berth:
        answers = await asyncio.gather(*(transcribe(berth, form()) for _ in range(4)))
        assert {answer.status for answer in answers} == {200}
        assert on_omlx.most_active == 1


@run_async
async def test_a_client_that_leaves_mlx_serve(files: Files, on_mlx_serve: FakeOmlx) -> None:
    """Unlike an image it is among the engine's running requests, so the engine is asked."""
    async with opened(files, on_mlx_serve) as berth:
        await transcribe(berth, form())
        [instance] = berth.loads._instances.values()
        asked = asyncio.create_task(transcribe(berth, form(wait="1.5")))
        await until(lambda: in_flight(berth) == [1])
        await asyncio.sleep(0.3)
        asked.cancel()
        await asyncio.sleep(0.6)
        assert in_flight(berth) == [1]
        await until(lambda: in_flight(berth) == [0])
        assert "/metrics.json" in (await get(instance.url + "/seen"))["asked"]


@run_async
async def test_a_client_that_leaves_omlx_before_the_first_text(
    files: Files, on_omlx: FakeOmlx
) -> None:
    on_omlx.hold, on_omlx.notices_s = True, 0.5
    async with opened(files, on_omlx) as berth:
        asked = asyncio.create_task(transcribe(berth, form()))
        await until(lambda: on_omlx.known["other-mlx"].active == 1)
        await asyncio.sleep(0.05)  # until it waits
        asked.cancel()
        on_omlx.hold = False
        waiting = asyncio.create_task(berth.chat("small"))
        await asyncio.sleep(0.2)
        assert on_omlx.in_memory() == ["other-mlx"]
        assert in_flight(berth) == [1, 0]
        assert (await waiting).status == 200
        assert on_omlx.aborted == 0


@run_async
async def test_a_client_that_leaves_a_stream_of_omlx(files: Files, on_omlx: FakeOmlx) -> None:
    on_omlx.hold, on_omlx.notices_s = True, 3
    async with opened(files, on_omlx) as berth:
        url = f"http://127.0.0.1:{berth.port}{TRANSCRIPTIONS_PATH}"
        body = form(stream="true")
        async with berth.session.post(url, data=body, headers=typed(CURL)) as answer:
            assert b"hello" in await answer.content.readuntil(b"\n\n")
            [one] = berth.loads.state().loads[0].running_requests
            assert (one.name, one.endpoint) == ("words", f"POST {TRANSCRIPTIONS_PATH}")
            assert one.last_output_s is not None
        async with asyncio.timeout(2):  # before the engine is done
            while in_flight(berth) != [0]:
                await asyncio.sleep(0.02)
        assert on_omlx.known["other-mlx"].active == 1


@run_async
async def test_one_that_is_stopped_by_hand(files: Files, on_omlx: FakeOmlx) -> None:
    on_omlx.hold = True
    async with opened(files, on_omlx) as berth:
        asked = asyncio.create_task(transcribe(berth, form()))
        await until(lambda: on_omlx.known["other-mlx"].active == 1)
        [one] = berth.loads.state().loads[0].running_requests
        stopped = await berth.call("POST", f"/api/v1/requests/{one.id}/stop", headers=OPERATOR)
        assert stopped.status == 202
        assert (await asked).error == (400, "request_stopped")
        await until(lambda: in_flight(berth) == [0])


# --- What Berth says and keeps ---


@run_async
async def test_the_engine_is_kept_through_the_management_api(
    files: Files, on_mlx_serve: FakeOmlx
) -> None:
    """The Engines page saves with the same call."""
    async with opened(files, on_mlx_serve) as berth:
        now = (await shown(berth))["settings"]["engines"]["pictures"]
        assert now["tasks"] == ["transcription"]
        assert (await with_engine(berth, "pictures", now | {"overhead_gb": 1})).status == 200
        long = now | {"context_length": {"default": 4096, "max": 8192}}
        answer = await with_engine(berth, "pictures", long)
        assert answer.status == 422
        assert "is not for an engine for transcription" in " ".join(answer.data["reasons"])


def test_the_engines_page_knows_the_task_and_asks_for_no_context() -> None:
    script = SCRIPTS["engines.js"]
    assert '  transcription: "Transcription",' in script
    [without] = [
        line for line in script.splitlines() if '"crispasr"].includes(values.type)' in line
    ]
    assert '"transcription"' in without


@run_async
async def test_the_totals(files: Files, engine: tuple[FakeOmlx, str, str, Received]) -> None:
    fake, alias, _, _ = engine
    async with opened(files, fake) as berth:
        await transcribe(berth, form())
        streams = fake.recordings != []
        if streams:
            await send(berth, form(stream="true"))
        else:
            await send(berth, form(response_format="text"))
        await transcribe(berth, form(None))
        rows = await berth.usage("alias,task")
        [row] = [one for one in rows if one["alias"] == alias]
        assert (row["task"], row["answered"], row["placed"]) == ("transcription", 2, 2)
        # The stream of oMLX says two tokens, and Berth takes none from any transcription.
        assert (row["tokens_unknown"], row["input_tokens"], row["output_tokens"]) == (0, 0, 0)
        assert row["time_to_first_token_requests"] == streams
        answer = await berth.call("GET", "/api/v1/requests", headers=OPERATOR)
        kept = [one for one in answer.data["requests"] if one["alias"] == alias]
        assert [(one["task"], one["outcome"]) for one in kept] == [
            ("transcription", "answered")
        ] * 2
        for one in kept:
            assert (one["input_tokens"], one["output_tokens"]) == (None, None)
            assert one["output_tokens_per_s"] is None
        assert sum(one["time_to_first_token_s"] is not None for one in kept) == streams


@run_async
async def test_what_berth_says_about_it(
    files: Files, engine: tuple[FakeOmlx, str, str, Received]
) -> None:
    fake, alias, _, _ = engine
    name = "omlx" if alias == "other" else "pictures"
    async with opened(files, fake) as berth:
        assert (await berth.models())["words"]["task"] == "transcription"
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        [one] = [one for one in listed if one["id"] == "words"]
        assert (one["max_model_len"], one["context_length"]) == (None, None)
        assert one["architecture"] == {"output_modalities": ["transcription"]}
        engines = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data["engines"]
        [shown] = [one for one in engines if one["name"] == name]
        assert "transcription" in shown["tasks"]
        await transcribe(berth, form())
        assert (await loaded(berth))[alias] == name
        [workload] = [one for one in (await berth.state())["workloads"] if one["name"] == "words"]
        assert (workload["task"], workload["engine"]) == ("transcription", name)

        manager = Manager(berth)
        body = {"alias": alias, "engine": name, "profile": {"task": "transcription"}}
        assert (await manager.edit("PUT", "workloads/new", body)).status == 200
        assert (await transcribe(berth, form("new"))).status == 200
        body["profile"] |= {"context_length": 4096}
        assert (await manager.edit("PUT", "workloads/long", body)).status == 422


@run_async
async def test_nothing_of_it_is_logged_or_kept(
    files: Files, engine: tuple[FakeOmlx, str, str, Received], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    said = form(recording=b"RIFF PRIVATE", prompt="PRIVATE", heard="PRIVATE")
    said = said.replace(b"a.wav", b"PRIVATE.wav")
    async with opened(files, engine[0]) as berth:
        assert (await transcribe(berth, said)).status == 200
        assert (await send(berth, said.replace(b"heard", b"stream")))[0] == 200
        assert (await transcribe(berth, said[:-9])).status == 400
        assert (await transcribe(berth, said.replace(b"words", b"PRIVATE"))).status == 404
        assert "PRIVATE" not in json.dumps(await berth.state())
    mine = [one.getMessage() for one in caplog.records if one.name.startswith("berth")]
    wanted = f"answered: POST {TRANSCRIPTIONS_PATH} for words from client unnamed, 200"
    assert any(wanted in one for one in mine)
    assert "PRIVATE" not in "\n".join(mine)
    kept = [path for path in (files.root / "data").rglob("*") if path.is_file()]
    assert kept
    assert not [path for path in kept if b"PRIVATE" in path.read_bytes()]
