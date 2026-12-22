"""What Berth answers over HTTP: inference and the model list with an inference key, state and
unload with the admin key. `berth.serve` listens and stops.

Every error has the shape OpenAI clients expect. Request bodies are never logged, and of a request
only its `model` field is read.
"""

import asyncio
import logging
import traceback
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from aiohttp import web

from berth.forward import MAX_REQUEST_BYTES, error_response, forward, new_app
from berth.keys import Access, KeyRing
from berth.load_runner import LoadRunner, ShuttingDown
from berth.loads import (
    HoldExpired,
    LoadFailed,
    LoadState,
    NotPossible,
    Phase,
    Rejected,
    RequestRefused,
    UnknownName,
)
from berth.model_field import BadRequestBody, find_model
from berth.profile import Task
from berth.resolve import Checked

log = logging.getLogger(__name__)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

INFERENCE_PATHS: dict[str, Task] = {
    "/v1/chat/completions": "chat",
    "/v1/completions": "chat",
    "/v1/responses": "chat",
    "/v1/embeddings": "embeddings",
    "/v1/rerank": "rerank",
}
MODELS_PATH = "/v1/models"
STATE_PATH = "/api/v1/state"
UNLOAD_PATH = "/api/v1/loads/{load_id}/unload"

RETRY_AFTER_S = 10
"""How long to wait before asking again. The catalog will give a better number for a copy."""

_INVALID = "invalid_request_error"
_UNAVAILABLE = "unavailable_error"
_ENGINE = "engine_error"


