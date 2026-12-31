"""Video on `mlx-serve`: what differs from images, which tests/test_mlx_serve_images.py has. The
fake engine answers in the form of a real 26.12.6."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import USER
from test_mlx_serve import cleaned, get, in_flight, profile
from test_mlx_serve_images import GENERATE, add_pictures, draw, opened, seen, studio

from berth.answer_facts import VIDEO_PATH, AnswerFacts
from berth.answer_model import PassedOn
from berth.mlx_serve import build_command

__all__ = ["cleaned", "studio"]  # fixtures


@pytest.fixture
def films(files: Files, studio: FakeOmlx) -> FakeOmlx:
    """The engine `pictures` and its model are for video."""
    files.host["engines"]["pictures"]["tasks"] = ["video"]
    files.store["model_defaults"]["painter"]["profile"]["task"] = "video"
    return studio


def test_the_command_line() -> None:
    wanted = profile(task="video", context_length=None, parallel=1)
    built = build_command(["mlx-serve"], port=9300, model=Path("film"), draft=None, profile=wanted)
    assert built == [
        *("mlx-serve", "--host", "127.0.0.1", "--port", "9300", "--model", "film"),
        *("--log-file", "off", "--api-key-env", "BERTH_ENGINE_KEY", "--api-key-strict"),
        *("--no-drafter", "--no-plugins", "--metrics"),
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"tasks": ["images", "video"]}, "Images and video each need an engine of their own"),
        (
            {"context_length": {"default": 4096, "max": 8192}},
            "engines.pictures.context_length: is not for an engine for video",
        ),
        ({"settings": ["task", "parallel"]}, "an engine for video has no parallel"),
        ({"settings": ["memory_gb"]}, "nothing can ask for video"),
    ],
)
def test_a_bad_engine_for_video(files: Files, change: dict[str, Any], message: str) -> None:
    add_pictures(files, **{"tasks": ["video"], **change})
    files.store["model_defaults"]["painter"]["profile"] = {"task": "video"}
    with pytest.raises(Exception, match=message):
        files.check()


def test_an_engine_for_images_makes_no_video(files: Files) -> None:
    add_pictures(files)
    files.store["model_defaults"]["painter"]["profile"] = {"task": "video"}
    assert "engine pictures cannot serve the task video" in reasons(files.check())


@run_async
async def test_a_video_and_what_the_engine_got(files: Files, films: FakeOmlx) -> None:
    async with opened(files, films) as berth:
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        [film] = [one for one in listed if one["id"] == "draw"]
        assert film["architecture"] == {"output_modalities": ["video"]}
        answer = await draw(berth, path=VIDEO_PATH, num_frames=25)
        assert answer.status == 200
        assert (answer.data["format"], answer.data["audio_format"]) == ("rgb8", "pcm_s16le")
        assert answer.headers["Berth-Alias"] == "painter"
        got = await seen(berth)
        assert got["images"][0]["path"] == VIDEO_PATH
        assert got["asked"] == ["/props"]
        assert (await draw(berth, path=GENERATE)).error == (400, "wrong_task")
        assert (await draw(berth, "chat", VIDEO_PATH)).error == (400, "wrong_task")


@run_async
async def test_a_request_that_names_adapters_loads_nothing(files: Files, films: FakeOmlx) -> None:
    async with opened(files, films) as berth:
        for name in ("lora_path", "lora_paths"):
            answer = await draw(berth, path=VIDEO_PATH, **{name: ["/secret"]})
            assert answer.error == (400, None)
            assert "adapter files" in answer.message
        assert not berth.loads.state().loads


@run_async
async def test_a_place_is_free_when_the_client_leaves(files: Files, films: FakeOmlx) -> None:
    async with opened(files, films) as berth:
        await draw(berth, path=VIDEO_PATH)
        url = f"http://127.0.0.1:{berth.port}{VIDEO_PATH}"
        body = {"model": "draw", "stream": True, "wait": 5}
        async with berth.session.post(url, json=body, headers=USER) as answer:
            assert b"keepalive" in await answer.content.readuntil(b"\n\n")
            assert in_flight(berth) == [1]
        async with asyncio.timeout(2):
            while in_flight(berth) != [0]:
                await asyncio.sleep(0.02)
        assert (await get(berth.loads._instances.popitem()[1].url + "/seen"))["images"]


# --- The answer goes through as it comes ---

PROGRESS = b'data: {"type":"progress","stage":"Generating","step":1,"total":8}\n\n'


def read(*pieces: bytes, streamed: bool = True) -> AnswerFacts:
    facts = AnswerFacts(VIDEO_PATH)
    answer = PassedOn(facts, streamed)
    assert [answer.feed(piece) for piece in pieces] == list(pieces)
    assert (answer.held(), answer.end()) == (b"", b"")
    return facts


def test_a_large_event_is_not_held() -> None:
    facts = AnswerFacts(VIDEO_PATH)
    answer = PassedOn(facts, True)
    answer.feed(PROGRESS + b'data: {"type":"complete","data":"')
    for _ in range(50):
        answer.feed(b"A" * 65_536)
        assert len(answer._line) <= 65_536
    answer.feed(b'"}\n\n')
    assert not facts.error


@pytest.mark.parametrize("size", [1, 7, 1000])
def test_an_error_in_a_stream_is_seen_however_it_is_cut(size: int) -> None:
    body = b": keepalive\n\n" + PROGRESS + b'data: {"type":"error","error":{"message":"no"}}\n\n'
    assert read(*(body[at : at + size] for at in range(0, len(body), size))).error
    assert not read(PROGRESS).error


def test_an_error_after_a_long_event_is_seen() -> None:
    long = b"data: " + json.dumps({"image": "A" * 100_000}).encode() + b"\n\n"
    assert not read(long).error
    assert read(long, b'data: {"type":"error"}\n\n').error


def test_an_answer_that_is_not_streamed() -> None:
    assert read(b'{"error":', b'{"message":"no"}}', streamed=False).error
    assert not read(b'{"frames":1,"data":"', b"A" * 100_000, b'"}', streamed=False).error
