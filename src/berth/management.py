"""The management API, under `/api/v1/`: state, loads, measurements, usage totals, recent requests,
and the registered models, model defaults and workloads. Every part needs the admin key, which
`berth.front_door` checks. What each endpoint takes and answers: docs/http-api.md.

No answer holds an engine command, the path of a program, the value of a custom option, a key or the
path of a key file. The address of a multi-model engine is only among the settings. Paths of model
files are never answered to an inference key. Outside this module only the state hook has any.
"""

import asyncio
import contextlib
import shutil
import socket
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from aiohttp import web
from pydantic import AfterValidator, Field, StringConstraints, TypeAdapter, ValidationError

from berth import __version__, client_side, settings
from berth.answers import SERVER, error, error_with, refusal, sentence
from berth.catalog import Catalog
from berth.entries import (
    CannotServe,
    Entries,
    Entry,
    FromCatalog,
    NeedsConfirming,
    NoSuchEntry,
    Stale,
)
from berth.events import Event
from berth.history import History, Page
from berth.host_config import STORED_ENGINES
from berth.instance import Measured, PromptCacheState
from berth.inventory import CatalogModel
from berth.key_store import KeyRefused, NoSuchKey, StaleKeys
from berth.keys import client_name
from berth.load_runner import LoadRunner, Measurements
from berth.loads import (
    NOT_IN_MEMORY,
    AlreadyReserved,
    LoadState,
    NoReservation,
    NotLoaded,
    NotPossible,
    RequestRefused,
    RequestState,
    RoomState,
    State,
    UnknownName,
)
from berth.logs import REQUEST
from berth.memory import gpu_limit_warning, not_given_back
from berth.model_files import FileProblem, ModelFolders
from berth.openid_connect import CALLBACK_PATH, FLOW_S, Provider, SignInFailed
from berth.problems import ConfigError, Problem, place
from berth.processes import gpu_limit
from berth.profile import (
    DEFAULT_IDLE_UNLOAD_S,
    DEFAULT_PARALLEL,
    DEFAULT_TASK,
    MAX_PARALLEL,
    EngineProfile,
    Name,
    Strict,
)
from berth.reservation import LONGEST_S, Reservation
from berth.resolve import (
    Checked,
    Resolved,
    Section,
    engines_by_default,
    switching,
    try_context,
)
from berth.sessions import Sessions
from berth.speed import (
    AlreadyMeasuring,
    CannotMeasure,
    Failure,
    NotForChat,
    NotRunning,
    Result,
    Running,
    SpeedMeter,
)
from berth.units import gb_to_bytes
from berth.usage import BadQuestion, Question, Usage, as_text
from berth.workloads_file import (
    ModelDefault,
    RegisteredModel,
    Workload,
    WorkloadsFile,
    parse,
    written,
)

API_VERSION = 1
ROOT = "/api/v1"

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

_ENTRIES: dict[str, tuple[Section, type[Entry]]] = {
    "models": ("models", RegisteredModel),
    "model-defaults": ("model_defaults", ModelDefault),
    "workloads": ("workloads", Workload),
}
_NAME = TypeAdapter(Name)


class _NameCommand(Strict):
    model: Annotated[str, StringConstraints(min_length=1)]
    """A workload or alias, as in a request."""


def _to_be_shown(text: str) -> str:
    """It goes into the log, to clients and into the UI."""
    if not text.isprintable() or text != text.strip():
        raise ValueError("must be one line of text without spaces around it")
    return text


_Seconds = Annotated[int, Field(ge=1, le=LONGEST_S)]


class _NewReservation(Strict):
    holder: Annotated[
        str, StringConstraints(min_length=1, max_length=80), AfterValidator(_to_be_shown)
    ] = Field(alias="for")
    seconds: _Seconds


class _NewClientKey(Strict):
    key: str
    client: Annotated[str, AfterValidator(client_name)] | None = None


class _ChangedClientKey(Strict):
    key: str | None = None
    """Without it only the name changes."""
    client: Annotated[str, AfterValidator(client_name)] | None


class _NewKey(Strict):
    key: str


_FLOW_COOKIE = "berth_signing_in"
_KEY_FIELDS = frozenset({"key", "client"})
"""What the answer to a wrong body may repeat of it: a key may be anywhere in it."""


class _Renewal(Strict):
    seconds: _Seconds


