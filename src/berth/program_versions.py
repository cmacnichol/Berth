"""Asks each program of a one-model engine for its version, with `--version`, so that it can be
shown without a load. Why this way: docs/design.md, "The versions of Berth and its engines".

A question is no engine instance: it is not in `instances.json`, loads nothing and uses no port.
"""

import asyncio
import logging
import os
import shutil
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple, Protocol

import psutil

from berth.host_config import Engine, OneModelEngine
from berth.instance import EngineError
from berth.logs import where
from berth.processes import own_group, stop_rest, stop_tree
from berth.stopping import Stop

log = logging.getLogger(__name__)

FOLDER_NAME = "version-questions"
"""The working directory of a question, in `data_dir`. Always empty, unless a program leaves
something there."""
TIMEOUT_S = 5
"""How long a program may take to answer."""
LOOK_EVERY_S = 30
"""How often the program files are looked at for a change."""
_POLL_S = 0.05
_REST_S = 1
"""For the rest of the output once the program has ended, and for a killed one to be gone."""
_MOST_OUTPUT = 8192
_KEYS = ("KEY", "TOKEN", "SECRET", "PASSW", "CREDENTIAL")
"""What the name of an environment variable with a key has in it."""


class AskedProgram(NamedTuple):
    """Engines with the same one share its version."""

    type: type[OneModelEngine]
    words: tuple[str, ...]

    @classmethod
    def of(cls, engine: OneModelEngine) -> "AskedProgram":
        return cls(type(engine), engine.program)


class EngineType(Protocol):
    """What belongs to one engine type."""

    def environment(self) -> dict[str, str]:
        """What every engine of this type gets, without a key. Raises EngineError."""
        ...

    def version_said(self, output: str) -> str | None:
        """The version in what the program prints for `--version`, in the form that a running
        engine gives it. None when there is none to show."""
        ...


class _File(NamedTuple):
    """Tells one version of a program file from the next, by the file that links lead to."""

    path: str
    device: int
    number: int
    size: int
    changed_ns: int


class _Command(NamedTuple):
    words: tuple[str, ...]
    """With whole paths, because the question runs in another folder."""
    files: tuple[_File, ...]
    """The program, and what it is given that is a file too, for one that runs another."""


class _Answer(NamedTuple):
    files: tuple[_File, ...] | None
    version: str | None


