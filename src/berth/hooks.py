"""The two hooks the catalog calls: state, which says what Berth uses, and release, which asks it to
unload a model. They have an address of their own, take only the catalog's token, and run only with
the catalog source. What they answer is in docs/hook-contract.md.

No answer is a safe answer here: the catalog then changes no file. So anything unclear is an error,
or said to be unknown, and never left out. Neither the token nor a body is logged.
"""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Self

from aiohttp import web
from pydantic import StringConstraints

from berth.addresses import take
from berth.answers import SERVER, UNAVAILABLE, error
from berth.catalog import Catalog
from berth.entries import Entries
from berth.forward import new_runner
from berth.host_config import Address, HostConfig
from berth.instance import OtherModel, Others
from berth.inventory import MODEL, Answer
from berth.load_runner import LoadRunner, NotKnownYet
from berth.loads import LoadState, NotPossible, Phase, State
from berth.logs import where
from berth.problems import ConfigError
from berth.resolve import Checked, named_draft
from berth.units import gb_to_bytes
from berth.workloads_file import parse

log = logging.getLogger(__name__)

STATE = "/v1/state"
RELEASE = "/v1/release"
WAIT_S = 3.0
"""The longest that either hook waits before it answers. ModelHarbor's agent gives state 5 s."""
LONGEST_BODY = 4096
AGAIN_S = 5.0
"""How long until Berth tries again to listen at an address that was in use."""

_LOADING = (Phase.WAITING, Phase.LOADING)
"""From when Berth has the paths of the files. While they are prepared it has none."""
_LOADED = (Phase.LOADED, Phase.UNLOADING)
"""Until the engine has closed the files."""


class _Release(Answer):
    alias: Annotated[str, StringConstraints(min_length=1)]


