"""All engines of the host config behind the one interface the scheduler uses."""

import asyncio
from collections.abc import Mapping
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
from berth.launcher import OneModelLauncher
from berth.omlx import Omlx
from berth.omlx_profiles import FILE_NAME as PROFILES_FILE
from berth.omlx_profiles import OwnProfiles
from berth.omlx_settings import FILE_NAME, SettingsBefore
from berth.profile import GivenOptions
from berth.resolve import Resolved


class Engines:
    """See `berth.instance.Launcher`. Use it with `async with`.

    Raises ConfigError when the key of an engine cannot be used. `file` is the host config's name,
    for that message.
    """

    def __init__(self, config: HostConfig, session: aiohttp.ClientSession, file: str) -> None:
        self._one_model = OneModelLauncher(config, session)
        before = SettingsBefore.read(config.data_dir / FILE_NAME)
        profiles = OwnProfiles.read(config.data_dir / PROFILES_FILE)
        self._attached = {
            name: Omlx(name, engine, session, file, before, profiles)
            for name, engine in config.engines.items()
            if isinstance(engine, OmlxEngine)
        }

    async def __aenter__(self) -> Self:
        await self._one_model.__aenter__()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        await asyncio.gather(*(engine.close() for engine in self._attached.values()))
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
        attached = self._attached.items()
        return {name: engine.watch(changed, waiting, in_use) for name, engine in attached}

    def memory(self) -> Mapping[str, EngineMemory]:
        return {name: engine.memory for name, engine in self._attached.items()}

    def versions(self) -> Mapping[str, str]:
        attached = {name: engine.version for name, engine in self._attached.items()}
        known = {name: version for name, version in attached.items() if version is not None}
        return {**self._one_model.versions(), **known}

    async def look_inside(self, limit_s: float) -> OthersNow:
        attached = self._attached
        found = await asyncio.gather(*(one.look_inside(limit_s) for one in attached.values()))
        return lambda: {name: others() for name, others in zip(attached, found, strict=True)}
