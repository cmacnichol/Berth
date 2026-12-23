"""Starts and stops `llama-server`, one engine instance per load, as children of Berth.

The interface is in `berth.instance`; what the engine does is in docs/design.md, "What
`llama-server` does".
"""

import asyncio
import errno
import json
import logging
import os
import socket
import sys
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import aiohttp
import psutil

from berth.forward import is_ready
from berth.host_config import HostConfig, LlamaServerEngine
from berth.instance import EngineChanged, EngineError, EngineStatus, LoadsWait
from berth.llama_server import build_command, listen_host
from berth.processes import (
    STOP_TIMEOUT_S,
    InstanceFile,
    Started,
    listens_on,
    own_group,
    stop_rest,
    stop_tree,
)
from berth.resolve import Resolved

log = logging.getLogger(__name__)

_POLL_S = 0.1
# While it reads a prompt the engine answers only between batches: 4 s was seen on a CPU.
_SLOTS_TIMEOUT_S = 30
_KEPT_OUTPUT = 4000


class LlamaServerLauncher:
    """Use it with `async with`.

    Entering stops what a crashed Berth left running, and raises ConfigError when another Berth
    uses the data folder. Leaving stops every engine instance.
    """

    def __init__(self, config: HostConfig, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.file = InstanceFile(config.data_dir)
        self._engines = config.engines
        self._ports: set[int] = set()
        self._instances: set[LlamaServerInstance] = set()
        self.simple_drafts: set[Path] = set()
        """Drafts that are an ordinary model, as seen when they were first used."""
        self._open = False

    async def __aenter__(self) -> Self:
        await self.file.take_over()
        self._open = True
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._open = False
        try:
            await asyncio.gather(*(instance.stop() for instance in self._instances))
        finally:
            self.file.release()

    def new_instance(self, load: Resolved) -> "LlamaServerInstance":
        engine = self._engines[load.engine]
        if not isinstance(engine, LlamaServerEngine):
            raise ValueError(f"engine {load.engine} is not a llama-server engine")
        return LlamaServerInstance(self, engine, load)

    def watch(self, changed: EngineChanged, waiting: LoadsWait) -> Mapping[str, EngineStatus]:
        return {}  # a one-model engine has no process of its own to watch

    def take_port(self, engine: LlamaServerEngine) -> int:
        host = listen_host(engine.command)
        for port in range(engine.ports.first, engine.ports.last + 1):
            if port not in self._ports and _is_free(host, port):
                self._ports.add(port)
                return port
        raise EngineError("every port in the engine's range is in use")

    def begin(self, instance: "LlamaServerInstance") -> None:
        if not self._open:
            raise EngineError("Berth is stopping")
        self._instances.add(instance)

    def give_back(self, port: int | None) -> None:
        self._ports.discard(port)

    def end(self, instance: "LlamaServerInstance", port: int | None) -> None:
        self._instances.discard(instance)
        self._ports.discard(port)


class LlamaServerInstance:
    """See `berth.instance.EngineInstance`."""

    def __init__(
        self, launcher: LlamaServerLauncher, engine: LlamaServerEngine, load: Resolved
    ) -> None:
        self._launcher = launcher
        self._engine = engine
        self._load = load
        self._port: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._start_called = False
        self._stop_asked = False
        self._ended: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._watcher: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[None] | None = None
        self._output: bytes | None = b""
        self._context_cut_to: int | None = None
        self._changing_process = False
        """While the first process is stopped to start another, which `start` does itself."""

    @property
    def url(self) -> str:
        host = listen_host(self._engine.command)
        return f"http://{f'[{host}]' if ':' in host else host}:{self._port}"

    @property
    def model(self) -> str:
        return self._load.alias

    @property
    def headers(self) -> Mapping[str, str]:
        return {}

    @property
    def context_cut_to(self) -> int | None:
        return self._context_cut_to

    async def start(self) -> None:
        if self._start_called:
            raise RuntimeError("an engine instance is started once")
        self._start_called = True
        try:
            if self._stop_asked:
                raise EngineError("the engine was stopped before it was started")
            self._launcher.begin(self)
            if self._load.draft is None:
                await self._start_once()
            else:
                await self._start_with_draft(self._load.draft.path)
            await self._look_at_context()
        except BaseException as error:
            failed = isinstance(error, EngineError | TimeoutError) and not self._stop_asked
            self._stop_asked = True
            self._changing_process = False
            if self._watcher is None or self._watcher.done():
                self._end(None)
            else:
                await self._stop_process()
            if failed:
                await self._log_output()
            if isinstance(error, TimeoutError):
                seconds = f"{self._engine.start_timeout_s:g}"
                raise EngineError(f"the engine was not ready within {seconds} s") from None
            raise
        finally:
            # From here on the engine may repeat parts of requests in its output.
            self._output = None

    async def stop(self) -> None:
        self._stop_asked = True
        if self._process is not None and not self._changing_process:
            await self._stop_process()
        elif self._start_called:
            await self.wait_exited()  # `start` is creating the process, and stops it itself.
        else:
            self._end(None)

    async def _stop_process(self) -> None:
        assert self._process is not None and self._watcher is not None
        for force in (False, True):
            # The process ID is this process's only until its end has been noticed.
            if self._process.returncode is None:
                with suppress(psutil.Error):
                    stop_tree(psutil.Process(self._process.pid), force=force)
            done, _ = await asyncio.wait({self._watcher}, timeout=None if force else STOP_TIMEOUT_S)
            if done:
                return
            log.warning("the engine of %s did not stop and is killed", self._load.alias)

    async def wait_exited(self) -> str | None:
        return await asyncio.shield(self._ended)

    async def running_requests(self) -> int:
        slots = await self._slots()
        if slots is None or not all("is_processing" in slot for slot in slots):
            raise EngineError("the engine did not say which requests are running")
        return sum(slot["is_processing"] is True for slot in slots)

    async def _slots(self) -> list[dict[str, Any]] | None:
        """What the engine says about its slots, or None. Never to be logged: a slot may hold
        request text."""
        try:
            async with (
                asyncio.timeout(_SLOTS_TIMEOUT_S),
                self._launcher.session.get(self.url + "/slots") as answer,
            ):
                slots = json.loads(await answer.read()) if answer.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None
        whole = isinstance(slots, list) and all(isinstance(slot, dict) for slot in slots)
        return slots if whole else None

    async def _start_once(self, *, simple_draft: bool = False) -> None:
        async with asyncio.timeout(self._engine.start_timeout_s):
            await self._start_process(simple_draft)
            await self._until_ready()

    async def _start_with_draft(self, draft: Path) -> None:
        """The engine has to be told when the draft is an ordinary model, and Berth does not look
        into the file. So the engine tries first, and is started once more when it did not use the
        draft. What a draft needed is remembered until Berth ends."""
        simple = self._launcher.simple_drafts
        if draft not in simple:
            await self._start_once()
            if await self._uses_draft():
                return
            log.info("engine %s is started again, for an ordinary draft", self._load.engine)
            self._changing_process = True
            await self._stop_process()
            self._launcher.give_back(self._port)
            self._port = None
            self._output = b""
            if self._stop_asked or self._ended.done():
                raise EngineError("the engine was stopped while it was starting")
        await self._start_once(simple_draft=True)
        if not await self._uses_draft():
            raise EngineError("the engine cannot use the draft with this model")
        simple.add(draft)

    async def _uses_draft(self) -> bool:
        """An engine that cannot use its draft says so in its output, and serves without it."""
        slots = await self._slots()
        if not slots or not all(isinstance(slot.get("speculative"), bool) for slot in slots):
            raise EngineError("the engine does not say whether it uses the draft")
        return all(slot["speculative"] for slot in slots)

    async def _look_at_context(self) -> None:
        """The engine cuts the context to the length the model was trained on, and says so only
        here. Berth does not look into the file, so it cannot know before."""
        slots = await self._slots() or []
        if self._stop_asked or self._ended.done():
            raise EngineError("the engine was stopped while it was starting")
        given = [slot.get("n_ctx") for slot in slots]
        asked = self._load.profile.context_length
        if asked is None or not given or not all(isinstance(one, int) for one in given):
            return
        if (least := min(given)) < asked:
            self._context_cut_to = least
            log.warning(
                "%s gets a context of %d tokens per request, not the %d of its profile: "
                "engine %s gives no more",
                self._load.alias,
                least,
                asked,
                self._load.engine,
            )

    async def _start_process(self, simple_draft: bool) -> None:
        self._port = self._launcher.take_port(self._engine)
        load = self._load
        arguments = build_command(
            self._engine.command,
            port=self._port,
            alias=load.alias,
            model=load.model,
            projector=load.projector,
            draft=load.draft.path if load.draft else None,
            profile=load.profile,
            simple_draft=simple_draft,
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *arguments,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=_environment(),
                **own_group(),
            )
        except OSError as error:
            log.error("engine %s cannot be started: %s", load.engine, error.strerror)
            raise EngineError("the engine program could not be started") from None
        # Nothing is awaited before the process is on file, so that a crash can hardly come between.
        self._process = process
        self._changing_process = False
        started = None
        try:
            with suppress(psutil.Error):  # It may have ended already.
                started = Started.of(process.pid)
                self._launcher.file.add(started)
        except OSError as error:
            log.error("the file of engine instances cannot be written: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        finally:
            self._reader = asyncio.create_task(self._read_output(process))
            self._watcher = asyncio.create_task(self._watch(process, started))

    async def _until_ready(self) -> None:
        assert self._process is not None and self._port is not None
        while not self._stop_asked and not self._ended.done():
            # Another program may have taken the port just before the engine could.
            if await is_ready(self.url, self._launcher.session) and listens_on(
                self._process.pid, self._port
            ):
                if self._stop_asked or self._ended.done():
                    break
                return
            await asyncio.wait({self._ended}, timeout=_POLL_S)
        reason = self._ended.result() if self._ended.done() else None
        raise EngineError(reason or "the engine was stopped while it was starting")

    async def _watch(self, process: asyncio.subprocess.Process, started: Started | None) -> None:
        """Clean up once the process is gone, however that came."""
        # `wait` also waits for the output to end, which a process the engine started can keep open.
        waiting = asyncio.ensure_future(process.wait())
        while process.returncode is None:
            await asyncio.wait({waiting}, timeout=_POLL_S)
        code = process.returncode
        waiting.cancel()
        stop_rest(process.pid)
        if started is not None:
            try:
                self._launcher.file.remove(started)
            except OSError as error:
                log.error("the file of engine instances cannot be written: %s", error.strerror)
        expected = self._stop_asked or self._changing_process
        reason = None if expected else f"the engine ended with exit code {code}"
        if reason:
            log.warning("engine instance of %s: %s", self._load.alias, reason)
        if not self._changing_process:
            self._end(reason)

    def _end(self, reason: str | None) -> None:
        if not self._ended.done():
            self._launcher.end(self, self._port)
            self._ended.set_result(reason)

    async def _read_output(self, process: asyncio.subprocess.Process) -> None:
        """Read everything, or the engine would stop once the pipe is full. Keep only the start."""
        assert process.stdout is not None
        while data := await process.stdout.read(65536):
            if self._output is not None:
                self._output = (self._output + data)[-_KEPT_OUTPUT:]

    async def _log_output(self) -> None:
        """For a failed start only. No request has reached the engine yet, so it quotes none."""
        if self._reader is not None:
            await asyncio.wait({self._reader}, timeout=1)
        if self._output:
            text = self._without_folders(self._output.decode("utf-8", "replace").strip())
            log.warning("engine %s, last output before it failed:\n%s", self._load.engine, text)

    def _without_folders(self, text: str) -> str:
        """File names say enough about what went wrong. Paths do not go into the log."""
        load = self._load
        draft = load.draft.path if load.draft else None
        for path in (load.model, load.projector, draft, Path(self._engine.command[0])):
            if path is not None and path.is_absolute():
                folder = str(path.parent)
                # Also as it reads inside JSON, where a backslash is doubled.
                for written in (json.dumps(folder)[1:-1], folder):
                    text = text.replace(written, "...")
        return text


def _environment() -> dict[str, str]:
    """Berth's own, without what `llama-server` reads options from, an API key among them."""
    return {name: value for name, value in os.environ.items() if not name.startswith("LLAMA_")}


def _is_free(host: str, port: int) -> bool:
    """Whether nothing uses the port. The engine does not always notice: on Windows two can.

    A program that listens on every address counts, although Windows and macOS would let the
    engine have 127.0.0.1 beside it. Not seen on Windows: one that does so through IPv6.
    """
    windows = sys.platform == "win32"
    for family, kind, protocol, _, address in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        every = ("::" if family == socket.AF_INET6 else "0.0.0.0", port)
        for wanted in (address, every) if windows else (address,):
            with socket.socket(family, kind, protocol) as probe:
                # Elsewhere than on Windows: connections that have just ended do not count.
                option = socket.SO_EXCLUSIVEADDRUSE if windows else socket.SO_REUSEADDR
                probe.setsockopt(socket.SOL_SOCKET, option, 1)
                try:
                    probe.bind(wanted)
                except OSError as error:
                    # `localhost` also has an IPv6 address, which may be turned off.
                    if error.errno != errno.EADDRNOTAVAIL:
                        return False
        if not windows:  # There, a refused connection takes 2 s.
            with socket.socket(family, kind, protocol) as probe:
                probe.settimeout(1)
                if probe.connect_ex(address) == 0:
                    return False
    return True