class ProgramVersions:
    """Nothing waits for it. It stops asking as soon as Berth is asked to stop."""

    def __init__(
        self, types: Mapping[type[OneModelEngine], EngineType], data_dir: Path, stop: Stop
    ) -> None:
        self._types = types
        self._folder = data_dir / FOLDER_NAME
        self._stop = stop
        self._engines: dict[str, AskedProgram] = {}
        self._answers: dict[AskedProgram, _Answer] = {}
        self._heard: dict[AskedProgram, str] = {}
        """What a running engine gave last, for a program that does not say it itself."""
        self._key_names: set[str] = set()
        self._look_now = asyncio.Event()
        self._tell: Callable[[Mapping[str, str | None]], None] | None = None
        self._told: Mapping[str, str | None] | None = None
        self._task: asyncio.Task[None] | None = None

    def use(self, engines: Mapping[str, Engine]) -> None:
        """Ask for the programs of these engines from now on, and forget all others."""
        self._engines = {
            name: AskedProgram.of(engine)
            for name, engine in engines.items()
            if isinstance(engine, OneModelEngine)
        }
        names = (getattr(engine, "admin_key_env", None) for engine in engines.values())
        self._key_names |= {name for name in names if name}
        programs = set(self._engines.values())
        self._answers = {one: got for one, got in self._answers.items() if one in programs}
        self._heard = {one: said for one, said in self._heard.items() if one in programs}
        self._look_now.set()
        self._told = None  # an edit has left out the version of a program that it changed
        self._changed()

    def when_changed(self, tell: Callable[[Mapping[str, str | None]], None]) -> None:
        """Tell this one what `by_engine` gives, now and after each change."""
        self._tell, self._told = tell, None
        self._changed()

    def _changed(self) -> None:
        now = self.by_engine()
        if self._tell is not None and now != self._told:
            self._told = now
            self._tell(now)

    def start(self) -> None:
        self._task = asyncio.create_task(self._watch())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})

    def heard(self, program: AskedProgram, version: str) -> None:
        """A running engine has said it."""
        if program in self._engines.values():
            self._heard[program] = version
            self._changed()

    def by_engine(self) -> dict[str, str | None]:
        """None for an engine whose program did not say it. One that is still being asked is not
        in it."""
        known: dict[str, str | None] = {}
        for name, program in self._engines.items():
            answer, heard = self._answers.get(program), self._heard.get(program)
            if answer is not None or heard is not None:
                known[name] = (answer.version if answer is not None else None) or heard
        return known

    async def _watch(self) -> None:
        stopping = asyncio.create_task(self._stop.asked.wait())
        try:
            while not self._stop.asked.is_set():
                self._look_now.clear()
                programs = set(self._engines.values())
                await asyncio.gather(*(self._look(program) for program in programs))
                changed = asyncio.create_task(self._look_now.wait())
                try:
                    await asyncio.wait(
                        {stopping, changed},
                        timeout=LOOK_EVERY_S,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    changed.cancel()
        finally:
            stopping.cancel()

    async def _look(self, program: AskedProgram) -> None:
        """Ask it, unless its files are as they were when it was last asked."""
        files: tuple[_File, ...] | None = None
        version = None
        last = self._answers.get(program)
        try:
            command = await asyncio.to_thread(_command, program.words)
            files = command.files if command is not None else None
            if last is not None and last.files == files:
                return
            if command is not None:
                output = await self._ask(command.words, self._environment(program))
                version = self._types[program.type].version_said(output)
        except (OSError, ValueError, EngineError):
            pass  # it cannot be started, which a load says too
        except Exception as error:
            log.error("a program could not be asked for its version: %s", where(error))
        if self._stop.asked.is_set() or program not in self._engines.values():
            return
        if last is not None and last.files != files:
            self._heard.pop(program, None)  # that was the version of the former file
        self._answers[program] = _Answer(files, version)
        self._changed()

    def _environment(self, program: AskedProgram) -> dict[str, str]:
        return {
            name: value
            for name, value in self._types[program.type].environment().items()
            if name not in self._key_names and not any(key in name.upper() for key in _KEYS)
        }

    async def _ask(self, words: tuple[str, ...], environment: dict[str, str]) -> str:
        """What the program prints, or nothing when it fails or takes too long. None of it is to be
        logged. Nothing of the program is left when this returns."""
        self._folder.mkdir(mode=0o700, exist_ok=True)
        process = await asyncio.create_subprocess_exec(
            *words,
            "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=self._folder,
            env=environment,
            **own_group(),
        )
        assert process.stdout is not None
        kept = bytearray()
        reading = asyncio.create_task(_read(process.stdout, kept))
        now = asyncio.get_running_loop().time
        ended = False
        try:
            until = now() + TIMEOUT_S
            while process.returncode is None and now() < until and not self._stop.asked.is_set():
                await asyncio.sleep(_POLL_S)
            if process.returncode is None:
                return ""
            ended = True
            stop_rest(process.pid)
            if process.returncode != 0:
                return ""
            await asyncio.wait({reading}, timeout=_REST_S)
            return kept.decode("utf-8", "replace")
        finally:
            # The process ID is this process's only until its end has been noticed.
            if process.returncode is None:
                with suppress(psutil.Error):
                    stop_tree(psutil.Process(process.pid), force=True)
                until = now() + _REST_S
                while process.returncode is None and now() < until:
                    await asyncio.sleep(_POLL_S)
            elif not ended:
                stop_rest(process.pid)
            reading.cancel()


async def _read(output: asyncio.StreamReader, kept: bytearray) -> None:
    """Read everything, or the program would stop once the pipe is full. Keep only the beginning."""
    while data := await output.read(65536):
        kept += data[: _MOST_OUTPUT - len(kept)]


def _command(words: tuple[str, ...]) -> _Command | None:
    """None when there is no such program. Every engine gets the `PATH` that Berth has."""
    if not words or (program := shutil.which(words[0])) is None:
        return None
    whole = [os.path.abspath(one) if os.path.isfile(one) else one for one in (program, *words[1:])]
    files = []
    for one in whole:
        if os.path.isfile(one):
            real = os.path.realpath(one)
            found = os.stat(real)
            files.append(_File(real, found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns))
    return _Command(tuple(whole), tuple(files))