class Management:
    def __init__(
        self,
        entries: Entries,
        loads: LoadRunner,
        speeds: SpeedMeter,
        sessions: Sessions,
        catalog: Catalog | None,
        usage: Usage,
        history: History,
    ) -> None:
        """`catalog` is None with the local source."""
        self._entries = entries
        self._loads = loads
        self._speeds = speeds
        self._sessions = sessions
        self._catalog = catalog
        self._usage = usage
        self._history = history
        self._provider = Provider(
            lambda: entries.checked.sign_in, lambda: entries.keys.sign_in_secret
        )

    def routes(self) -> list[tuple[str, str, Handler]]:
        routes: list[tuple[str, str, Handler]] = [
            ("GET", "/host", self._show_host),
            ("GET", "/state", self._show_state),
            ("GET", "/usage", self._show_usage),
            ("GET", "/requests", self._show_requests),
            ("POST", "/loads", self._load_model),
            ("POST", "/loads/{load_id}/unload", self._by_hand(self._loads.unload)),
            ("POST", "/loads/{load_id}/reload", self._by_hand(self._loads.reload)),
            ("POST", "/loads/{load_id}/cancel", self._by_hand(self._loads.cancel)),
            ("POST", "/requests/{request_id}/stop", self._stop_request),
            ("POST", "/measurements", self._measure),
            ("POST", "/measurements/{measurement_id}/cancel", self._cancel_measurement),
            ("POST", "/reservation", self._reserve),
            ("DELETE", "/reservation", self._end_reservation),
            ("POST", "/reservation/{reservation_id}", self._renew_reservation),
            ("DELETE", "/reservation/{reservation_id}", self._end_reservation),
            ("GET", "/entries", self._show_entries),
            ("GET", "/settings", self._show_settings),
            ("PUT", "/settings", self._save_settings),
            ("GET", "/settings/export", self._export_settings),
            ("POST", "/settings/addresses/keep", self._keep_addresses),
            ("GET", "/session", self._show_session),
            ("POST", "/session", self._sign_in),
            ("POST", "/session/openid-connect", self._go_to_provider),
            ("GET", "/session/openid-connect", self._back_from_provider),
            ("DELETE", "/session", self._sign_out),
            ("GET", "/keys", self._show_keys),
            ("POST", "/keys/inference", self._add_client_key),
            ("PUT", "/keys/inference/{id}", self._change_client_key),
            ("DELETE", "/keys/inference/{id}", self._remove_client_key),
            ("PUT", "/keys/openid-connect", self._set_sign_in_secret),
            ("DELETE", "/keys/openid-connect", self._remove_sign_in_secret),
            ("PUT", "/keys/catalog", self._set_catalog_key),
            ("DELETE", "/keys/catalog", self._remove_catalog_key),
            ("PUT", "/keys/engines/{name}", self._set_engine_key),
            ("DELETE", "/keys/engines/{name}", self._remove_engine_key),
            ("GET", "/files", self._list_files),
            ("POST", "/context-length", self._show_context),
            ("GET", "/export", self._export),
            ("POST", "/import", self._import),
        ]
        for path, (section, form) in _ENTRIES.items():
            # A name may hold a slash, which a proxy may have decoded.
            routes.append(("PUT", f"/{path}/{{name:.+}}", self._save(section, form)))
            routes.append(("DELETE", f"/{path}/{{name:.+}}", self._delete(section)))
        return [(method, ROOT + path, handler) for method, path, handler in routes]

    def without_a_key(self) -> set[Handler]:
        """What a browser needs before it has signed in. Only with the web UI."""
        return {self._show_session, self._go_to_provider, self._back_from_provider}

    # Host and session.

    async def _show_host(self, request: web.Request) -> web.Response:
        config = self._entries.checked.config
        engines = [
            {
                "name": name,
                "formats": engine.formats,
                "settings": engine.settings,
                "tasks": engine.tasks,
                "context_length": {"default": engine.context.default, "max": engine.context.max}
                if engine.context is not None
                else None,
                "support_options": [asdict(one) for one in engine.support.options]
                if engine.support is not None
                else None,
                **(
                    {"prompt_cache": engine.default_prompt_cache}
                    if engine.default_prompt_cache is not None
                    else {}
                ),
                **({"drafting": True} if engine.default_drafting else {}),
                **(
                    {"support_notes": engine.support.notes}
                    if engine.support is not None and engine.support.notes
                    else {}
                ),
            }
            for name, engine in config.engines.items()
        ]
        return web.json_response(
            {
                "host": socket.gethostname(),
                "api_version": API_VERSION,
                "berth_version": __version__,
                "model_source": config.models.source,
                "engines": engines,
                "engine_types": _engine_types(),
                "default_engine": config.models.default_engine,
                "setting_defaults": {
                    "task": DEFAULT_TASK,
                    "parallel": DEFAULT_PARALLEL,
                    "drafting": False,
                    "idle_unload_s": DEFAULT_IDLE_UNLOAD_S,
                    "keep_loaded": "no",
                },
                "max_parallel": MAX_PARALLEL,
            }
        )

    async def _sign_in(self, request: web.Request) -> web.Response:
        if not self._sessions.ui:
            raise web.HTTPNotFound
        if not self._sessions.from_own_page(request):
            return cross_site()
        response = web.json_response({"signed_in": True})
        if not self._sessions.sign_in(request, response):
            return error(401, "Signing in needs the admin key.", code="invalid_api_key")
        await self._signed_in_at(request)
        return response

    async def _signed_in_at(self, request: web.Request, origin: str | None = None) -> None:
        """New addresses are kept when somebody has signed in with them."""
        clients = self._entries.clients
        if clients is not None and clients.reached_by(request, browser=True, origin=origin):
            # If they cannot be written, they stay on trial, and the log says why.
            with contextlib.suppress(OSError):
                await self._entries.keep_addresses(clients.trial)

    async def _show_session(self, request: web.Request) -> web.Response:
        """Also for a browser that has not signed in: it has to know how it can."""
        if not self._sessions.ui:
            raise web.HTTPNotFound
        return web.json_response(
            {
                "signed_in": self._sessions.allows(request),
                "name": self._sessions.name(request),
                "openid_connect": self._provider.is_ready,
            }
        )

    async def _go_to_provider(self, request: web.Request) -> web.Response:
        if not self._sessions.ui:
            raise web.HTTPNotFound
        if not self._sessions.from_own_page(request):
            return cross_site()
        origin = request.headers["Origin"].rstrip("/")
        try:
            url, cookie = await self._provider.begin(origin, request.query.get("page"))
        except SignInFailed as problem:
            return error(502, "Signing in this way does not work now.", SERVER, problem.reason)
        response = web.json_response({"url": url})
        response.set_cookie(
            _FLOW_COOKIE,
            cookie,
            max_age=FLOW_S,
            path=CALLBACK_PATH,
            httponly=True,
            # The browser comes back from another site, and sends no Strict cookie then.
            samesite="Lax",
            secure=origin.lower().startswith("https:"),
        )
        return response

    async def _back_from_provider(self, request: web.Request) -> web.Response:
        """The browser itself asks this, so every answer leads it to a page of the web UI."""
        if not self._sessions.ui:
            raise web.HTTPNotFound
        flow = self._provider.flow(request.cookies.get(_FLOW_COOKIE, ""))
        response = web.Response(status=303)
        try:
            if flow is None:
                raise SignInFailed("not_begun_here")
            began_with = self._signs_in_with()
            name = await self._provider.finish(flow, request.query)
        except SignInFailed as problem:
            response.headers["Location"] = f"/#/sign-in/{problem.reason}"
        else:
            self._sessions.begin(
                response,
                lambda: self._signs_in_with() == began_with,
                name,
                is_https=flow.origin.lower().startswith("https:"),
            )
            response.headers["Location"] = f"/#{flow.page}"
            await self._signed_in_at(request, flow.origin)
        response.del_cookie(_FLOW_COOKIE, path=CALLBACK_PATH)
        return response

    def _signs_in_with(self) -> tuple[object, ...]:
        """A session from the provider ends when any of this changes."""
        entries = self._entries
        return entries.checked.sign_in, entries.keys.sign_in_secret

    async def _sign_out(self, request: web.Request) -> web.Response:
        if not self._sessions.ui:
            raise web.HTTPNotFound
        response = web.json_response({"signed_in": False})
        self._sessions.sign_out(request, response)
        return response

    # State, loads and measurements.

    async def _show_state(self, request: web.Request) -> web.Response:
        caches = await self._loads.prompt_caches()
        measured = await self._loads.measure()  # first, so that all the rest is of one moment
        limit = gpu_limit()  # each time: an operator may have changed it
        checked = self._entries.checked
        memory = checked.config.memory
        keep = memory.keep_free_gb
        state = self._loads.state()
        workloads = []
        for name, workload in checked.file.workloads.items():
            served = checked.names.get(name)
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
                "host": socket.gethostname(),
                "api_version": API_VERSION,
                "version": self._entries.version,
                "settings_version": self._entries.settings_version,
                "keys_version": self._entries.keys.version,
                "memory": [
                    {
                        "engine": room.engine,
                        "capacity_bytes": room.capacity,
                        "used_bytes": room.used,
                        "measured_bytes": _measured_in(room, state, measured),
                    }
                    for room in state.rooms
                ],
                "memory_maxima": [
                    {
                        "engine": most.engine,
                        "max_bytes": most.capacity,
                        "used_bytes": most.used,
                        "measured_bytes": measured.of_engine(most.engine).used,
                        "counts_in_full": most.counts_in_full,
                    }
                    for most in state.maxima
                ],
                "host_memory": {
                    "total_bytes": measured.host_total,
                    "available_bytes": measured.host_available,
                    "keep_free_bytes": gb_to_bytes(keep) if keep is not None else None,
                    "gpu_limit_bytes": limit,
                    "gpu_limit_warning": gpu_limit_warning(
                        gb_to_bytes(memory.budget_gb), limit, measured.host_total
                    ),
                    "not_given_back_bytes": measured.not_given_back,
                    "not_given_back_warning": not_given_back(measured.not_given_back),
                },
                "workloads": workloads,
                "loads": [
                    self._load_shown(load, measured.loads.get(load.id), caches.get(load.id))
                    for load in state.loads
                ],
                "not_loaded": [_not_loaded(one) for one in state.not_loaded],
                "rejected": state.rejected,
                "failed": state.failed,
                "failed_at": {name: _time(at) for name, at in state.failed_at.items()},
                "reservation": self._reservation(state.reservation) if state.reservation else None,
                "engines": [
                    {
                        "name": name,
                        "answers": engine.away is None,
                        "waits_for": engine.away or engine.blocked,
                        "memory_pressure": engine.memory_pressure,
                        "problems": engine.problems,
                        "others": [
                            {"model": model, "measured_bytes": size}
                            for model, size in measured.of_engine(name).others.items()
                        ],
                    }
                    for name, engine in state.engines.items()
                ],
                "engine_versions": self._engine_versions(),
                "catalog": self._catalog_state(),
                "measurements": {
                    "running": _running(now) if (now := self._speeds.running) else None,
                    "results": [_result(one) for one in self._speeds.results],
                    "failed": [_failure(one) for one in self._speeds.failures],
                },
                "events": [asdict(one) | _times(one) for one in state.events],
            }
        )

    async def _show_usage(self, request: web.Request) -> web.Response:
        try:
            given = {name: request.query.getall(name) for name in request.query}
            question = Question.read(given, datetime.now(UTC))
            answer = await self._usage.ask(question)
        except BadQuestion as problem:
            return error(400, sentence(str(problem)))
        return web.json_response(
            {
                "state": answer.state,
                "since": answer.since,
                "from": as_text(question.begin),
                "to": as_text(question.end),
                "step": question.step,
                "rows": answer.rows,
            }
        )

    def _load_shown(
        self, load: LoadState, measured: Measured | None, cache: PromptCacheState | None
    ) -> dict[str, Any]:
        """A load as state has it, with the rate that only the history knows."""
        return _load(load, measured, cache) | {"output_tokens_per_s": self._history.rate(load.id)}

    async def _show_requests(self, request: web.Request) -> web.Response:
        try:
            page = Page.read({name: request.query.getall(name) for name in request.query})
        except BadQuestion as problem:
            return error(400, sentence(str(problem)))
        records, older = self._history.page(page)
        return web.json_response({"requests": [asdict(one) for one in records], "next": older})

    def _engine_versions(self) -> list[dict[str, Any]]:
        known = self._loads.versions()

        def missing(name: str) -> str | None:
            if name not in known:
                return "asking"
            return "not_said" if known[name] is None else None

        return [
            {
                "name": name,
                "version": known.get(name),
                "version_missing": missing(name),
                "blocked_options_from": {
                    "version": engine.blocked_options_from.version,
                    "commit": engine.blocked_options_from.commit,
                    "date": engine.blocked_options_from.date,
                },
            }
            for name, engine in self._entries.checked.config.engines.items()
        ]

    def _catalog_state(self) -> dict[str, Any] | None:
        if self._catalog is None:
            return None
        inventory = self._entries.checked.inventory
        status = self._catalog.status
        return {
            "answers": status.answers,
            "problem": status.problem,
            "inventory_at": inventory.generated_at if inventory is not None else None,
        }

    async def _load_model(self, request: web.Request) -> web.Response:
        """The answer does not wait for the load: state shows how it goes on."""
        try:
            name = await self._name_in(request, "load")
        except ConfigError as problem:
            return _invalid_body("Not loaded", problem)
        measured = await self._loads.measure()  # first: nothing may come between the rest
        try:
            load_id, is_new = self._loads.load(name)
        except RequestRefused as problem:
            return _refused(request, problem)
        load = self._find(load_id)
        assert load is not None
        cache = await self._loads.prompt_cache(load_id)  # `load` is taken already
        return web.json_response(
            self._load_shown(load, measured.loads.get(load_id), cache),
            status=202 if is_new else 200,
        )

    async def _name_in(self, request: web.Request, command: str) -> str:
        """The name that a command is for. Raises ConfigError."""
        name = parse(await request.read(), _NameCommand, command).model
        checked = self._entries.checked
        if name in checked.names or name in checked.rejected:
            request[REQUEST].name = name
        return name

    def _by_hand(self, action: Callable[[str], None]) -> Handler:
        async def handle(request: web.Request) -> web.Response:
            """A busy load is drained first, so the answer does not wait for it: state shows it."""
            load_id = request.match_info["load_id"]
            measured = await self._loads.measure()  # first: nothing may come between the rest
            before = self._find(load_id)
            if before is None:
                return error(404, "There is no load with this id.", code="load_not_found")
            try:
                action(load_id)
            except NotPossible as problem:
                return error(409, sentence(str(problem)), code="not_possible")
            after = self._find(load_id)
            if after is None:  # a load that was taken back, and that nothing else needs
                return web.json_response(self._load_shown(before, None, None))
            cache = await self._loads.prompt_cache(load_id)
            return web.json_response(
                self._load_shown(after, measured.loads.get(load_id), cache), status=202
            )

        return handle

    def _find(self, load_id: str) -> LoadState | None:
        return next((load for load in self._loads.state().loads if load.id == load_id), None)

    async def _stop_request(self, request: web.Request) -> web.Response:
        """The answer does not wait for its engine, which may go on: state shows it."""
        request_id = request.match_info["request_id"]
        if self._find_request(request_id) is None:
            message = "There is no running request with this id. It may have ended."
            return error(404, message, code="request_not_found")
        try:
            self._loads.stop_request(request_id)
        except NotPossible as problem:
            return error(409, sentence(str(problem)), code="not_possible")
        asked = self._find_request(request_id)
        assert asked is not None  # its handler has not run since
        return web.json_response(_request(asked), status=202)

    def _find_request(self, request_id: str) -> RequestState | None:
        running = (one for load in self._loads.state().loads for one in load.running_requests)
        return next((one for one in running if one.id == request_id), None)

    async def _measure(self, request: web.Request) -> web.Response:
        """The answer does not wait for the measurement: state shows it, and later its result."""
        try:
            name = await self._name_in(request, "measurement")
        except ConfigError as problem:
            return _invalid_body("Not measured", problem)
        try:
            return web.json_response(_running(self._speeds.start(name)), status=202)
        except RequestRefused as problem:
            return _refused(request, problem)
        except NotForChat as problem:
            return error(400, sentence(str(problem)), code="wrong_task")
        except AlreadyMeasuring as problem:
            return error(409, sentence(str(problem)), code="already_measuring")
        except CannotMeasure as problem:
            return error(409, sentence(str(problem)), code="not_possible")

    async def _cancel_measurement(self, request: web.Request) -> web.Response:
        """The answer does not wait for its end, which comes in a moment."""
        try:
            running = self._speeds.cancel(request.match_info["measurement_id"])
        except NotRunning:
            message = "There is no running measurement with this id. It may have ended."
            return error(404, message, code="measurement_not_found")
        return web.json_response(_running(running), status=202)

    # The reservation of the host. Its id is a secret, so it is in one answer only.

    async def _reserve(self, request: web.Request) -> web.Response:
        try:
            asked = parse(await request.read(), _NewReservation, "reservation")
        except ConfigError as problem:
            return _invalid_body("Not reserved", problem)
        try:
            reservation = self._loads.reserve(asked.holder, asked.seconds)
        except AlreadyReserved as problem:
            there = self._reservation(problem.reservation)
            return error_with(409, sentence(str(problem)), "host_reserved", reservation=there)
        except RequestRefused as problem:
            return refusal(problem)
        said = {"id": reservation.id} | self._reservation(reservation)
        return web.json_response(said, status=201)

    async def _renew_reservation(self, request: web.Request) -> web.Response:
        try:
            asked = parse(await request.read(), _Renewal, "reservation")
        except ConfigError as problem:
            return _invalid_body("Not renewed", problem)
        try:
            reservation = self._loads.renew_reservation(
                request.match_info["reservation_id"], asked.seconds
            )
        except NoReservation:
            return _no_reservation()
        return web.json_response(self._reservation(reservation))

    async def _end_reservation(self, request: web.Request) -> web.Response:
        """With the id for its holder, and without one for the user."""
        try:
            ended = self._loads.end_reservation(request.match_info.get("reservation_id"))
        except NoReservation:
            return _no_reservation()
        return web.json_response(self._reservation(ended))

    def _reservation(self, reservation: Reservation) -> dict[str, Any]:
        return {
            "for": reservation.holder,
            "until": reservation.until_at.isoformat(timespec="seconds"),
            "seconds_left": self._loads.seconds_left(reservation),
        }

    # Models, model defaults and workloads.

    async def _show_entries(self, request: web.Request) -> web.Response:
        await self._entries.refresh()
        return web.json_response(self._all_entries())

    def _all_entries(self) -> dict[str, Any]:
        checked = self._entries.checked
        file = checked.file
        switches = switching(checked)
        hidden = file.workloads  # A name that is both means the workload.
        return {
            "version": self._entries.version,
            "models": {
                alias: _model(model)
                | {
                    "engine_by_default": _engine_by_default(checked, model),
                    "reasons": checked.reasons("models", alias),
                    "served": None if alias in hidden else _served(checked.names.get(alias)),
                }
                for alias, model in checked.models.items()
            },
            "model_defaults": {
                alias: written(default) | {"reasons": checked.reasons("model_defaults", alias)}
                for alias, default in file.model_defaults.items()
            },
            "workloads": {
                name: written(workload)
                | {
                    "reasons": checked.reasons("workloads", name),
                    "served": _served(checked.names.get(name)),
                    "switches_with": switches.get(name, []),
                }
                for name, workload in file.workloads.items()
            },
            "problems": self._entries.problems,
        }

    def _save(self, section: Section, form: type[Entry]) -> Handler:
        async def handle(request: web.Request) -> web.Response:
            name = request.match_info["name"]
            try:
                _NAME.validate_python(name)
            except ValidationError:
                message = (
                    "A name has up to 128 letters, digits, . _ : / @ and -, and starts with a "
                    "letter or digit."
                )
                return error_with(400, message, "invalid_entry", reasons=[message])
            try:
                entry = parse(await request.read(), form, name)
            except ConfigError as problem:
                return _invalid(problem)
            return await self._change(
                request, lambda *given: self._entries.save(section, name, entry, *given)
            )

        return handle

    def _delete(self, section: Section) -> Handler:
        async def handle(request: web.Request) -> web.Response:
            name = request.match_info["name"]
            return await self._change(
                request, lambda *given: self._entries.delete(section, name, *given)
            )

        return handle

    async def _export(self, request: web.Request) -> web.Response:
        headers = {"Content-Disposition": 'attachment; filename="berth-export.json"'}
        return web.json_response(written(self._entries.checked.file), headers=headers)

    async def _import(self, request: web.Request) -> web.Response:
        try:
            file = parse(await request.read(), WorkloadsFile, "import")
        except ConfigError as problem:
            return _invalid(problem)
        return await self._change(request, lambda *given: self._entries.replace(file, *given))

    # The settings that Berth keeps itself.

    def _settings(self) -> dict[str, Any]:
        checked = self._entries.checked
        now = checked.all_settings.model_dump(mode="json", exclude={"version"})
        if settings.has_no_budget(checked.config, checked.bad_settings):
            now["memory"] = None
        provider = None
        if (given := checked.config.openid_connect) is not None:
            provider = given.model_dump(mode="json", exclude={"client_secret_file"})
        return {
            "version": self._entries.settings_version,
            "settings": now,
            # What the host config has goes before the same in `settings`. Without the path.
            "from_host_config": {"openid_connect": provider},
            "after_restart": [*settings.waits_for_a_restart(checked.config, checked.all_settings)],
            "on_trial": client_side.shown(self._entries.clients),
            "problems": [str(one) for one in checked.setting_problems()],
            # Never the paths, and of a custom option never the value: it may be a key.
            "programs": [
                {"name": name, "type": one.type, "found": shutil.which(one.words[0]) is not None}
                for name, one in checked.config.programs.items()
            ],
            "custom_options": {
                section: {
                    name: sorted(given) for name, given in getattr(checked.custom, section).items()
                }
                for section in type(checked.custom).model_fields
            },
        }

    async def _show_settings(self, request: web.Request) -> web.Response:
        return web.json_response(self._settings())

    async def _save_settings(self, request: web.Request) -> web.Response:
        try:
            new = parse(await request.read(), settings.Settings, "settings")
        except ConfigError as problem:
            return _invalid(problem)
        # An export from before Berth kept these must not take it off the network.
        now = self._entries.checked.all_settings
        left_out = {"usage_keep_days", "openid_connect", *settings.ADDRESSES} - new.model_fields_set
        new = new.model_copy(update={name: getattr(now, name) for name in left_out})
        return await self._change(
            request,
            lambda *given: self._entries.save_settings(new, *given),
            answer=self._settings,
            stale=lambda: {"settings": self._settings()},
        )

    async def _keep_addresses(self, request: web.Request) -> web.Response:
        """For a page that is signed in already, and for the key: without the UI nobody can sign
        in."""
        clients = self._entries.clients
        if clients is None or clients.until is None:
            return error(409, "No new addresses are on trial.", code="nothing_on_trial")
        with_key = self._keys_given(request)
        if not clients.reached_by(request, browser=not with_key):
            message = "This did not come by the new addresses. Send it again by them."
            return error(409, message, code="not_reached_by_them")
        try:
            await self._entries.keep_addresses(clients.trial)
        except OSError as problem:
            return _not_written(problem)
        return web.json_response(self._settings())

    @staticmethod
    def _keys_given(request: web.Request) -> bool:
        return (request.headers.get("Authorization") or "").lower().startswith("bearer")

    async def _export_settings(self, request: web.Request) -> web.Response:
        checked = self._entries.checked
        if checked.bad_settings:
            message = "Some settings cannot be used, so there is nothing whole to export."
            reasons = [str(one) for one in checked.setting_problems()]
            return error_with(409, message, "settings_unusable", reasons=reasons)
        headers = {"Content-Disposition": 'attachment; filename="berth-settings.json"'}
        return web.json_response(checked.all_settings.model_dump(mode="json"), headers=headers)

    # Keys. No answer has one.

    def _all_keys(self) -> dict[str, Any]:
        checked = self._entries.checked
        return self._entries.keys.shown(checked.config, checked.sign_in)

    async def _show_keys(self, request: web.Request) -> web.Response:
        return web.json_response(self._all_keys())

    async def _add_client_key(self, request: web.Request) -> web.Response:
        async def edit(new: _NewClientKey, version: str) -> None:
            await self._entries.keys.add_client(new.key, new.client, version)

        return await self._change_keys(request, edit, _NewClientKey)

    async def _change_client_key(self, request: web.Request) -> web.Response:
        async def edit(new: _ChangedClientKey, version: str) -> None:
            key_id = request.match_info["id"]
            await self._entries.keys.change_client(key_id, new.key, new.client, version)

        return await self._change_keys(request, edit, _ChangedClientKey)

    async def _remove_client_key(self, request: web.Request) -> web.Response:
        async def edit(_: None, version: str) -> None:
            await self._entries.keys.remove_client(request.match_info["id"], version)

        return await self._change_keys(request, edit)

    async def _set_sign_in_secret(self, request: web.Request) -> web.Response:
        async def edit(new: _NewKey, version: str) -> None:
            await self._entries.keys.set_sign_in_secret(new.key, version)

        return await self._change_keys(request, edit, _NewKey)

    async def _remove_sign_in_secret(self, request: web.Request) -> web.Response:
        async def edit(_: None, version: str) -> None:
            await self._entries.keys.set_sign_in_secret(None, version)

        return await self._change_keys(request, edit)

    async def _set_catalog_key(self, request: web.Request) -> web.Response:
        async def edit(new: _NewKey, version: str) -> None:
            await self._entries.keys.set_catalog(new.key, version)
            if self._catalog is not None:
                self._catalog.ask()

        return await self._change_keys(request, edit, _NewKey)

    async def _remove_catalog_key(self, request: web.Request) -> web.Response:
        async def edit(_: None, version: str) -> None:
            await self._entries.keys.set_catalog(None, version)

        return await self._change_keys(request, edit)

    async def _set_engine_key(self, request: web.Request) -> web.Response:
        async def edit(new: _NewKey, version: str) -> None:
            await self._engine_key(request, new.key, version)

        return await self._change_keys(request, edit, _NewKey)

    async def _remove_engine_key(self, request: web.Request) -> web.Response:
        async def edit(_: None, version: str) -> None:
            await self._engine_key(request, None, version)

        return await self._change_keys(request, edit)

    async def _engine_key(self, request: web.Request, key: str | None, version: str) -> None:
        config = self._entries.checked.config
        await self._entries.keys.set_engine(request.match_info["name"], key, version, config)

    async def _change_keys(
        self,
        request: web.Request,
        edit: Callable[[Any, str], Awaitable[None]],
        form: type[Strict] | None = None,
    ) -> web.Response:
        """Without a `form` the request has no body to read."""
        version = request.query.get("version")
        if not version:
            return _version_required()
        try:
            new = parse(await request.read(), form, "key", names=_KEY_FIELDS) if form else None
            await edit(new, version)
        except ConfigError as problem:
            return _invalid(_at_client(problem))
        except StaleKeys:
            message = "A key was changed since the version this edit is based on."
            return error_with(409, message, "stale_version", keys=self._all_keys())
        except NoSuchKey:
            return error(404, "There is no such key.", code="key_not_found")
        except KeyRefused as problem:
            message = f"Not saved: {problem}."
            return error_with(400, message, "invalid_key", reasons=[str(problem)])
        except OSError as problem:
            return _not_written(problem)
        return web.json_response(self._all_keys())

    async def _change(
        self,
        request: web.Request,
        edit: Callable[[str, bool], Awaitable[None]],
        answer: Callable[[], dict[str, Any]] | None = None,
        stale: Callable[[], dict[str, Any]] | None = None,
    ) -> web.Response:
        """Every edit answers with all of what it is an edit of, as it is after it: without
        `answer` that is the entries."""
        answer = answer or self._all_entries
        stale = stale or (lambda: {"entries": self._all_entries()})
        version = request.query.get("version")
        if not version:
            return _version_required()
        try:
            await edit(version, request.query.get("confirm") == "true")
        except Stale:
            message = "Something was edited since the version this edit is based on."
            return error_with(409, message, "stale_version", **stale())
        except NoSuchEntry:
            return error(404, "There is no entry with this name.", code="entry_not_found")
        except FromCatalog:
            return _models_are_the_catalogs()
        except CannotServe as problem:
            message = f"Not saved: {problem}."
            return error_with(422, message, "cannot_be_served", reasons=problem.reasons)
        except NeedsConfirming as question:
            return error_with(
                409,
                "Not saved yet: this affects other entries. Send it again with &confirm=true.",
                "confirm_needed",
                unavailable=question.unavailable,
                switches_with=question.switches_with,
                replaces=question.replaces,
            )
        except OSError as problem:
            return _not_written(problem)
        return web.json_response(answer())

    async def _show_context(self, request: web.Request) -> web.Response:
        """What an entry would get, for a form that is not saved yet."""
        try:
            asked = parse(await request.read(), _ContextQuestion, "question")
        except ConfigError as problem:
            return _invalid_body("Not looked at", problem)
        entry = (
            ModelDefault(engine=asked.engine, profile=asked.profile)
            if asked.workload is None
            else Workload(alias=asked.alias, engine=asked.engine, profile=asked.profile)
        )
        checked = self._entries.checked
        served, reasons = await asyncio.to_thread(
            try_context, checked, asked.workload, entry, asked.alias
        )
        return web.json_response(
            {
                "engine": served.engine if served is not None else None,
                "context_length": served.profile.context_length if served is not None else None,
                "context": _context(served),
                "reasons": reasons,
            }
        )

    async def _list_files(self, request: web.Request) -> web.Response:
        """One folder at a time, so that a large tree is never read as a whole."""
        if self._entries.checked.from_catalog:
            return _models_are_the_catalogs()
        folder = request.query.get("folder")
        if folder is not None and ("\0" in folder or not Path(folder).is_absolute()):
            return error(400, "The folder must be an absolute path.", code="invalid_folder")

        def look() -> list[dict[str, Any]]:
            folders = ModelFolders(self._entries.checked.config.models.folders)
            return [
                {
                    "name": found.path.name,
                    "path": str(found.path),
                    "kind": found.kind,
                    "size_bytes": found.size,
                }
                for found in folders.contents(Path(folder) if folder is not None else None)
            ]

        try:
            return web.json_response({"folder": folder, "contents": await asyncio.to_thread(look)})
        except FileProblem as problem:
            return error(400, sentence(str(problem)), code="invalid_folder")


