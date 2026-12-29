"""`berth videos`: the reader of the engine's answer, the jobs, and all of it in front of a Berth
with a fake engine. `ffmpeg` is a fake too, but for the tests that say so."""

import asyncio
import base64
import json
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import FormData, web
from conftest import Files
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import USER
from test_launcher import free_ports
from test_mlx_serve_images import cleaned, opened, seen, studio
from test_mlx_serve_video import films

from berth import video_file, video_jobs
from berth.answer_facts import VIDEO_PATH
from berth.cli import main
from berth.forward import new_engine_session
from berth.problems import ConfigError
from berth.serve import Stop
from berth.video_answer import (
    AnswerReader,
    BadAnswer,
    Complete,
    Data,
    EngineError,
    Progress,
    Shape,
    Sound,
)
from berth.video_jobs import Rejected, VideoSettings, frames_for, read_settings, run_videos

__all__ = ["cleaned", "films", "studio"]  # fixtures

FAKE = Path(__file__).with_name("fake_ffmpeg.py")
REAL = video_file.find_ffmpeg()
with_ffmpeg = pytest.mark.skipif(REAL is None, reason="ffmpeg is not installed")
OTHER = {"Authorization": "Bearer another-key"}
PICTURES, SOUND = bytes(range(256)) * 3, bytes(range(200))  # 16x8, 2 frames
SHAPE = {"frames": 2, "height": 8, "width": 16, "fps": 24, "format": "rgb8"}
HEARD = {"audio_sample_rate": 16000, "audio_channels": 2, "audio_format": "pcm_s16le"}


def text(data: bytes) -> str:
    return base64.b64encode(data).decode()


def event(said: dict[str, Any]) -> bytes:
    """Without spaces, as the engine writes it."""
    return b"data: " + json.dumps(said, separators=(",", ":")).encode() + b"\n\n"


def done(**changes: Any) -> bytes:
    said = {"type": "complete", **SHAPE, "data": text(PICTURES), **HEARD, "audio_data": text(SOUND)}
    return event({name: value for name, value in {**said, **changes}.items() if value is not None})


STEP = event({"type": "progress", "stage": "Generating", "step": 1, "total": 8})


# --- The answer of the engine ---


def read(body: bytes, size: int = 65_536) -> list[Any]:
    """Pieces of the same data that follow each other are put together."""
    reader, parts = AnswerReader(), []
    for at in range(0, len(body), size):
        for part in reader.feed(body[at : at + size]):
            if isinstance(part, Data) and isinstance(parts[-1], Data) and parts[-1].of == part.of:
                parts[-1] = Data(part.of, parts[-1].bytes + part.bytes)
            else:
                parts.append(part)
    return parts


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 65_536])
def test_an_answer_however_it_is_cut(size: int) -> None:
    *begun, last = read(b": keepalive\n\n" + STEP + done(), size)
    assert begun == [
        Progress(1, 8),
        Shape(16, 8, 2, 24),
        Data("pictures", PICTURES),
        Sound(16000, 2),
        Data("sound", SOUND),
    ]
    assert isinstance(last, Complete)


def test_an_answer_without_sound() -> None:
    parts = read(done(audio_data=None, **dict.fromkeys(HEARD)))
    assert [type(part) for part in parts] == [Shape, Data, Complete]


def test_nothing_large_is_held() -> None:
    reader = AnswerReader()
    head, _, _ = done().partition(text(PICTURES).encode())
    list(reader.feed(head))
    for _ in range(50):
        [part] = reader.feed(b"A" * 65_536)
        assert len(part.bytes) == 49_152
        assert len(reader._line) < 200


@pytest.mark.parametrize(
    "said", [{"error": {"message": "no room"}}, {"message": "no room", "code": "out_of_memory"}]
)
def test_an_error_of_the_engine(said: dict[str, Any]) -> None:
    with pytest.raises(EngineError, match="no room"):
        read(STEP + event({"type": "error", **said}), 5)


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (done(format="rgb16"), "unknown form"),
        (done(audio_format="mp3"), "unknown form"),
        (done(width=None), "width is missing"),
        (done(fps=0), "fps is missing"),
        (done(data="AA*A"), "not base64"),
        (done(data="AAAAA"), "not base64"),
        (event({"type": "progress", "data": "AAAA"}), "not the last"),
        (b"data: {no}\n\n", "cannot be read"),
        (b"data: " + b"x" * 70_000, "too long"),
    ],
)
def test_an_answer_that_cannot_be_used(body: bytes, why: str) -> None:
    with pytest.raises(BadAnswer, match=why):
        read(body)


