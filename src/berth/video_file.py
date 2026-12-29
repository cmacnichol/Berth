"""Makes an MP4 with `ffmpeg` while the pictures arrive. For `berth videos`.

The sound comes after the last picture, so the pictures are encoded first, and both are put together
at the end without encoding the pictures again.
"""

import asyncio
import contextlib
import logging
import os
import shutil
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

from berth.video_answer import BadAnswer, Data, Shape, Sound

log = logging.getLogger(__name__)

ENCODER = "libx264"
_ALSO_IN = ("/opt/homebrew/bin", "/usr/local/bin")
"""A service of launchd has not got Homebrew's folder in its PATH."""
_LONGEST_SIDE = 2048
"""Of a first picture that is sent to the engine, which fits it to the video anyway."""
_PICTURES = ((b"\x89PNG\r\n\x1a\n", "png_pipe"), (b"\xff\xd8\xff", "jpeg_pipe"))


class FilmError(Exception):
    """`ffmpeg` did not do it. Says it for a client."""


class BadPicture(Exception):
    """A first picture that cannot be used. Says why."""


def find_ffmpeg() -> Path | None:
    path = os.pathsep.join((os.environ.get("PATH", ""), *_ALSO_IN))
    found = shutil.which("ffmpeg", path=path)
    return Path(found) if found else None


def _command(ffmpeg: Path) -> list[str]:
    """What starts it. Tests put another program here."""
    return [str(ffmpeg)]


async def can_encode(ffmpeg: Path) -> bool:
    """Raises OSError when it cannot be run."""
    process = await asyncio.create_subprocess_exec(
        *_command(ffmpeg),
        *("-hide_banner", "-encoders"),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    said, _ = await process.communicate()
    return ENCODER.encode() in said


class Film:
    """One video. `folder` is empty, for this one alone, and is deleted by the caller."""

    def __init__(self, ffmpeg: Path, folder: Path) -> None:
        self._ffmpeg = ffmpeg
        self._folder = folder
        self._shape: Shape | None = None
        self._sound: Sound | None = None
        self._encoder: asyncio.subprocess.Process | None = None
        self._running = contextlib.AsyncExitStack()
        self.came = 0
        """How many bytes of the pictures have come."""

    async def __aenter__(self) -> "Film":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._running.aclose()

    async def start(self, shape: Shape) -> None:
        if self._shape is not None:
            raise BadAnswer("it has pictures twice")
        self._shape = shape
        self._encoder = await self._running.enter_async_context(
            _ffmpeg_running(self._ffmpeg, _encode(shape, self._folder), self._folder, fed=True)
        )

    def start_sound(self, sound: Sound) -> None:
        if self._shape is None or self._sound is not None:
            raise BadAnswer("its sound is out of place")
        self._sound = sound

    async def add(self, data: Data) -> None:
        if data.of == "sound":
            with (self._folder / "sound.pcm").open("ab") as file:
                file.write(data.bytes)
            return
        assert self._shape is not None and self._encoder is not None
        assert self._encoder.stdin is not None
        self.came += len(data.bytes)
        if self.came > self._shape.size:
            raise BadAnswer("it has more pictures than it says")
        try:
            self._encoder.stdin.write(data.bytes)
            await self._encoder.stdin.drain()
        except ConnectionError:
            await self._ended(self._encoder)
            raise FilmError("The video could not be encoded.") from None

    async def finish(self) -> Path:
        """The MP4. Raises FilmError and BadAnswer."""
        if self._shape is None or self._encoder is None or self.came != self._shape.size:
            raise BadAnswer("it has fewer pictures than it says")
        assert self._encoder.stdin is not None
        self._encoder.stdin.close()
        await self._ended(self._encoder)
        arguments = _put_together(self._shape, self._sound, self._folder)
        async with _ffmpeg_running(self._ffmpeg, arguments, self._folder) as process:
            await self._ended(process)
        return self._folder / "film.mp4"

    async def _ended(self, process: asyncio.subprocess.Process) -> None:
        if code := await process.wait():
            said = (self._folder / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")
            last = said.strip().rpartition("\n")[2].replace(str(self._folder), "...")
            log.error("ffmpeg ended with exit code %d: %s", code, last)
            raise FilmError("The video could not be encoded.")


def _encode(shape: Shape, folder: Path) -> list[str]:
    # Untagged, or with the other matrix, players show an HD video in slightly wrong colours.
    colours = [f"-{name}" for name in ("colorspace", "color_primaries", "color_trc")]
    return [
        *("-f", "rawvideo", "-pix_fmt", "rgb24"),
        *("-video_size", f"{shape.width}x{shape.height}", "-framerate", str(shape.fps)),
        *("-i", "pipe:0", "-vf", "scale=out_color_matrix=bt709:out_range=tv"),
        *("-c:v", ENCODER, "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"),
        *(part for name in colours for part in (name, "bt709")),
        *("-color_range", "tv", str(folder / "pictures.mp4")),
    ]


def _put_together(shape: Shape, sound: Sound | None, folder: Path) -> list[str]:
    arguments = ["-i", str(folder / "pictures.mp4")]
    if sound is not None:
        arguments += ["-f", "s16le", "-ar", str(sound.rate), "-ac", str(sound.channels)]
        # Sound that goes on after the last picture is left out.
        arguments += ["-i", str(folder / "sound.pcm"), "-c:a", "aac", "-b:a", "192k"]
        arguments += ["-t", f"{shape.frames / shape.fps:.6f}"]
    # The index goes to the front, so that a browser can play the file while it loads.
    return [*arguments, "-c:v", "copy", "-movflags", "+faststart", str(folder / "film.mp4")]


async def first_picture(ffmpeg: Path, data: bytes, folder: Path) -> bytes:
    """As a PNG. The engine leaves out one that it cannot read without saying so, so it is read
    here first. Raises BadPicture."""
    form = next((form for start, form in _PICTURES if data.startswith(start)), None)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        form = "webp_pipe"
    if form is None:
        raise BadPicture("The first picture must be a PNG, JPEG or WebP.")
    # The form is given and only pipes may be opened: what a client sends must not name files.
    fit = f"scale='min({_LONGEST_SIDE},iw)':'min({_LONGEST_SIDE},ih)'"
    arguments = [
        *("-protocol_whitelist", "pipe", "-f", form, "-i", "pipe:0"),
        *("-frames:v", "1", "-vf", f"{fit}:force_original_aspect_ratio=decrease"),
        *("-f", "image2pipe", "-c:v", "png", "pipe:1"),
    ]
    async with _ffmpeg_running(ffmpeg, arguments, folder, fed=True, answers=True) as process:
        picture, _ = await process.communicate(data)
    if process.returncode or not picture:
        raise BadPicture("The first picture cannot be read.")
    return picture


@contextlib.asynccontextmanager
async def _ffmpeg_running(
    ffmpeg: Path, arguments: Sequence[str], folder: Path, fed: bool = False, answers: bool = False
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Killed at the end if it still runs. What it says goes to a file, so it never has to wait for
    somebody to read it."""
    with (folder / "ffmpeg.log").open("ab") as said:
        process = await asyncio.create_subprocess_exec(
            *_command(ffmpeg),
            *("-nostdin", "-hide_banner", "-loglevel", "error", "-y"),
            *arguments,
            stdin=asyncio.subprocess.PIPE if fed else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if answers else asyncio.subprocess.DEVNULL,
            stderr=said,
        )
    try:
        yield process
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
