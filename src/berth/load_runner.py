"""Carries out what `berth.loads` decides: starts and stops engine instances, wakes the requests
that wait, and asks an engine about dropped requests. It decides nothing itself.

A client that leaves cancels its handler, so loads and unloads run in tasks of their own here.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Self

from berth.host_config import HostConfig
from berth.instance import EngineError, EngineInstance, EngineStatus, Launcher
from berth.loads import (
    Action,
    Forward,
    Load,
    Loads,
    Phase,
    Refuse,
    Request,
    RequestRefused,
    Start,
    State,
    Stop,
)
from berth.resolve import Resolved

log = logging.getLogger(__name__)

ASK_EVERY_S = 1.0
"""How often an engine is asked whether it has finished a dropped request."""
STOP_RETRY_S = 5.0


class ShuttingDown(RequestRefused):
    """Berth is stopping."""


@dataclass
class Place:
    """A request's place in a load: where to forward it, and what it says about its answer."""

    load_id: str
    url: str
    """The engine instance's base URL."""
    model: str
    """The name the engine knows, for the request's `model` field."""
    headers: Mapping[str, str]
    """What the engine needs besides the client's headers: its own key. Never to be logged."""
    streaming: bool = False
    """Set this once a streamed answer has begun. If the client then leaves, the place is free at
    once. Until it is set, the engine is asked first."""


class LoadRunner:
    """Use as an async context manager: entering loads the resident models, leaving stops all."""

    def __init__(
        self,
        config: HostConfig,
        names: Mapping[str, Resolved],
        rejected: Mapping[str, Sequence[str]],
        launcher: Launcher,
    ) -> None:
        self._loads = Loads(config)
        self._first_names = names, rejected
        self._launcher = launcher
        self._instances: dict[str, EngineInstance] = {}
        self._waiters: dict[Request, asyncio.Future[Place]] = {}
        self._running: dict[str, asyncio.Task[None]] = {}
        """By load: starts the instance, then watches it."""
        self._asking: dict[str, asyncio.Task[None]] = {}
        self._stopping: dict[str, asyncio.Task[None]] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._refusing = False
        self._closed = False

    async def __aenter__(self) -> Self:
        for engine, status in self._launcher.watch(self._engine_changed).items():
            self._loads.engine_is(engine, status, (), self._now())
        self.set_names(*self._first_names)
        return self

    async def __aexit__(self, *_: object) -> None:
        """Stop every engine instance. Let requests in flight finish before this."""
        self.refuse_waiting()
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
        tasks = [*self._running.values(), *self._asking.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for load_id, instance in self._instances.items():
            if load_id not in self._stopping:
                self._stopping[load_id] = asyncio.create_task(self._stop_instance(instance))
        await asyncio.gather(*self._stopping.values(), return_exceptions=True)

    def refuse_waiting(self) -> None:
        """Berth is about to stop: refuse the requests that wait for a place, and any new one.
        Those that have a place go on."""
        self._refusing = True
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.set_exception(ShuttingDown("Berth is stopping"))

    def set_names(
        self, names: Mapping[str, Resolved], rejected: Mapping[str, Sequence[str]]
    ) -> None:
        """Use these names for new requests. Raises ValueError when the residents do not fit."""
        self._loads.set_names(names, rejected, self._now())
        self._step()

    @asynccontextmanager
    async def place(self, name: str) -> AsyncIterator[Place]:
        """Hold until `name` is loaded and there is a place for this request, then keep the place
        until the block ends. Raises RequestRefused, whose type and message say why.

        An exception out of the block, a cancelled handler included, means the client did not get
        a whole answer.
        """
        if self._refusing:
            raise ShuttingDown("Berth is stopping")
        request = self._loads.arrive(name, self._now(), datetime.now(UTC))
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
            self._leave(request, engine_may_work_on=not place.streaming)
            raise
        self._leave(request)

    def unload(self, load_id: str) -> None:
        """Raises NotPossible. A busy load is drained first; `state` shows what it waits for."""
        self._loads.unload(load_id)
        self._step()

    def reload(self, load_id: str) -> None:
        self._loads.reload(load_id)
        self._step()

    def cancel(self, load_id: str) -> None:
        """Take back an unload or reload that is still waiting. Raises NotPossible."""
        self._loads.cancel(load_id)
        self._step()

    def state(self) -> State:
        return self._loads.state()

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

    def _step(self, planned: float = 0) -> None:
        """Carry out what there is to do now, and come back when the next thing is due."""
        if self._closed:
            return
        # A timer may fire a little early.
        for action in self._loads.decide(max(self._now(), planned)):
            self._carry_out(action)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        at = self._loads.next_time()
        if at is not None:
            self._timer = asyncio.get_running_loop().call_at(at, self._step, at)

    def _carry_out(self, action: Action) -> None:
        match action:
            case Start(load):
                self._spawn(self._running, load.id, self._run(load))
            case Stop(load):
                for tasks in (self._running, self._asking):
                    if (task := tasks.get(load.id)) is not None:
                        task.cancel()
                self._spawn(self._stopping, load.id, self._stop(load))
            # A waiter that is done already belongs to a client that has just left.
            case Forward(request, load):
                if not (waiter := self._waiters[request]).done():
                    engine = self._instances[load.id]
                    waiter.set_result(Place(load.id, engine.url, engine.model, engine.headers))
            case Refuse(request, error):
                if not (waiter := self._waiters[request]).done():
                    waiter.set_exception(error)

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
                log.error("a task of load %s failed", load_id, exc_info=error)

        task.add_done_callback(done)

    async def _run(self, load: Load) -> None:
        """Start the instance, then wait for it to end."""
        instance = None
        try:
            instance = self._launcher.new_instance(load.given)
            self._instances[load.id] = instance
            await instance.start()
        except Exception as error:
            if isinstance(error, EngineError):
                reason = str(error)
            else:
                log.exception("the engine instance of %s could not be started", load.given.alias)
                reason = "the engine could not be started"
                if instance is not None:
                    await self._stop_instance(instance)
            self._instances.pop(load.id, None)
            self._loads.failed(load, reason)
            self._step()
            return
        self._loads.ready(load, self._now(), instance.context_cut_to)
        self._step()

        reason = await instance.wait_exited()
        del self._running[load.id]  # so that unloading it does not cancel this
        self._loads.exited(load, reason or "the engine stopped", self._now())
        self._step()

    async def _stop(self, load: Load) -> None:
        await self._stop_instance(self._instances[load.id])
        del self._instances[load.id]
        self._loads.stopped(load)
        self._step()

    async def _stop_instance(self, instance: EngineInstance) -> None:
        """Its memory counts as used until this has worked."""
        told = False
        while True:
            try:
                return await instance.stop()
            except EngineError as error:
                # Nothing is wrong yet: oMLX can take long to unload after a very long prompt.
                if not told:
                    log.warning("the memory of a load is not free yet: %s", error)
                told = True
            except Exception:
                log.exception("an engine instance could not be stopped")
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
                        "an engine does not say what it is working on, so a dropped request "
                        "keeps its place: %s",
                        type(error).__name__,
                    )
                silent = True
                continue
            silent = False
            self._loads.engine_reports(load, working_on, asked, self._now())
            self._step()