def _engine_types() -> dict[str, dict[str, Any]]:
    """What a form for an engine has to know of each type."""
    return {
        name: {
            "kind": form.kind,
            "formats": form.known_formats,
            "tasks": None if "tasks" in form.model_fields else form.tasks,  # type: ignore[attr-defined]
            "profile_settings": form.known_settings,
            "settings": [one for one in form.model_fields if one != "type"],
            "support_options": [asdict(one) for one in form.support.options]
            if form.support
            else [],
            "support_notes": form.support.notes if form.support else "",
        }
        for name, form in STORED_ENGINES.items()
    }


def cross_site() -> web.Response:
    message = (
        "The request does not come from Berth's own page. When this is that page, the address it "
        "was opened at is not public_url in the settings, or Berth does not know the proxy "
        "before it (trusted_proxies)."
    )
    return error(403, message, code="cross_site")


def _models_are_the_catalogs() -> web.Response:
    message = "The models come from the catalog, so none is registered or removed here."
    return error(409, message, code="models_from_catalog")


def _refused(request: web.Request, problem: RequestRefused) -> web.Response:
    if not isinstance(problem, UnknownName):  # which quotes the name
        request[REQUEST].reason = str(problem)
    return refusal(problem)


def _invalid(problem: ConfigError) -> web.Response:
    reasons = [str(one) for one in problem.problems]
    return error_with(400, f"Not saved: {'; '.join(reasons)}.", "invalid_entry", reasons=reasons)


