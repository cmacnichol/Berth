"""Starts and stops the one-model engines, one engine instance per load, as children of Berth.

The interface is in `berth.instance`. What belongs to one engine type only is behind `Program`:
`berth.llama_server_program` has it for `llama-server`, `berth.mlx_serve_program` for `mlx-serve`,
`berth.basalt_program` for Basalt, `berth.splash_program` for Splash and `berth.crispasr_program`
for CrispASR.
"""

import asyncio
import errno
import json
import logging
import re
import socket
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self

import aiohttp
import psutil

from berth.basalt_program import BasaltPrograms
from berth.crispasr_program import CrispasrPrograms
from berth.host_config import (
    BasaltEngine,
    CrispasrEngine,
    Engine,
    HostConfig,
    LlamaServerEngine,
    MlxServeEngine,
    OneModelEngine,
    SplashEngine,
)
from berth.instance import (
    EngineChanged,
    EngineError,
    EngineMemory,
    EngineStatus,
    InUse,
    LoadsWait,
    Measured,
    PromptCacheState,
)
from berth.llama_server_program import LlamaServerPrograms
from berth.logs import where
from berth.memory import not_given_back
from berth.mlx_serve_program import MlxServePrograms
from berth.open_files import with_first_limit
from berth.processes import (
    GIVEN_BACK_S,
    STOP_TIMEOUT_S,
    InstanceFile,
    Killed,
    Started,
    before_a_kill,
    listens_on,
    memory_of,
    own_group,
    stop_rest,
    stop_tree,
)
from berth.program_versions import AskedProgram, ProgramVersions
from berth.resolve import Resolved
from berth.splash_program import CACHE_NAME as SPLASH_CACHE
from berth.splash_program import SplashPrograms
from berth.stopping import KILL_S, Stop
from berth.voices import FOLDER, make_folder

log = logging.getLogger(__name__)

_POLL_S = 0.1
_KEPT_OUTPUT = 4000


class Program(Protocol):
    """How one load runs on an engine of its type. Made for one engine instance.

    A `url` is that of the running engine. What it answers may hold request text, so none of it is
    logged or put into an error.
    """

    @property
    def headers(self) -> Mapping[str, str]:
        """For every request to the instance, in place of any key of a client: the instance's own
        key, when the engine is given one. `environment` gives it to the engine, and what the
        program asks of the engine sends it."""
        ...

    def arguments(self, port: int) -> list[str]:
        """The command line for the next start, the engine program first."""
        ...

    def environment(self) -> dict[str, str]:
        """The environment variables the engine gets. Berth's own can hold options for it."""
        ...

    async def is_ready(self, url: str) -> bool:
        """Whether the engine can answer requests."""
        ...

    async def running_requests(self, url: str) -> int:
        """See `berth.instance.EngineInstance`."""
        ...

    async def uses_draft(self, url: str) -> bool:
        """Whether the engine uses the load's draft. Asked once it is ready, and only for a load
        with a draft. Raises EngineError when it does not say, or with why it does not."""
        ...

    def try_draft_again(self) -> bool:
        """Whether to start the engine once more because it did not use the draft. `arguments` then
        gives another command line."""
        ...

    async def context_length(self, url: str) -> int | None:
        """The tokens one request really gets, or None when the engine does not say."""
        ...

    async def version(self, url: str) -> str | None:
        """The engine's version, or None when it does not say."""
        ...

    async def prompt_cache(self, url: str) -> PromptCacheState | None:
        """Its prompt cache on disk, or None for an engine without the setting."""
        ...


class Programs(Protocol):
    """One engine type, for all engines of that type. See also
    `berth.program_versions.EngineType`."""

    def new(self, engine: Any, load: Resolved) -> Program: ...

    def environment(self) -> dict[str, str]: ...

    def version_said(self, output: str) -> str | None: ...


