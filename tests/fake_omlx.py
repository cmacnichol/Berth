"""An oMLX without models: the endpoints Berth uses, answering as its source says (v0.8.8, with the
differences of v0.8.5 noted in docs/design.md, "What oMLX does"). Its profiles do what a real v0.8.9
was seen to do. Tests change what it does."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fake_chat
import fake_speech
from aiohttp import web
from mlx_serve_form import read_form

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

TRANSCRIBE = "/v1/audio/transcriptions"
ENGINE_TYPES = {"llm": "batched", "audio_tts": "audio_tts", "audio_stt": "stt"}
ENGINE_TYPES |= {name: name for name in ("vlm", "embedding", "reranker")}
DFLASH_MODELS = {
    ("batched", "qwen3"),
    ("batched", "qwen3_5"),
    ("vlm", "qwen3_5"),
    ("vlm", "gemma4"),
    ("vlm", "glm5_next"),
}
"""Some of the engine and model types it can use a DFlash draft with."""
ONLY_AS_VISION = {"glm5_next"}
"""Some of the model types it cannot run as text instead."""
SETTINGS: dict[str, Any] = {
    "is_pinned": False,
    "external_engine": None,
    "turboquant_kv_enabled": False,
    "turboquant_kv_scheme": "turboquant",
    "turboquant_kv_bits": 4,
    "turboquant_skip_last": True,
    "specprefill_enabled": False,
    "specprefill_draft_model": None,
    "dflash_enabled": False,
    "dflash_draft_model": None,
    "mtp_enabled": False,
    "vlm_mtp_enabled": False,
    "vlm_mtp_draft_model": None,
    "active_profile_name": None,
    "qwen4_ple_ssd_offload": False,
}
"""Some of what it saves for each model, with the defaults. It shows them all once one is saved."""
FOR_THE_PROMPT: dict[str, Any] = {
    "enable_thinking": None,
    "preserve_thinking": None,
    "thinking_budget_enabled": False,
    "thinking_budget_tokens": None,
    "reasoning_parser": None,
    "cache_reasoning_output": None,
    "max_tool_result_tokens": None,
    "chat_template_kwargs": None,
    "forced_ct_kwargs": None,
    "guided_grammar_enabled": False,
    "guided_grammar": None,
}
"""Those that it looks up before it prepares the prompt of a request."""
FOR_THE_ANSWER: dict[str, Any] = {
    "temperature": None,
    "top_p": None,
    "top_k": None,
    "min_p": None,
    "repetition_penalty": None,
    "presence_penalty": None,
    "force_sampling": False,
    "max_tokens": None,
    "max_context_window": None,
}
"""Those that it looks up after that, by the name in the request again."""
FOR_A_REQUEST = FOR_THE_PROMPT | FOR_THE_ANSWER
"""All that it takes from a profile for a request. Any other in a profile is for the load."""
SETTINGS |= FOR_A_REQUEST
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


@dataclass
class Model:
    id: str
    path: str
    type: str = "llm"
    loaded: bool = False
    loading: bool = False
    failed: bool = False
    """It remembers a failed load, and refuses the model until a rescan, or until a setting it uses
    at the load is changed. Both the load that fails and those it refuses get a `409`."""
    pinned: bool = False
    active: int = 0
    takes: Any = 1_000
    """The size it gives for the model once it is loaded."""
    last_access: float = 0
    config_type: str = "qwen3"
    dflash_draft: bool = False
    settings: dict[str, Any] | None = None
    drafter_error: str | None = None
    vision_fails: bool = False
    """It does not start as a vision model, but does as text."""
    found_as: str = ""
    """Its type by its files. A rescan gives it back."""
    drafts_with: str | None = None
    """The draft it really uses, which it says only in its log."""
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    """By name, as it gives them. They outlive its process."""
    loaded_with: dict[str, Any] = field(default_factory=dict)
    """The settings for the load that it has in memory."""

    @property
    def engine_type(self) -> str:
        return ENGINE_TYPES.get(self.type, "batched")

    @property
    def helper(self) -> bool:
        return self.dflash_draft or self.config_type.endswith(("_assistant", "_mtp"))

    @property
    def draft(self) -> tuple[str, str] | None:
        """The kind and path of the draft its settings ask for."""
        now = self.settings or {}
        for kind in ("dflash", "vlm_mtp"):
            if now.get(f"{kind}_enabled") and now.get(f"{kind}_draft_model"):
                return kind, now[f"{kind}_draft_model"]
        return None

    def for_load(self, profile: dict[str, Any]) -> dict[str, Any]:
        now = (self.settings or SETTINGS) | profile
        return {n: v for n, v in now.items() if n not in (*FOR_A_REQUEST, "active_profile_name")}

    def set(self, **settings: Any) -> None:
        """By hand, on oMLX's own page, while the model is not in memory."""
        self.settings = (self.settings or dict(SETTINGS)) | settings

    @property
    def in_memory(self) -> bool:
        return self.loaded or self.loading


