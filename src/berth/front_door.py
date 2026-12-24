"""What Berth answers over HTTP: inference and the model list with an inference key, and with the
admin key the management API, which is in `berth.management`. `berth.serve` listens and stops.

Every error has the shape OpenAI clients expect. Request bodies are never logged, and of a request
only its `model` field is read. One for images is also refused when it names adapter files.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable

import aiohttp
from aiohttp import web

from berth.answers import ENGINE, INVALID, SERVER, UNAVAILABLE, error, sentence
from berth.catalog import Catalog
from berth.entries import Entries
from berth.forward import ALIAS_HEADER, MAX_REQUEST_BYTES, forward, new_app
from berth.image_form import ModelPart, find_model_part
from berth.keys import Access, KeyRing
from berth.load_runner import LoadRunner, ShuttingDown
from berth.loads import (
    CannotLoadNow,
    HoldExpired,
    LoadFailed,
    Phase,
    Rejected,
    RequestRefused,
    UnknownName,
)
from berth.logs import CODE, REQUEST, RequestNote, short, where
from berth.management import ROOT, Management, cross_site
from berth.model_field import BadRequestBody, ModelField, find_model
from berth.profile import Task
from berth.sessions import Sessions
from berth.web_ui import pages

log = logging.getLogger(__name__)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

EDITS_PATH = "/v1/images/edits"
"""The only one that takes a form and not JSON."""
INFERENCE_PATHS: dict[str, Task] = {
    "/v1/chat/completions": "chat",
    "/v1/completions": "chat",
    "/v1/responses": "chat",
    "/v1/embeddings": "embeddings",
    "/v1/rerank": "rerank",
    "/v1/images/generations": "images",
    EDITS_PATH: "images",
}
MODELS_PATH = "/v1/models"

RETRY_AFTER_S = 10
"""How long to wait before asking again, unless the catalog has said how long for a copy."""

_READING = ("GET", "HEAD")


class FrontDoor:
    def __init__(
        self,
        entries: Entries,
        loads: LoadRunner,
        keys: KeyRing,
        session: aiohttp.ClientSession,
        catalog: Catalog | None = None,
    ) -> None:
        self._entries = entries
        self._loads = loads
        self._keys = keys
        self._session = session
        config = entries.checked.config
        self._sessions = Sessions(config, keys) if config.ui else None
        self._management = Management(entries, loads, self._sessions, catalog).routes()
        self._operator = {handler for _, _, handler in self._management}
        self._pages = {path: page.show for path, page in pages().items()} if config.ui else {}
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()

    def app(self) -> web.Application:
        app = new_app()
        app.middlewares.append(self._answer)
        for path, task in INFERENCE_PATHS.items():
            app.router.add_post(path, self._inference(task))
        app.router.add_get(MODELS_PATH, self._list_models)
        for method, path, handler in self._management:
            app.router.add_route(method, path, handler)
        for path, show in self._pages.items():
            app.router.add_get(path, show)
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
        request[REQUEST] = note = RequestNote()
        self._active += 1
        self._idle.clear()
        try:
            response = await self._respond(request, handler)
            self._log_answer(request, response)
            return response
        except (asyncio.CancelledError, ConnectionError):
            # The client left, Berth is stopping, or `forward` has logged why it cut the answer off.
            log.info(
                "request %s ended before its whole answer was sent: %s, after %.1f s",
                note.id,
                _asked(request),
                note.seconds,
            )
            raise
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def _respond(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        try:
            response: web.StreamResponse | None = self._refuse(request)
            if response is None:
                response = await handler(request)
            if request.path.startswith(ROOT) and not response.prepared:
                response.headers["Cache-Control"] = "no-store"
            return response
        except web.HTTPException as problem:
            return _http_error(problem)
        except web.RequestPayloadError:
            return error(400, "The request body cannot be read.", INVALID)
        except ConnectionError:
            raise  # The client left, or an answer that had begun was cut off.
        except Exception as problem:
            log.error("request %s: Berth itself failed: %s", request[REQUEST].id, where(problem))
            if request.writer.output_size > 0:
                raise ConnectionResetError("failed in the middle of an answer") from None
            return error(500, "Berth failed to answer. Its log says where.", SERVER)

    def _log_answer(self, request: web.Request, response: web.StreamResponse) -> None:
        """One line for each request that failed, and at debug level for the others that ask for
        more than a look."""
        note, status = request[REQUEST], response.status
        if status < 400:
            if request.method not in _READING:
                log.debug(
                    "request %s answered: %s, %d after %.1f s",
                    note.id,
                    _asked(request),
                    status,
                    note.seconds,
                )
            return
        operator = request.match_info.handler in self._operator
        by_engine = ALIAS_HEADER in response.headers
        reason = note.reason
        level = logging.WARNING
        if status == 401 and not by_engine:
            gave_key = (request.headers.get("Authorization") or "").lower().startswith("bearer")
            said = "its key does not open this" if gave_key else "it has no key"
            reason = f"{said}; it came from {request.remote}"
            if not gave_key and (operator or request.match_info.http_exception is not None):
                level = logging.DEBUG  # A browser asks like this before the user signs in.
        elif operator and status < 500 and status != 403:
            level = logging.INFO  # Such as an edit that has to be confirmed.
        if reason is None and by_engine:
            reason = "the engine answered so; what it said is not logged"
        code = response.get(CODE)
        log.log(
            level,
            "request %s failed: %s, %d%s after %.1f s%s",
            note.id,
            _asked(request),
            status,
            f" {code}" if code else "",
            note.seconds,
            f": {reason}" if reason else "",
        )

    def _refuse(self, request: web.Request) -> web.Response | None:
        """The answer to a request without the key or session its endpoint needs."""
        if request.match_info.handler in self._pages.values():
            return None
        authorization = request.headers.get("Authorization")
        access: tuple[Access, ...] = ("inference",)
        if request.match_info.http_exception is not None:
            access = ("inference", "admin")  # No such endpoint, which either key may be told.
        elif request.match_info.handler in self._operator:
            access = ("admin",)
        if any([self._keys.allows(each, authorization) for each in access]):
            return None
        if (
            "admin" in access
            and self._sessions is not None
            # One that gives a key gets what the key opens. A proxy may add a header of its own.
            and not (authorization or "").lower().startswith("bearer")
            and self._sessions.allows(request)
        ):
            if request.method in _READING or self._sessions.from_own_page(request):
                return None
            return cross_site()
        message = "A valid key is needed: Authorization: Bearer <key>."
        return error(401, message, INVALID, "invalid_api_key", {"WWW-Authenticate": "Bearer"})

    # With an inference key.

    def _inference(self, task: Task) -> Handler:
        async def handle(request: web.Request) -> web.StreamResponse:
            return await self._infer(request, task)

        return handle

    async def _infer(self, request: web.Request, task: Task) -> web.StreamResponse:
        note = request[REQUEST]
        body = await request.read()
        content_type = "application/json"
        model: ModelField | ModelPart
        try:
            if request.path == EDITS_PATH:
                content_type = ",".join(request.headers.getall("Content-Type", []))
                model = find_model_part(body, content_type)
            else:
                model = find_model(body, adapters=task != "images")
        except BadRequestBody as problem:
            note.reason = str(problem)
            return error(400, sentence(str(problem)), INVALID)
        checked = self._entries.checked
        resolved = checked.names.get(model.name)
        if resolved is not None or model.name in checked.rejected:
            note.name = model.name
        if resolved is not None and resolved.profile.task != task:
            return error(
                400,
                f"{model.name} is for {resolved.profile.task}, and this endpoint is for {task}.",
                INVALID,
                "wrong_task",
            )
        try:
            log.debug("request %s waits for a place: %s", note.id, _asked(request))
            async with self._loads.place(model.name) as place:
                log.debug(
                    "request %s has a place after %.1f s: load %s of %s on %s",
                    note.id,
                    note.seconds,
                    short(place.load_id),
                    place.alias,
                    place.engine,
                )
                # The engine does not count images among its requests, and stops by itself when the
                # client leaves.
                place.free_at_once = task == "images"

                def streaming() -> None:
                    place.free_at_once = True

                def left(answered: Awaitable[None]) -> None:
                    place.goes_on = answered

                unseen = checked.config.engines[place.engine].finishes_unseen(task)
                for_engine = model.replace(body, place.model)  # which can still refuse the request
                place.handed_over()
                return await forward(
                    request,
                    for_engine,
                    place.url,
                    self._session,
                    model.name,
                    place.alias,
                    streaming,
                    place.headers,
                    content_type,
                    left if unseen else None,
                )
        except RequestRefused as problem:
            if not isinstance(problem, UnknownName):  # which quotes the name
                note.reason = str(problem)
            return _refusal(problem)
        except BadRequestBody as problem:  # The name the engine knows does not go into the form.
            note.reason = str(problem)
            return error(400, sentence(str(problem)), INVALID)

    async def _list_models(self, request: web.Request) -> web.Response:
        """Every workload and alias, also those that cannot be served, which are not ready."""
        checked = self._entries.checked
        workloads, names = checked.file.workloads, checked.names
        state = self._loads.state()
        phases: dict[str, str] = {}
        for load in state.loads:
            for name in load.names:
                # Beside one that is unloading, the next one may be loading already.
                if name not in phases or load.phase is not Phase.UNLOADING:
                    phases[name] = load.reported
        models = [
            {
                "id": name,
                "object": "model",
                "created": 0,  # The field is required. Berth does not know.
                "owned_by": "berth",
                "berth": {
                    "kind": "workload" if name in workloads else "alias",
                    "task": names[name].profile.task if name in names else None,
                    "ready": name in names and name not in state.rejected,
                    "load": phases.get(name, "unloaded"),
                },
            }
            # A workload hides an alias of the same name. One that the catalog no longer lists is
            # still served while it is loaded.
            for name in dict.fromkeys([*workloads, *checked.models, *names])
        ]
        return web.json_response({"object": "list", "data": models})


def _asked(request: web.Request) -> str:
    """The endpoint, as Berth names it and not as it was sent, and the model Berth knows."""
    resource = request.match_info.route.resource
    if resource is None:
        return "an unknown endpoint"
    name = request[REQUEST].name
    return f"{request.method} {resource.canonical}{f' for {name}' if name else ''}"


def _refusal(refused: RequestRefused) -> web.Response:
    retry = {"Retry-After": str(RETRY_AFTER_S)}
    reason = str(refused)
    match refused:
        case UnknownName():
            return error(404, sentence(reason), INVALID, "model_not_found")
        case HoldExpired():
            message = f"The model is not ready yet: {reason}. Try again later."
            if refused.retry_after_s is not None:
                retry = {"Retry-After": str(math.ceil(refused.retry_after_s))}
            return error(503, message, UNAVAILABLE, "model_not_ready", retry)
        case CannotLoadNow():
            message = f"The model cannot be loaded now: {reason}. Try again later."
            return error(503, message, UNAVAILABLE, "model_not_ready", retry)
        case ShuttingDown():
            return error(503, "Berth is stopping.", UNAVAILABLE, "shutting_down", retry)
        case LoadFailed():
            message = f"The model could not be loaded, or its engine stopped: {reason}."
            return error(502, message, ENGINE, "load_failed")
        case Rejected():
            message = f"The model cannot be served: {reason}."
            return error(503, message, UNAVAILABLE, "model_unavailable")
    return error(503, sentence(reason), UNAVAILABLE)


def _http_error(problem: web.HTTPException) -> web.Response:
    """What aiohttp itself refuses, in the same shape as the rest."""
    headers = {"Allow": problem.headers["Allow"]} if "Allow" in problem.headers else {}
    match problem.status:
        case 404:
            message = "There is no such endpoint."
        case 405:
            message = "This endpoint does not take this method."
        case 413:
            message = f"The request is larger than {MAX_REQUEST_BYTES // 1024**2} MB."
        case _:
            message = f"{problem.reason}."
    return error(problem.status, message, INVALID, None, headers)
