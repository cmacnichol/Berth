"""Attaches to a running oMLX: loads and unloads models inside it through its API, and watches what
it has in memory. Its process belongs to the service manager and is never started or stopped here.

The interface is in `berth.instance`; what the engine does, and in which version that was read, is
in docs/design.md, "What oMLX does". Of its settings only a model's own are changed, just before
that model is loaded: those for its draft, and the options of the profile that the load needs.
Request settings are in profiles of oMLX's that Berth makes and removes (`berth.omlx_profiles`). Its
error texts are neither shown nor logged: they can hold paths.
"""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Hashable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from berth.host_config import OmlxEngine
from berth.instance import (
    EngineChanged,
    EngineError,
    EngineInstance,
    EngineMemory,
    EngineStatus,
    InUse,
    LoadsWait,
    Measured,
    MemoryPressure,
    NeedsEmptyEngine,
    OtherModel,
    profile_key,
)
from berth.logs import where
from berth.omlx_drafts import (
    OFF,
    DraftSettings,
    Listed,
    differing,
    listed,
    needed,
    problems,
)
from berth.omlx_options import (
    Change,
    change_for,
    not_set,
    settings_of,
    shown,
    used_at_load,
)
from berth.omlx_profiles import NoProfile, OwnProfiles, Profiles, name_for
from berth.omlx_settings import SettingsBefore
from berth.processes import ProcessAt
from berth.profile import GivenOptions, Task
from berth.resolve import Resolved
from berth.stopping import Stop
from berth.units import gb_to_bytes
from berth.versions import version_in

log = logging.getLogger(__name__)

LOOK_EVERY_S = 2.0
"""How often oMLX is asked what it has in memory. It calls that endpoint cheap enough to poll."""
LOOK_AWAY_EVERY_S = 1.0
SETTINGS_EVERY_S = 60.0
"""Also how often it is asked for the list of its models while no load needs that."""
FALLBACK_EVERY_S = 10.0
"""The same for its global settings alone, while a name has request settings."""
LIST_AGAIN_S = 10.0
"""How soon it is asked again for a list that has failed. It logs each failure."""
ANSWER_S = 10.0
"""How long it may take to answer anything but a load."""
LIST_S = 30.0
"""The same for the list of its models. For that it reads something of each model."""
STOP_S = 10.0
"""How long an unload may take before it counts as failed. The runner then tries again."""
RETRY_S = 0.5
PROFILE_TRIES = 3
"""How often it may fail to answer about a profile while it answers all else."""

_TURNS = "Until then names that differ in request settings take turns, each time with a load"

_TASKS: dict[str, Task] = {
    "llm": "chat",
    "vlm": "chat",
    "embedding": "embeddings",
    "reranker": "rerank",
    "audio_tts": "speech",
    "audio_stt": "transcription",
}
"""What oMLX uses its model types for. It has others that Berth does not serve."""


class _Away(Exception):
    """oMLX cannot be used now. The message is the reason."""


class _NotRunning(_Away):
    """Nothing listens at its address, so none of its models is in memory."""


class _NoAnswer(_Away):
    """It could be reached, but this one answer did not come or cannot be used."""


@dataclass(frozen=True)
class _InMemory:
    id: str
    loading: bool
    working_on: int
    pinned: bool
    times_out: bool
    """oMLX unloads it by itself after a time without requests."""
    size: int | None
    """By how much its process grew when it loaded the model. None while it loads one."""


@dataclass(frozen=True)
class _Refused:
    """Request settings that oMLX can have no profile for, and the model they are for."""

    reason: NoProfile
    model: str
    settings: Mapping[str, Any]

    @property
    def problem(self) -> str:
        return (
            f"there is no profile with {shown(self.settings)} for {self.model} in oMLX: "
            f"{self.reason}. Names with these options take turns with the model's other names, and "
            "are not served while one of those is resident"
        )


@dataclass(frozen=True)
class _Inside:
    """What came of one question about what it has in memory."""

    question: int
    """They are counted: a higher one was asked later."""
    models: tuple[str, ...] | None
    """Those loaded or loading. None when it did not say."""


