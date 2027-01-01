"""All engines behind the one interface the scheduler uses."""

import asyncio
from collections.abc import Callable, Mapping
from functools import partial
from types import TracebackType
from typing import Self

import aiohttp

from berth.host_config import HostConfig, OmlxEngine
from berth.instance import (
    EngineChanged,
    EngineInstance,
    EngineMemory,
    EngineStatus,
    InUse,
    LoadsWait,
    OthersNow,
)
from berth.key_store import KeyStore
from berth.launcher import OneModelLauncher
from berth.memory import EngineProcess
from berth.omlx import Omlx
from berth.omlx_profiles import FILE_NAME as PROFILES_FILE
from berth.omlx_profiles import OwnProfiles
from berth.omlx_settings import FILE_NAME, SettingsBefore
from berth.processes import Started, engine_processes, host_memory
from berth.profile import GivenOptions
from berth.resolve import Resolved
from berth.stopping import Stop


class Engines:
    """See `berth.instance.Launcher`. Use it with `async with`."""

    def __init__(
        self,
        config: HostConfig,
        session: aiohttp.ClientSession,
        keys: KeyStore,
        stop: Stop | None = None,
    ) -> None:
        """`stop` says when Berth is asked to stop, and how long that may take."""
        self._stop = stop or Stop()
        self._one_model = OneModelLauncher(config, session, self._stop)
        self._session = session
        self._keys = keys
        self._before = SettingsBefore.read(config.data_dir / FILE_NAME)
        self._profiles = OwnProfiles.read(config.data_dir / PROFILES_FILE)
        self._attached = {
            name: self._attach(name, engine)
            for name, engine in config.engines.items()
            if isinstance(engine, OmlxEngine)
        }
        self._watched_with: tuple[EngineChanged, LoadsWait, InUse] | None = None
        self._closing: set[asyncio.Task[None]] = set()
        """Each ends what Berth had with an oMLX that it does not use any more."""

    def _attach(self, name: str, engine: OmlxEngine) -> Omlx:
        key = partial(self._keys.engine_key, name)
        return Omlx(name, engine, self._session, key, self._before, self._profiles, self._stop)

    async def __aenter__(self) -> Self:
        await self._one_model.__aenter__()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        await asyncio.gather(
            *(engine.close() for engine in self._attached.values()), *self._closing
        )
        await self._one_model.__aexit__(kind, error, trace)

    def new_instance(self, load: Resolved) -> EngineInstance:
        attached = self._attached.get(load.engine)
        return (attached or self._one_model).new_instance(load)

    async def look_for(self, load: Resolved, new_files: bool) -> None:
        if (attached := self._attached.get(load.engine)) is not None:
            await attached.look_for(load, new_files)

    async def keep_profile(self, load: Resolved, settings: GivenOptions) -> None:
        if (attached := self._attached.get(load.engine)) is not None:
            await attached.keep_profile(load, settings)

    def watch(
        self, changed: EngineChanged, waiting: LoadsWait, in_use: InUse
    ) -> Mapping[str, EngineStatus]:
        self._watched_with = changed, waiting, in_use
        attached = self._attached.items()
        return {name: engine.watch(changed, waiting, in_use) for name, engine in attached}

    def change(self, config: HostConfig) -> Mapping[str, EngineStatus]:
        """One at another address is another oMLX. The old one has none of Berth's models then, see
        `berth.loads.Loads.close_engines`."""
        assert self._watched_with is not None
        self._one_model.change(config)
        found = {}
        now, self._attached = self._attached, {}
        for name, engine in config.engines.items():
            if not isinstance(engine, OmlxEngine):
                continue
            there = now.get(name)
            if there is not None and there.url == engine.endpoint:
                del now[name]
                there.use(engine)
                self._attached[name] = there
                continue
            self._attached[name] = new = self._attach(name, engine)
            found[name] = new.watch(*self._watched_with)
        for gone in now.values():
            gone.leave()
            task = asyncio.create_task(gone.close())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        return found

    def memory(self) -> Mapping[str, EngineMemory]:
        return {name: engine.memory for name, engine in self._attached.items()}

    async def host_memory(self) -> tuple[int, int] | None:
        """See `berth.processes.host_memory`. An oMLX at whose address nothing listens has no
        process. One whose process cannot be seen is not known, and then no file page counts."""
        attached = [one.process for one in self._attached.values() if not one.not_running]

        def processes() -> list[EngineProcess] | None:
            started: list[Started] = [*self._one_model.file.running()]
            for one in attached:
                if not (found := one.find()):
                    return None
                started += found
            return engine_processes(started)

        return await asyncio.to_thread(host_memory, processes)

    def when_programs_change(self, tell: Callable[[Mapping[str, str | None]], None]) -> None:
        self._one_model.when_programs_change(tell)

    def not_given_back(self) -> int:
        return self._one_model.not_given_back()

    def versions(self) -> Mapping[str, str | None]:
        attached = self._attached.items()
        known = {name: engine.version for name, engine in attached if engine.version_asked}
        return {**self._one_model.versions(), **known}

    async def look_inside(self, limit_s: float) -> OthersNow:
        attached = self._attached
        found = await asyncio.gather(*(one.look_inside(limit_s) for one in attached.values()))
        return lambda: {name: others() for name, others in zip(attached, found, strict=True)}