class OneModelLauncher:
    """Use it with `async with`.

    Entering stops what a crashed Berth left running, and raises ConfigError when another Berth
    uses the data folder. Leaving stops every engine instance.
    """

    def __init__(
        self, config: HostConfig, session: aiohttp.ClientSession, stop: Stop | None = None
    ) -> None:
        """`stop` says when Berth is asked to stop, and how long that may take."""
        self.stop = stop or Stop()
        self._programs: dict[type[OneModelEngine], Programs] = {
            LlamaServerEngine: LlamaServerPrograms(session),
            MlxServeEngine: MlxServePrograms(session, config.data_dir),
            BasaltEngine: BasaltPrograms(session, config.data_dir),
            SplashEngine: SplashPrograms(session, config.data_dir),
            CrispasrEngine: CrispasrPrograms(session, config.data_dir),
        }
        self.data_dir = config.data_dir
        self.file = InstanceFile(config.data_dir)
        self._engines: dict[str, Engine] = dict(config.engines)
        """Also those that were removed: one may be about to start."""
        self._ports: set[int] = set()
        self._instances: set[OneModelInstance] = set()
        self._program_versions = ProgramVersions(self._programs, config.data_dir, self.stop)
        self._program_versions.use(config.engines)
        self._running_versions: dict[OneModelInstance, tuple[str, str]] = {}
        """The engine's name and the version, for what is loaded: it may run an older program than
        the one on disk now."""
        self._not_given_back = 0
        self._asking: set[asyncio.Task[None]] = set()
        self._looking: asyncio.Task[None] | None = None
        """For the memory of what an earlier Berth left and this one had to kill."""
        self._open = False

    async def __aenter__(self) -> Self:
        await self.file.take_over()
        if self.file.killed is not None:
            self._looking = asyncio.create_task(self.look_for_memory(self.file.killed))
        self._open = True
        self._program_versions.start()
        _look_for_left_cache(self._engines, self.data_dir)
        _make_voice_folder(self._engines, self.data_dir)
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._open = False
        tasks = [*self._asking, *([self._looking] if self._looking else [])]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            stops = (instance.stop() for instance in self._instances)
            await asyncio.gather(self._program_versions.close(), *stops)
        finally:
            self.file.release()

    def new_instance(self, load: Resolved) -> "OneModelInstance":
        engine = self._engines[load.engine]
        if not isinstance(engine, OneModelEngine):
            raise ValueError(f"engine {load.engine} is not a one-model engine")
        return OneModelInstance(self, engine, self._programs[type(engine)].new(engine, load), load)

    def watch(
        self, changed: EngineChanged, waiting: LoadsWait, in_use: InUse
    ) -> Mapping[str, EngineStatus]:
        return {}  # a one-model engine has no process of its own to watch

    def change(self, config: HostConfig) -> Mapping[str, EngineStatus]:
        """For the instances that are started from now on."""
        self._program_versions.use(config.engines)
        self._engines = {**self._engines, **config.engines}
        _look_for_left_cache(config.engines, self.data_dir)
        _make_voice_folder(config.engines, self.data_dir)
        return {}

    def memory(self) -> Mapping[str, EngineMemory]:
        return {}

    def versions(self) -> Mapping[str, str | None]:
        return {**self._program_versions.by_engine(), **dict(self._running_versions.values())}

    def when_programs_change(self, tell: Callable[[Mapping[str, str | None]], None]) -> None:
        """Tell this one the version of each engine's program, now and after each change. What is
        loaded may still run an older one, which `versions` has."""
        self._program_versions.when_changed(tell)

    def not_given_back(self) -> int:
        return self._not_given_back

    async def look_for_memory(self, before: Killed) -> None:
        """Until the memory of what was killed is back, or has had its time. Not while Berth stops:
        nobody would read what comes of it."""
        now = asyncio.get_running_loop().time
        until = now() + GIVEN_BACK_S
        while (missing := before.missing()) and now() < until:
            if self.stop.asked.is_set():
                return
            await asyncio.sleep(_POLL_S)
        self._not_given_back += missing
        if warning := not_given_back(missing):
            log.warning("%s", warning)

    async def looked_for_left_over(self) -> None:
        """Wait with a start until then: what it takes would look like memory that is missing."""
        if self._looking is not None:
            await asyncio.wait({self._looking})

    def ask_version(
        self, instance: "OneModelInstance", engine: str, asked: AskedProgram, program: Program
    ) -> None:
        """Nobody waits for the answer. When it has no version, that of the program counts."""
        if not self._open:
            return
        task = asyncio.create_task(self._ask_version(instance, engine, asked, program))
        self._asking.add(task)
        task.add_done_callback(self._asking.discard)

    async def _ask_version(
        self, instance: "OneModelInstance", engine: str, asked: AskedProgram, program: Program
    ) -> None:
        try:
            version = await program.version(instance.url)
        except Exception as error:
            log.error("engine %s: could not ask for its version: %s", engine, where(error))
            return
        if version is not None and instance in self._instances:
            self._running_versions[instance] = engine, version
            self._program_versions.heard(asked, version)

    def take_port(self, engine: OneModelEngine) -> int:
        host = engine.listen_host
        for port in range(engine.ports.first, engine.ports.last + 1):
            if port not in self._ports and _is_free(host, port):
                self._ports.add(port)
                return port
        raise EngineError("every port in the engine's range is in use")

    def begin(self, instance: "OneModelInstance") -> None:
        if not self._open:
            raise EngineError("Berth is stopping")
        self._instances.add(instance)

    def give_back(self, port: int | None) -> None:
        self._ports.discard(port)

    def end(self, instance: "OneModelInstance", port: int | None) -> None:
        self._instances.discard(instance)
        self._running_versions.pop(instance, None)
        self._ports.discard(port)