def _at_client(problem: ConfigError) -> ConfigError:
    """Names the client of a key as the Keys page does, and not as a part of the key."""
    return ConfigError(
        Problem("Client", one.reason) if one.where == place("key", "client") else one
        for one in problem.problems
    )


def _invalid_body(result: str, problem: ConfigError) -> web.Response:
    reasons = [str(one) for one in problem.problems]
    return error_with(400, f"{result}: {'; '.join(reasons)}.", "invalid_body", reasons=reasons)


def _version_required() -> web.Response:
    message = "Say which version the edit is based on: ?version=, from what it changes."
    return error(400, message, code="version_required")


def _not_written(problem: OSError) -> web.Response:
    message = f"Not saved: the file cannot be written: {problem.strerror}."
    return error(500, message, SERVER, "not_saved")


def _no_reservation() -> web.Response:
    message = "There is no such reservation of the host. It may be over."
    return error(404, message, code="reservation_not_found")


def _model(model: RegisteredModel | CatalogModel) -> dict[str, Any]:
    """A registered model as it is in the file, and one of the catalog's without its paths: they
    are where the files were, and prepare says where they are."""
    if isinstance(model, RegisteredModel):
        return written(model)
    return {
        "format": model.format,
        "revision": model.revision,
        "size_bytes": model.bytes,
        "on_demand_bytes": model.on_demand_bytes,
        "context_length": model.context_length,
        "context_bytes_per_token": model.context_bytes_per_token,
        "on_serving_tier": model.on_serving_tier,
        "engines": model.engines,
        "suggested_engines": model.suggested_engines,
        "incompatible_engines": model.incompatible_engines,
        "dependencies": {
            one.role: {
                "alias": one.alias,
                "revision": one.revision,
                "size_bytes": one.bytes,
                "on_demand_bytes": one.on_demand_bytes,
            }
            for one in model.dependencies
        },
        "drafts": {
            draft.alias: {
                "revision": draft.revision,
                "size_bytes": draft.bytes,
                "on_demand_bytes": draft.on_demand_bytes,
                "context_bytes_per_token": draft.context_bytes_per_token,
                "on_serving_tier": draft.on_serving_tier,
                "engines": draft.engines,
                "incompatible_engines": draft.incompatible_engines,
            }
            for draft in model.drafts
        },
    }