# --- What a request asks for ---


@pytest.mark.parametrize(
    ("seconds", "frames"), [(1, 25), (2, 49), (4, 97), (5, 121), (12, 289), (0.1, 9), (0.4, 9)]
)
def test_the_number_of_frames(seconds: float, frames: int) -> None:
    assert frames_for(seconds) == frames


def asked(names: tuple[str, ...] = ("film",), **given: Any) -> dict[str, Any]:
    settings = VideoSettings(folder=str(Path.cwd()))
    given = {"prompt": "a cat", **given}
    job = video_jobs.new_job(given, None, settings, list(names), b"", "")
    assert job.asked is not None
    return job.asked


def test_what_berth_is_asked() -> None:
    everything = {"width": 1280, "height": 704, "num_frames": 97, "stream": True}
    assert asked() == {"model": "film", "prompt": "a cat", **everything}
    more = asked(model="other", size="768X512", seconds="2", seed="7", decoder="conv", user="me")
    assert more == {
        **{"model": "other", "prompt": "a cat", "width": 768, "height": 512, "num_frames": 49},
        **{"stream": True, "seed": 7, "decoder": "conv"},
    }
    assert asked(size="auto", num_frames=17, seconds=4)["num_frames"] == 17


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"prompt": " "}, "prompt is required"),
        ({"prompt": "x" * 8001}, "prompt is required"),
        ({"prompt": 5}, "prompt must be text"),
        ({"size": "big"}, "size must be"),
        ({"seconds": "61"}, "seconds must be"),
        ({"seconds": "0"}, "seconds must be"),
        ({"seconds": "1e1"}, "seconds must be"),
        ({"seed": "-1"}, "seed must be"),
        ({"lora_path": "/secret"}, "Not supported here: lora_path"),
        ({"model": "a\nb"}, "model is not a name"),
        ({"model": "x" * 201}, "model is not a name"),
        ({"names": ()}, "model is required"),
        ({"names": ("a", "b")}, "model is required"),
    ],
)
def test_a_request_that_is_refused(given: dict[str, Any], why: str) -> None:
    with pytest.raises(Rejected, match=why):
        asked(**given)


# --- The settings and the start ---


def written(root: Path, **settings: Any) -> Path:
    file = root / "videos.yml"
    file.write_text(json.dumps({"folder": str(root / "videos"), **settings}), encoding="utf-8")
    return file


def test_the_settings(tmp_path: Path) -> None:
    settings = read_settings(written(tmp_path))
    assert (str(settings.listen), settings.berth) == ("127.0.0.1:8090", "http://127.0.0.1:8080")
    for wrong, why in (
        ({"listen": "8090"}, "listen: must be an IP address and a port"),
        ({"berth": "http://berth.example.lan/v1"}, "berth: must be an http or https URL"),
        ({"folder": "videos"}, "folder: must be an absolute path"),
        ({"key": "x"}, "key: is not a known setting"),
        ({"default_size": "big"}, "default_size: "),
    ):
        with pytest.raises(ConfigError, match=why):
            read_settings(written(tmp_path, **wrong))


def test_the_example(tmp_path: Path) -> None:
    text = (Path(__file__).parent.parent / "config/berth-videos.example.yml").read_text("utf-8")
    file = tmp_path / "videos.yml"
    # The path is not an absolute one on Windows.
    folder = (tmp_path / "videos").as_posix()
    file.write_text(text.replace("/usr/local/var/berth-videos", folder), encoding="utf-8")
    settings = read_settings(file)
    given = settings.model_dump(exclude={"folder"})
    assert given == VideoSettings(folder=folder).model_dump(exclude={"folder"})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(video_file, "_command", lambda _: [sys.executable, str(FAKE)])
    monkeypatch.setattr(video_file, "find_ffmpeg", lambda: FAKE)
    monkeypatch.setattr(video_jobs, "find_ffmpeg", lambda: FAKE)
    return monkeypatch