class Hooks:
    def __init__(self, entries: Entries, loads: LoadRunner, catalog: Catalog) -> None:
        self._entries = entries
        self._loads = loads
        self._catalog = catalog

    def app(self) -> web.Application:
        app = web.Application(client_max_size=LONGEST_BODY, middlewares=[self._answer])
        app.router.add_get(STATE, self._state, allow_head=False)
        app.router.add_post(RELEASE, self._release)
        return app

    @asynccontextmanager
    async def listening(self, address: socket.socket) -> AsyncIterator[None]:
        """Answer there until the block ends. A question still open then gets no answer."""
        runner = new_runner(self.app(), shutdown_timeout=0.1)
        await runner.setup()
        try:
            await web.SockSite(runner, address).start()
            host, port = address.getsockname()[:2]
            log.info("listening for the catalog on %s port %d", host, port)
            yield
        finally:
            await runner.cleanup()

    @web.middleware
    async def _answer(
        self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        try:
            if self._catalog.is_calling(request.headers.get("Authorization")):
                response = await handler(request)
            else:
                response = error(401, "This needs the catalog's token.", code="invalid_token")
        except web.HTTPException as problem:
            response = error(problem.status, f"{problem.reason}.")
        except ConnectionError:
            raise  # The catalog left.
        except Exception as problem:
            log.error("a hook failed: %s", where(problem))
            response = error(500, "Berth failed to answer. Its log says where.", SERVER)
        if response.status in (400, 401):
            log.warning(
                "a call to the catalog's hooks was refused, %d: %s",
                response.status,
                "it did not have the catalog's token"
                if response.status == 401
                else "its body is not what the hook takes",
            )
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _state(self, request: web.Request) -> web.Response:
        try:
            state, others = await self._loads.state_for_catalog(WAIT_S)
        except NotKnownYet:
            log.info("the catalog asked for state while prepare had not answered yet")
            reason = "Berth waits for prepare to answer, and cannot say yet what it will load."
            return error(503, reason, UNAVAILABLE)
        since = self._loads.counts_since
        return web.json_response(state_answer(self._entries.checked, state, others, since))

    async def _release(self, request: web.Request) -> web.Response:
        try:
            alias = parse(await request.read(), _Release, "release").alias
        except ConfigError:
            return error(400, "The body must be a JSON object with an alias.")
        # Looked up first: once released, a load that the catalog no longer lists is gone.
        known = self._knows(alias)
        try:
            await self._loads.release(alias, WAIT_S, self._entries.revisions_with_a_path)
        except NotPossible as problem:
            log.info("release refused to the catalog: %s", problem)
            return web.json_response({"state": "refused", "reason": str(problem)}, status=409)
        log.info("released to the catalog: %s", alias if known else "an alias Berth does not know")
        return web.json_response({"state": "released"})

    def _knows(self, alias: str) -> bool:
        """Whether the alias is the catalog's or a load's. Any other text may not be logged."""
        return alias in self._entries.checked.models or any(
            alias in load.files.values() for load in self._loads.state().loads
        )


class CatalogSide:
    """Listens for the catalog's calls, and follows a change of the settings for the catalog. Use it
    with `async with`.

    An address that is in use does not stop Berth: the models go on answering, and the catalog
    changes no file while it gets no answer.
    """

    def __init__(self, catalog: Catalog, hooks: Hooks, address: Address | None) -> None:
        self.problem: str | None = None
        """Why nothing listens."""
        self._catalog = catalog
        self._hooks = hooks
        self._address = address
        self._open = AsyncExitStack()
        """What listens now."""
        self._listens = False
        self._next: socket.socket | None = None
        """Taken for an edit that is not saved yet."""
        self._trying: asyncio.Task[None] | None = None
        self._ended = False

    async def __aenter__(self) -> Self:
        await self._start()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._ended = True
        self.drop()
        await self._stop()

    def prepare(self, address: Address | None) -> None:
        """Before an edit is saved. Raises OSError when nobody can listen there. Then follows
        `change` or `drop`."""
        if self._ended or address is None or (self._listens and address == self._address):
            return
        self._next = take(address)

    def drop(self) -> None:
        if self._next is not None:
            self._next.close()
            self._next = None

    async def change(self, config: HostConfig) -> None:
        self._catalog.use(config.catalog)
        if self._ended or (self._listens and config.hooks_listen == self._address):
            return self.drop()
        taken, self._next = self._next, None
        await self._stop()
        self._address = config.hooks_listen
        await self._start(taken)

    async def _start(self, taken: socket.socket | None = None) -> None:
        if self._address is not None and not await self._listen(taken):
            self._trying = asyncio.create_task(self._try_again())

    async def _stop(self) -> None:
        if self._trying is not None:
            self._trying.cancel()
            await asyncio.gather(self._trying, return_exceptions=True)
            self._trying = None
        self._listens = False
        self.problem = None
        await self._open.aclose()

    async def _try_again(self) -> None:
        while True:
            await asyncio.sleep(AGAIN_S)
            if await self._listen():
                return

    async def _listen(self, taken: socket.socket | None = None) -> bool:
        assert self._address is not None
        try:
            taken = taken or take(self._address)
            await self._open.enter_async_context(self._hooks.listening(taken))
        except OSError as error:
            if taken is not None:
                taken.close()
            why = f"Berth cannot listen there for the catalog: {error.strerror}"
            if self.problem is None:
                log.error("hooks_listen: %s. It tries again", why)
            self.problem = f"hooks_listen: {why}"
            return False
        self._listens = True
        self.problem = None
        return True


def state_answer(
    checked: Checked, state: State, others: Others, counts_since: datetime
) -> dict[str, Any]:
    status = state.engines
    return {
        "host": socket.gethostname(),
        "memory": {
            "budget_bytes": gb_to_bytes(checked.config.memory.budget_gb),
            "used_bytes": sum(room.used for room in state.rooms),
        },
        "engines": [
            {
                "name": name,
                "kind": engine.kind,
                "type": engine.type,
                "reachable": name not in status or status[name].away is None,
                # The processes of a one-model engine are Berth's own.
                "others": [] if engine.kind == "one-model" else _others(others.get(name)),
            }
            for name, engine in checked.config.engines.items()
        ],
        "workloads": _workloads(checked),
        "loaded": [_load(load) for load in state.loads if load.phase in _LOADED],
        "loading": [_load(load) for load in state.loads if load.phase in _LOADING],
        "rejected": [
            {"name": name, "reason": "; ".join(reasons)} for name, reasons in state.rejected.items()
        ],
        "requests": {
            "since": _time(counts_since),
            "counts": [
                {"alias": alias, "revision": revision, "count": count}
                for (alias, revision), count in sorted(state.requests.items())
            ],
        },
    }


def _others(models: Sequence[OtherModel] | None) -> list[dict[str, Any]] | None:
    if models is None:
        return None
    return [{"model": one.name, "path": one.path} for one in models]


def _workloads(checked: Checked) -> list[dict[str, Any]]:
    """Every one in the file, also those that cannot be served: the catalog knows no others."""
    workloads = []
    for name, workload in checked.file.workloads.items():
        served = checked.names.get(name)
        if served is not None and served.alias != workload.alias:
            served = None  # it still answers with the load it had before an edit
        if served is not None:
            draft = served.draft.alias if served.draft is not None else None
        else:
            draft = named_draft(checked, workload)
        workloads.append(
            {
                "name": name,
                "alias": workload.alias,
                "draft": draft,
                "engine": served.engine if served is not None else workload.engine,
            }
        )
    return workloads


def _load(load: LoadState) -> dict[str, Any]:
    return {
        "id": load.id,
        "names": load.names,
        "alias": load.alias,
        "revision": load.revisions[MODEL],
        "engine": load.engine,
        "dependencies": [
            {"alias": alias, "revision": load.revisions[role], "role": role}
            for role, alias in load.files.items()
            if role != MODEL
        ],
        "in_flight": load.in_flight,
        "queued": load.queued,
        "last_request_at": _time(load.last_request_at),
        "resident": load.resident,
        "keep_loaded": load.keep_loaded,
    }


def _time(at: datetime | None) -> str | None:
    return None if at is None else f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