class FrontDoor:
    def __init__(
        self, checked: Checked, loads: LoadRunner, keys: KeyRing, session: aiohttp.ClientSession
    ) -> None:
        self._checked = checked
        self._loads = loads
        self._keys = keys
        self._session = session
        self._operator: set[Handler] = {self._show_state, self._unload}
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def app(self) -> web.Application:
        app = new_app()
        app.middlewares.append(self._answer)
        for path, task in INFERENCE_PATHS.items():
            app.router.add_post(path, self._inference(task))
        app.router.add_get(MODELS_PATH, self._list_models)
        app.router.add_get(STATE_PATH, self._show_state)
        app.router.add_post(UNLOAD_PATH, self._unload)
        return app

    async def finish(self, limit_s: float, hurry: asyncio.Event) -> None:
        """Wait until every request is answered, `limit_s` has passed or `hurry` is set."""
        waiting = [asyncio.create_task(event.wait()) for event in (self._idle, hurry)]
        await asyncio.wait(waiting, timeout=limit_s, return_when=asyncio.FIRST_COMPLETED)
        for task in waiting:
            task.cancel()
        if self._active:
            log.warning("stopping with %d requests unanswered", self._active)

    # What holds for every request.

    @web.middleware
    async def _answer(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        self._active += 1
        self._idle.clear()
        try:
            if not self._may(request, handler):
                return _error(
                    401,
                    "A valid key is needed: Authorization: Bearer <key>.",
                    _INVALID,
                    "invalid_api_key",
                    {"WWW-Authenticate": "Bearer"},
                )
            return await handler(request)
        except web.HTTPException as error:
            return _http_error(error)
        except web.RequestPayloadError:
            return _error(400, "The request body cannot be read.", _INVALID)
        except ConnectionError:
            raise  # The client left, or an answer that had begun was cut off.
        except Exception as error:
            # The error's own message is left out: it may quote the request.
            where = "".join(traceback.format_tb(error.__traceback__))
            log.error("a request failed: %s\n%s", type(error).__name__, where)
            if request.writer.output_size > 0:
                raise ConnectionResetError("failed in the middle of an answer") from None
            return _error(500, "Berth failed to answer. Its log says where.", "server_error")
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    def _may(self, request: web.Request, handler: Handler) -> bool:
        authorization = request.headers.get("Authorization")
        access: tuple[Access, ...] = ("inference",)
        if request.match_info.http_exception is not None:
            access = ("inference", "admin")  # No such endpoint, which either key may be told.
        elif request.match_info.handler in self._operator:
            access = ("admin",)
        return any([self._keys.allows(each, authorization) for each in access])

    # With an inference key.

    def _inference(self, task: Task) -> Handler:
        async def handle(request: web.Request) -> web.StreamResponse:
            return await self._infer(request, task)

        return handle

    async def _infer(self, request: web.Request, task: Task) -> web.StreamResponse:
        body = await request.read()
        try:
            model = find_model(body)
        except BadRequestBody as error:
            return _error(400, _sentence(str(error)), _INVALID)
        resolved = self._checked.names.get(model.name)
        if resolved is not None and resolved.profile.task != task:
            return _error(
                400,
                f"{model.name} is for {resolved.profile.task}, and this endpoint is for {task}.",
                _INVALID,
                "wrong_task",
            )
        try:
            async with self._loads.place(model.name) as place:

                def streaming() -> None:
                    place.streaming = True

                return await forward(
                    request, model.replace(body, place.alias), place.url, self._session, streaming
                )
        except RequestRefused as error:
            return _refusal(error)

    async def _list_models(self, request: web.Request) -> web.Response:
        """Every workload and alias, also those that cannot be served, which are not ready."""
        file, names = self._checked.file, self._checked.names
        state = self._loads.state()
        phases: dict[str, Phase] = {}
        for load in state.loads:
            for name in load.names:
                # Beside one that is unloading, the next one may be loading already.
                if name not in phases or load.phase is not Phase.UNLOADING:
                    phases[name] = load.phase
        models = [
            {
                "id": name,
                "object": "model",
                "created": 0,  # The field is required. Berth does not know.
                "owned_by": "berth",
                "berth": {
                    "kind": "workload" if name in file.workloads else "alias",
                    "task": names[name].profile.task if name in names else None,
                    "ready": name in names and name not in state.rejected,
                    "load": phases.get(name, "unloaded"),
                },
            }
            # A workload hides an alias of the same name.
            for name in dict.fromkeys([*file.workloads, *file.models])
        ]
        return web.json_response({"object": "list", "data": models})

    # With the admin key.

    async def _show_state(self, request: web.Request) -> web.Response:
        file, names = self._checked.file, self._checked.names
        state = self._loads.state()
        workloads = []
        for name, workload in file.workloads.items():
            served = names.get(name)
            workloads.append(
                {
                    "name": name,
                    "alias": workload.alias,
                    "task": served.profile.task if served else None,
                    "engine": served.engine if served else workload.engine,
                    "draft": served.draft.alias if served and served.draft else None,
                }
            )
        return web.json_response(
            {
                "memory": [
                    {
                        "engine": room.engine,
                        "capacity_bytes": room.capacity,
                        "used_bytes": room.used,
                    }
                    for room in state.rooms
                ],
                "workloads": workloads,
                "loads": [_load(load) for load in state.loads],
                "rejected": state.rejected,
                "failed": state.failed,
            }
        )

    async def _unload(self, request: web.Request) -> web.Response:
        """A busy load is drained first, so the answer does not wait for it: state shows it."""
        load_id = request.match_info["load_id"]
        if all(load.id != load_id for load in self._loads.state().loads):
            return _error(404, "There is no load with this id.", _INVALID, "load_not_found")
        try:
            self._loads.unload(load_id)
        except NotPossible as error:
            return _error(409, _sentence(str(error)), _INVALID, "not_possible")
        [load] = [load for load in self._loads.state().loads if load.id == load_id]
        return web.json_response(_load(load), status=202)


def _load(load: LoadState) -> dict[str, Any]:
    at = load.last_request_at
    return {
        "id": load.id,
        "names": load.names,
        "alias": load.alias,
        "engine": load.engine,
        "draft": load.draft,
        "phase": load.phase,
        "draining": load.draining,
        "resident": load.resident,
        "size_bytes": load.size,
        "size_stated": load.size_stated,
        "in_flight": load.in_flight,
        "queued": load.queued,
        "last_request_at": at.isoformat(timespec="seconds") if at is not None else None,
    }


def _refusal(error: RequestRefused) -> web.Response:
    retry = {"Retry-After": str(RETRY_AFTER_S)}
    reason = str(error)
    match error:
        case UnknownName():
            return _error(404, _sentence(reason), _INVALID, "model_not_found")
        case HoldExpired():
            message = f"The model is not ready yet: {reason}. Try again later."
            return _error(503, message, _UNAVAILABLE, "model_not_ready", retry)
        case ShuttingDown():
            return _error(503, "Berth is stopping.", _UNAVAILABLE, "shutting_down", retry)
        case LoadFailed():
            message = f"The model could not be loaded, or its engine stopped: {reason}."
            return _error(502, message, _ENGINE, "load_failed")
        case Rejected():
            message = f"The model cannot be served: {reason}."
            return _error(503, message, _UNAVAILABLE, "model_unavailable")
    return _error(503, _sentence(reason), _UNAVAILABLE)


def _http_error(error: web.HTTPException) -> web.Response:
    """What aiohttp itself refuses, in the same shape as the rest."""
    headers = {"Allow": error.headers["Allow"]} if "Allow" in error.headers else {}
    match error.status:
        case 404:
            message = "There is no such endpoint."
        case 405:
            message = "This endpoint does not take this method."
        case 413:
            message = f"The request is larger than {MAX_REQUEST_BYTES // 1024**2} MB."
        case _:
            message = f"{error.reason}."
    return _error(error.status, message, _INVALID, None, headers)


def _error(
    status: int,
    message: str,
    kind: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> web.Response:
    response = error_response(status, message, kind, code)
    response.headers.update(headers or {})
    return response


def _sentence(reason: str) -> str:
    return f"{reason[:1].upper()}{reason[1:]}."