@dataclass
class FakeOmlx:
    key: str = "omlx-key"
    load_s: float = 0.02
    answer_s: float = 0
    speeds: str = fake_chat.SPEEDS
    """For a client that asks for the number of tokens, in place of `answer_s`."""
    activity_s: float = 0
    """How late its answer about what is in memory comes, which is then as old."""
    activity_is: tuple[int, str] | None = None
    """While set, the status and body of that answer instead of its own."""
    notices_s: float = 0.1
    """How long it goes on after its client has left. It looks every 2 s."""
    port: int = 0
    version: Any = "0.8.9"
    version_s: float = 0
    """How long it takes to say that."""
    version_status: int = 200
    takes: Any = 5_000
    """The size it gives for its whole process."""
    on_disk: dict[str, Model] = field(default_factory=dict)
    known: dict[str, Model] = field(default_factory=dict)
    broken: set[str] = field(default_factory=set)
    """Models whose load fails, also as a draft."""
    fails_unremembered: bool = False
    """Such a load gets a `500` then, and the next one is tried."""
    lost_config: set[str] = field(default_factory=set)
    """Model folders whose `config.json` has gone since the last scan, such as a link that leads to
    nothing. Its list then fails for every model, and a scan leaves these folders out."""
    list_fails: bool = False
    """Its list fails for a reason that a scan does not help with."""
    list_s: float = 0
    lists_asked: int = 0
    reload_s: float = 0
    tells_draft_failed: bool = True
    """Off for a version before 0.8.8."""
    before_load: Callable[[Model], None] | None = None
    """Something that happens between Berth's settings and its load."""
    written: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    """Each change of a model's settings, and whether it was in memory then."""
    log: list[str] = field(default_factory=list)
    """Loads and unloads that happened, and rescans."""
    received: list[tuple[dict[str, Any], dict[str, str]]] = field(default_factory=list)
    recordings: list[tuple[bytes, str]] = field(default_factory=list)
    """Each form with a recording, and its content type."""
    names_model: bool = False
    """While set, an answer to a recording has the model's name. The real one has none."""
    used: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    """The model that answered each of these, and the settings for the answer that were not its
    defaults."""
    profile_calls: list[str] = field(default_factory=list)
    """Each question about profiles and each change of one."""
    profiles_fail: int | None = None
    """While set, the status with which it refuses to make one."""
    profiles_fail_late: bool = False
    """While set, it answers `500` when it has made one: its file cannot be written, and it goes on
    with what it has in memory."""
    profiles_unclear: bool = False
    """While set, its list of them is no JSON."""
    profile_s: float = 0
    """How long it takes to make one."""
    lacks: set[str] = field(default_factory=set)
    """Settings that it does not know, as an older version."""
    asked: int = 0
    """How often it has been asked what is in memory."""
    most_active: int = 0
    most_loading: int = 0
    aborted: int = 0
    silent: bool = False
    """While set, it answers nothing. It goes on running, with the models it has."""
    slow_to_unload: bool = False
    """While set, a model stays in memory, as after a client has left a very long prompt."""
    idle_timeout: int | None = None
    single_model_mode: bool = False
    model_fallback: Any = False
    """Whether the default model, which is the first one, answers for a name that it does not find.
    None leaves it out of its settings."""
    settings_status: int = 200
    settings_failures: int = 0
    """How often it still fails to show them, whatever that says."""
    guard_from: int | None = None
    pressure_level: Any = "ok"
    """What it says about how short of memory it is. None leaves the field out."""
    go_on: asyncio.Event = field(default_factory=asyncio.Event)
    """While `hold` is set, an answer waits for this."""
    hold: bool = False
    holds_prompt: bool = False
    """While set, a request waits for the same between its two looks for its settings."""
    _pool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def put(self, path: Any, model_type: str = "llm", *, found: bool = True, **more: Any) -> Model:
        """A model folder. With `found` off it was put there after the last scan."""
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        model = self.on_disk[name] = Model(name, str(path), model_type, **more)
        if found:
            self.known[name] = model
        return model

    def in_memory(self) -> list[str]:
        return [model.id for model in self.known.values() if model.in_memory]

    @asynccontextmanager
    async def running(self) -> AsyncIterator["FakeOmlx"]:
        """One life of its process. The next one is on the same port, with nothing loaded."""
        app = web.Application(middlewares=[self._check_key])
        app.router.add_get("/admin/api/models", self._list)
        app.router.add_put("/admin/api/models/{id}/settings", self._change)
        app.router.add_get("/admin/api/models/{id}/profiles", self._show_profiles)
        app.router.add_post("/admin/api/models/{id}/profiles", self._make_profile)
        app.router.add_put("/admin/api/models/{id}/profiles/{name}", self._change_profile)
        app.router.add_delete("/admin/api/models/{id}/profiles/{name}", self._delete_profile)
        app.router.add_get("/admin/api/activity", self._activity)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/admin/api/global-settings", self._settings)
        app.router.add_post("/admin/api/reload", self._reload)
        app.router.add_post("/admin/api/models/{id}/load", self._load)
        app.router.add_post("/admin/api/models/{id}/unload", self._unload)
        audio = ("audio/speech", "audio/transcriptions")
        for path in ("chat/completions", "completions", "embeddings", *audio):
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
                model.drafter_error = model.drafts_with = None
                model.active = 0

    # The API.

    @web.middleware
    async def _check_key(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if self.silent and request.transport is not None:
            request.transport.abort()
        if request.headers.get("Authorization") != f"Bearer {self.key}":
            return _detail(401, "Invalid API key")
        return await handler(request)

    async def _status(self, request: web.Request) -> web.Response:
        await asyncio.sleep(self.version_s)
        said = {"status": "ok", "version": self.version, "default_model": "/private/model"}
        return web.json_response(said, status=self.version_status)

    async def _list(self, request: web.Request) -> web.Response:
        self.lists_asked += 1
        await asyncio.sleep(self.list_s)
        if self.list_fails or self.lost_config & set(self.known):
            return _detail(500, "Internal server error")
        models: list[dict[str, Any]] = []
        for model in self.known.values():
            takes = (model.engine_type, model.config_type) in DFLASH_MODELS
            one = {
                "id": model.id,
                "model_path": model.path,
                "loaded": model.loaded,
                "is_loading": model.loading,
                "pinned": model.pinned,
                "is_helper": model.helper,
                "engine_type": model.engine_type,
                "model_type": model.type,
                "config_model_type": model.config_type,
                "distributed": False,
                "dflash_compatible": takes,
                "dflash_compatibility_reason": "" if takes else "DFlash supports Qwen3, ...",
            }
            if self.tells_draft_failed:
                one |= {"is_dflash_draft": model.dflash_draft, "drafter_error": model.drafter_error}
            if model.settings is not None:
                one["settings"] = {n: v for n, v in model.settings.items() if n not in self.lacks}
            one["exposed_profiles"] = [
                profile for profile in model.profiles.values() if profile["expose_as_model"]
            ]
            models.append(one)
        models.append(
            {
                "id": "markitdown",
                "model_path": "builtin://markitdown",
                "loaded": True,
                "is_loading": False,
                "engine_type": "markitdown",
                "model_type": "markitdown",
                "config_model_type": "markitdown",
                "dflash_compatible": False,
                "virtual": True,
            }
        )
        return web.json_response({"models": models})

    async def _change(self, request: web.Request) -> web.Response:
        """Only what is sent is changed. A draft that does not fit is refused only here."""
        model = self.known.get(request.match_info["id"])
        sent = await request.json()
        if any(name not in SETTINGS or name in self.lacks for name in sent):
            return _detail(422, "Extra inputs are not permitted")
        if model is None:
            return _detail(404, f"Model not found: {request.match_info['id']}")
        now = dict(model.settings or SETTINGS)
        for name, value in sent.items():
            if _is_wrong(name, value):
                return _detail(422, "Input should be a valid number")
            if name == "qwen4_ple_ssd_offload":  # and says 200
                value = bool(value) and model.config_type == "qwen4_exp"
            if name.endswith("_draft_model") or name == "max_tool_result_tokens":
                value = value or None
            now[name] = bool(value) if name.endswith("_enabled") else value
        if now["turboquant_kv_scheme"] == "affine4" and now["turboquant_kv_bits"] != 4:
            return _detail(422, "affine4 requires turboquant_kv_bits=4")
        diffusion = model.config_type == "diffusion"
        if diffusion:
            now |= {"dflash_enabled": False, "vlm_mtp_enabled": False, "mtp_enabled": False}
        if sent.get("dflash_enabled") and not diffusion:
            if (model.engine_type, model.config_type) not in DFLASH_MODELS:
                return _detail(400, "DFlash supports Qwen3, ...")
            if now["mtp_enabled"]:
                return _detail(400, "mtp_enabled and dflash_enabled cannot both be True")
        if sent.get("vlm_mtp_enabled") and not diffusion:
            if not now["vlm_mtp_draft_model"]:
                return _detail(400, "vlm_mtp_enabled requires vlm_mtp_draft_model")
            others = ("dflash", "specprefill", "mtp", "turboquant_kv")
            if any(now[f"{one}_enabled"] for one in others):
                return _detail(400, "choose one speculative-decoding path.")
        for kind in ("dflash", "vlm_mtp"):
            draft = now[f"{kind}_draft_model"]
            touched = {f"{kind}_enabled", f"{kind}_draft_model"} & set(sent)
            used = touched and now[f"{kind}_enabled"] and draft
            if used and not (Path(draft) / "config.json").is_file():
                return _detail(422, f"Draft model has no config.json: {draft}")

        if (applied := model.profiles.get(now["active_profile_name"])) is not None:
            if any(now[one] != value for one, value in applied["settings"].items()):
                now["active_profile_name"] = None
            else:  # it takes over all that is saved for the model
                applied["settings"] |= _kept(now | {"active_profile_name": None})
        saved, before = model.settings or SETTINGS, model.draft
        model.settings = now
        self.written.append((model.id, sent, model.in_memory))
        used_at_load = any("dflash" in one or "turboquant" in one for one in sent)
        kept = "turboquant_kv_enabled"
        if before != model.draft or saved[kept] != now[kept]:
            model.failed = False
        reload = model.loaded and (before != model.draft or used_at_load)
        unloaded = reload and not model.active
        if unloaded:
            self._drop(model)
        return web.json_response(
            {
                "success": True,
                "model_id": model.id,
                "settings": {name: value for name, value in now.items() if value is not None},
                "model_type": model.type,
                "engine_type": model.engine_type,
                "requires_reload": reload,
                "auto_unloaded": unloaded,
                "auto_reloaded": False,
                "reload_deferred": reload and not unloaded,
            }
        )

    async def _show_profiles(self, request: web.Request) -> web.Response:
        self.profile_calls.append("GET")
        if self.profiles_unclear:
            return web.Response(text="{", content_type="application/json")
        model = self.known.get(request.match_info["id"])
        if model is None:
            return _detail(404, "Model not found")
        return web.json_response({"profiles": list(model.profiles.values())})

    async def _make_profile(self, request: web.Request) -> web.Response:
        model = self.known.get(request.match_info["id"])
        sent = await request.json()
        self.profile_calls.append(f"POST {sent['name']}")
        await asyncio.sleep(self.profile_s)
        if self.profiles_fail is not None:
            return _detail(self.profiles_fail, "cannot save /private/profiles")
        # It says nothing about a setting that it does not know, and leaves it out.
        settings = self._known(sent["settings"])
        if any(_is_wrong(name, value) for name, value in settings.items()):
            return _detail(422, "Input should be a valid number")
        if model is None:
            return _detail(404, "Model not found")
        if not PROFILE_NAME.fullmatch(sent["name"]):
            return _detail(400, "Invalid profile name")
        if sent["name"] in model.profiles:
            return _detail(409, f"Profile '{sent['name']}' already exists")
        profile = self.make_profile(
            model.id,
            sent["name"],
            sent.get("api_name") or sent["name"],
            expose_as_model=sent.get("expose_as_model", False),
            **settings,
        )
        if self.profiles_fail_late:
            return _detail(500, "cannot save /private/profiles")
        return web.json_response({"profile": profile})

    async def _change_profile(self, request: web.Request) -> web.Response:
        """At once: no request sees it without its settings."""
        model, name = self.known.get(request.match_info["id"]), request.match_info["name"]
        sent = await request.json()
        self.profile_calls.append(f"PUT {name}")
        if self.profiles_fail is not None:
            return _detail(self.profiles_fail, "cannot save /private/profiles")
        settings = self._known(sent["settings"])
        if any(_is_wrong(name, value) for name, value in settings.items()):
            return _detail(422, "Input should be a valid number")
        if model is None or name not in model.profiles:
            return _detail(404, "Profile not found")
        profile = self.make_profile(
            model.id, name, sent["api_name"], expose_as_model=sent["expose_as_model"], **settings
        )
        return web.json_response({"profile": profile})

    def _known(self, settings: dict[str, Any]) -> dict[str, Any]:
        return {n: v for n, v in settings.items() if n in SETTINGS and n not in self.lacks}

    async def _delete_profile(self, request: web.Request) -> web.Response:
        model, name = self.known.get(request.match_info["id"]), request.match_info["name"]
        self.profile_calls.append(f"DELETE {name}")
        if model is None or name not in model.profiles:
            return _detail(404, "Profile not found")
        self.delete_profile(model.id, name)
        return web.json_response({"deleted": True, "name": name})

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
                    "actual_size": model.takes if model.loaded else 0,
                    "idle_seconds": idle,
                    "ttl_remaining_seconds": self.idle_timeout if timeout else None,
                }
            )
        # "enabled" is also true while the guard is off. Its limits are then 0.
        guard = {"enabled": True, "soft_bytes": self.guard_from or 0, "current_bytes": self.takes}
        if self.pressure_level is not None:
            guard["pressure_level"] = self.pressure_level
        answer = {"active_models": {"models": models, "memory_pressure": guard}}
        self.asked += 1
        await asyncio.sleep(self.activity_s)
        if self.activity_is is not None:
            status, text = self.activity_is
            return web.Response(status=status, text=text, content_type="application/json")
        return web.json_response(answer)

    async def _settings(self, request: web.Request) -> web.Response:
        if self.settings_failures > 0:
            self.settings_failures -= 1
            return _detail(500, "Server not initialized")
        if self.settings_status != 200:
            return _detail(self.settings_status, "Server not initialized")
        model = {"single_model_mode": self.single_model_mode, "model_dirs": ["/private"]}
        if self.model_fallback is not None:
            model["model_fallback"] = self.model_fallback
        return web.json_response(
            {
                "idle_timeout": {"idle_timeout_seconds": self.idle_timeout},
                "model": model,
                "auth": {"sub_keys": [{"key": "a-sub-key"}]},
            }
        )

    async def _reload(self, request: web.Request) -> web.Response:
        self.log.append("rescan")
        await asyncio.sleep(self.reload_s)
        for model in self.known.values():
            if model.loaded:
                self._drop(model)
            model.failed = False
            model.type = model.found_as or model.type
            model.found_as = ""
        self.known = {
            name: model for name, model in self.on_disk.items() if name not in self.lost_config
        }
        return web.json_response({"status": "ok"})

    async def _load(self, request: web.Request) -> web.Response:
        model = self.known.get(request.match_info["id"])
        if model is None:
            return _detail(404, "Model not found")
        if model.loaded:
            return web.json_response({"status": "ok"})
        if model.loading:
            return _detail(409, "Model is already loading")
        if self.before_load is not None:
            self.before_load(model)
        return await self._get(model) or web.json_response({"status": "ok"})

    async def _unload(self, request: web.Request) -> web.Response:
        model = self.known.get(request.match_info["id"])
        if model is None:
            return _detail(404, "Model not found")
        if not model.loaded:
            return _detail(400, "Model not loaded")  # also while it is loading
        if self.slow_to_unload:
            return _detail(202, "Aborting active requests")
        if model.active:
            self.aborted += model.active
            self.log.append(f"abort {model.id}")
            return _detail(202, "Aborting active requests")
        self._drop(model)
        return web.json_response({"status": "ok"})

    async def _infer(self, request: web.Request) -> web.StreamResponse:
        if request.path == TRANSCRIBE:
            sent, kind = await request.read(), request.headers["Content-Type"]
            self.recordings.append((sent, kind))
            fields = {name: data for name, data in read_form(sent, kind) if name != "file"}
            body = {name: data.decode() for name, data in fields.items()}
        elif request.content_type != "application/json":
            return _detail(422, "body: Input should be a valid dictionary")
        else:
            body = await request.json()
        model, profile = self._find(body["model"])
        if model is None and self.model_fallback:
            model = next(iter(self.known.values()))  # and nothing in its answer says so
        if model is None:
            return _detail(404, f"Model '{body['model']}' not found. Available models: ...")
        if model.loaded and model.loaded_with != model.for_load(profile):
            if model.active:
                return _detail(409, "Cannot reload: the model is busy")
            self._drop(model)
        if not model.loaded:
            self.log.append(f"self-load {model.id}")  # Berth must never cause this
            if (problem := await self._get(model, profile)) is not None:
                return problem
        now = (model.settings or SETTINGS) | profile
        gets = {name: now[name] for name in FOR_THE_PROMPT}
        self.received.append((body, dict(request.headers)))
        began = time.perf_counter()
        model.active += 1
        self.most_active = max(self.most_active, model.active)
        goes_on_s = 0.0
        try:
            if request.path == fake_speech.PATH:
                return await self._speak(request, body, model)
            if self.holds_prompt:
                await self.go_on.wait()
            # A name that it does not find any more gets the defaults here, and no error. From now
            # on a change of the profile does not reach the request.
            found, profile = self._find(body["model"])
            now = (SETTINGS if found is None else found.settings or SETTINGS) | profile
            gets |= {name: now[name] for name in FOR_THE_ANSWER}
            self.used.append(
                (model.id, {n: v for n, v in gets.items() if v is not FOR_A_REQUEST[n]})
            )
            if request.path == TRANSCRIBE:
                return await self._transcribe(request, body)
            if body.get("stream"):
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                await response.write(KEEPALIVE)
                if request.path == "/v1/chat/completions":
                    await response.write(ROLE)
                if fake_chat.wants_usage(body):
                    if self.hold:
                        await self.go_on.wait()
                    for due, piece in fake_chat.answer(body, self.speeds):
                        await asyncio.sleep(began + due - time.perf_counter())
                        await response.write(piece)
                    return response
                await self._work()
                await response.write(TOKEN + b"data: [DONE]\n\n")
                return response
            await self._work()
            return web.json_response({"model": body["model"], "path": request.path})
        except asyncio.CancelledError:
            goes_on_s = self.notices_s
            raise
        finally:
            self._in_background(self._end(model, goes_on_s))

    async def _speak(
        self, request: web.Request, body: dict[str, Any], model: Model
    ) -> web.StreamResponse:
        """It is counted among the requests, as every other. None of the model's settings reach it.
        `cuts` is no setting of the real one: it fails in the middle of a stream."""
        if model.type != "audio_tts":
            return _detail(400, f"Model '{model.id}' is not a text-to-speech model")
        kind = body.get("response_format", "wav")
        if kind not in fake_speech.OMLX_TYPES or (body.get("stream") and kind != "wav"):
            return _detail(400, f"Unsupported response_format: {kind}")
        sound = fake_speech.wav(body["input"])
        if not body.get("stream"):
            await self._work()
            return web.Response(body=sound, content_type=fake_speech.OMLX_TYPES[kind])
        response = web.StreamResponse(headers={"Content-Type": "audio/wav"})
        await response.prepare(request)
        await response.write(sound[:1000])
        if body.get("cuts") and request.transport is not None:
            request.transport.close()
            return response
        await self._work()
        await response.write(sound[1000:])
        return response

    async def _transcribe(self, request: web.Request, form: dict[str, str]) -> web.StreamResponse:
        """It hears `hello you`. `response_format` changes nothing here: the real one looks at it
        only for `diarized_json`. A stream begins with its first text, and has no `[DONE]`."""
        named = {"model": form["model"]} if self.names_model else {}
        if form.get("stream") != "true":
            await self._work()
            whole = {"text": "hello you", "language": "en", "duration": 1.0, "segments": []}
            return web.json_response(named | whole)
        if self.holds_prompt:
            await self.go_on.wait()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for text in ("hello", " you"):
            delta = {"type": "transcript.text.delta", "delta": text} | named
            await response.write(b"data: " + json.dumps(delta).encode() + b"\n\n")
        await self._work()
        usage = {"type": "tokens", "input_tokens": 0, "output_tokens": 2, "total_tokens": 2}
        done = {"type": "transcript.text.done", "text": "hello you", "usage": usage} | named
        await response.write(b"data: " + json.dumps(done).encode() + b"\n\n")
        return response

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

    def _find(self, name: str) -> tuple[Model | None, dict[str, Any]]:
        """The model that a request names, and the settings of the profile if it names one."""
        for model in self.known.values():
            if name == model.id:
                return model, {}
            for profile in model.profiles.values():
                if profile["expose_as_model"] and name == f"{model.id}:{profile['api_name']}":
                    return model, profile["settings"]
        return None, {}

    async def _get(
        self, model: Model, profile: dict[str, Any] | None = None
    ) -> web.Response | None:
        """Load it in a task of its own, because a caller that leaves does not stop a load."""
        if model.failed:
            return _detail(409, f"unavailable after a previous load failure: {model.path}")
        await asyncio.shield(self._in_background(self._bring_in(model, profile or {})))
        if model.loaded:
            return None
        return _detail(409 if model.failed else 500, f"failed to load: cannot read {model.path}")

    async def _bring_in(self, model: Model, profile: dict[str, Any]) -> None:
        async with self._pool_lock:
            if model.loaded:
                return
            model.loading = True
            self.most_loading = max(
                self.most_loading, sum(one.loading for one in self.known.values())
            )
            try:
                await asyncio.sleep(self.load_s)
                falls_back = model.engine_type == "vlm" and model.vision_fails
                if model.id in self.broken or (falls_back and model.config_type in ONLY_AS_VISION):
                    model.failed = not self.fails_unremembered
                    self.log.append(f"fail {model.id}")
                    return
                if falls_back:  # it stays text, also after an unload, and is said nowhere else
                    model.found_as, model.type = model.type, "llm"
                model.loaded, model.last_access = True, time.time()
                model.loaded_with = model.for_load(profile)
                await self._attach_draft(model)
                with_draft = f" with {model.drafts_with}" if model.drafts_with else ""
                self.log.append(f"load {model.id}{with_draft}")
            finally:
                model.loading = False

    async def _attach_draft(self, model: Model) -> None:
        """The model counts as loaded already, and as loading still. A draft that fails is left
        out, and the load ends well all the same."""
        if model.draft is None:
            return
        kind, path = model.draft
        if kind == "vlm_mtp" and model.engine_type != "vlm":
            return
        if kind == "dflash" and (model.engine_type, model.config_type) not in DFLASH_MODELS:
            return
        await asyncio.sleep(self.load_s)
        name = Path(path).name
        if name in self.broken:
            feature = "DFlash" if kind == "dflash" else "VLM MTP"
            model.drafter_error = (
                f"{feature} is off because its draft model failed to load: cannot read {path}"
            )
        else:
            model.drafts_with = name

    def _drop(self, model: Model) -> None:
        model.loaded = False
        model.drafter_error = model.drafts_with = None
        self.log.append(f"unload {model.id}")

    # Something other than Berth.

    async def load_from_outside(self, name: str) -> None:
        await self._bring_in(self.known[name], {})

    def unload_from_outside(self, name: str) -> None:
        self._drop(self.known[name])

    def make_profile(
        self, model: str, name: str, api_name: str | None = None, **settings: Any
    ) -> dict[str, Any]:
        """As on its own page. It drops what has no value, and gives another `api_name` than was
        asked for when that is taken."""
        exposed = settings.pop("expose_as_model", True)
        profiles = self.known[model].profiles
        taken = {one["api_name"] for other, one in profiles.items() if other != name}
        base = given = api_name or name
        number = 2
        while given in taken:
            given, number = f"{base}-{number}", number + 1
        profiles[name] = {
            "name": name,
            "display_name": name,
            "api_name": given,
            "settings": _kept(settings),
            "expose_as_model": exposed,
            "model_id": f"{model}:{given}",
        }
        return profiles[name]

    def rename_profile(self, model: str, name: str, new: str) -> None:
        """On its own page. Its `api_name` stays, so requests find it as before."""
        profiles = self.known[model].profiles
        profiles[new] = profiles.pop(name) | {"name": new}

    def delete_profile(self, model: str, name: str) -> None:
        one = self.known[model]
        del one.profiles[name]
        if one.settings is not None and one.settings["active_profile_name"] == name:
            one.settings["active_profile_name"] = None

    def apply_profile(self, model: str, name: str) -> None:
        """On its own page: the settings become those of the model itself."""
        one = self.known[model]
        one.set(**FOR_A_REQUEST | one.profiles[name]["settings"] | {"active_profile_name": name})


def _kept(settings: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in settings.items() if value is not None and value != ""}


def _is_wrong(name: str, value: Any) -> bool:
    number = name in ("temperature", "top_p", "top_k", "min_p", "max_tokens", "max_context_window")
    if name == "reasoning_parser":  # it knows the parsers of xgrammar
        return value not in (None, "", "qwen", "qwen_3")
    return number and value is not None and type(value) not in (int, float)


def _detail(status: int, text: str) -> web.Response:
    return web.Response(
        status=status, text=json.dumps({"detail": text}), content_type="application/json"
    )
