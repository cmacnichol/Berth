"""An oMLX without models: the endpoints Berth uses, answering as its source says (v0.8.8, with the
differences of v0.8.5 noted in docs/design.md, "What oMLX does"). Tests change what it does."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

KEEPALIVE = (
    b'data: {"id":"c-1","object":"chat.completion.chunk","created":1,"model":"m",'
    b'"choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n'
)
ROLE = (
    b'data: {"id":"c-1","object":"chat.completion.chunk","created":1,"model":"m",'
    b'"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
)
"""Sent before the engine inside is asked, whatever keepalives are set to."""
TOKEN = b'data: {"id":"c-1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'


@dataclass
class Model:
    id: str
    path: str
    type: str = "llm"
    loaded: bool = False
    loading: bool = False
    failed: bool = False
    """It remembers a failed load, and refuses the model until a rescan."""
    pinned: bool = False
    active: int = 0
    last_access: float = 0

    @property
    def in_memory(self) -> bool:
        return self.loaded or self.loading


@dataclass
class FakeOmlx:
    key: str = "omlx-key"
    load_s: float = 0.02
    answer_s: float = 0
    activity_s: float = 0
    """How late its answer about what is in memory comes, which is then as old."""
    notices_s: float = 0.1
    """How long it goes on after its client has left. It looks every 2 s."""
    port: int = 0
    on_disk: dict[str, Model] = field(default_factory=dict)
    known: dict[str, Model] = field(default_factory=dict)
    broken: set[str] = field(default_factory=set)
    """Models whose load fails."""
    log: list[str] = field(default_factory=list)
    """Loads and unloads that happened, and rescans."""
    received: list[tuple[dict[str, Any], dict[str, str]]] = field(default_factory=list)
    asked: int = 0
    """How often it has been asked what is in memory."""
    most_active: int = 0
    most_loading: int = 0
    aborted: int = 0
    idle_timeout: int | None = None
    single_model_mode: bool = False
    guard_from: int | None = None
    go_on: asyncio.Event = field(default_factory=asyncio.Event)
    """While `hold` is set, an answer waits for this."""
    hold: bool = False
    _pool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def put(self, path: Any, model_type: str = "llm", *, found: bool = True) -> Model:
        """A model folder. With `found` off it was put there after the last scan."""
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        model = self.on_disk[name] = Model(name, str(path), model_type)
        if found:
            self.known[name] = model
        return model

    def in_memory(self) -> list[str]:
        return [model.id for model in self.known.values() if model.in_memory]

    @asynccontextmanager
    async def running(self) -> AsyncIterator["FakeOmlx"]:
        """One life of its process. The next one is on the same port, with nothing loaded."""
        app = web.Application(middlewares=[self._check_key])
        app.router.add_get("/v1/models/status", self._status)
        app.router.add_get("/admin/api/activity", self._activity)
        app.router.add_get("/admin/api/global-settings", self._settings)
        app.router.add_post("/admin/api/reload", self._reload)
        app.router.add_post("/admin/api/models/{id}/load", self._load)
        app.router.add_post("/admin/api/models/{id}/unload", self._unload)
        for path in ("chat/completions", "completions", "embeddings"):
            app.router.add_post(f"/v1/{path}", self._infer)
        runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=0.05)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.port).start()
        self.port = runner.addresses[0][1]
        try:
            yield self
        finally:
            self.go_on.set()
            await runner.cleanup()
            for task in self._tasks:
                task.cancel()
            for model in self.known.values():
                model.loaded = model.loading = False
                model.active = 0

    # The API.

    @web.middleware
    async def _check_key(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            return _detail(401, "Invalid API key")
        return await handler(request)

    async def _status(self, request: web.Request) -> web.Response:
        models: list[dict[str, Any]] = [
            {
                "id": model.id,
                "model_path": model.path,
                "loaded": model.loaded,
                "is_loading": model.loading,
                "model_type": model.type,
                "pinned": model.pinned,
            }
            for model in self.known.values()
        ]
        models.append({"id": "markitdown", "loaded": True, "virtual": True})
        return web.json_response({"models": models})

    async def _activity(self, request: web.Request) -> web.Response:
        models = []
        for model in self.known.values():
            if not model.in_memory:
                continue
            idle = None if not model.loaded else max(1e-6, time.time() - model.last_access)
            idle = 0.0 if model.active else idle
            timeout = self.idle_timeout is not None and idle is not None
            models.append(
                {
                    "id": model.id,
                    "is_loading": model.loading,
                    "pinned": model.pinned,
                    "active_requests": model.active,
                    "waiting_requests": 0,
                    "actual_size": 1_000 if model.loaded else 0,
                    "idle_seconds": idle,
                    "ttl_remaining_seconds": self.idle_timeout if timeout else None,
                }
            )
        # "enabled" is also true while the guard is off. Its limits are then 0.
        guard = {"enabled": True, "soft_bytes": self.guard_from or 0}
        answer = {"active_models": {"models": models, "memory_pressure": guard}}
        self.asked += 1
        await asyncio.sleep(self.activity_s)
        return web.json_response(answer)

    async def _settings(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "idle_timeout": {"idle_timeout_seconds": self.idle_timeout},
                "model": {"single_model_mode": self.single_model_mode, "model_dirs": ["/private"]},
                "auth": {"sub_keys": [{"key": "a-sub-key"}]},
            }
        )

    async def _reload(self, request: web.Request) -> web.Response:
        self.log.append("rescan")
        for model in self.known.values():
            if model.loaded:
                self._drop(model)
            model.failed = False
        self.known = dict(self.on_disk)
        return web.json_response({"status": "ok"})

    async def _load(self, request: web.Request) -> web.Response:
        model = self.known.get(request.match_info["id"])
        if model is None:
            return _detail(404, "Model not found")
        if model.loaded:
            return web.json_response({"status": "ok"})
        if model.loading:
            return _detail(409, "Model is already loading")
        return await self._get(model) or web.json_response({"status": "ok"})

    async def _unload(self, request: web.Request) -> web.Response:
        model = self.known.get(request.match_info["id"])
        if model is None:
            return _detail(404, "Model not found")
        if not model.loaded:
            return _detail(400, "Model not loaded")  # also while it is loading
        if model.active:
            self.aborted += model.active
            self.log.append(f"abort {model.id}")
            return _detail(202, "Aborting active requests")
        self._drop(model)
        return web.json_response({"status": "ok"})

    async def _infer(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        model = self.known.get(body["model"])
        if model is None:
            return _detail(404, "Model not found")
        if not model.loaded:
            self.log.append(f"self-load {model.id}")  # Berth must never cause this
            if (problem := await self._get(model)) is not None:
                return problem
        self.received.append((body, dict(request.headers)))
        model.active += 1
        self.most_active = max(self.most_active, model.active)
        goes_on_s = 0.0
        try:
            if body.get("stream"):
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                await response.write(KEEPALIVE)
                if request.path == "/v1/chat/completions":
                    await response.write(ROLE)
                await self._work()
                await response.write(TOKEN + b"data: [DONE]\n\n")
                return response
            await self._work()
            return web.json_response({"model": model.id, "path": request.path})
        except asyncio.CancelledError:
            goes_on_s = self.notices_s
            raise
        finally:
            self._in_background(self._end(model, goes_on_s))

    # What happens inside.

    def _in_background(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _end(self, model: Model, after_s: float) -> None:
        await asyncio.sleep(after_s)
        model.active -= 1
        model.last_access = time.time()

    async def _work(self) -> None:
        await asyncio.sleep(self.answer_s)
        if self.hold:
            await self.go_on.wait()

    async def _get(self, model: Model) -> web.Response | None:
        """Load it in a task of its own, because a caller that leaves does not stop a load."""
        if model.failed:
            return _detail(409, f"Model unavailable: {model.path}")
        await asyncio.shield(self._in_background(self._bring_in(model)))
        return None if model.loaded else _detail(500, f"cannot read {model.path}")

    async def _bring_in(self, model: Model) -> None:
        async with self._pool_lock:
            if model.loaded:
                return
            model.loading = True
            self.most_loading = max(
                self.most_loading, sum(one.loading for one in self.known.values())
            )
            try:
                await asyncio.sleep(self.load_s)
                if model.id in self.broken:
                    model.failed = True
                    return
                model.loaded, model.last_access = True, time.time()
                self.log.append(f"load {model.id}")
            finally:
                model.loading = False

    def _drop(self, model: Model) -> None:
        model.loaded = False
        self.log.append(f"unload {model.id}")

    # Something other than Berth.

    async def load_from_outside(self, name: str) -> None:
        await self._bring_in(self.known[name])

    def unload_from_outside(self, name: str) -> None:
        self._drop(self.known[name])


def _detail(status: int, text: str) -> web.Response:
    return web.Response(
        status=status, text=json.dumps({"detail": text}), content_type="application/json"
    )
