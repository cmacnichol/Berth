"""What Berth answers over HTTP: inference and the model list with an inference key, and with the
admin key the management API, which is in `berth.management`. `berth.serve` listens and stops.

Every error has the shape OpenAI clients expect. Request bodies are never logged, and of a request
only its `model` field is read, and its size is counted. One for images, video or sound is also
refused when it names adapter files. Each request to an inference endpoint is counted once, when it
ends: `_count`, which adds it to the usage totals and to the recent requests.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp
from aiohttp import web

from berth.answer_facts import (
    SPEECH_PATH,
    TRANSCRIPTIONS_PATH,
    VIDEO_PATH,
    AnswerFacts,
    Timings,
)
from berth.answers import INVALID, SERVER, STOPPED, error, refusal, sentence, stopped
from berth.catalog import Catalog
from berth.entries import Entries
from berth.forward import (
    ALIAS_HEADER,
    MAX_REQUEST_BYTES,
    RESERVATION_HEADER,
    forward,
    new_app,
)
from berth.history import History
from berth.host_config import CrispasrEngine, Engine
from berth.inventory import MODEL
from berth.keys import UNNAMED, Access, KeyRing
from berth.load_runner import LoadRunner, Place, RequestStopped
from berth.loads import Phase, RequestRefused, UnknownName
from berth.logs import CODE, REQUEST, RequestNote, from_client, short, where
from berth.management import ROOT, Management, cross_site
from berth.model_field import BadRequestBody, ModelField, find_model
from berth.model_part import ModelPart, find_model_part
from berth.profile import MEDIA_TASKS, Task
from berth.sessions import Sessions
from berth.settings import Addresses
from berth.speed import SpeedMeter
from berth.usage import Ended, Outcome, Usage, as_text
from berth.voices import FOLDER, request_problem
from berth.web_ui import Page, pages

log = logging.getLogger(__name__)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

CHAT_PATH = "/v1/chat/completions"
EDITS_PATH = "/v1/images/edits"
FORM_PATHS = {
    EDITS_PATH: ". To edit an image with JSON, send mode: edit to /v1/images/generations",
    TRANSCRIPTIONS_PATH: "",
}
"""Those that take a form and not JSON, each with what else to tell a client that sends none."""
INFERENCE_PATHS: dict[str, Task] = {
    CHAT_PATH: "chat",
    "/v1/completions": "chat",
    "/v1/responses": "chat",
    "/v1/embeddings": "embeddings",
    "/v1/rerank": "rerank",
    "/v1/images/generations": "images",
    EDITS_PATH: "images",
    VIDEO_PATH: "video",
    SPEECH_PATH: "speech",
    TRANSCRIPTIONS_PATH: "transcription",
}
MODELS_PATH = "/v1/models"
OUTPUT_MODALITIES: dict[Task, str] = {
    "chat": "text",
    "embeddings": "embeddings",
    "rerank": "rerank",
    "images": "image",
    "video": "video",
    "speech": "speech",
    "transcription": "transcription",
}
"""What a name of each task answers with, in the words of OpenRouter's model list. Clients that read
that list take a name for a chat model when it answers with text."""

_READING = ("GET", "HEAD")


@dataclass
class _Call:
    """A request for a model that Berth knows, as far as it has come: what is counted of it."""

    task: Task
    """That of the endpoint."""
    facts: AnswerFacts
    place: Place | None = None
    placed_at: float = 0
    """In seconds from its arrival, as the next one."""
    first_output_at: float | None = None
    outcome: Outcome | None = None

    def came_to_an_end(self) -> None:
        """An engine got it, and neither the client nor Berth's own stopping ended it."""
        went_well = self.facts.whole_sent and not self.facts.is_bad
        self.outcome = "answered" if went_well else "failed"


_CALL = web.RequestKey("berth_call", _Call)


