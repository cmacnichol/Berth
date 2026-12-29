"""`berth videos`: OpenAI's `/v1/videos` in front of Berth, for clients such as Open WebUI. What it
does and its settings: docs/videos.md.

A program of its own. It asks Berth as any client does, with the key of the client whose job it is,
and Berth knows nothing of it. The jobs are kept in memory, the finished videos as files, until they
are deleted.

The jobs, their queue and the reading of a request are taken over from ltx-serve
(https://github.com/meirongdev/mlx-learning, src/mlx_learning/ltx_serve.py at 0f8332d), which is
under this licence:

    MIT License

    Copyright (c) 2026 Your Name

    Permission is hereby granted, free of charge, to any person obtaining a copy of this software
    and associated documentation files (the "Software"), to deal in the Software without
    restriction, including without limitation the rights to use, copy, modify, merge, publish,
    distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the
    Software is furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all copies or
    substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING
    BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
    NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
    DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""

import asyncio
import base64
import contextlib
import json
import logging
import re
import secrets
import shutil
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import aiohttp
from aiohttp import web
from pydantic import Field, ValidationError

from berth import __version__
from berth.addresses import take
from berth.answer_facts import VIDEO_PATH
from berth.forward import error_response, new_engine_session, new_runner
from berth.host_config import AbsolutePath, Address, ListenAddress, PublicUrl, read_yaml
from berth.keys import digest_of
from berth.logs import where
from berth.problems import ConfigError, Problem, from_validation, place
from berth.profile import Strict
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
    message_of,
)
from berth.video_file import (
    ENCODER,
    BadPicture,
    Film,
    FilmError,
    can_encode,
    find_ffmpeg,
    first_picture,
)

log = logging.getLogger(__name__)

FPS = 24
"""LTX on `mlx-serve` always has this many."""
MAX_BODY = 32 * 1024 * 1024
MAX_PROMPT = 8000
TIDY_EVERY_S = 30
AGAIN_S = 10
"""When Berth does not say how long to wait before asking again."""
INVALID = "invalid_request_error"

_NAME = re.compile(r"video_[0-9a-f]{32}(\.mp4)?")
"""Of a file or folder that this program makes. It deletes no other."""
_SIZE = re.compile(r"\s*([0-9]{2,5})\s*[xX]\s*([0-9]{2,5})\s*")
_FIELDS = {"model", "prompt", "seconds", "size", "input_reference"}
_MORE_FIELDS = {"seed", "num_frames", "pipeline", "decoder", "user"}


class VideoSettings(Strict):
    listen: ListenAddress = Address("127.0.0.1", 8090)
    berth: PublicUrl = "http://127.0.0.1:8080"
    folder: AbsolutePath
    """For the videos, and for nothing else."""
    ffmpeg: AbsolutePath | None = None
    default_size: Annotated[str, Field(pattern=r"^[0-9]{2,5}x[0-9]{2,5}$")] = "1280x704"
    default_seconds: Annotated[int, Field(ge=1, le=60)] = 4
    keep_minutes: Annotated[int, Field(ge=1, le=10_080)] = 60
    max_waiting: Annotated[int, Field(ge=0, le=100)] = 3
    wait_minutes: Annotated[int, Field(ge=0, le=1440)] = 15
    limit_minutes: Annotated[int, Field(ge=1, le=1440)] = 60


def read_settings(path: Path) -> VideoSettings:
    """Raises ConfigError."""
    try:
        return VideoSettings.model_validate(read_yaml(path))
    except ValidationError as error:
        raise ConfigError(from_validation(path.name, error)) from None


class Rejected(Exception):
    """A request that gets an error and no job."""

    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


class Failed(Exception):
    """Why a job came to nothing, for its client."""


type Status = Literal["queued", "in_progress", "completed", "failed"]


@dataclass
class Job:
    owner: bytes
    """The digest of the key it came with. Nobody else is told that it exists."""
    model: str
    size: str
    frames: int
    asked: dict[str, Any] | None
    """What Berth is asked, and `authorization` with which key. Both only until the job is over."""
    authorization: str
    picture: bytes | None = None
    id: str = field(default_factory=lambda: "video_" + secrets.token_hex(16))
    created_at: float = field(default_factory=time.time)
    status: Status = "queued"
    progress: int = 0
    completed_at: float | None = None
    ended_at: float | None = None
    """By a clock that nobody sets."""
    file: Path | None = None
    error: str | None = None

    def end(self, status: Status, error: str | None = None) -> None:
        self.status, self.error = status, error
        self.completed_at, self.ended_at = time.time(), time.monotonic()
        self.asked = self.picture = None
        self.authorization = ""

    def shown(self, keep_s: float) -> dict[str, Any]:
        """OpenAI's video object."""
        ends = None if self.completed_at is None else int(self.completed_at + keep_s)
        error = None
        if self.error is not None:
            error = {"code": "generation_failed", "message": self.error}
        return {
            "id": self.id,
            "object": "video",
            "model": self.model,
            "status": self.status,
            "progress": self.progress,
            "created_at": int(self.created_at),
            "completed_at": None if self.completed_at is None else int(self.completed_at),
            "expires_at": ends,
            "size": self.size,
            "seconds": f"{self.frames / FPS:g}",
            "error": error,
        }