def _engine_by_default(
    checked: Checked, model: RegisteredModel | CatalogModel
) -> dict[str, dict[str, str] | None]:
    return {
        task: {"engine": chosen[0], "engine_from": chosen[1]} if chosen is not None else None
        for task, chosen in engines_by_default(checked, model).items()
    }


class _ContextQuestion(Strict):
    alias: Name
    workload: Name | None = None
    """Its name. Without one, the question is about the model default."""
    engine: Name | None = None
    profile: EngineProfile = EngineProfile()


def _context(resolved: Resolved | None) -> dict[str, Any] | None:
    return asdict(resolved.context) if resolved is not None and resolved.context else None


def _served(resolved: Resolved | None) -> dict[str, Any] | None:
    """What a name gets, with every default filled in."""
    if resolved is None:
        return None
    profile = resolved.profile
    return {
        "engine": resolved.engine,
        "engine_from": resolved.engine_from,
        "next_engine": resolved.next_engine,
        "task": profile.task,
        "context_length": profile.context_length,
        "context": _context(resolved),
        "parallel": profile.parallel,
        "drafting": profile.drafting,
        "draft": resolved.draft.alias if resolved.draft is not None else None,
        "gpu_layers": profile.gpu_layers,
        "idle_unload_s": profile.idle_unload_s,
        "resident": profile.resident,
        "keep_loaded": profile.keep_loaded,
        "prompt_cache": profile.prompt_cache,
        "options": {
            name: value for name, value in profile.options if name not in resolved.custom_options
        },
        "custom_options": resolved.custom_options,
        "size_bytes": resolved.size.size,
        "size_stated": resolved.size.stated,
        "on_demand_bytes": resolved.size.on_demand,
    }