class OneModelInstance:
    """See `berth.instance.EngineInstance`."""

    def __init__(
        self,
        launcher: OneModelLauncher,
        engine: OneModelEngine,
        program: Program,
        load: Resolved,
    ) -> None:
        self._launcher = launcher
        self._engine = engine
        self._program = program
        self._load = load
        self._port: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._stopping: asyncio.Task[None] | None = None
        """Of this process, from when it is first asked to stop."""
        self._start_called = False
        self._stop_asked = False
        self._ended: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._watcher: asyncio.Task[None] | None = None
        self._reader: asyncio.Task[None] | None = None
        self._output: bytes | None = b""
        self._gave_up = ""
        """Why the engine will not be ready, when it has said so."""
        self._context_cut_to: int | None = None
        self._changing_process = False
        """While the first process is stopped to start another, which `start` does itself."""

    @property
    def url(self) -> str:
        host = self._engine.listen_host
        return f"http://{f'[{host}]' if ':' in host else host}:{self._port}"

    @property
    def model(self) -> str:
        return self._engine.model_name or self._load.alias

    @property
    def headers(self) -> Mapping[str, str]:
        return self._program.headers

    @property
    def context_cut_to(self) -> int | None:
        return self._context_cut_to

    async def start(self) -> None:
        if self._start_called:
            raise RuntimeError("an engine instance is started once")
        self._start_called = True
        try:
            await self._launcher.looked_for_left_over()
            if self._stop_asked:
                raise EngineError("the engine was stopped before it was started")
            self._launcher.begin(self)
            if self._load.draft is None:
                await self._start_once()
            else:
                await self._start_with_draft()
            await self._look_at_context()
            asked = AskedProgram.of(self._engine)
            self._launcher.ask_version(self, self._load.engine, asked, self._program)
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
        """All who call this wait for the same stop, until its memory has been looked for, which is
        left out while Berth stops. It goes on when one of them is cancelled, so the process has its
        time to stop only once."""
        if self._stopping is None:
            self._stopping = asyncio.create_task(self._stop_and_look())
        await asyncio.shield(self._stopping)

    async def _stop_and_look(self) -> None:
        assert self._process is not None and self._watcher is not None
        now, berth = asyncio.get_running_loop().time, self._launcher.stop
        self._signal(force=False)
        needed = self._engine.stop_timeout_s(self._load.profile)
        until = now() + max(STOP_TIMEOUT_S, needed or 0)
        # Berth may be asked to stop during this, and then there can be less time.
        while not self._watcher.done() and (left := min(until, berth.kill_at) - now()) > 0:
            await asyncio.wait({self._watcher}, timeout=min(left, _POLL_S))
        if self._watcher.done():
            return
        log.warning("the engine of %s did not stop and is killed", self._load.alias)
        before = None
        if not berth.asked.is_set():
            with suppress(psutil.Error):
                process = psutil.Process(self._process.pid)
                before = await asyncio.to_thread(before_a_kill, [process])
        self._signal(force=True)
        killed = now()
        while not self._watcher.done() and now() < max(killed, berth.kill_at) + KILL_S:
            await asyncio.wait({self._watcher}, timeout=_POLL_S)
        if not self._watcher.done():
            # It stays on file, so the next start tries again.
            log.error("the engine of %s is still there and uses memory", self._load.alias)
            self._end(None)
        elif before is not None:
            # Until it is back, the load counts as in memory.
            await self._launcher.look_for_memory(before)

    def _signal(self, *, force: bool) -> None:
        assert self._process is not None
        # The process ID is this process's only until its end has been noticed.
        if self._process.returncode is None:
            with suppress(psutil.Error):
                stop_tree(psutil.Process(self._process.pid), force=force)

    async def wait_exited(self) -> str | None:
        return await asyncio.shield(self._ended)

    async def running_requests(self) -> int:
        return await self._program.running_requests(self.url)

    async def measure(self) -> Measured | None:
        process = self._process
        # The process ID is this process's only until its end has been noticed.
        if process is None or process.returncode is not None:
            return None
        size = await asyncio.to_thread(memory_of, process.pid)
        return Measured(size, "now") if size is not None else None

    async def prompt_cache(self) -> PromptCacheState | None:
        process = self._process
        if process is None or process.returncode is not None:
            return None
        return await self._program.prompt_cache(self.url)

    async def _start_once(self) -> None:
        async with asyncio.timeout(self._engine.start_timeout_s):
            await self._start_process()
            await self._until_ready()

    async def _start_with_draft(self) -> None:
        """Some engines have to be told what kind of draft it is, which shows only when they do not
        use it. A load whose draft is not used fails: it is never served without."""
        await self._start_once()
        while not await self._program.uses_draft(self.url):
            if not self._program.try_draft_again():
                raise EngineError("the engine cannot use the draft with this model")
            log.info("engine %s is started again, for its draft", self._load.engine)
            self._changing_process = True
            await self._stop_process()
            self._launcher.give_back(self._port)
            self._port = None
            self._output = b""
            if self._stop_asked or self._ended.done():
                raise EngineError("the engine was stopped while it was starting")
            await self._start_once()

    async def _look_at_context(self) -> None:
        """An engine may give a request less than it was asked to."""
        least = await self._program.context_length(self.url)
        if self._stop_asked or self._ended.done():
            raise EngineError("the engine was stopped while it was starting")
        asked = self._load.profile.context_length
        if self._load.context is not None and self._load.context.set_by == "load":
            self._context_cut_to = least  # no length was asked for, so State shows this one
            log.info("%s gets the context that its engine picked: %s", self._load.alias, least)
        elif asked is not None and least is not None and least < asked:
            self._context_cut_to = least
            log.warning(
                "%s gets a context of %d tokens per request, not the %d of its profile: "
                "engine %s gives no more",
                self._load.alias,
                least,
                asked,
                self._load.engine,
            )

    async def _start_process(self) -> None:
        self._port = self._launcher.take_port(self._engine)
        load = self._load
        arguments = self._program.arguments(self._port)
        environment = self._program.environment()
        try:
            process = await asyncio.create_subprocess_exec(
                *with_first_limit(arguments, environment.get("PATH")),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=environment,
                **own_group(),
            )
        except OSError as error:
            log.error("engine %s cannot be started: %s", load.engine, error.strerror)
            raise EngineError("the engine program could not be started") from None
        log.debug("engine instance of %s started, process %d", load.alias, process.pid)
        # Nothing is awaited before the process is on file, so that a crash can hardly come between.
        self._process = process
        self._stopping = None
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
        while not self._stop_asked and not self._ended.done() and not self._gave_up:
            # Another program may have taken the port just before the engine could.
            if await self._program.is_ready(self.url) and listens_on(self._process.pid, self._port):
                if self._stop_asked or self._ended.done():
                    break
                return
            await asyncio.wait({self._ended}, timeout=_POLL_S)
        if self._gave_up:
            raise EngineError(self._gave_up)
        reason = self._ended.result() if self._ended.done() else None
        if reason and reason.endswith(("exit code 1", "exit code 2")):
            assert self._reader is not None
            await asyncio.wait({self._reader}, timeout=1)
            output = (self._output or b"").decode("utf-8", "replace")
            if note := self._engine.failure_note(self._without_folders(output)):
                reason = f"{reason}. {note}"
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
        """Read everything, or the engine would stop once the pipe is full. Keep only the end."""
        assert process.stdout is not None
        while data := await process.stdout.read(65536):
            if self._output is not None:
                output = self._output + data
                # Before the cut, so that what comes after it cannot push it out.
                text = output.decode("utf-8", "replace")
                self._gave_up = self._gave_up or self._engine.gave_up(text)
                self._output = output[-_KEPT_OUTPUT:]

    async def _log_output(self) -> None:
        """For a failed start only. No request has reached the engine yet, so it quotes none."""
        if self._reader is not None:
            await asyncio.wait({self._reader}, timeout=1)
        if self._output:
            text = self._without_folders(self._output.decode("utf-8", "replace").strip())
            for value in self._program.headers.values():
                text = text.replace(value.rpartition(" ")[2], "...")  # the instance's key
            for word in self._engine.private_words(self._load.profile):
                text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", "...", text)
            log.warning("engine %s, last output before it failed:\n%s", self._load.engine, text)

    def _without_folders(self, text: str) -> str:
        """File names say enough about what went wrong. Paths do not go into the log."""
        load = self._load
        draft = load.draft.path if load.draft else None
        files = (
            *(load.model, load.real_model, draft, load.real_draft),
            *load.needed_files.values(),
        )
        folders = [path.parent for path in (*files, Path(self._engine.program_path)) if path]
        for path in (*folders, self._launcher.data_dir):
            if path.is_absolute():
                folder = str(path)
                # Also as it reads inside JSON, where a backslash is doubled.
                for written in (json.dumps(folder)[1:-1], folder):
                    text = text.replace(written, "...")
        return text


def _make_voice_folder(engines: Mapping[str, object], data_dir: Path) -> None:
    """Before the first load, so that voices can be put there."""
    if any(isinstance(engine, CrispasrEngine) for engine in engines.values()):
        try:
            make_folder(data_dir)
        except OSError as error:
            log.warning("the folder %s in data_dir cannot be used: %s", FOLDER, error.strerror)


def _look_for_left_cache(engines: Mapping[str, object], data_dir: Path) -> None:
    """Only a start with a persistent cache empties its folder of old caches. When no engine keeps
    one any more, what is there stays until somebody deletes it, so say it."""
    if any(
        isinstance(engine, SplashEngine) and engine.prompt_cache == "persistent"
        for engine in engines.values()
    ):
        return
    folder = data_dir / SPLASH_CACHE
    try:
        left = folder.is_dir() and any(folder.iterdir())
    except OSError:
        left = True
    if left:
        log.warning(
            "the folder %s in data_dir still holds a prompt cache, with prompts and replies "
            "unencrypted, and no engine keeps one now: delete it",
            SPLASH_CACHE,
        )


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