class Jobs:
    """One video is made at a time, as the engine does. The others wait in the order they came."""

    def __init__(
        self,
        settings: VideoSettings,
        ffmpeg: Path,
        session: aiohttp.ClientSession,
    ) -> None:
        self._settings = settings
        self._ffmpeg = ffmpeg
        self._session = session
        self._jobs: dict[str, Job] = {}
        self._waiting: deque[Job] = deque()
        self._one_came = asyncio.Event()
        self._making: tuple[Job, asyncio.Task[Path]] | None = None

    # What clients ask.

    def add(self, job: Job) -> None:
        busy = len(self._waiting) + (self._making is not None)
        if busy > self._settings.max_waiting:
            raise Rejected(429, "Too many videos are waiting. Try again later.", "queue_full")
        self._jobs[job.id] = job
        self._waiting.append(job)
        self._one_came.set()
        log.info("job %s for %s waits, %d before it", _short(job), job.model, busy)

    def of(self, owner: bytes) -> list[Job]:
        """The newest first."""
        return [job for job in reversed(self._jobs.values()) if job.owner == owner]

    def find(self, owner: bytes, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            raise Rejected(404, "There is no such video, or not any more.", "video_not_found")
        return job

    async def delete(self, job: Job) -> None:
        """Also one that waits or is being made, which then ends."""
        if job in self._waiting:
            self._waiting.remove(job)
        if self._making is not None and self._making[0] is job:
            task = self._making[1]
            task.cancel()
            await asyncio.wait({task})
        self._forget(job)
        log.info("job %s was deleted", _short(job))

    # What happens by itself.

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Videos that an earlier run left are deleted: nobody can ask for them any more."""
        self._clear_folder()
        tasks = [asyncio.create_task(self._work()), asyncio.create_task(self._tidy())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)
            self._clear_folder()

    async def _work(self) -> None:
        while True:
            self._one_came.clear()
            while self._waiting:
                job = self._waiting.popleft()
                job.status = "in_progress"
                task = asyncio.create_task(self._made(job))
                self._making = job, task
                try:
                    await asyncio.wait({task})
                finally:
                    if not task.done():  # this program stops
                        task.cancel()
                        await asyncio.wait({task})
                    self._making = None
                self._settle(job, task)
            await self._one_came.wait()

    def _settle(self, job: Job, task: asyncio.Task[Path]) -> None:
        if task.cancelled():  # deleted
            return
        error = task.exception()
        if error is None and job.id not in self._jobs:  # deleted just when it was done
            task.result().unlink(missing_ok=True)
        elif error is None:
            job.file, job.progress = task.result(), 100
            job.end("completed")
            assert job.completed_at is not None
            log.info("job %s is done after %.0f s", _short(job), job.completed_at - job.created_at)
        else:
            self._fail(job, error)

    def _fail(self, job: Job, error: BaseException) -> None:
        if isinstance(error, Failed | FilmError | BadPicture | EngineError):
            reason = str(error)
        elif isinstance(error, BadAnswer):
            reason = f"The engine's answer cannot be used: {error}."
        elif isinstance(error, TimeoutError):
            reason = f"The video was not ready after {self._settings.limit_minutes} minutes."
        elif isinstance(error, aiohttp.ClientError):
            reason = "Berth cut the answer off."
        else:
            log.error("job %s failed: %s", _short(job), where(error))
            reason = "The video could not be made."
        job.end("failed", reason)
        # The type only: the reason can quote what the engine sent.
        log.warning("job %s for %s failed: %s", _short(job), job.model, type(error).__name__)

    async def _made(self, job: Job) -> Path:
        work = self._settings.folder / job.id
        await asyncio.to_thread(work.mkdir, mode=0o700)
        try:
            async with asyncio.timeout(self._settings.limit_minutes * 60):
                assert job.asked is not None
                if job.picture is not None:
                    picture = await first_picture(self._ffmpeg, job.picture, work)
                    job.asked["first_frame_image"] = base64.b64encode(picture).decode()
                    job.picture = None
                async with self._answer(job) as answer, Film(self._ffmpeg, work) as film:
                    made = await self._film(job, answer, film)
            file = work.with_name(f"{job.id}.mp4")
            await asyncio.to_thread(made.replace, file)
            return file
        finally:
            await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)

    async def _film(self, job: Job, answer: aiohttp.ClientResponse, film: Film) -> Path:
        """How far a job is, is a rough number: half for the engine's steps, which do not take the
        same time, and half for the pictures as they come."""
        reader, shape, over = AnswerReader(), None, False
        async for piece in answer.content.iter_any():
            for part in reader.feed(piece):
                match part:
                    case Progress(step, total):
                        job.progress = max(job.progress, 50 * step // total)
                    case Shape():
                        await film.start(part)
                        shape = part
                        job.size, job.frames = f"{part.width}x{part.height}", part.frames
                    case Sound():
                        film.start_sound(part)
                    case Data():
                        await film.add(part)
                        if shape is not None:
                            job.progress = 50 + 49 * film.came // shape.size
                    case Complete():
                        over = True
        if not over:
            raise BadAnswer("it ends too early")
        return await film.finish()

    @contextlib.asynccontextmanager
    async def _answer(self, job: Job) -> AsyncIterator[aiohttp.ClientResponse]:
        """Berth's streamed answer. While Berth says that it is only a matter of time, or does not
        answer at all, it is asked again."""
        give_up = time.monotonic() + self._settings.wait_minutes * 60
        while True:
            pause: float = AGAIN_S
            try:
                async with self._session.post(
                    self._settings.berth + VIDEO_PATH,
                    json=job.asked,
                    headers={"Authorization": job.authorization},
                    allow_redirects=False,
                ) as answer:
                    if answer.status == 200:
                        yield answer
                        return
                    reason = await _reason(answer)
                    later = answer.headers.get("Retry-After", "")
                    if answer.status != 503 or not later.isdecimal():
                        raise Failed(reason)
                    pause = min(max(int(later), 1), 60)
            except aiohttp.ClientConnectorError:
                reason = "Berth does not answer."
            if time.monotonic() + pause > give_up:
                raise Failed(reason)
            log.debug("job %s asks Berth again in %.0f s", _short(job), pause)
            await asyncio.sleep(pause)

    async def _tidy(self) -> None:
        while True:
            await asyncio.sleep(TIDY_EVERY_S)
            self.forget_old()

    def forget_old(self) -> None:
        before = time.monotonic() - self._settings.keep_minutes * 60
        for job in list(self._jobs.values()):
            if job.ended_at is not None and job.ended_at <= before:
                self._forget(job)

    def _forget(self, job: Job) -> None:
        """One whose file is being read, which Windows does not delete, is tried again later."""
        if job.file is not None:
            try:
                job.file.unlink(missing_ok=True)
            except OSError as error:
                log.warning("a video could not be deleted: %s", error.strerror)
                return
        self._jobs.pop(job.id, None)

    def _clear_folder(self) -> None:
        for path in self._settings.folder.iterdir():
            if not _NAME.fullmatch(path.name) or path.is_symlink():
                continue
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    path.unlink()


def _short(job: Job) -> str:
    return job.id.removeprefix("video_")[:8]


async def _reason(answer: aiohttp.ClientResponse) -> str:
    try:
        said = json.loads(await answer.content.read(65_536))
    except ValueError:
        said = None
    message = message_of(said) if isinstance(said, dict) else None
    return message or f"Berth answered with the status {answer.status}."


# --- What a request asks for ---


def frames_for(seconds: float) -> int:
    """The nearest number that LTX can make: a multiple of 8, and 1 more."""
    return max(round((seconds * FPS - 1) / 8), 1) * 8 + 1


def new_job(
    given: Mapping[str, Any],
    picture: bytes | None,
    settings: VideoSettings,
    video_names: list[str],
    owner: bytes,
    authorization: str,
) -> Job:
    """Raises Rejected."""
    unknown = sorted(set(given) - _FIELDS - _MORE_FIELDS)
    if unknown:
        # A name is the client's own text.
        named = ", ".join(name[:40] for name in unknown[:5])
        raise Rejected(400, f"Not supported here: {named}.")
    prompt = _said(given, "prompt")
    if not prompt or len(prompt) > MAX_PROMPT:
        raise Rejected(400, f"prompt is required, with at most {MAX_PROMPT} characters.")
    model = _said(given, "model")
    if not model:
        if len(video_names) != 1:
            raise Rejected(400, "model is required: the name of a model for video in Berth.")
        [model] = video_names
    if len(model) > 200 or not model.isprintable():  # it goes into the log
        raise Rejected(400, "model is not a name.")
    size = _said(given, "size")
    if size in ("", "auto"):
        size = settings.default_size
    if (sides := _SIZE.fullmatch(size)) is None:
        raise Rejected(400, "size must be a width and a height, such as 1280x704.")
    width, height = int(sides[1]), int(sides[2])
    if given.get("num_frames") not in (None, ""):
        frames = _whole(given, "num_frames", 1, 10_000)
    else:
        frames = frames_for(_seconds(given, settings.default_seconds))
    asked: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "width": width,
        "height": height,
        "num_frames": frames,
        "stream": True,
    }
    if given.get("seed") not in (None, ""):
        asked["seed"] = _whole(given, "seed", 0, 2**32 - 1)
    for name in ("pipeline", "decoder"):
        if text := _said(given, name):
            asked[name] = text
    return Job(owner, model, f"{width}x{height}", frames, asked, authorization, picture)


def _said(given: Mapping[str, Any], name: str) -> str:
    value = given.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Rejected(400, f"{name} must be text.")
    return value.strip()


def _whole(given: Mapping[str, Any], name: str, least: int, most: int) -> int:
    text = str(given[name]).strip()
    if not re.fullmatch(r"[0-9]{1,10}", text) or not least <= int(text) <= most:
        raise Rejected(400, f"{name} must be a whole number from {least} to {most}.")
    return int(text)


def _seconds(given: Mapping[str, Any], default: int) -> float:
    text = str(given.get("seconds") or "").strip()
    if not text:
        return default
    if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3})?", text) or not 0 < float(text) <= 60:
        raise Rejected(400, "seconds must be a number above 0 and up to 60.")
    return float(text)


async def _read(request: web.Request) -> tuple[dict[str, Any], bytes | None]:
    """The fields of a form or a JSON object, and the first picture."""
    if request.content_type == "application/json":
        try:
            given = json.loads(await request.read())
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise Rejected(400, "The body is not a JSON object.")
        if given.get("input_reference") is not None:
            raise Rejected(400, "input_reference must be a file in a form.")
        return given, None
    if request.content_type not in ("multipart/form-data", "application/x-www-form-urlencoded"):
        raise Rejected(415, "The body must be a form or JSON.")
    try:
        form = await request.post()
    except (ValueError, AssertionError):
        raise Rejected(400, "The form cannot be read.") from None
    if len(form) != len(set(form)):
        raise Rejected(400, "A field is given twice.")
    picture = form.get("input_reference")
    if picture is None or picture == "":
        return dict(form), None
    if not isinstance(picture, web.FileField):
        raise Rejected(400, "input_reference must be a file.")
    return dict(form), await asyncio.to_thread(picture.file.read)


# --- HTTP ---


class VideoDoor:
    def __init__(self, settings: VideoSettings, jobs: Jobs, session: aiohttp.ClientSession) -> None:
        self._settings = settings
        self._jobs = jobs
        self._session = session

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY, middlewares=[_errors])
        for prefix in ("", "/v1"):  # as ltx-serve: some clients leave the `/v1` out
            app.router.add_post(f"{prefix}/videos", self._create)
            app.router.add_get(f"{prefix}/videos", self._list)
            app.router.add_get(f"{prefix}/videos/{{id}}", self._show)
            app.router.add_delete(f"{prefix}/videos/{{id}}", self._delete)
            app.router.add_get(f"{prefix}/videos/{{id}}/content", self._content)
            app.router.add_get(f"{prefix}/models", self._models)
            app.router.add_get(f"{prefix}/model/info", self._model_info)
        app.router.add_get("/health", self._health)
        return app

    async def _create(self, request: web.Request) -> web.Response:
        owner, authorization = _key(request)
        models = await self._berth_models(authorization)  # before the body: it checks the key
        given, picture = await _read(request)
        names = [name for name, task in models.items() if task == "video"]
        job = new_job(given, picture, self._settings, names, owner, authorization)
        if models.get(job.model, "video") != "video":  # a name that is not listed can be hidden
            raise Rejected(400, "This model is not for video.", "wrong_task")
        self._jobs.add(job)
        return self._shown(job)

    async def _list(self, request: web.Request) -> web.Response:
        jobs = self._jobs.of(_key(request)[0])
        shown = [job.shown(self._keep_s) for job in jobs]
        ends = {"first_id": jobs[0].id, "last_id": jobs[-1].id} if jobs else {}
        return web.json_response({"object": "list", "data": shown, "has_more": False, **ends})

    async def _show(self, request: web.Request) -> web.Response:
        return self._shown(self._job(request))

    async def _delete(self, request: web.Request) -> web.Response:
        job = self._job(request)
        await self._jobs.delete(job)
        return web.json_response({"id": job.id, "object": "video.deleted", "deleted": True})

    async def _content(self, request: web.Request) -> web.StreamResponse:
        job = self._job(request)
        if request.query.get("variant", "video") != "video":
            raise Rejected(400, "Only the video itself can be had, and no thumbnail.")
        if job.file is None:
            why = "failed" if job.status == "failed" else "not ready yet"
            raise Rejected(409, f"The video is {why}.", "video_not_ready")
        headers = {
            "Content-Type": "video/mp4",
            "Content-Disposition": f'attachment; filename="{job.id}.mp4"',
            "Cache-Control": "private, no-store",
        }
        return web.FileResponse(job.file, headers=headers)

    async def _models(self, request: web.Request) -> web.Response:
        names = await self._video_names(request)
        data = [{"id": name, "object": "model", "owned_by": "berth"} for name in names]
        return web.json_response({"object": "list", "data": data})

    async def _model_info(self, request: web.Request) -> web.Response:
        """In the form of LiteLLM, by which Open WebUI knows that a model is for video."""
        info = {"mode": "video_generation"}
        names = await self._video_names(request)
        return web.json_response({"data": [{"model_name": n, "model_info": info} for n in names]})

    async def _health(self, _: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    @property
    def _keep_s(self) -> float:
        return self._settings.keep_minutes * 60

    def _job(self, request: web.Request) -> Job:
        return self._jobs.find(_key(request)[0], request.match_info["id"])

    def _shown(self, job: Job) -> web.Response:
        return web.json_response(job.shown(self._keep_s))

    async def _video_names(self, request: web.Request) -> list[str]:
        models = await self._berth_models(_key(request)[1])
        return [name for name, task in models.items() if task == "video"]

    async def _berth_models(self, authorization: str) -> dict[str, str | None]:
        """The task of each name that Berth lists. Also says whether Berth takes the key."""
        try:
            async with self._session.get(
                f"{self._settings.berth}/v1/models",
                headers={"Authorization": authorization},
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as answer:
                if answer.status == 401:
                    raise Rejected(401, "Berth does not take this key.", "invalid_api_key")
                said = await answer.json(content_type=None) if answer.status == 200 else None
            return {model["id"]: model["berth"]["task"] for model in said["data"]}
        except (aiohttp.ClientError, TimeoutError):
            raise Rejected(503, "Berth does not answer.", "berth_unavailable") from None
        except (ValueError, TypeError, KeyError):
            raise Rejected(502, "What answers there is not a Berth.") from None


def _key(request: web.Request) -> tuple[bytes, str]:
    """The digest of the key, and the header it came in."""
    header = request.headers.get("Authorization", "")
    scheme, _, key = header.partition(" ")
    key = key.strip()
    if scheme.lower() != "bearer" or not key or not key.isascii() or not key.isprintable():
        raise Rejected(401, "An inference key of Berth is needed.", "invalid_api_key")
    return digest_of(key), f"Bearer {key}"


@web.middleware
async def _errors(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    try:
        return await handler(request)
    except Rejected as problem:
        return error_response(problem.status, problem.message, INVALID, problem.code)
    except web.HTTPException as problem:
        return error_response(problem.status, f"{problem.reason}.", INVALID)
    except ConnectionError:
        raise  # the client has left
    except Exception as error:
        log.error("a request failed: %s", where(error))
        return error_response(500, "Something went wrong here.", "server_error")


# --- The program ---


async def run_videos(
    settings: VideoSettings,
    file: str,
    stop: Stop,
    listening: Callable[[], None] = lambda: None,
) -> None:
    """Raises ConfigError when it cannot start. `listening` is given the port."""
    ffmpeg = await _usable_ffmpeg(settings, file)
    try:
        settings.folder.mkdir(mode=0o700, exist_ok=True)
    except OSError as error:
        why = f"cannot be made: {error.strerror}"
        raise ConfigError([Problem(place(file, "folder"), why)]) from None
    try:
        address = take(settings.listen)
    except OSError as error:
        why = f"cannot listen there: {error.strerror}"
        raise ConfigError([Problem(place(file, "listen"), why)]) from None
    with address:
        async with new_engine_session() as session:
            jobs = Jobs(settings, ffmpeg, session)
            runner = new_runner(VideoDoor(settings, jobs, session).app(), shutdown_timeout=1)
            await runner.setup()
            try:
                async with jobs.running():
                    await web.SockSite(runner, address).start()
                    log.info("berth videos %s listens on %s", __version__, settings.listen)
                    listening()
                    await stop.asked.wait()
                    log.info("stopping")
            finally:
                await runner.cleanup()
    log.info("stopped")


async def _usable_ffmpeg(settings: VideoSettings, file: str) -> Path:
    where_set = place(file, "ffmpeg")
    ffmpeg = settings.ffmpeg or find_ffmpeg()
    if ffmpeg is None:
        raise ConfigError([Problem(where_set, "is not set, and no ffmpeg was found")])
    try:
        usable = await can_encode(ffmpeg)
    except OSError as error:
        why = f"cannot be run: {error.strerror}"
        raise ConfigError([Problem(where_set, why)]) from None
    if not usable:
        raise ConfigError([Problem(where_set, f"has no encoder {ENCODER}")])
    return ffmpeg