def _measured_in(room: RoomState, state: State, measured: Measurements) -> int | None:
    """What this part of the budget really holds. None when any of it is not known."""
    if room.engine is not None:
        return measured.of_engine(room.engine).used
    whole = [measured.of_engine(most.engine).used for most in state.maxima]
    if None in whole:
        return None
    total = sum(used for used in whole if used is not None)
    for load in state.loads:
        if load.phase in NOT_IN_MEMORY or load.engine in state.engines:
            continue  # what is in a multi-model engine is in the number for its whole process
        if (one := measured.loads.get(load.id)) is None:
            return None
        total += one.size
    return total


def _load(
    load: LoadState, measured: Measured | None, cache: PromptCacheState | None
) -> dict[str, Any]:
    at, left = load.last_request_at, load.unloads_in_s
    return {
        "id": load.id,
        "names": load.names,
        "alias": load.alias,
        "engine": load.engine,
        "task": load.task,
        "draft": load.draft,
        "dependencies": dict(load.dependencies),
        "revisions": dict(load.revisions),
        "phase": load.reported,
        "preparing": {
            "done_bytes": load.preparation.done_bytes,
            "total_bytes": load.preparation.total_bytes,
            "problem": load.preparation.problem,
        }
        if load.preparation is not None
        else None,
        "waits_for": load.waits_for,
        "by_command": load.by_command,
        "times": {
            name: None if seconds is None else round(seconds, 3)
            for name, seconds in asdict(load.times).items()
        },
        "draining": load.draining,
        "outdated": load.outdated,
        "resident": load.resident,
        "keep_loaded": load.keep_loaded,
        "size_bytes": load.size,
        "context_bytes": load.context_size,
        "size_stated": load.size_stated,
        "measured": _measured(measured),
        "prompt_cache": asdict(cache) if cache is not None else None,
        "context_length": load.context_length,
        "context_cut_to": load.context_cut_to,
        "context_now": load.context_now,
        "in_flight": load.in_flight,
        "running_requests": [_request(one) for one in load.running_requests],
        "queued": load.queued,
        "last_request_at": _time(at) if at is not None else None,
        "unloads_in_s": round(left, 3) if left is not None else None,
    }