class FrontDoor:
    def __init__(
        self,
        entries: Entries,
        loads: LoadRunner,
        keys: KeyRing,
        session: aiohttp.ClientSession,
        catalog: Catalog | None = None,
        usage: Usage | None = None,
    ) -> None:
        """Without `usage` no totals are kept."""
        self._entries = entries
        self._loads = loads
        self._keys = keys
        self._session = session
        config = entries.checked.config
        self.sessions = Sessions(Addresses.of(config), keys)
        self._speeds = SpeedMeter(entries, loads, session)
        self._usage = usage or Usage()
        self._history = History()
        management = Management(
            entries, loads, self._speeds, self.sessions, catalog, self._usage, self._history
        )
        self._management = management.routes()
        self._operator = {handler for _, _, handler in self._management}
        self._pages = {path: self._page(page) for path, page in pages().items()}
        self._without_a_key = {*self._pages.values(), *management.without_a_key()}
        self._handlers: set[asyncio.Task[Any]] = set()
        """One for each request that is not answered yet."""
        self._cut_off: set[asyncio.Task[Any]] = set()
        """Those that Berth has cancelled because it stops."""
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
        app.on_shutdown.append(self._end_measurement)
        return app

    async def _end_measurement(self, _: web.Application) -> None:
        await self._speeds.close()

    async def finish(self, limit_s: float, hurry: asyncio.Event) -> None:
        """Wait until every request is answered, `limit_s` has passed or `hurry` is set."""
        waiting = [asyncio.create_task(event.wait()) for event in (self._idle, hurry)]
        await asyncio.wait(waiting, timeout=limit_s, return_when=asyncio.FIRST_COMPLETED)
        for task in waiting:
            task.cancel()
        if self._handlers:
            log.warning("stopping with %d requests unanswered", len(self._handlers))

    async def cut_off(self, limit_s: float) -> None:
        """Cut off the answers that are left: they get `limit_s` to be sent out, and then as long
        to end. aiohttp would do that too, but in the same way as when a client leaves, and without
        waiting for the end. Then they could not be counted."""
        if self._handlers:
            await asyncio.wait(self._handlers, timeout=limit_s)
        for handler in self._handlers:
            if not handler.cancelling():  # else its client has left, or it was stopped by hand
                self._cut_off.add(handler)
                handler.cancel()
        if self._handlers:
            await asyncio.wait(self._handlers, timeout=limit_s)

    # What holds for every request.

    @web.middleware
    async def _answer(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        request[REQUEST] = note = RequestNote()
        handler_task = asyncio.current_task()
        assert handler_task is not None
        self._handlers.add(handler_task)
        self._idle.clear()
        try:
            response = await self._respond(request, handler)
            self._log_answer(request, response)
            return response
        except (asyncio.CancelledError, ConnectionError):
            # The client left, Berth is stopping, `forward` has logged why it cut the answer off, or
            # the request was stopped by hand, which is the only one with a reason here.
            log.info(
                "request %s ended before its whole answer was sent: %s, after %.1f s%s",
                note.id,
                _asked(request),
                note.seconds,
                _because(note.reason),
            )
            raise
        finally:
            self._handlers.discard(handler_task)
            self._cut_off.discard(handler_task)
            if not self._handlers:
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
        reason, code = note.reason, response.get(CODE)
        level = logging.WARNING
        if status == 401 and not by_engine:
            gave_key = (request.headers.get("Authorization") or "").lower().startswith("bearer")
            said = "its key does not open this" if gave_key else "it has no key"
            reason = f"{said}; it came from {request.remote}"
            if not gave_key and (operator or request.match_info.http_exception is not None):
                level = logging.DEBUG  # A browser asks like this before the user signs in.
        elif operator and status < 500 and status != 403:
            level = logging.INFO  # Such as an edit that has to be confirmed.
        elif code == STOPPED:
            level = logging.INFO  # Nothing is wrong: the user wanted it.
        if reason is None and by_engine:
            reason = "the engine answered so; what it said is not logged"
        log.log(
            level,
            "request %s failed: %s, %d%s after %.1f s%s",
            note.id,
            _asked(request),
            status,
            f" {code}" if code else "",
            note.seconds,
            _because(reason),
        )

    def _page(self, page: Page) -> Handler:
        async def show(request: web.Request) -> web.StreamResponse:
            if not self.sessions.ui:
                raise web.HTTPNotFound
            return await page.show(request)

        return show

    def _refuse(self, request: web.Request) -> web.Response | None:
        """The answer to a request without the key or session its endpoint needs. For the others,
        the note about the request gets the name of the client."""
        is_open = request.match_info.handler in self._without_a_key
        if is_open and self.sessions.ui:
            return None
        authorization = request.headers.get("Authorization")
        access: tuple[Access, ...] = ("inference",)
        if request.match_info.http_exception is not None or is_open:
            access = ("inference", "admin")  # No such endpoint, which either key may be told.
        elif request.match_info.handler in self._operator:
            access = ("admin",)
        client = self._keys.client(authorization) if "inference" in access else None
        operator = "admin" in access and self._keys.allows("admin", authorization)
        if client is not None or operator:
            # Only once for each request: the key files can change while it runs.
            request[REQUEST].client = client
            return None
        if (
            "admin" in access
            # One that gives a key gets what the key opens. A proxy may add a header of its own.
            and not (authorization or "").lower().startswith("bearer")
            and self.sessions.allows(request)
        ):
            if request.method in _READING or self.sessions.from_own_page(request):
                return None
            return cross_site()
        message = "A valid key is needed: Authorization: Bearer <key>."
        return error(401, message, INVALID, "invalid_api_key", {"WWW-Authenticate": "Bearer"})

    # With an inference key.

    def _inference(self, task: Task) -> Handler:
        async def handle(request: web.Request) -> web.StreamResponse:
            try:
                return await self._infer(request, task)
            except (asyncio.CancelledError, ConnectionError):
                call = request.get(_CALL)
                if call is not None and call.outcome is None:
                    call.outcome = self._cut_short(call)
                raise
            finally:
                self._count(request)

        return handle

    def _cut_short(self, call: _Call) -> Outcome:
        """What became of a request whose handler was cancelled, or that could not be written to
        its client any more: the client left, Berth stops, or `forward` cut the answer off."""
        if call.facts.whole_sent or call.facts.is_bad:  # which came first
            call.came_to_an_end()
            assert call.outcome is not None
            return call.outcome
        if asyncio.current_task() in self._cut_off:
            return "failed" if call.place is not None else "refused"
        return "left"

    def _count(self, request: web.Request) -> None:
        """The one place where a request is counted. One without a key, or for a name that Berth
        does not know, has no `_Call`: the name is the client's own text."""
        note, call = request[REQUEST], request.get(_CALL)
        if call is None or note.name is None:
            return
        place, facts = call.place, call.facts
        alias = revision = engine = ""
        if place is not None:
            alias, revision, engine = place.alias, place.revision, place.engine
        elif (now := self._entries.checked.names.get(note.name)) is not None:
            alias, revision, engine = now.alias, now.revisions.get(MODEL, ""), now.engine
        first = call.first_output_at
        if facts.error and not facts.had_output:
            first = None  # what came first was the error
        total_s = note.seconds
        ended = Ended(
            client=note.client or UNNAMED,
            requested_model=note.name,
            alias=alias,
            revision=revision,
            engine=engine,
            task=call.task,
            outcome=call.outcome or "failed",  # without one Berth itself has failed
            total_s=total_s,
            wait_s=call.placed_at if place is not None else None,
            time_to_first_token_s=first - call.placed_at if first is not None else None,
            tokens=facts.tokens,
        )
        self._usage.count(ended)
        self._history.add(
            ended,
            request_id=note.id,
            ended_at=as_text(datetime.now(UTC)),
            load_id=place.load_id if place is not None else None,
            output_s=total_s - first if first is not None else None,
        )

    async def _infer(self, request: web.Request, task: Task) -> web.StreamResponse:
        note = request[REQUEST]
        body = await request.read()
        content_type = "application/json"
        model: ModelField | ModelPart
        try:
            if (instead := FORM_PATHS.get(request.path)) is not None:
                content_type = ",".join(request.headers.getall("Content-Type", []))
                model = find_model_part(body, content_type, instead)
            else:
                model = find_model(body, adapters=task not in MEDIA_TASKS)
        except BadRequestBody as problem:
            note.reason = str(problem)
            return error(400, sentence(str(problem)), INVALID)
        checked = self._entries.checked
        resolved = checked.names.get(model.name)
        call = _Call(task, AnswerFacts(request.path))
        if resolved is not None or model.name in checked.rejected:
            note.name = model.name
            request[_CALL] = call
        if resolved is not None and resolved.profile.task != task:
            call.outcome = "refused"
            return error(
                400,
                f"{model.name} is for {resolved.profile.task}, and this endpoint is for {task}.",
                INVALID,
                "wrong_task",
            )
        served_by = checked.config.engines[resolved.engine] if resolved is not None else None
        if served_by is not None and request.path in served_by.paths_not_served:
            call.outcome = "refused"
            return error(
                400,
                f"{model.name} is on engine {resolved.engine}, which has no {request.path}.",
                INVALID,
                "no_such_endpoint",
            )
        try:
            log.debug("request %s waits for a place: %s", note.id, _asked(request))
            asked = _endpoint(request)
            reservation_id = request.headers.get(RESERVATION_HEADER)
            async with self._loads.place(
                model.name, note.id, asked, reservation_id=reservation_id, size=len(body)
            ) as place:
                engine = checked.config.engines[place.engine]
                call.place, call.placed_at = place, note.seconds
                call.facts = facts = AnswerFacts(request.path, _timings(engine, request.path))
                log.debug(
                    "request %s has a place after %.1f s: load %s of %s on %s",
                    note.id,
                    note.seconds,
                    short(place.load_id),
                    place.alias,
                    place.engine,
                )
                place.free_at_once = engine.is_left_at_once(task)

                def output_came() -> None:
                    place.free_at_once = True
                    # What comes before a picture is only progress. A transcription is text.
                    if task not in MEDIA_TASKS or task == "transcription":
                        place.output_came()
                        if call.first_output_at is None:
                            call.first_output_at = note.seconds

                def left(answered: Awaitable[None]) -> None:
                    place.goes_on = answered

                unseen = engine.finishes_unseen(task)
                if task == "speech" and isinstance(engine, CrispasrEngine):
                    voices = checked.config.data_dir / FOLDER
                    if why := await asyncio.to_thread(request_problem, body, voices):
                        place.free_at_once = True  # the engine has nothing of it
                        raise BadRequestBody(why)
                for_engine = model.replace(body, place.model)  # which can still refuse the request
                place.handed_over()
                response = await forward(
                    request,
                    for_engine,
                    place.url,
                    self._session,
                    model.name,
                    place.alias,
                    output_came,
                    place.headers,
                    content_type,
                    left if unseen else None,
                    facts,
                    engine.headers_not_passed_on,
                )
                call.came_to_an_end()
                if call.outcome == "answered" and facts.tokens is not None:
                    place.had_tokens(facts.tokens.input)
                elif facts.too_long is not None:  # so the next one is not taken to be as short
                    place.had_tokens(facts.too_long)
                return response
        except RequestRefused as problem:
            call.outcome = "refused"
            if not isinstance(problem, UnknownName):  # which quotes the name
                note.reason = str(problem)
            return refusal(problem)
        except RequestStopped:
            note.reason = "stopped by hand"
            call.came_to_an_end()
            if request.writer.output_size > 0:  # then cutting the connection is all that is left
                raise ConnectionResetError("stopped in the middle of an answer") from None
            return stopped()
        except BadRequestBody as problem:  # The name the engine knows does not go into the form.
            call.outcome = "refused"
            note.reason = str(problem)
            return error(400, sentence(str(problem)), INVALID)

    async def _list_models(self, request: web.Request) -> web.Response:
        """Every workload and alias that the settings do not hide. One that cannot be served is not
        ready."""
        checked = self._entries.checked
        workloads, names = checked.file.workloads, checked.names
        hide = checked.config.model_list
        state = self._loads.state()
        lengths = {
            name: served.profile.context_length
            for name, served in names.items()
            if name not in state.rejected
        }
        phases: dict[str, str] = {}
        for load in state.loads:
            for name in load.names:
                # Beside one that is unloading, the next one may be loading already.
                if name not in phases or load.phase is not Phase.UNLOADING:
                    phases[name] = load.reported
                gives = load.context_cut_to or load.context_length
                if load.phase is Phase.LOADED and gives and name in lengths:
                    lengths[name] = gives
        ready = {name for name in names if name not in state.rejected}
        outputs = {name: [OUTPUT_MODALITIES[names[name].profile.task]] for name in ready}
        # A workload hides an alias of the same name. One that the catalog no longer lists is still
        # served while it is loaded.
        aliases = () if hide.hide_without_workload else (*checked.models, *names)
        models = [
            {
                "id": name,
                "object": "model",
                "created": 0,  # The field is required. Berth does not know.
                "owned_by": "berth",
                "max_model_len": lengths.get(name),
                "context_length": lengths.get(name),
                "architecture": {"output_modalities": outputs.get(name, [])},
                "berth": {
                    "kind": "workload" if name in workloads else "alias",
                    "task": names[name].profile.task if name in names else None,
                    "ready": name in ready,
                    "load": phases.get(name, "unloaded"),
                },
            }
            for name in dict.fromkeys([*workloads, *aliases])
            if name in ready or not hide.hide_unservable
        ]
        return web.json_response({"object": "list", "data": models})


def _timings(engine: Engine, path: str) -> Timings | None:
    """How to read the `timings` in a stream. `mlx-serve` has them in chat only, and oMLX none."""
    if engine.type == "llama-server":
        return "llama-server"
    return "mlx-serve" if engine.type == "mlx-serve" and path == CHAT_PATH else None


def _because(reason: str | None) -> str:
    return f": {reason}" if reason else ""


def _asked(request: web.Request) -> str:
    """The endpoint, and the model and the client when Berth knows them."""
    name = request[REQUEST].name
    return f"{_endpoint(request)}{f' for {name}' if name else ''}{from_client(request)}"


def _endpoint(request: web.Request) -> str:
    """As Berth names it, and not as it was sent."""
    resource = request.match_info.route.resource
    if resource is None:
        return "an unknown endpoint"
    return f"{request.method} {resource.canonical}"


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
