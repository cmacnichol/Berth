"""Carries out what `berth.loads` decides: has the catalog make files ready, starts and stops engine
instances, wakes the requests that wait, and asks an engine about dropped requests. It decides
nothing itself.

A client that leaves cancels its handler, so loads and unloads run in tasks of their own here.
"""

import asyncio
import logging
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Self

from berth.catalog import RETRY_S, Copying, FileSource, NoAnswer, Ready, Refused
from berth.doubts import Doubts, NotKept
from berth.host_config import HostConfig
from berth.instance import (
    EngineError,
    EngineInstance,
    EngineMemory,
    EngineStatus,
    Launcher,
    Measured,
    NeedsEmptyEngine,
    Others,
    PromptCacheState,
)
from berth.inventory import MODEL
from berth.loads import (
    Action,
    Drain,
    Drop,
    Failed,
    Forward,
    KeepProfile,
    Load,
    Loads,
    Look,
    Measure,
    NotPossible,
    OtherWork,
    Phase,
    Preparation,
    Prepare,
    Refuse,
    Request,
    RequestRefused,
    ReservationExpired,
    Short,
    Start,
    State,
    Stop,
)
from berth.logs import short, where
from berth.memory import HostMemory
from berth.processes import host_memory
from berth.profile import GivenOptions
from berth.reservation import Reservation, new_id
from berth.resolve import Resolved, with_files, without_files
from berth.units import show_gb

log = logging.getLogger(__name__)

ASK_EVERY_S = 1.0
"""How often an engine is asked whether it has finished a dropped request."""
STOP_RETRY_S = 5.0
LONGEST_RETRY_S = 60.0
"""The catalog says when to ask again for files that are not ready. At least this often, Berth
asks."""

_NOT_LISTED = "the catalog has made files ready that its list of models does not have yet"


class ShuttingDown(RequestRefused):
    """Berth is stopping."""


class RequestStopped(Exception):
    """The user has ended this request. Its client is still there, and is owed an answer."""


class NotKnownYet(Exception):
    """The catalog may have just told Berth to use files that no load shows yet."""


@dataclass
class Place:
    """A request's place in a load: where to forward it, and what it says about its answer."""

    load_id: str
    url: str
    """The engine instance's base URL."""
    model: str
    """The name the engine knows, for the request's `model` field. A request with settings of its
    own can have another one than the others in the load."""
    headers: Mapping[str, str]
    """What the engine needs besides the client's headers: its own key. Never to be logged."""
    alias: str
    """Of the files the load was given, whatever the workload points to by now."""
    revision: str
    """Of those files. Empty with the local model source, which has none."""
    engine: str
    handed_over: Callable[[], None]
    """Call this once, right before the request goes to the engine: it is counted then."""
    output_came: Callable[[], None]
    """Call this each time the engine has sent output. State says how long ago the last was."""
    had_tokens: Callable[[int], None]
    """Call this with the number of tokens that the prompt had, once the engine has said it."""
    free_at_once: bool = False
    """Set this once a streamed answer has begun, and from the start for what the engine does not
    count, such as images. If the client then leaves, the place is free at once. Until it is set,
    the engine is asked first."""
    goes_on: Awaitable[None] | None = None
    """Set this when the client has left and the engine cannot say when it is done. It ends then,
    and the place is taken until that."""


@dataclass(frozen=True)
class Measurements:
    """What the models take, and what the host has left, as far as it is known."""

    loads: Mapping[str, Measured]
    """By load ID."""
    engines: Mapping[str, EngineMemory]
    """By multi-model engine."""
    host_total: int | None
    host_available: int | None
    not_given_back: int
    """See `berth.instance.Launcher`."""

    def of_engine(self, name: str) -> EngineMemory:
        return self.engines.get(name, EngineMemory())

    def for_rules(self) -> HostMemory:
        """A size from when a model was loaded is not in it: it says nothing of now."""
        return HostMemory(
            self.host_total,
            self.host_available,
            {load_id: one.size for load_id, one in self.loads.items() if one.when == "now"},
            {name: one.used for name, one in self.engines.items() if one.used is not None},
        )