def _not_loaded(one: NotLoaded) -> dict[str, Any]:
    return {
        "names": one.names,
        "alias": one.alias,
        "engine": one.engine,
        "size_bytes": one.size,
        "size_stated": one.size_stated,
        "reason": one.reason,
    }


def _measured(one: Measured | None) -> dict[str, Any] | None:
    return {"bytes": one.size, "when": one.when} if one is not None else None


def _request(one: RequestState) -> dict[str, Any]:
    last = one.last_output_s
    return {
        "id": one.id,
        "name": one.name,
        "endpoint": one.endpoint,
        "age_s": round(one.age_s, 3),
        "last_output_s": round(last, 3) if last is not None else None,
        "client_left": one.client_left,
        "stopped": one.stopped,
        "measurement": one.measurement,
    }


def _running(one: Running) -> dict[str, Any]:
    return {"id": one.id, "name": one.name, "age_s": round(one.age_s, 3)}


def _result(one: Result) -> dict[str, Any]:
    speeds = one.speeds
    return {
        "name": one.name,
        "at": _time(one.at),
        "alias": one.alias,
        "engine": one.engine,
        "draft": one.draft,
        "context_length": one.context_length,
        "was_loaded": one.was_loaded,
        "loading_s": _digits(one.loading_s),
        "first_token_s": _digits(speeds.first_token_s),
        "prompt_tokens": speeds.prompt_tokens,
        "cached_tokens": speeds.cached_tokens,
        "prompt_tokens_per_s": _digits(speeds.prompt_tokens_per_s),
        "answer_tokens": speeds.answer_tokens,
        "answer_tokens_per_s": _digits(speeds.answer_tokens_per_s),
        "measured": _measured(one.measured),
        "size_bytes": one.size,
        "other_work": {"in_load": one.other_work.in_load, "on_host": one.other_work.on_host},
    }


def _failure(one: Failure) -> dict[str, Any]:
    return {"name": one.name, "at": _time(one.at), "reason": one.reason}


def _digits(value: float | None) -> float | None:
    """Four digits that count, so that a small value never becomes 0."""
    return None if value is None else float(f"{value:.4g}")


def _times(event: Event) -> dict[str, str]:
    return {"at": _time(event.at), "since": _time(event.since)}


def _time(at: datetime) -> str:
    return at.isoformat(timespec="seconds")