def test_what_stops_the_start(
    tmp_path: Path, fake: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.setenv("BROKEN", "encoders")
    assert main(["videos", "--config", str(written(tmp_path))]) == 1
    assert "videos.yml: ffmpeg: has no encoder libx264" in capsys.readouterr().err
    fake.setattr(video_jobs, "find_ffmpeg", lambda: None)
    assert main(["videos", "--config", str(written(tmp_path))]) == 1
    assert "no ffmpeg was found" in capsys.readouterr().err


# --- The jobs, in front of something that answers like Berth ---


class FakeBerth:
    """`answers` are given one after the other, the last one again and again."""

    def __init__(self) -> None:
        self.answers: list[Callable[[], web.Response] | bytes] = [STEP + done()]
        self.got: list[tuple[str | None, dict[str, Any]]] = []
        self.hold = asyncio.Event()
        self.hold.set()
        self.left = 0

    async def models(self, request: web.Request) -> web.Response:
        if request.headers.get("Authorization") not in (
            USER["Authorization"],
            "Bearer another-key",
        ):
            return web.json_response({}, status=401)
        tasks = {"film": "video", "talk": "chat", "broken": None}
        rows = [{"id": name, "berth": {"task": task}} for name, task in tasks.items()]
        return web.json_response({"object": "list", "data": rows})

    async def make(self, request: web.Request) -> web.StreamResponse:
        self.got.append((request.headers.get("Authorization"), await request.json()))
        answer = self.answers[0] if len(self.answers) == 1 else self.answers.pop(0)
        if not isinstance(answer, bytes):
            return answer()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(STEP)
        try:
            await self.hold.wait()
        except asyncio.CancelledError:
            self.left += 1
            raise
        await response.write(answer)
        return response


class Client:
    def __init__(self, port: int, berth: Any, folder: Path) -> None:
        self.url, self.berth, self.folder = f"http://127.0.0.1:{port}/v1", berth, folder
        self.session = new_engine_session()

    async def call(
        self, method: str, path: str, headers: dict[str, str] = USER, **more: Any
    ) -> tuple[int, Any]:
        async with self.session.request(method, self.url + path, headers=headers, **more) as answer:
            if answer.content_type != "application/json":
                return answer.status, await answer.read()
            return answer.status, await answer.json()

    async def create(self, headers: dict[str, str] = USER, **given: Any) -> dict[str, Any]:
        """As Open WebUI does: always a form in parts."""
        form = FormData(default_to_multipart=True)
        for name, value in {"model": "film", "prompt": "a cat", **given}.items():
            form.add_field(name, value)
        status, job = await self.call("POST", "/videos", headers, data=form)
        assert status == 200, job
        return job

    async def until(self, job_id: str, *states: str) -> dict[str, Any]:
        async with asyncio.timeout(20):
            while True:
                _, job = await self.call("GET", f"/videos/{job_id}")
                if job["status"] in states:
                    return job
                assert job["status"] in ("queued", "in_progress"), job
                await asyncio.sleep(0.02)

    async def failed(self, **given: Any) -> str:
        job = await self.until((await self.create(**given))["id"], "failed")
        return job["error"]["message"]


@asynccontextmanager
async def videos(
    root: Path, berth_url: str, berth: Any, forget_at_once: bool = False, **more: Any
) -> AsyncIterator[Client]:
    port = free_ports(1)
    settings = read_settings(written(root, berth=berth_url, listen=f"127.0.0.1:{port}", **more))
    if forget_at_once:  # less than can be set
        settings = settings.model_copy(update={"keep_minutes": 0})
    stop, listening = Stop(), asyncio.Event()
    task = asyncio.create_task(run_videos(settings, "videos.yml", stop, listening.set))
    waiting = asyncio.create_task(listening.wait())
    await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if task.done():
        task.result()
    client = Client(port, berth, settings.folder)
    try:
        yield client
    finally:
        await client.session.close()
        stop.ask()
        await task
        assert not list(settings.folder.iterdir())


@asynccontextmanager
async def beside(root: Path, **more: Any) -> AsyncIterator[Client]:
    berth = FakeBerth()
    app = web.Application()
    app.router.add_get("/v1/models", berth.models)
    app.router.add_post(VIDEO_PATH, berth.make)
    runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        async with videos(root, url, berth, **more) as client:
            yield client
    finally:
        await runner.cleanup()


@run_async
async def test_a_video_from_the_request_to_the_file(
    tmp_path: Path, fake: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", "berth")
    async with beside(tmp_path) as client:
        client.berth.hold.clear()
        job = await client.create(prompt="a secret cat", seconds="2", size="1280x720")
        assert (job["object"], job["status"], job["seconds"]) == ("video", "queued", "2.04167")
        path = f"/videos/{job['id']}"
        await client.until(job["id"], "in_progress")
        assert (await client.call("GET", path + "/content"))[0] == 409
        client.berth.hold.set()
        ended = await client.until(job["id"], "completed")
        assert (ended["size"], ended["progress"], ended["error"]) == ("16x8", 100, None)
        assert ended["expires_at"] == ended["completed_at"] + 3600

        status, film = await client.call("GET", path + "/content")
        assert (status, json.loads(film)) == (
            200,
            {
                **{"size": "16x8", "pictures": len(PICTURES), "seconds": "0.083333"},
                "sound": ["16000", "2", len(SOUND)],
            },
        )
        # A browser asks for a part of the file.
        ranged = {**USER, "Range": "bytes=0-3"}
        assert await client.call("GET", path + "/content", ranged) == (206, film[:4])
        assert (await client.call("GET", path + "/content?variant=thumbnail"))[0] == 400
        [(key, body)] = client.berth.got
        assert key == USER["Authorization"]
        assert body == {
            **{"model": "film", "prompt": "a secret cat", "stream": True},
            **{"width": 1280, "height": 720, "num_frames": 49},
        }
        assert [path.name for path in client.folder.iterdir()] == [f"{job['id']}.mp4"]
    assert "secret" not in caplog.text and "inference-key" not in caplog.text


@run_async
async def test_only_its_owner_knows_a_video(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    async with beside(tmp_path) as client:
        job = await client.create()
        await client.until(job["id"], "completed")
        for method, path in (("GET", ""), ("GET", "/content"), ("DELETE", "")):
            for headers, status in ((OTHER, 404), ({}, 401)):
                assert (await client.call(method, f"/videos/{job['id']}{path}", headers))[
                    0
                ] == status
        assert (await client.call("GET", "/videos", OTHER))[1]["data"] == []
        assert [one["id"] for one in (await client.call("GET", "/videos"))[1]["data"]] == [
            job["id"]
        ]
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic eA=="}):
            status, said = await client.call("POST", "/videos", headers, json={"prompt": "x"})
            assert (status, said["error"]["code"]) == (401, "invalid_api_key")
        assert len(client.berth.got) == 1


@run_async
async def test_the_queue(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    async with beside(tmp_path, max_waiting=2) as client:
        client.berth.hold.clear()
        first = await client.create()
        await client.until(first["id"], "in_progress")
        waiting = [await client.create(prompt=prompt) for prompt in ("second", "third")]
        status, said = await client.call("POST", "/videos", json={"prompt": "x"})
        assert (status, said["error"]["code"]) == (429, "queue_full")

        # One that waits never reaches Berth, and one that is being made ends there.
        assert (await client.call("DELETE", f"/videos/{waiting[0]['id']}"))[1]["deleted"]
        assert (await client.call("DELETE", f"/videos/{first['id']}"))[0] == 200
        assert (await client.call("GET", f"/videos/{first['id']}"))[0] == 404
        await client.until(waiting[1]["id"], "in_progress")
        client.berth.hold.set()
        await client.until(waiting[1]["id"], "completed")
        assert [body["prompt"] for _, body in client.berth.got] == ["a cat", "third"]
        assert client.berth.left == 1


def refusal(status: int, message: str, **headers: str) -> Callable[[], web.Response]:
    return lambda: web.json_response(
        {"error": {"message": message}}, status=status, headers=headers
    )


@run_async
async def test_berth_is_asked_again_while_it_is_a_matter_of_time(
    tmp_path: Path, fake: pytest.MonkeyPatch
) -> None:
    busy = refusal(503, "The model waits for room.", **{"Retry-After": "0"})
    async with beside(tmp_path) as client:
        client.berth.answers = [busy, STEP + done()]
        await client.until((await client.create())["id"], "completed")
        assert len(client.berth.got) == 2
        client.berth.answers = [refusal(503, "It can never fit.")]
        assert await client.failed() == "It can never fit."
        client.berth.answers = [refusal(400, "too large", **{"Retry-After": "1"})]
        assert await client.failed() == "too large"
        assert len(client.berth.got) == 4


@run_async
async def test_berth_is_not_asked_for_ever(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    async with beside(tmp_path, wait_minutes=0) as client:
        client.berth.answers = [refusal(503, "Still waiting.", **{"Retry-After": "10"})]
        assert await client.failed() == "Still waiting."


@run_async
async def test_what_a_failed_job_says(
    tmp_path: Path, fake: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with beside(tmp_path) as client:
        for answer, why in (
            (event({"type": "error", "error": {"message": "no room"}}), "no room"),
            (STEP, "it ends too early"),
            (done(frames=3), "it has fewer pictures than it says"),
            (done(frames=1), "it has more pictures than it says"),
            (done() + done(), "it has pictures twice"),
        ):
            client.berth.answers = [answer]
            assert why in await client.failed()
        client.berth.answers = [done()]
        fake.setenv("BROKEN", "encode")
        assert await client.failed() == "The video could not be encoded."
        assert "ffmpeg ended with exit code 3: cannot write ..." in caplog.text
        assert str(client.folder) not in caplog.text
        assert not list(client.folder.iterdir())
        fake.delenv("BROKEN")
        await client.until((await client.create())["id"], "completed")  # and the next one works


@run_async
async def test_a_first_picture(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    async with beside(tmp_path) as client:

        def form(picture: bytes) -> FormData:
            form = FormData({"model": "film", "prompt": "it moves"})
            form.add_field("input_reference", picture, filename="a.png", content_type="image/png")
            return form

        status, job = await client.call("POST", "/videos", data=form(b"\x89PNG\r\n\x1a\nCATS"))
        assert status == 200
        await client.until(job["id"], "completed")
        [(_, body)] = client.berth.got
        assert base64.b64decode(body["first_frame_image"]) == b"PNG of CATS"

        # The engine would make a video without it and say nothing.
        _, job = await client.call("POST", "/videos", data=form(b"#EXTM3U"))
        said = (await client.until(job["id"], "failed"))["error"]["message"]
        assert said == "The first picture must be a PNG, JPEG or WebP."
        assert len(client.berth.got) == 1


@run_async
async def test_a_request_that_gets_no_job(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    async with beside(tmp_path) as client:
        for more, expected in (
            ({"json": {"prompt": "x", "model": "talk"}}, 400),
            ({"json": ["x"]}, 400),
            ({"data": b"{", "headers": {**USER, "Content-Type": "application/json"}}, 400),
            ({"data": b"x", "headers": {**USER, "Content-Type": "text/plain"}}, 415),
            ({"json": {"prompt": "x", "input_reference": {"image_url": "http://a"}}}, 400),
        ):
            assert (await client.call("POST", "/videos", **more))[0] == expected
        assert not client.berth.got
        assert (await client.call("PUT", "/videos"))[0] == 405
        assert (await client.call("GET", "/nothing"))[0] == 404


@run_async
async def test_the_models_as_open_webui_asks_for_them(
    tmp_path: Path, fake: pytest.MonkeyPatch
) -> None:
    async with beside(tmp_path) as client:
        _, models = await client.call("GET", "/models")
        assert [model["id"] for model in models["data"]] == ["film"]
        _, info = await client.call("GET", "/model/info")
        assert info["data"] == [
            {"model_name": "film", "model_info": {"mode": "video_generation"}},
        ]
        # Without a name it is the only one there is.
        status, job = await client.call("POST", "/videos", json={"prompt": "x"})
        assert (status, job["model"]) == (200, "film")


@run_async
async def test_old_videos_go_and_other_files_stay(tmp_path: Path, fake: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "videos"
    folder.mkdir()
    left = folder / f"video_{'0' * 32}.mp4"
    left.touch()
    (folder / f"video_{'1' * 32}").mkdir()
    fake.setattr(video_jobs, "TIDY_EVERY_S", 0.02)
    other = folder / "mine.mp4"
    other.touch()
    async with beside(tmp_path, forget_at_once=True) as client:
        assert [path.name for path in folder.iterdir()] == ["mine.mp4"]
        other.unlink()
        job = await client.create()
        async with asyncio.timeout(20):
            while (await client.call("GET", f"/videos/{job['id']}"))[0] != 404:
                await asyncio.sleep(0.02)


# --- With more that is real ---


@run_async
async def test_through_the_whole_of_berth(
    files: Files, films: FakeOmlx, fake: pytest.MonkeyPatch
) -> None:
    async with opened(files, films) as berth:
        url = f"http://127.0.0.1:{berth.port}"
        async with videos(files.root, url, berth) as client:
            _, models = await client.call("GET", "/models")
            assert [model["id"] for model in models["data"]] == ["draw", "painter"]
            job = await client.create(model="draw", size="64x32", num_frames="9")
            ended = await client.until(job["id"], "completed")
            assert (ended["size"], ended["seconds"]) == ("64x32", "0.375")
            assert (await seen(berth))["images"][0]["path"] == VIDEO_PATH
            [row] = await berth.usage("client,task")
            assert (row["client"], row["task"], row["answered"]) == ("unnamed", "video", 1)
            wrong = {"model": "small", "prompt": "x"}
            assert (await client.call("POST", "/videos", json=wrong))[0] == 400


def probe(file: Path) -> dict[str, dict[str, Any]]:
    assert REAL is not None
    program = shutil.which("ffprobe", path=str(REAL.parent)) or "ffprobe"
    shown = subprocess.run(
        [program, "-v", "error", "-show_streams", "-count_frames", "-of", "json", str(file)],
        capture_output=True,
        check=True,
    )
    return {stream["codec_type"]: stream for stream in json.loads(shown.stdout)["streams"]}


@with_ffmpeg
@run_async
async def test_a_real_ffmpeg_makes_a_real_video(tmp_path: Path) -> None:
    assert REAL is not None
    red = bytes((200, 30, 30)) * (64 * 32 * 9)
    shape = {"frames": 9, "height": 32, "width": 64, "data": text(red)}
    second = bytes(64_000)  # longer than the pictures
    async with beside(tmp_path, ffmpeg=str(REAL)) as client:
        for sound in ({"audio_data": text(second)}, {"audio_data": None, "audio_format": None}):
            client.berth.answers = [done(**shape, **sound)]
            job = await client.until((await client.create())["id"], "completed")
            _, film = await client.call("GET", f"/videos/{job['id']}/content")
            made = tmp_path / "made.mp4"
            made.write_bytes(film)
            streams = probe(made)
            video = streams["video"]
            assert (video["codec_name"], video["pix_fmt"]) == ("h264", "yuv420p")
            assert (video["width"], video["height"], video["nb_read_frames"]) == (64, 32, "9")
            assert video["color_space"] == "bt709"
            if sound["audio_data"]:
                assert streams["audio"]["codec_name"] == "aac"
                assert float(streams["audio"]["duration"]) < 0.5
            else:
                assert "audio" not in streams
            colour = subprocess.run(
                [REAL, "-v", "error", "-i", made, "-frames:v", "1", "-f", "rawvideo"]
                + ["-pix_fmt", "rgb24", "-"],
                capture_output=True,
                check=True,
            ).stdout[:3]
            assert all(abs(a - b) <= 6 for a, b in zip(colour, (200, 30, 30), strict=True)), colour


@with_ffmpeg
@run_async
async def test_a_real_ffmpeg_reads_the_first_picture(tmp_path: Path) -> None:
    assert REAL is not None
    for name in ("png", "jpg", "webp"):
        source = ["-f", "lavfi", "-i", "color=red:s=3000x1000", "-frames:v", "1"]
        subprocess.run([REAL, "-v", "error", *source, tmp_path / f"a.{name}"], check=True)
        got = await video_file.first_picture(REAL, (tmp_path / f"a.{name}").read_bytes(), tmp_path)
        assert got.startswith(b"\x89PNG")
        assert [int.from_bytes(got[at : at + 4]) for at in (16, 20)] == [2048, 683]
    for bad in (b"\x89PNG\r\n\x1a\nnothing", b"#EXTM3U\n/etc/passwd", b""):
        with pytest.raises(video_file.BadPicture):
            await video_file.first_picture(REAL, bad, tmp_path)