class Omlx:
    """One attached oMLX. `watch` starts to look at it, and `close` stops that.

    Raises ConfigError when its key cannot be used.
    """

    def __init__(
        self,
        name: str,
        engine: OmlxEngine,
        session: aiohttp.ClientSession,
        key: Callable[[], str | None],
        before: SettingsBefore,
        own: OwnProfiles,
        stop: Stop,
    ) -> None:
        """`key` gives the one that counts now."""
        self._stop = stop
        self.name = name
        self.before = before
        self._own = own
        self._profiles = Profiles(name, own, self._call, self._applied_to)
        self._profiling = asyncio.Lock()
        """Held while profiles are made, compared or removed."""
        self._no_profiles = False
        self._refused: dict[Hashable, _Refused] = {}
        """By `profile_key`."""
        self._applied: dict[str, str] = {}
        """By oMLX's name for the model, from the last list that worked: the profile of Berth's that
        is applied to the model itself."""
        self._fallback_read = 0.0
        self._unread = 1
        """How often in a row oMLX has not shown its settings. One failure after a good answer says
        little, so it is asked again before that counts. After it was away, nothing is known."""
        self._removed_at: float | None = None
        """When a profile last stayed that should have gone."""
        self._in_use: InUse = lambda _: ()
        self.url = engine.endpoint
        address = urlsplit(engine.endpoint)
        self.process = ProcessAt(address.port or (443 if address.scheme == "https" else 80))
        self.not_running = False
        """Nothing listened at its address at the last look."""
        self.start_timeout_s = engine.start_timeout_s
        self._one_at_a_time = asyncio.Lock()
        """Held by a start, or by a rescan for a list that fails."""
        self._starts = 0
        """That hold the lock or wait for it."""
        self._wanted: set[Hashable] = set()
        """The files of loads that wait for a rescan. One rescan does for all of them."""
        self._not_found: set[Hashable] = set()
        """The files of loads that oMLX did not find with a rescan. Its models are not unloaded
        for another one. It is always asked first, so a restart or somebody else's rescan that
        finds them is enough."""
        self._engine = engine
        self._session = session
        self._models: dict[str, OmlxModel] = {}
        """By oMLX's name: the models Berth loads, has loaded or unloads."""
        self.may_have_others = True
        """It has a model in memory that Berth did not load, or may have one: Berth has not seen
        yet what is there since it started, or since a load of its own failed."""
        self._status = EngineStatus(
            away=f"engine {name} has not answered yet", may_have_others=self.may_have_others
        )
        self._changed: EngineChanged = lambda *_: None
        self._looking = asyncio.Lock()
        self._watching: list[asyncio.Task[None]] = []
        self._waiting: LoadsWait = lambda _: False
        self.memory = EngineMemory()
        """What it said at the last look, and nothing while it is away."""
        self.version: str | None = None
        """What it said last, also while it is away."""
        self.version_asked = False
        """Whether it has answered that question, with a version or without."""
        self._version_read: float | None = None
        self._sizes: dict[str, int | None] = {}
        """By oMLX's name, also from the last look."""
        self._looked_at = 0.0
        self._questions = 0
        """How often it was asked what it has in memory, by a look or anything else."""
        self._inside = _Inside(0, None)
        """Of the question that was asked last, of those that have come to an end."""
        self._paths: dict[str, str] = {}
        """By oMLX's name, from the last list that worked. Never to be logged."""
        self._paths_forgotten = 0
        """How often. A list that was asked for before the last time may have old ones."""
        self._failed: set[str] = set()
        """By oMLX's name: the models whose load has failed, as far as Berth has seen. oMLX refuses
        them until a rescan, or until a setting it loads with is changed."""
        self._stranger = False
        """It has a model in memory that Berth did not load."""
        self._list_fails = False
        """One broken model folder is enough for that. Nothing can be loaded then, while all else
        goes on, so no other call shows it."""
        self._list_read: float | None = None
        self._lists_given = 0
        self._rescans = 0
        self._rescanned_in_vain = False
        """The list has not worked since the last rescan, so another one is not worth it."""
        self._rescanning = False
        """The list fails, and what a rescan does for it is not known yet."""
        self._mending: asyncio.Task[bool] | None = None
        """The rescan for a list that fails. Whoever finds that it fails meanwhile waits for it."""
        self._settings_read: float | None = None
        self._settings_problems: list[str] = []
        self._model_problems: list[str] = []
        self._logged: set[str] = set()
        self._key = key

    @property
    def headers(self) -> dict[str, str]:
        key = self._key()
        return {"Authorization": f"Bearer {key}"} if key is not None else {}

    def new_instance(self, load: Resolved) -> "OmlxModel":
        return OmlxModel(self, load)

    # Watching.

    def watch(self, changed: EngineChanged, waiting: LoadsWait, in_use: InUse) -> EngineStatus:
        self._changed, self._waiting, self._in_use = changed, waiting, in_use
        self._watching = [
            asyncio.create_task(self._watch()),
            asyncio.create_task(self._watch_list()),
            asyncio.create_task(self._watch_version()),
        ]
        return self._status

    def use(self, engine: OmlxEngine) -> None:
        """Its settings have changed, but not its address."""
        self._engine = engine
        self.start_timeout_s = engine.start_timeout_s
        self.check_settings_soon()  # what is compared with the memory it may take

    def leave(self) -> None:
        """Berth does not use it any more: nothing is reported or unloaded from this moment. Follow
        it with `close`."""
        self._changed = lambda *_: None
        for task in self._watching:
            task.cancel()

    async def close(self) -> None:
        tasks: list[asyncio.Task[Any]] = [*self._watching]
        if self._mending is not None:
            tasks.append(self._mending)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _watch(self) -> None:
        while True:
            try:
                await self.look()
            except Exception as error:
                log.error("engine %s cannot be watched: %s", self.name, where(error))
                self._report(
                    EngineStatus(
                        away=f"engine {self.name} cannot be watched",
                        may_have_others=self.may_have_others,
                    )
                )
            away = self._status.away is not None
            await asyncio.sleep(LOOK_AWAY_EVERY_S if away else LOOK_EVERY_S)

    async def _watch_list(self) -> None:
        """Apart from the other looks, because the list can take long.

        While a load waits, the list is asked for as often as they look, so that no model is
        unloaded or drained for a load that has become impossible since it began to wait.
        """
        while True:
            await asyncio.sleep(LOOK_EVERY_S)
            if self._list_fails:
                every_s = LIST_AGAIN_S
            else:
                every_s = 0 if self._waiting(self.name) else SETTINGS_EVERY_S
            due = self._list_read is None or _now() >= self._list_read + every_s
            if self._status.away is not None or not due:
                continue
            try:
                await self._list()
            except _Away:
                pass  # `_list` has reported it, or the next look does
            except Exception as error:
                log.error("engine %s: its list failed: %s", self.name, where(error))

    async def _watch_version(self) -> None:
        """Apart from the looks, so that no load waits for it. Asked again when oMLX has been away,
        because it may have been updated then. An answer without a version changes nothing."""
        while True:
            read = self._version_read
            due = read is None or _now() >= read + SETTINGS_EVERY_S
            if self._status.away is None and due:
                self._version_read = _now()
                try:
                    _, answer = await self._call("GET", "/api/status")
                    self.version = version_in(answer, "version") or self.version
                    self.version_asked = True
                except _Away:
                    pass  # the next look says so, if it is
                except Exception as error:
                    log.error(
                        "engine %s: could not ask for its version: %s", self.name, where(error)
                    )
            await asyncio.sleep(LOOK_EVERY_S)

    async def look(self) -> None:
        """Compare what oMLX has in memory with what Berth loaded, and report the difference.

        A model that Berth did not load takes memory it does not count, so it is unloaded once
        nobody uses it. Until it is gone, nothing new is loaded.
        """
        async with self._looking:
            for _ in range(3):
                if not await self._look_once():
                    return

    async def _look_once(self) -> bool:
        """Whether something was unloaded, so that another look is worth it."""
        before = set(self._models)
        asked = _now()
        try:
            here, guard_from, used, pressure = await self._in_memory()
            if self._settings_read is None or asked >= self._settings_read + SETTINGS_EVERY_S:
                self._settings_problems = await self._check_settings()
                self._model_problems = await self._check_models()
                await self._try_profiles_again()
                self._settings_read = self._fallback_read = asked
            elif self._has_to_check_fallback(asked):
                self._settings_problems = await self._check_settings()
                self._fallback_read = asked
            await self._check_profiles()
        except _Away as away:
            self._settings_read = self._version_read = None
            self._unread = 1
            self.memory, self._sizes = EngineMemory(), {}
            self.not_running = isinstance(away, _NotRunning)
            if self.not_running:
                self.may_have_others = False
            self._report(
                EngineStatus(
                    away=str(away),
                    problems=self._problems([], None),
                    may_have_others=self.may_have_others,
                )
            )
            return False

        self.not_running = False
        names = {model.id for model in here}
        # One that became ready after the question was sent is not in the answer yet.
        lost = [
            model
            for name, model in self._models.items()
            if name not in names
            and model.ready_at is not None
            and model.ready_at < asked
            and not model.stopping
        ]
        for model in lost:
            self.release(model)
        strangers = [one for one in here if one.id not in before and one.id not in self._models]
        self._stranger = self.may_have_others = bool(strangers)
        self.memory = EngineMemory(used, {one.id: one.size for one in strangers})
        self._sizes, self._looked_at = {one.id: one.size for one in here}, asked
        problems = self._problems(here, guard_from)
        status = EngineStatus(
            blocked=self._blocked(),
            refuses=self._refuses(),
            problems=problems,
            memory_pressure=pressure,
            may_have_others=self.may_have_others,
        )
        self._report(status, lost)

        unloaded = False
        for one in strangers:
            if one.loading or one.working_on or one.id in self._models:
                continue
            try:
                status, _ = await self._call("POST", _of_model(one.id, "unload"))
            except _Away:
                return False  # the next look says so
            if status == 200:
                log.info("engine %s: unloaded %s, which Berth had not loaded", self.name, one.id)
                unloaded = True
        try:
            await self._remove_profiles()
        except _Away:
            return False  # as above
        return unloaded

    def _blocked(self) -> str | None:
        if self._list_fails:
            return (
                f"engine {self.name} cannot list its models; a model folder with missing files can "
                "be the cause"
            )
        if self._stranger:
            return f"engine {self.name} has a model in memory that Berth did not load"
        return None

    def _refuses(self) -> bool:
        """Not while a rescan may still mend the list: requests wait for it. With nothing in memory
        Berth asks for one when it next asks for the list."""
        if not self._list_fails or self._rescanning:
            return False
        return bool(self._models) or self._stranger or self._rescanned_in_vain

    def _report(self, status: EngineStatus, lost: Sequence[EngineInstance] = ()) -> None:
        if status.away is not None:
            for model in self._models.values():
                model.profiles.clear()  # it may be another oMLX that comes back
        status = self._with_profiles(status)
        before, self._status = self._status, status
        if status == before and not lost:
            return
        if status.away is not None and status.away != before.away:
            log.warning("%s; requests for its models wait", status.away)
        elif status.away is None and before.away is not None:
            log.info("engine %s answers", self.name)
        if status.blocked is not None and status.blocked != before.blocked:
            log.warning("%s; it loads nothing new until that is gone", status.blocked)
        elif status.blocked is None and status.away is None and before.blocked is not None:
            log.info("engine %s can load models again", self.name)
        for problem in status.problems:
            self._warn_once(problem)
        self._changed(self.name, status, lost)

    def _warn_once(self, text: str) -> None:
        if text not in self._logged:
            self._logged.add(text)
            log.warning("engine %s: %s", self.name, text)

    def _problems(self, here: Sequence[_InMemory], guard_from: int | None) -> tuple[str, ...]:
        """What the operator should change in oMLX. No numbers that move: each is logged once."""
        found = [*self._settings_problems, *self._model_problems]
        found += [
            f"a profile that Berth keeps was applied to {model} in oMLX, so its settings act on "
            "all names of the model, and oMLX has cleared others that were saved for it, such as "
            "the temperature or the context window; on the page of the model there, set back each "
            f"setting that {profile} has, and enter again what you had saved"
            for model, profile in self._applied.items()
        ]
        found += [
            f"{model.id} is pinned in oMLX, which loads it without Berth; unpin it there and use "
            "keep_loaded in Berth"
            for model in here
            if model.pinned
        ]
        found += [
            f"oMLX unloads {model.id} by itself after a time without requests; turn off its idle "
            "timeout there"
            for model in here
            if model.times_out and not self._settings_problems
        ]
        pool, most = self._engine.memory_pool_gb, self._engine.memory_max_gb
        if guard_from is not None and guard_from < gb_to_bytes(pool or most or 0):
            setting, lower = ("memory_pool_gb", "pool") if pool else ("memory_max_gb", "maximum")
            found.append(
                f"oMLX's memory guard acts before {setting} is full, so it can unload models "
                f"Berth has loaded; raise its limit or lower the {lower}"
            )
        return tuple(found)

    async def _check_settings(self) -> list[str]:
        """The answer also holds keys of oMLX's: only these three values are looked at.

        With its model fallback on, oMLX answers a request for a profile that has gone with another
        model or other settings, and says nothing. So Berth uses none unless it is surely off."""
        status, settings = await self._call("GET", "/admin/api/global-settings")
        wants_profiles = self._wants_profiles()
        if status != 200 or not isinstance(settings, dict):
            self._unread += 1
            if self._unread == 1:
                return self._settings_problems  # until the next look, which asks again
            self._use_profiles(False)
            unread = "oMLX does not show its settings, so Berth cannot check them"
            return [f"{unread}. {_TURNS}" if wants_profiles else unread]
        self._unread = 0
        found = []
        fallback = _value(settings, "model", "model_fallback")
        self._use_profiles(fallback is False)
        if fallback is not False and wants_profiles:
            found.append(
                "oMLX's model fallback is on, so another model can answer a request for one that "
                f"oMLX does not find; turn it off. {_TURNS}"
                if fallback
                else f"oMLX does not say whether its model fallback is off. {_TURNS}"
            )
        if _value(settings, "idle_timeout", "idle_timeout_seconds") is not None:
            found.append(
                "oMLX's own idle timeout is on, so it unloads models Berth has loaded; turn it off"
            )
        if _value(settings, "model", "single_model_mode"):
            found.append(
                "oMLX's single model mode is on, so each load unloads the other models; turn it off"
            )
        return found

    async def _check_models(self) -> list[str]:
        """What is set in oMLX for the models Berth has loaded. The list takes oMLX longer than its
        other answers, so having none of it here does not mean that oMLX is away."""
        ready = {name: one for name, one in self._models.items() if one.ready_at is not None}
        if not ready:
            return []
        try:
            models = await self._list()
        except _Away:
            return self._model_problems
        return [
            problem
            for model in models
            if model.id in ready
            for problem in problems(
                model, ready[model.id].draft_settings, ready[model.id].option_settings
            )
        ]

    def check_settings_soon(self) -> None:
        """With the next look, instead of up to SETTINGS_EVERY_S later."""
        self._settings_read = None

    # Profiles, for names that share a load and differ in request settings.

    def _use_profiles(self, use: bool) -> None:
        """Reported at once: no request may go under a profile's name after this."""
        changed, self._no_profiles = self._no_profiles == use, not use
        if changed and self._status.away is None:
            self._report(self._status)

    async def keep_profile(self, load: Resolved, options: GivenOptions) -> None:
        """See `berth.instance.Launcher`."""
        key, settings = profile_key(load.alias, options), settings_of(options)
        silent = 0
        while (model := self._ready(load.alias)) is not None:
            async with self._profiling:
                if self._no_profiles or key in self._status.profiles:
                    return
                refused = None
                try:
                    name = await self._profiles.make(model.model, settings)
                    model.profiles[key] = (name, settings)
                except NoProfile as reason:
                    refused = reason
                except _Away as away:  # the next look says so, if it still is
                    silent += isinstance(away, _NoAnswer)
                    if silent == PROFILE_TRIES:
                        refused = NoProfile("it does not answer when it is asked for one")
                if refused is not None:
                    self._refused[key] = _Refused(refused, model.model, settings)
                if refused is not None or key in model.profiles:
                    self._report(self._status)
                    return
            await asyncio.sleep(RETRY_S)

    def _ready(self, alias: str) -> "OmlxModel | None":
        for model in self._models.values():
            if model.alias == alias and model.ready_at is not None and not model.stopping:
                return model
        return None

    def _with_profiles(self, status: EngineStatus) -> EngineStatus:
        """With what is known of them in this moment."""
        profiles: dict[Hashable, str | None] = {
            key: f"{model.model}:{name}"
            for model in self._models.values()
            for key, (name, _) in model.profiles.items()
        }
        problems = [one.problem for one in self._refused.values()]
        problems += [
            f"a profile that Berth keeps for {model.model} was changed or deleted in oMLX, and "
            "Berth makes it again when a request needs it; change the engine options in Berth "
            "instead"
            for model in self._models.values()
            if model.profiles_were_changed
        ]
        return replace(
            status,
            no_profiles=self._no_profiles,
            profiles=profiles | dict.fromkeys(self._refused),
            problems=tuple(dict.fromkeys((*status.problems, *problems))),
        )

    def _wants_profiles(self) -> bool:
        return any(self._engine.request_options(one.profile) for one in self._in_use(self.name))

    def _has_to_check_fallback(self, now: float) -> bool:
        due = now >= self._fallback_read + FALLBACK_EVERY_S
        return self._unread == 1 or (due and self._wants_profiles())

    async def _check_profiles(self) -> None:
        """Whether those that requests are using are still what Berth has made. One that is not
        gets no more requests from this moment, and is made again for the next that needs it."""
        if self._profiling.locked():
            return
        async with self._profiling:
            for model in [one for one in self._models.values() if one.profiles]:
                try:
                    there = await self._profiles.of(model.model)
                except (NoProfile, _NoAnswer):
                    model.profiles.clear()
                    self._report(self._status)
                    continue
                changed = [
                    key
                    for key, (name, settings) in model.profiles.items()
                    if name not in there or not there[name].gives(settings)
                ]
                if changed:
                    for key in changed:
                        del model.profiles[key]
                    model.profiles_were_changed = True
                    self._report(self._status)

    async def _try_profiles_again(self) -> None:
        """What was in the way may be gone. Nobody waits for this: until it works, the names take
        turns."""
        if self._profiling.locked():
            return
        async with self._profiling:
            for key, one in list(self._refused.items()):
                if not self._needs(one.model, name_for(one.settings)):
                    del self._refused[key]
                elif not one.reason.lasting:
                    try:
                        await self._profiles.make(one.model, one.settings)
                        self._refused.pop(key, None)
                    except NoProfile as reason:
                        self._refused[key] = replace(one, reason=reason)
                    except _NoAnswer:
                        pass  # about this alone, and all else can go on

    async def _remove_profiles(self) -> None:
        """Those of Berth's own that no name and no request needs any more. This finds them at every
        look, so none stays because Berth or oMLX was not running when it was last needed."""
        waits = self._removed_at is not None and _now() < self._removed_at + SETTINGS_EVERY_S
        if waits or self._profiling.locked():
            return
        async with self._profiling:
            for model, names in dict(self._own.of(self.name)).items():
                for name in names:
                    # Each time anew: a name can have come to need it while the last one went.
                    if model not in self._paths or self._needs(model, name):
                        continue
                    self._stop_using(model, name)
                    try:
                        await self._profiles.remove(model, name)
                    except NoProfile as reason:
                        self._warn_once(f"the profile {name} of {model} stays: {reason}")
                        self._removed_at = _now()
                    except _NoAnswer:
                        self._removed_at = _now()
                        return

    async def _applied_to(self, model: str) -> str | None:
        """Asked anew, because of what is changed or deleted next."""
        await self._list()
        if model not in self._paths:
            raise NoProfile("oMLX does not list the model now")
        return self._applied.get(model)

    def _needs(self, model: str, name: str) -> bool:
        """Whether a name, or a request that is not over, can use this profile.

        The model in memory answers for its alias also when that has other files by now. The catalog
        may not have said yet where the files of a name are: then it counts for every model.
        """
        loaded, path = self._models.get(model), self._paths.get(model)
        for one in self._in_use(self.name):
            options = self._engine.request_options(one.profile)
            if not options or name_for(settings_of(options)) != name:
                continue
            if loaded is not None and one.alias == loaded.alias:
                return True
            files = [_plain(file) for file in (one.model, one.real_model) if file is not None]
            if not files or path is None or _plain(path) in files:
                return True
        return False

    def _stop_using(self, name: str, profile: str) -> None:
        model = self._models.get(name)
        if model is not None:
            unused = [key for key, (one, _) in model.profiles.items() if one == profile]
            for key in unused:
                del model.profiles[key]
        self._report(self._status)  # also when the model has just left

    # What it has that is not Berth's.

    async def look_inside(self, limit_s: float) -> Callable[[], Sequence[OtherModel] | None]:
        """See `berth.instance.Launcher`. It only asks: what it finds is left to the next look."""
        since = self._questions
        try:
            async with asyncio.timeout(limit_s):
                await self._in_memory()
        except (_Away, TimeoutError):
            pass  # `_others` says so
        except Exception as error:
            log.error("engine %s: could not ask what it has: %s", self.name, where(error))
        return lambda: self._others(since)

    def _others(self, since: int) -> list[OtherModel] | None:
        """The models in its memory that are no loads of Berth's now, or None when no question
        after number `since` got an answer.

        It goes by the question asked last, whoever asked it. A load that fails is followed by a
        look before Berth forgets it, so the model it may have left there is in one of the two.
        """
        if self._inside.question <= since or self._inside.models is None:
            return None
        return [
            OtherModel(name, self._paths.get(name))
            for name in self._inside.models
            if name not in self._models
        ]

    # What the models use.

    @asynccontextmanager
    async def starting(self) -> AsyncIterator[None]:
        """oMLX loads one model at a time, so a start waits here and its time does not run."""
        self._starts += 1
        try:
            async with self._one_at_a_time:
                yield
        finally:
            self._starts -= 1

    def claim(self, name: str, model: "OmlxModel") -> None:
        if self._models.get(name, model) is not model:
            raise EngineError("another registered model has the same files and is in memory")
        self._models[name] = model

    def release(self, model: "OmlxModel") -> None:
        for name in [name for name, one in self._models.items() if one is model]:
            del self._models[name]
            self.check_settings_soon()
            if self._list_fails:
                self._list_read = None  # with nothing in memory now, a rescan may help

    def has(self, model: "OmlxModel") -> bool:
        return model in self._models.values()

    def size_of(self, model: "OmlxModel") -> int | None:
        """Not from before the model was ready: that would be of an earlier load of it."""
        if model.ready_at is None or model.ready_at >= self._looked_at or not self.has(model):
            return None
        return self._sizes.get(model.model)

    async def find(self, load: Resolved) -> tuple[Listed | None, Listed | None]:
        """What oMLX has under the load's folder, and under its draft's.

        Its name for a model is only the folder's own name, and the same name in two of its model
        folders means the first, so the whole path is compared.

        Links are not followed again here: they may lead to a folder that Berth has not checked.
        """
        paths = {_plain(one.path): one for one in reversed(await self._list())}
        model = paths.get(_plain(load.real_model)) or paths.get(_plain(load.model))
        draft = None
        if load.draft is not None:
            draft = paths.get(_plain(load.real_draft or load.draft.path))
            draft = draft or paths.get(_plain(load.draft.path))
        return model, draft

    async def look_for(self, load: Resolved, new_files: bool) -> None:
        """See `berth.instance.Launcher`. With nothing in memory, the start itself can rescan.

        That the list fails is reported as the engine's status, before this returns.
        """
        if new_files:
            self._wanted.discard(_files(load))
            self._not_found.discard(_files(load))
        try:
            missing = self.missing(load, *await self.find(load))
            if missing is None or not load.revisions or not (await self._in_memory())[0]:
                return  # with the local source, nothing is unloaded only for a rescan
        except _Away:
            return  # the start says so, if it is still away then
        raise self.not_listed(load, missing)

    def missing(self, load: Resolved, known: Listed | None, draft: Listed | None) -> str | None:
        """What of the load oMLX does not list, for a message."""
        if known is None:
            return "the model"
        if draft is None and load.draft is not None:
            return "its draft"
        self._wanted.discard(_files(load))
        self._not_found.discard(_files(load))
        return None

    def not_listed(self, load: Resolved, missing: str, rescanned: bool = False) -> EngineError:
        """Why a load cannot start, and whether it is worth unloading the others for it."""
        files = _files(load)
        if rescanned:
            self._not_found.add(files)
        if rescanned or files in self._not_found:
            return EngineError(f"the engine does not find {missing} in its model folders")
        reason = (
            f"the engine does not know {missing} yet, and can look for new ones only while it has "
            "none in memory"
        )
        if not load.revisions:
            return EngineError(reason)
        self._wanted.add(files)  # the catalog may have put it there a moment ago
        return NeedsEmptyEngine(reason)

    async def _list(self) -> list[Listed]:
        """What oMLX has in its model folders. When that fails, it may rescan them once, because a
        broken folder is left out then. Only if that does not help, the failure is reported.

        Several ask at once. A question that fails after another has had its answer says nothing
        about oMLX as it is now, so it is asked again."""
        rescans, given = self._rescans, self._lists_given
        try:
            try:
                models = await self._ask_list()
            except _NoAnswer:
                if self._lists_given == given and not await self._rescan_for_list(rescans):
                    raise
                models = await self._ask_list()
        except _NoAnswer:
            self._list_is(fails=True)
            raise _NoAnswer(self._blocked()) from None
        self._list_is(fails=False)
        return models

    async def _rescan_for_list(self, rescans: int) -> bool:
        """Whether there was a rescan since there were `rescans`, so that asking again is worth it.

        None is asked for while a model is in memory or being loaded, and only one until the list
        has worked again. It has a task of its own: oMLX goes on when the caller is cancelled, and
        nothing may be loaded before it is done.
        """
        if self._mending is None or self._mending.done():
            if self._rescans != rescans:
                return True
            if self._rescanned_in_vain or self._starts:
                return False
            self._mending = asyncio.create_task(self._rescan_alone())
        return await asyncio.shield(self._mending)

    async def _rescan_alone(self) -> bool:
        """It never waits for a start: one whose own question for the list fails waits for this."""
        if self._starts:
            return False
        async with self._one_at_a_time:
            return await self.rescan()

    async def _ask_list(self) -> list[Listed]:
        """The answer holds every setting of every model: only what `listed` takes is looked at."""
        forgotten = self._paths_forgotten
        status, answer = await self._call("GET", "/admin/api/models", LIST_S)
        if status != 200:
            raise self._unclear()
        try:
            models = [listed(one) for one in answer["models"] if one.get("model_path")]
        except (KeyError, TypeError, AttributeError):
            raise self._unclear() from None
        if self._paths_forgotten == forgotten:
            self._paths = {one.id: one.path for one in models}
        self._applied = {one.id: one.applied for one in models if one.applied is not None}
        return models

    def _forget(self) -> None:
        """After a rescan or a restart a name can mean another folder, and oMLX tries every model
        again."""
        self._paths = {}
        self._paths_forgotten += 1
        self._failed.clear()
        self._refused.clear()

    def _list_is(self, *, fails: bool) -> None:
        self._list_read = _now()
        self._list_fails, self._rescanning = fails, False
        if not fails:
            self._lists_given += 1
            self._rescanned_in_vain = False
        self.report_list()

    def report_list(self) -> None:
        """Whether the list works, and what that means for requests, when it may have changed."""
        if self._status.away is None:
            self._report(replace(self._status, blocked=self._blocked(), refuses=self._refuses()))

    async def write_settings(
        self, name: str, draft: DraftSettings, options: Mapping[str, Any]
    ) -> int:
        """Only for a model that Berth is about to load and that is not in memory: oMLX unloads
        one whose draft changes, or another setting it uses at the load. It saves these for good,
        and leaves its other settings as they are. Gives the HTTP status, and raises EngineError
        when it did not take them."""
        settings = {**options, **draft}
        status, answer = await self._call("PUT", _of_model(name, "settings"), body=settings)
        if status != 200:
            return status
        saved = answer.get("settings") if isinstance(answer, dict) else None
        if not isinstance(saved, dict):
            raise self._unclear()
        if differing(saved, draft):  # it answers so for a kind of model that takes no draft
            raise EngineError("oMLX does not use a draft with this kind of model")
        if ignored := not_set(saved, options):
            raise EngineError(f"oMLX does not use {shown(ignored)} as given with this model")
        if used_at_load(settings):
            self._failed.discard(name)
        if settings:
            log.info("engine %s: set %s for %s", self.name, ", ".join(sorted(settings)), name)
        return status

    async def load(self, name: str) -> int:
        """Gives the HTTP status, once the load has ended. oMLX goes on when Berth stops waiting."""
        status, _ = await self._call("POST", _of_model(name, "load"), None)
        log.debug("engine %s: answered %d to loading %s", self.name, status, name)
        if status == 200:
            self._failed.discard(name)
        return status

    def failed_before(self, name: str) -> bool:
        """For a load that oMLX has answered with `409`: whether an earlier one had failed, so that
        this one was only refused. The one that fails gets the same status, so Berth has to
        remember it. It does not know of failures from before its own start."""
        before = name in self._failed
        self._failed.add(name)
        return before

    async def rescan(self) -> bool:
        """Have oMLX look at its model folders again, which also makes it forget failed loads.

        That unloads every model it has, so it is done only while there is none.
        """
        here, *_ = await self._in_memory()
        if here:
            return False
        log.info("engine %s: asked to look at its model folders again", self.name)
        wanted = set(self._wanted)
        self._rescanned_in_vain = True  # until the list works
        self._rescanning = True
        self.report_list()  # requests wait for this one
        # Before too: it can do it although its answer is lost, or nobody waits for it any more.
        self._forget()
        if (await self._call("POST", "/admin/api/reload", None))[0] != 200:
            return False
        self._forget()
        self._not_found |= wanted  # until they turn out to be listed now
        self._wanted -= wanted
        self._rescans += 1
        return True

    async def unload(self, name: str) -> None:
        """Returns when the model is out of memory, and raises EngineError when it may not be.

        oMLX aborts what the model is working on. Berth calls this for an idle one, or when it
        stops.
        """
        try:
            async with asyncio.timeout(min(STOP_S, self._stop.kill_at - _now())):
                while True:
                    status, _ = await self._call("POST", _of_model(name, "unload"))
                    if status in (200, 404):
                        return
                    # It answers 400, "not loaded", also while the model is still loading.
                    if status == 400:
                        here, *_ = await self._in_memory()
                        if all(one.id != name for one in here):
                            return
                    await asyncio.sleep(RETRY_S)
        except _NotRunning:
            return
        except _Away as away:
            raise EngineError(str(away)) from None
        except TimeoutError:
            raise EngineError(f"engine {self.name} has not unloaded a model yet") from None

    async def working_on(self, name: str) -> int:
        try:
            here, *_ = await self._in_memory()
        except _Away as away:
            raise EngineError(str(away)) from None
        return sum(one.working_on for one in here if one.id == name)

    async def _in_memory(
        self,
    ) -> tuple[list[_InMemory], int | None, int | None, MemoryPressure | None]:
        """What `_ask_in_memory` gives. What comes of it is kept for `_others`, whoever asks."""
        self._questions += 1
        question = self._questions
        try:
            answer = await self._ask_in_memory()
        except _NotRunning:
            self._keep(_Inside(question, ()))
            self._forget()  # once it runs again
            self._list_read = None  # so that it is asked for the list soon
            raise
        except Exception:
            self._keep(_Inside(question, None))
            raise
        self._keep(_Inside(question, tuple(one.id for one in answer[0])))
        return answer

    def _keep(self, inside: _Inside) -> None:
        if inside.question > self._inside.question:
            self._inside = inside

    async def _ask_in_memory(
        self,
    ) -> tuple[list[_InMemory], int | None, int | None, MemoryPressure | None]:
        """The models loaded or loading, from how many bytes its memory guard unloads some, and how
        many its process has now, and how short of memory it says it is.

        With the guard off it says "enabled" all the same, and gives 0, which means no limit.
        """
        status, answer = await self._call("GET", "/admin/api/activity")
        if status != 200:
            raise self._unclear()
        try:
            active = answer["active_models"]
            here = [_in_memory(one) for one in active["models"]]
            guard = active.get("memory_pressure") or {}
            guard_from = (int(guard["soft_bytes"]) or None) if guard.get("enabled") else None
            level = guard.get("pressure_level")
            # Read with the guard off too: it says `ok` then. Any other word means no level.
            pressure: MemoryPressure | None = level if level in ("soft", "hard") else None
            return here, guard_from, _size(guard.get("current_bytes")), pressure
        except (KeyError, TypeError, AttributeError, ValueError):
            raise self._unclear() from None

    # Calls.

    async def _call(
        self,
        method: str,
        path: str,
        limit_s: float | None = ANSWER_S,
        body: Mapping[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """The status, and the body of a `200`. Of any other answer the body is not looked at."""
        try:
            async with (
                asyncio.timeout(limit_s),
                self._session.request(
                    method,
                    self.url + path,
                    json=body,
                    headers=self.headers,
                    allow_redirects=False,
                ) as answer,
            ):
                status, text = answer.status, await answer.read()
        except aiohttp.ClientConnectorError as error:
            kind = _NotRunning if isinstance(error.os_error, ConnectionRefusedError) else _Away
            raise kind(f"engine {self.name} does not answer") from None
        except (aiohttp.ClientError, TimeoutError):
            raise _NoAnswer(f"engine {self.name} does not answer") from None
        if status in (401, 403):
            if self._key() is None:
                raise _Away(f"engine {self.name} asks for a key, and Berth has none for it")
            raise _Away(f"engine {self.name} does not accept the key Berth has for it")
        if status != 200:
            return status, None
        try:
            return status, json.loads(text)
        except ValueError:
            raise self._unclear() from None

    def _unclear(self) -> _NoAnswer:
        return _NoAnswer(f"engine {self.name} gives an answer that Berth does not understand")


def _files(load: Resolved) -> Hashable:
    """What has to change before oMLX may find a load that it did not find."""
    draft = load.draft.path if load.draft is not None else None
    return load.model, draft, tuple(sorted(load.revisions.items()))


class OmlxModel:
    """One model inside oMLX. See `berth.instance.EngineInstance`."""

    def __init__(self, engine: Omlx, load: Resolved) -> None:
        self.ready_at: float | None = None
        self.stopping = False
        self.draft_settings: DraftSettings = dict(OFF)
        """What this load needs, once it is known which kind of draft it has."""
        self.option_settings = settings_of(load.profile.options)
        self.alias = load.alias
        self.profiles: dict[Hashable, tuple[str, Mapping[str, Any]]] = {}
        """By `profile_key`: the name and the settings of each that Berth has seen to be right since
        it loaded the model. Requests go under these."""
        self.profiles_were_changed = False
        """By somebody else, since then."""
        self._engine = engine
        self._load = load
        self._name: str | None = None
        self._start_called = False
        self._load_asked_for = False
        self._has_asked_for_settings = False
        self._ended: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

    @property
    def url(self) -> str:
        return self._engine.url

    @property
    def model(self) -> str:
        assert self._name is not None
        return self._name

    @property
    def headers(self) -> Mapping[str, str]:
        return self._engine.headers

    @property
    def context_cut_to(self) -> int | None:
        return None  # no profile states a context length for oMLX

    async def start(self) -> None:
        if self._start_called:
            raise RuntimeError("an engine instance is started once")
        self._start_called = True
        async with self._engine.starting():
            try:
                async with asyncio.timeout(self._engine.start_timeout_s):
                    await self._start()
            except (EngineError, _Away, TimeoutError) as error:
                # oMLX may have the model all the same, or still be loading it. This look reports
                # that before the memory counts as free.
                self._engine.release(self)
                if self._load_asked_for:
                    self._engine.may_have_others = True
                await self._engine.look()
                if isinstance(error, TimeoutError):
                    reason = f"it was not ready after {self._engine.start_timeout_s:g} s"
                else:
                    reason = str(error)
                kind = NeedsEmptyEngine if isinstance(error, NeedsEmptyEngine) else EngineError
                raise kind(reason) from None
            self.ready_at = _now()
            self._engine.check_settings_soon()

    async def _start(self) -> None:
        rescanned = False
        while True:
            if self.stopping:
                raise EngineError("it was unloaded before it was ready")
            known, draft = await self._engine.find(self._load)
            missing = self._engine.missing(self._load, known, draft)
            if known is None or missing is not None:
                if not rescanned and await self._engine.rescan():
                    rescanned = True
                    continue
                raise self._engine.not_listed(self._load, missing or "the model", rescanned)
            self._check_task(known)
            before = self._engine.before.of(self._engine.name, known.path)
            change = change_for(known.settings, self.option_settings, before)
            changed = replace(known, settings={**known.settings, **change.settings})
            self.draft_settings = needed(changed, draft)
            self._name = known.id
            self._engine.claim(known.id, self)
            if not await self._set_settings(known, change):
                await asyncio.sleep(RETRY_S)
                continue

            self._load_asked_for = True
            status = await self._engine.load(known.id)
            if status in (200, 409):
                known, draft = await self._engine.find(self._load)
                if status == 200 and known is not None and known.loaded and not known.loading:
                    await self._check_settings(known, draft)
                    return
                if status == 200 or (known is not None and (known.loaded or known.loading)):
                    # Something else is loading or unloading it.
                    await asyncio.sleep(RETRY_S)
                    continue
            if status == 404:
                await asyncio.sleep(RETRY_S)  # it went between the two questions
                continue
            if status == 409:
                # It has just failed, or oMLX remembers that it did and refuses until a rescan.
                before = self._engine.failed_before(self.model)
                if not rescanned and await self._engine.rescan():
                    rescanned = True
                    continue
                raise EngineError(
                    "the engine could not load it before, and can try again only while it has no "
                    "other model in memory"
                    if before
                    else "the engine could not load it"
                )
            if status == 507:
                raise EngineError("the engine has too little memory for it")
            raise EngineError("the engine could not load it; its own log says why")

    async def _set_settings(self, known: Listed, change: Change) -> bool:
        """Have oMLX use the load's draft, or none, and its options. False when the model has to be
        looked at again.

        One that something else has just brought into memory has other settings than this load
        needs. They are not changed under it: it is unloaded first, once nobody uses it.
        """
        engine, options = self._engine, change.settings
        draft = differing(known.settings, self.draft_settings)
        if not draft and not options:
            await engine.before.keep(engine.name, known.path, change.after)
            return True
        if known.applied is not None:
            # oMLX would write them into the profile too, or forget that it is applied.
            raise EngineError(
                "a profile that Berth keeps is applied to the model itself in oMLX, so Berth does "
                f"not change {shown({**options, **draft})} there; set back each setting that "
                f"{known.applied} has, on the page of the model there"
            )
        if known.loading:
            return False
        if known.loaded:
            if not await self._engine.working_on(known.id):
                await self._engine.unload(known.id)
            return False
        if options and not known.settings:
            # It shows them only once some were saved. Until then Berth would not know what to put
            # back, or which names oMLX knows.
            if self._has_asked_for_settings:
                raise EngineError("oMLX does not show the settings it has for the model")
            self._has_asked_for_settings = True
            await engine.write_settings(known.id, {}, {})
            return False
        if unknown := [name for name in self.option_settings if name not in known.settings]:
            raise EngineError(f"this oMLX does not know the option {shown(unknown)}")
        await engine.before.keep(engine.name, known.path, change.during)
        status = await engine.write_settings(known.id, draft, options)
        if status == 200:
            await engine.before.keep(engine.name, known.path, change.after)
            return True
        if status == 404:
            return False
        if options:
            raise EngineError(
                f"oMLX refuses the change of {shown({**options, **draft})}: a value cannot be "
                "used, or does not go with another setting the model has there"
            )
        raise EngineError(
            "oMLX refuses this draft for the model: another setting the model has there does "
            "not go with it, or the draft's files are not usable"
            if self._load.draft is not None
            else "oMLX does not turn its draft off"
        )

    async def _check_settings(self, known: Listed, draft: Listed | None) -> None:
        """oMLX also answers `200` when it has loaded the model without its draft."""
        changed = "its draft settings in oMLX were changed while it was being loaded"
        try:
            if known.draft_failed and self._load.draft is not None:
                raise EngineError(
                    "the engine cannot use its draft and loaded it without; its own log says why"
                )
            if differing(known.settings, self.draft_settings):
                raise EngineError(changed)
            if other := not_set(known.settings, self.option_settings):
                raise EngineError(
                    f"{shown(other)} was changed in oMLX while the model was being loaded"
                )
            # oMLX may run the model in another way than before the load, and then takes no draft.
            if needed(known, draft) != self.draft_settings:
                raise EngineError(changed)
        except EngineError:
            await self._engine.unload(known.id)
            raise

    def _check_task(self, known: Listed) -> None:
        """A type Berth does not know is let through: a newer oMLX may have more of them."""
        wanted = self._load.profile.task
        task = _TASKS.get(known.type or "")
        if task is not None and task != wanted:
            raise EngineError(f"the engine serves this model for {task}, not for {wanted}")

    async def stop(self) -> None:
        self.stopping = True
        if self._name is not None and self._engine.has(self):
            await self._engine.unload(self._name)
            self._engine.release(self)
            self._engine.report_list()
        if not self._ended.done():
            self._ended.set_result(None)

    async def wait_exited(self) -> str | None:
        """Only `stop` ends this. A model that leaves without Berth is reported by `Omlx.look`."""
        return await asyncio.shield(self._ended)

    async def running_requests(self) -> int:
        return await self._engine.working_on(self.model)

    async def prompt_cache(self) -> None:
        """oMLX's cache is set in oMLX, not by Berth."""
        return None

    async def measure(self) -> Measured | None:
        size = self._engine.size_of(self)
        return Measured(size, "load") if size is not None else None


def _in_memory(one: dict[str, Any]) -> _InMemory:
    working_on = int(one["active_requests"]) + int(one["waiting_requests"])
    # It can be in use without a request in its counts: idle time is then exactly 0.
    if not working_on and one["idle_seconds"] == 0:
        working_on = 1
    return _InMemory(
        id=str(one["id"]),
        loading=bool(one["is_loading"]),
        working_on=working_on,
        pinned=bool(one["pinned"]),
        times_out=one["ttl_remaining_seconds"] is not None,
        size=_size(one.get("actual_size")),
    )


def _size(value: Any) -> int | None:
    """It says 0 for what it does not know. A size is only shown, so a wrong one is no reason to
    stop using oMLX."""
    return value if type(value) is int and value > 0 else None


def _of_model(name: str, action: str) -> str:
    return f"/admin/api/models/{quote(name, safe='')}/{action}"


def _value(settings: dict[str, Any], section: str, setting: str) -> Any:
    part = settings.get(section)
    return part.get(setting) if isinstance(part, dict) else None


def _plain(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def _now() -> float:
    return asyncio.get_running_loop().time()