async def _plain_host_memory() -> tuple[int, int] | None:
    return host_memory()


class LoadRunner:
    """Use as an async context manager: entering loads the resident models, leaving stops all."""

    def __init__(
        self,
        config: HostConfig,
        names: Mapping[str, Resolved],
        rejected: Mapping[str, Sequence[str]],
        launcher: Launcher,
        catalog: FileSource | None = None,
        doubts: Doubts | None = None,
        host_memory: Callable[[], Awaitable[tuple[int, int] | None]] = _plain_host_memory,
    ) -> None:
        """`catalog` is needed with the catalog source, and not used with the local one. Without
        `doubts` they are forgotten when this ends. `host_memory` gives the bytes the host has and
        those that are free."""
        self._loads = Loads(config)
        self.counts_since = datetime.now(UTC)
        """When the count of requests in `state` began at 0."""
        self._first_names = names, rejected
        self._engines = config.engines
        self._launcher = launcher
        self._catalog = catalog
        self._doubts = doubts or Doubts()
        self._host_memory = host_memory
        self._host_unknown = False
        """That the system does not say how much memory is free has been logged."""
        self._instances: dict[str, EngineInstance] = {}
        self._waiters: dict[Request, asyncio.Future[Place]] = {}
        self._handlers: dict[Request, asyncio.Task[Any]] = {}
        """What is inside `place` for each request."""
        self._preparing: dict[str, asyncio.Task[None]] = {}
        self._looking: dict[str, asyncio.Task[None]] = {}
        self._keeping: set[asyncio.Task[None]] = set()
        """Each has an engine keep a profile with some request settings."""
        self._running: dict[str, asyncio.Task[None]] = {}
        """By load: starts the instance, then watches it."""
        self._asking: dict[str, asyncio.Task[None]] = {}
        self._going_on: set[asyncio.Task[None]] = set()
        """One for each request whose client has left and that the engine still works on unseen."""
        self._measuring: dict[str, asyncio.Task[None]] = {}
        """At most one, for all loads together."""
        self._stopping: dict[str, asyncio.Task[None]] = {}
        self._questions: set[asyncio.Event] = set()
        """To prepare, that have no answer yet or whose load does not show it. Each is set then."""
        self._timer: asyncio.TimerHandle | None = None
        self._refusing = False
        self._closed = False

    async def __aenter__(self) -> Self:
        watched = self._launcher.watch(
            self._engine_changed, self._loads.waits_in, self._loads.in_use
        )
        for engine, status in watched.items():
            self._loads.engine_is(engine, status, (), self._now(), at_start=True)
        self.set_names(*self._first_names)
        return self

    async def __aexit__(self, *_: object) -> None:
        """Stop every engine instance. Let requests in flight finish before this."""
        self.refuse_waiting()
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
        starting = dict(self._running)
        kinds = (self._preparing, self._looking, self._running, self._asking, self._measuring)
        tasks = [
            *self._going_on,
            *self._keeping,
            *(task for tasks in kinds for task in tasks.values()),
        ]
        for task in tasks:
            task.cancel()
        # All at once: a start that is given up stops its engine first, and one that hangs must not
        # take the time of the others.
        for load_id, instance in self._instances.items():
            if load_id not in self._stopping:
                stop = self._stop_at_the_end(load_id, instance, starting.get(load_id))
                self._stopping[load_id] = asyncio.create_task(stop)
        await asyncio.gather(*tasks, *self._stopping.values(), return_exceptions=True)
        await self._doubts.close()

    async def _stop_at_the_end(
        self, load_id: str, instance: EngineInstance, running: asyncio.Task[None] | None
    ) -> None:
        if running is not None:
            await asyncio.wait({running})
        await self._stop_instance(f"load {short(load_id)}", instance)

    def refuse_waiting(self) -> None:
        """Berth is about to stop: refuse the requests that wait for a place, and any new one.
        Those that have a place go on."""
        self._refusing = True
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.set_exception(ShuttingDown("Berth is stopping"))

    def set_names(
        self,
        names: Mapping[str, Resolved],
        rejected: Mapping[str, Sequence[str]],
        config: HostConfig | None = None,
    ) -> None:
        """Use these names for new requests, and the settings in `config` when they have changed.
        Raises ValueError when the residents do not fit."""
        self._loads.set_names(names, rejected, self._now(), config)
        if config is not None and config.engines != self._engines:
            self._engines = config.engines
            for engine, status in self._launcher.change(config).items():
                self._loads.engine_is(engine, status, (), self._now(), at_start=True)
        self._step()

    def close_engines(self, config: HostConfig) -> None:
        """See `Loads.close_engines`. Follow it with `set_names` or `open_engines`."""
        self._loads.close_engines(config)

    def open_engines(self) -> None:
        self._loads.open_engines()
        self._step()

    @asynccontextmanager
    async def place(
        self,
        name: str,
        request_id: str = "-",
        endpoint: str = "-",
        *,
        measurement: OtherWork | None = None,
        reservation_id: str | None = None,
        size: int = 0,
    ) -> AsyncIterator[Place]:
        """Hold until `name` is loaded and there is a place for this request, then keep the place
        until the block ends. Raises RequestRefused, whose type and message say why. While the host
        is reserved, `reservation_id` has to be the right one.

        `state` shows the request by its ID in the log and the endpoint, as Berth names it.

        An exception out of the block, a cancelled handler included, means the client did not get
        a whole answer. `stop_request` cancels the handler too, and this then raises
        RequestStopped.

        `size` is that of the request's body in bytes, by which the memory for it is estimated.

        `measurement` is for a request of Berth's own: see `Loads.arrive`. For that one do not call
        `Place.handed_over`: it is no use of the model by a client.
        """
        if self._refusing:
            raise ShuttingDown("Berth is stopping")
        at = datetime.now(UTC)
        request = self._loads.arrive(
            name,
            self._now(),
            at,
            request_id,
            endpoint,
            measurement=measurement,
            reservation_id=reservation_id,
            size=size,
        )
        with self._can_be_stopped(request):
            self._waiters[request] = waiter = asyncio.get_running_loop().create_future()
            try:
                self._step()
                place = await waiter
            except BaseException:
                self._leave(request)
                raise
            finally:
                del self._waiters[request]

            try:
                yield place
            except BaseException:
                if place.goes_on is not None:
                    self._loads.client_left(request)
                    task = asyncio.create_task(self._leave_after(request, place.goes_on))
                    self._going_on.add(task)
                    task.add_done_callback(self._going_on.discard)
                else:
                    self._leave(request, engine_may_work_on=not place.free_at_once)
                raise
            self._leave(request)

    @contextmanager
    def _can_be_stopped(self, request: Request) -> Iterator[None]:
        """Around all that is done for a request. Tells a stop by hand from a client that leaves:
        both cancel the handler. When both have, the client has left."""
        handler = asyncio.current_task()
        assert handler is not None
        self._handlers[request] = handler
        cancelled_before = handler.cancelling()
        try:
            yield
        except asyncio.CancelledError:
            if request.stopped and handler.uncancel() <= cancelled_before:
                raise RequestStopped from None
            raise
        finally:
            del self._handlers[request]

    def check(self, name: str) -> None:
        """Raises RequestRefused when `place` would refuse this name at once."""
        if self._refusing:
            raise ShuttingDown("Berth is stopping")
        self._loads.check(name, self._now())

    def load(self, name: str) -> tuple[str, bool]:
        """Load what `name` stands for, without a request and without waiting for it. Gives the
        load's id, and whether there was none before. Raises RequestRefused, as `place` does."""
        if self._refusing:
            raise ShuttingDown("Berth is stopping")
        load, is_new = self._loads.load(name, self._now())
        if is_new:
            log.info("%s is asked for by hand", _named(load))
        self._step()
        return load.id, is_new

    def unload(self, load_id: str) -> None:
        """Raises NotPossible. A busy load is drained first; `state` shows what it waits for."""
        self._loads.unload(load_id)
        log.info("load %s: unload asked for by hand", short(load_id))
        self._step()

    def reload(self, load_id: str) -> None:
        self._loads.reload(load_id)
        log.info("load %s: reload asked for by hand", short(load_id))
        self._step()

    def cancel(self, load_id: str) -> None:
        """Take back a load, unload or reload that is still waiting. Raises NotPossible."""
        self._loads.cancel(load_id)
        log.info("load %s: what was asked for by hand is taken back", short(load_id))
        self._step()

    def stop_request(self, request_id: str) -> None:
        """End a running request, by its ID in state. For its engine and its place this is the same
        as when its client leaves. Raises NotPossible."""
        request = self._loads.stop_request(request_id)
        assert request.load is not None
        log.info("request %s is stopped by hand: %s", request.id, _named(request.load))
        self._handlers[request].cancel()

    def reserve(self, holder: str, seconds: int) -> Reservation:
        """Take only the requests that give the id of this, until it ends. Raises AlreadyReserved,
        and RequestRefused while Berth stops."""
        if self._refusing:
            raise ShuttingDown("Berth is stopping")
        at = datetime.now(UTC)
        reservation = self._loads.reserve(new_id(), holder, seconds, self._now(), at)
        log.info("the host is reserved for %s, for %d s unless renewed", holder, seconds)
        self._step()
        return reservation

    def renew_reservation(self, reservation_id: str, seconds: int) -> Reservation:
        """Raises NoReservation, also when it was over for a moment only."""
        at = datetime.now(UTC)
        reservation = self._loads.renew_reservation(reservation_id, seconds, self._now(), at)
        log.debug("the reservation for %s goes on for %d s", reservation.holder, seconds)
        self._step()
        return reservation

    def end_reservation(self, reservation_id: str | None = None) -> Reservation:
        """The one with this id, or whichever there is. Raises NoReservation."""
        ended = self._loads.end_reservation(reservation_id, self._now())
        by = "without its id" if reservation_id is None else "by its holder"
        log.info("the reservation for %s was ended %s", ended.holder, by)
        self._step()
        return ended

    def seconds_left(self, reservation: Reservation) -> int:
        return reservation.seconds_left(self._now())

    def state(self) -> State:
        return self._loads.state(self._now())

    async def measure(self) -> Measurements:
        """Never fails: what cannot be measured is left out."""
        instances = dict(self._instances)
        found = await asyncio.gather(
            *(instance.measure() for instance in instances.values()), return_exceptions=True
        )
        for load_id, one in zip(instances, found, strict=True):
            if isinstance(one, Exception):
                log.error("load %s: it cannot be measured: %s", short(load_id), where(one))
        loads = {
            load_id: one
            for load_id, one in zip(instances, found, strict=True)
            if isinstance(one, Measured)
        }
        try:
            total, available = await self._host_memory() or (None, None)
        except Exception as error:
            log.error("the host's memory cannot be measured: %s", where(error))
            total = available = None
        missing = self._launcher.not_given_back()
        return Measurements(loads, self._launcher.memory(), total, available, missing)

    async def measure_load(self, load_id: str) -> Measured | None:
        """The same for one load. None when it cannot be measured or is gone."""
        instance = self._instances.get(load_id)
        try:
            return None if instance is None else await instance.measure()
        except Exception as error:
            log.error("load %s: it cannot be measured: %s", short(load_id), where(error))
            return None

    async def prompt_caches(self) -> Mapping[str, PromptCacheState]:
        """By load ID, for the loads with a prompt cache that Berth sets. Never fails."""
        ids = list(self._instances)
        found = await asyncio.gather(*(self.prompt_cache(load_id) for load_id in ids))
        return {load_id: one for load_id, one in zip(ids, found, strict=True) if one is not None}

    async def prompt_cache(self, load_id: str) -> PromptCacheState | None:
        """The same for one load."""
        instance = self._instances.get(load_id)
        try:
            return None if instance is None else await instance.prompt_cache()
        except Exception as error:
            log.error("load %s: its prompt cache cannot be read: %s", short(load_id), where(error))
            return None

    def versions(self) -> Mapping[str, str | None]:
        """See `berth.instance.Launcher`."""
        return self._launcher.versions()

    async def state_for_catalog(self, limit_s: float) -> tuple[State, Others]:
        """The state, with a load for every "ready" the catalog said before this was called, and
        what the engines have, asked after it, that is no load of Berth's.

        Both waits begin at once and have the same `limit_s`. An engine that takes longer is None.
        """
        _, others = await asyncio.gather(
            self._all_shown(limit_s), self._launcher.look_inside(limit_s)
        )
        # Both in one moment: else a model whose load fails in between could be in neither.
        return self.state(), others()

    async def _all_shown(self, limit_s: float) -> None:
        """Wait until every question to prepare that is open now shows in the loads.

        Its answer may be a "ready" that is on its way. Without this the catalog could be told that
        nothing uses the files, remove them, and Berth would then load them. Raises NotKnownYet
        after `limit_s`.
        """
        try:
            async with asyncio.timeout(limit_s):
                for shown in list(self._questions):
                    await shown.wait()
        except TimeoutError:
            raise NotKnownYet from None

    async def release(
        self, alias: str, limit_s: float, with_a_path: Callable[[str], Iterable[str]]
    ) -> None:
        """Unload everything that uses this alias's files, and return when it is out of memory and
        the release would outlive a crash of Berth. Raises NotPossible, also when the two together
        take longer than `limit_s`; the unloading and the writing go on.

        A request that comes meanwhile has the catalog make the files ready again. Until it says
        they are, their paths in the inventory are not used. `with_a_path` gives the revisions of an
        alias that Berth has such a path for, also when no load uses them yet.
        """
        until = self._now() + limit_s
        released = self._loads.release(alias, self._now())
        self._step()
        stopping = [task for load in released if (task := self._stopping.get(load.id)) is not None]
        if stopping:
            await asyncio.wait(stopping, timeout=limit_s)
        if left := [load for load in released if self._loads.find(load.id) is not None]:
            raise NotPossible(f"{left[0].given.alias} is still being unloaded")
        try:
            await self._doubts.expect_change(alias, with_a_path(alias), until - self._now())
        except NotKept as problem:
            raise NotPossible(str(problem)) from None

    def names_with_a_load(self) -> set[str]:
        return {name for load in self.state().loads for name in load.names}

    def _engine_changed(
        self, engine: str, status: EngineStatus, gone: Sequence[EngineInstance]
    ) -> None:
        if self._closed:
            return
        lost = [
            load
            for load_id, instance in self._instances.items()
            if instance in gone and (load := self._loads.find(load_id)) is not None
        ]
        self._loads.engine_is(engine, status, lost, self._now())
        self._step()

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _leave(self, request: Request, *, engine_may_work_on: bool = False) -> None:
        self._loads.leave(request, self._now(), engine_may_work_on=engine_may_work_on)
        self._step()
        load = request.load
        if (
            request.dropped
            and load is not None
            and load.phase is Phase.LOADED  # else its engine has ended, and nobody can be asked
            and not self._closed
        ):
            asking = self._asking.get(load.id)
            if asking is None or asking.done():
                self._spawn(self._asking, load.id, self._ask(load))

    async def _leave_after(self, request: Request, done: Awaitable[None]) -> None:
        try:
            await done
        finally:
            self._leave(request)

    def _step(self, planned: float = 0) -> None:
        """Carry out what there is to do now, and come back when the next thing is due."""
        if self._closed:
            return
        # A timer may fire a little early.
        for action in self._loads.decide(max(self._now(), planned), datetime.now(UTC)):
            self._carry_out(action)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        at = self._loads.next_time()
        if at is not None:
            self._timer = asyncio.get_running_loop().call_at(at, self._step, at)

    def _carry_out(self, action: Action) -> None:
        match action:
            case Failed(load, reason):
                self._log_failure(load, reason)
            case Drain(load):
                log.debug("%s gets no new requests: its room is needed", _named(load))
            case ReservationExpired(reservation):
                log.warning(
                    "the reservation for %s ran out: it was neither renewed nor ended",
                    reservation.holder,
                )
            case Prepare(load):
                log.debug("%s: the catalog is asked for its files", _named(load))
                self._spawn(self._preparing, load.id, self._prepare(load))
            case Drop(load):
                log.debug("%s is not needed any more", _named(load))
                if (task := self._preparing.get(load.id)) is not None:
                    task.cancel()
            case Look(load, new_files):
                log.debug("%s: the engine is asked whether it knows the model", _named(load))
                # An answer from before the engine looked at its folders is worth nothing now.
                if (task := self._looking.get(load.id)) is not None:
                    task.cancel()
                self._spawn(self._looking, load.id, self._look(load, new_files))
            case KeepProfile(load, settings):
                task = asyncio.create_task(self._keep_profile(load, settings))
                self._keeping.add(task)
                task.add_done_callback(self._keeping.discard)
            case Measure():
                self._spawn(self._measuring, "memory", self._measure_for_rules())
            case Short(load, reason):
                log.info("%s waits: %s", _named(load), reason)
            case Start(load):
                log.info("%s is loading, with %s", _named(load), show_gb(load.size))
                most = load.given.profile.context_length
                if load.context is not None and most is not None and load.context < most:
                    why = "%s gets a context of %d tokens per request for now, of %d at the most"
                    log.info(why, _named(load), load.context, most)
                self._spawn(self._running, load.id, self._run(load))
            case Stop(load):
                log.info("%s is being unloaded: %s", _named(load), load.unloaded_for)
                for tasks in (self._running, self._asking):
                    if (task := tasks.get(load.id)) is not None:
                        task.cancel()
                self._spawn(self._stopping, load.id, self._stop(load))
            # A waiter that is done already belongs to a client that has just left.
            case Forward(request, load, profile):
                if not (waiter := self._waiters[request]).done():
                    engine = self._instances[load.id]
                    place = Place(
                        load.id,
                        engine.url,
                        profile or engine.model,
                        engine.headers,
                        load.given.alias,
                        load.given.revisions.get(MODEL, ""),
                        load.given.engine,
                        partial(self._loads.handed_over, request),
                        lambda: self._loads.output_came(request, self._now()),
                        partial(self._loads.had_tokens, request),
                    )
                    waiter.set_result(place)
            case Refuse(request, error):
                if not (waiter := self._waiters[request]).done():
                    waiter.set_exception(error)

    @staticmethod
    def _log_failure(load: Load, reason: str) -> None:
        if load.phase is Phase.UNLOADING:
            log.warning("%s: its engine stopped: %s", _named(load), reason)
        else:
            log.warning("%s could not be loaded: %s", _named(load), reason)

    def _spawn(
        self,
        tasks: dict[str, asyncio.Task[None]],
        load_id: str,
        work: Coroutine[Any, Any, None],
    ) -> None:
        task = tasks[load_id] = asyncio.create_task(work)

        def done(task: asyncio.Task[None]) -> None:
            if tasks.get(load_id) is task:
                del tasks[load_id]
            if not task.cancelled() and (error := task.exception()) is not None:
                log.error("load %s: a task failed: %s", short(load_id), where(error))

        task.add_done_callback(done)

    async def _prepare(self, load: Load) -> None:
        """Ask the catalog until the files are ready or it refuses. Cancelled when nobody needs
        them any more; the catalog goes on by itself."""
        assert self._catalog is not None
        copying = False
        while True:
            with self._question():
                retry_s = RETRY_S
                given = None
                try:
                    in_doubt = self._doubts.about(load.given)
                    asked = without_files(load.given) if in_doubt else load.given
                    answer = await self._catalog.prepare(asked, load.id)
                    self._doubts.learn(load.given, answer)
                    if isinstance(answer, Copying):
                        copying = True
                        retry_s = min(max(answer.retry_after_s, 1), LONGEST_RETRY_S)
                        now = Preparation(
                            answer.done_bytes,
                            answer.total_bytes,
                            retry_after_s=retry_s,
                            waits_for_unload=answer.waits_for_unload,
                        )
                    else:
                        given = await self._with_files(load, answer)
                        now = Preparation(problem=_NOT_LISTED)
                except Refused as refusal:
                    log.warning("%s: the catalog refuses: %s", _named(load), refusal)
                    self._loads.refused(load, str(refusal))
                    return self._step()
                except NoAnswer as problem:
                    # The inventory says where the files are, unless prepare has said something else
                    # since: for this load, an earlier one, or before a restart.
                    if load.given.has_files and not self._doubts.about(load.given):
                        given = load.given
                    now = Preparation(problem=str(problem))
                except Exception as error:
                    log.error(
                        "%s: asking the catalog for files failed: %s", _named(load), where(error)
                    )
                    now = Preparation(problem="Berth failed to ask the catalog")
                if given is not None:
                    self._loads.prepared(load, given, self._now(), new_files=copying)
                    return self._step()
                self._loads.preparing(load, now)
                self._step()  # the catalog may wait for a model that can be unloaded for it
            await asyncio.sleep(retry_s)

    @contextmanager
    def _question(self) -> Iterator[None]:
        """Around one question to prepare, until its answer shows in the loads."""
        shown = asyncio.Event()
        self._questions.add(shown)
        try:
            yield
        finally:
            self._questions.discard(shown)
            shown.set()

    async def _with_files(self, load: Load, ready: Ready) -> Resolved | None:
        """The load with these files, or None when the inventory does not have their revisions.

        Only the inventory has the sizes. So when an alias has moved since the last one, Berth
        asks for it again before it makes room.
        """
        assert self._catalog is not None
        if ready.revisions != load.given.revisions:
            await self._catalog.refresh()
        if ready.revisions != load.given.revisions:
            return None
        try:
            return with_files(load.given, ready.files)
        except ValueError as problem:
            log.warning("the catalog's files for %s cannot be used: %s", load.given.alias, problem)
            raise NoAnswer(f"the catalog's answer cannot be used: {problem}") from None

    async def _look(self, load: Load, new_files: bool) -> None:
        """Ask the engine whether it knows the model. A start that cannot work says so itself, so
        a question that fails holds nothing up."""
        given, needs_empty, failure = load.given, False, None
        try:
            await self._launcher.look_for(given, new_files)
        except NeedsEmptyEngine:
            needs_empty = True
        except EngineError as error:
            failure = str(error)
        except Exception as error:
            log.error("%s: could not ask the engine for it: %s", _named(load), where(error))
        self._loads.looked(load, given, needs_empty=needs_empty, failure=failure)
        self._step()

    async def _keep_profile(self, load: Load, settings: GivenOptions) -> None:
        """What comes of it is in the engine's status before this has ended."""
        try:
            await self._launcher.keep_profile(load.given, settings)
        except Exception as error:
            log.error("%s: its engine cannot be given settings: %s", _named(load), where(error))
            await asyncio.sleep(ASK_EVERY_S)  # it is asked again while a request waits for it
        self._loads.profile_answered(load, settings)
        self._step()

    async def _measure_for_rules(self) -> None:
        """No load starts before this has an answer, so it always gives one."""
        try:
            measured = (await self.measure()).for_rules()
        except Exception as error:
            log.error("memory cannot be measured: %s", where(error))
            measured = HostMemory()
        unknown = measured.available is None
        if unknown and not self._host_unknown and self._loads.keeps_free:
            log.warning("the system does not say how much memory is free: only the budget counts")
        self._host_unknown = unknown
        self._loads.measured(measured, self._now())
        self._step()

    async def _run(self, load: Load) -> None:
        """Start the instance, then wait for it to end."""
        instance, began = None, self._now()
        try:
            # An engine that is given a limit gets what is reserved for the load, which names that
            # share it can state differently from the one whose settings it was given.
            reserved = replace(load.given.size, size=load.size)
            profile = replace(load.given.profile, context_length=load.context)
            instance = self._launcher.new_instance(
                replace(load.given, size=reserved, profile=profile)
            )
            self._instances[load.id] = instance
            await instance.start()
        except Exception as error:
            if isinstance(error, EngineError):
                reason = str(error)
            else:
                log.error("%s: Berth could not start it: %s", _named(load), where(error))
                reason = "the engine could not be started"
                if instance is not None:
                    await self._stop_instance(_named(load), instance)
            self._instances.pop(load.id, None)
            if isinstance(error, NeedsEmptyEngine):
                log.debug("%s could not be loaded beside others: %s", _named(load), reason)
                self._loads.needs_empty_engine(load, reason, self._now())
            else:
                self._loads.failed(load, reason)
            self._step()
            return
        log.info("%s is ready after %.1f s", _named(load), self._now() - began)
        self._loads.ready(load, self._now(), instance.context_cut_to)
        self._step()

        reason = await instance.wait_exited()
        del self._running[load.id]  # so that unloading it does not cancel this
        self._loads.exited(load, reason or "the engine stopped", self._now())
        self._step()

    async def _stop(self, load: Load) -> None:
        began = self._now()
        await self._stop_instance(_named(load), self._instances[load.id])
        if not self._closed:  # else it may have been given up
            log.info("%s is unloaded after %.1f s", _named(load), self._now() - began)
        del self._instances[load.id]
        self._loads.stopped(load)
        self._step()

    async def _stop_instance(self, name: str, instance: EngineInstance) -> None:
        """Its memory counts as used until this has worked."""
        told = False
        while True:
            try:
                return await instance.stop()
            except EngineError as error:
                # Nothing is wrong yet: oMLX can take long to unload after a very long prompt.
                if not told:
                    log.warning("%s: its memory is not free yet: %s", name, error)
                told = True
            except Exception as error:
                log.error("%s: its engine instance could not be stopped: %s", name, where(error))
            if self._closed:
                return None
            await asyncio.sleep(STOP_RETRY_S)

    async def _ask(self, load: Load) -> None:
        """Ask the engine what it is working on until every dropped request is over."""
        instance = self._instances[load.id]
        silent = False
        while any(request.dropped for request in load.in_flight):
            await asyncio.sleep(ASK_EVERY_S)
            asked = self._now()
            try:
                working_on = await instance.running_requests()
            except Exception as error:
                if not silent:
                    log.warning(
                        "%s: the engine does not say what it is working on, so a dropped "
                        "request keeps its place: %s",
                        _named(load),
                        type(error).__name__,
                    )
                silent = True
                continue
            silent = False
            self._loads.engine_reports(load, working_on, asked, self._now())
            self._step()


def _named(load: Load) -> str:
    return f"load {short(load.id)}, {load.given.alias} on {load.given.engine}"
