"""What the tests of loads share: a host config, names, a clock that jumps, and a fake engine."""

import asyncio
import selectors
from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import wraps
from pathlib import Path
from typing import Any

from berth.host_config import HostConfig
from berth.instance import (
    EngineChanged,
    EngineError,
    EngineMemory,
    EngineStatus,
    InUse,
    LoadsWait,
    Measured,
    Others,
    OthersNow,
)
from berth.memory import load_size
from berth.profile import EffectiveProfile, GivenOptions
from berth.resolve import DraftFile, Resolved, with_files, without_files

GB = 1_000_000_000
MODELS = Path.cwd() / "models"
"""Never opened. The host config only takes absolute paths."""


def host(
    budget_gb: float = 10,
    pool_gb: float | None = None,
    keep_free_gb: float | None = None,
    max_gb: float | None = None,
    **changes: Any,
) -> HostConfig:
    """With an oMLX when it has a pool, or shares the budget up to `max_gb`."""
    engines: dict[str, Any] = {
        "llama": {
            "type": "llama-server",
            "program": "llama-server",
            "options": {"cache-ram": 0},
            "ports": "9100-9119",
            "formats": ["gguf"],
            "overhead_factor": 1,
            "settings": [],
            "context_length": {"default": 4096, "max": 32768},
        }
    }
    if pool_gb is not None or max_gb is not None:
        engines["omlx"] = an_omlx(8001, memory_pool_gb=pool_gb, memory_max_gb=max_gb)
    return HostConfig.model_validate(
        {
            "listen": "127.0.0.1:8080",
            "keys": {"inference_file": str(MODELS / "a"), "admin_file": str(MODELS / "b")},
            "memory": {"budget_gb": budget_gb, "keep_free_gb": keep_free_gb},
            "data_dir": str(MODELS),
            "models": {"folders": [str(MODELS)]},
            "engines": engines,
        }
        | changes
    )


def an_omlx(port: int, **memory: float | None) -> dict[str, Any]:
    return {
        "type": "omlx",
        "endpoint": f"http://127.0.0.1:{port}",
        "formats": ["mlx"],
        "overhead_factor": 1,
        "settings": [],
    } | memory


def model(
    name: str,
    gb: float = 6,
    *,
    alias: str | None = None,
    engine: str = "llama",
    revision: str | None = None,
    draft: str | None = None,
    resident: bool = False,
    **settings: Any,
) -> Resolved:
    """What `name` gets, with files of `gb` GB and no overhead. `resident` is short for
    `keep_loaded="always"`."""
    if resident:
        settings["keep_loaded"] = "always"
    alias = alias or name
    profile = EffectiveProfile(
        **{
            "task": "chat",
            "context_length": 4096,
            "parallel": 1,
            "drafting": draft is not None,
            "draft": draft,
            "gpu_layers": None,
            "idle_unload_s": 900,
            "keep_loaded": "no",
            "memory_gb": None,
        }
        | settings
    )
    folder = MODELS / (revision or "")
    revisions = {} if revision is None else {"model": f"{alias}@{revision}"}
    if revision is not None and draft is not None:
        revisions["draft"] = f"{draft}@{revision}"
    return Resolved(
        name=name,
        alias=alias,
        engine=engine,
        profile=profile,
        model=folder / f"{alias}.gguf",
        real_model=folder / f"{alias}.gguf",
        draft=None if draft is None else DraftFile(draft, folder / f"{draft}.gguf"),
        size=load_size(round(gb * GB), 1, 0, profile.memory_gb),
        revisions=revisions,
    )


def catalog_host(budget_gb: float = 10, pool_gb: float | None = None, **changes: Any) -> HostConfig:
    """The same with the catalog source."""
    source = {
        "models": {"source": "catalog"},
        "hooks_listen": "127.0.0.1:8767",
        "catalog": {
            "url": "http://127.0.0.1:8770",
            "token_file": str(MODELS / "c"),
        },
    }
    return host(budget_gb, pool_gb, **source | changes)


def listed(name: str, gb: float = 6, *, cached: bool = False, **more: Any) -> Resolved:
    """What `name` gets from the catalog's inventory: with paths only when `cached`."""
    resolved = replace(model(name, gb, **{"revision": "r1"} | more), format="gguf")
    return resolved if cached else without_files(resolved)


def at_paths(load: Resolved) -> Resolved:
    """`load` once its files are ready."""
    return with_files(load, {role: MODELS / f"{one}.gguf" for role, one in load.aliases.items()})


def named(*models: Resolved) -> dict[str, Resolved]:
    return {resolved.name: resolved for resolved in models}


def saying[T](look: Callable[[], T]) -> Callable[[], Coroutine[Any, Any, T]]:
    """`look` as the runner measures the host's memory."""

    async def said() -> T:
        return look()

    return said


class _JumpingSelector(selectors.DefaultSelector):
    """Instead of waiting until a timer is due, moves the clock there."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        ready = super().select(0)
        if not ready:
            if timeout is None:
                raise AssertionError("everything waits and no timer is set")
            self.now += timeout
        return ready


def _jumping_loop() -> asyncio.AbstractEventLoop:
    selector = _JumpingSelector()
    loop = asyncio.SelectorEventLoop(selector)
    loop.time = lambda: selector.now  # type: ignore[method-assign]
    return loop


def on_fake_clock(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """Run an async test on a clock that jumps to the next timer, so that nothing takes time."""

    @wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        with asyncio.Runner(loop_factory=_jumping_loop) as runner:
            runner.run(test(*args, **kwargs))

    return run


class FakeInstance:
    """An engine instance without a process. Tests set how it behaves."""

    def __init__(self, launcher: "FakeLauncher", load: Resolved, number: int) -> None:
        self._launcher = launcher
        self.load = load
        self.url = f"http://127.0.0.1:{9100 + number}"
        self.model = load.alias
        self.headers: dict[str, str] = {}
        self.context_cut_to = launcher.context_cut_to
        self.state = "new"
        self.working_on = 0
        self.asked = 0
        self.measured: Measured | Exception | None = None
        self._gone: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

    async def start(self) -> None:
        self.state = "starting"
        self._launcher.measure()
        try:
            await asyncio.sleep(self._launcher.start_s)
        except asyncio.CancelledError:
            self.state = "gone"
            raise
        if self._launcher.start_error is not None:
            self.state = "gone"
            raise self._launcher.start_error
        self.state = "ready"

    def finish_one(self) -> None:
        assert self.state == "ready", "stopped while it was working on a request"
        self.working_on -= 1

    async def stop(self) -> None:
        if self.state != "gone":
            if self._launcher.stop_errors:
                raise self._launcher.stop_errors.pop()
            self.state = "stopping"
            await asyncio.sleep(self._launcher.stop_s)
            self.state = "gone"
        if not self._gone.done():
            self._gone.set_result(None)

    async def wait_exited(self) -> str | None:
        return await asyncio.shield(self._gone)

    async def running_requests(self) -> int:
        self.asked += 1
        if self.working_on < 0:
            raise EngineError("the engine does not answer")
        return self.working_on

    async def prompt_cache(self) -> None:
        return None

    async def measure(self) -> Measured | None:
        if isinstance(self.measured, Exception):
            raise self.measured
        return self.measured

    def die(self, reason: str) -> None:
        self.state = "gone"
        self._gone.set_result(reason)


class FakeLauncher:
    def __init__(self, start_s: float = 5, stop_s: float = 1, budget_gb: float = 10) -> None:
        self.start_s = start_s
        self.stop_s = stop_s
        self.start_error: Exception | None = None
        self.context_cut_to: int | None = None
        """What each new instance gives in place of what its profile asks for."""
        self.look_error: Exception | None = None
        self.looked_for: list[tuple[str, bool]] = []
        self.kept: list[tuple[str, GivenOptions]] = []
        self.stop_errors: list[Exception] = []
        self.budget = budget_gb * GB
        self.most_used = 0
        self.instances: list[FakeInstance] = []
        self.engines: dict[str, EngineStatus] = {}
        """What is known of the multi-model engines at the start."""
        self.known_versions: dict[str, str | None] = {}
        self.changed_to: list[HostConfig] = []
        """The configs with other engines, as they came."""
        self.missing = 0
        """The bytes of killed engines that did not come back."""
        self.others: Others = {}
        self.look_inside_s = 0.0
        """How long they take to say what they have."""

    def new_instance(self, load: Resolved) -> FakeInstance:
        instance = FakeInstance(self, load, len(self.instances))
        self.instances.append(instance)
        return instance

    async def look_for(self, load: Resolved, new_files: bool) -> None:
        self.looked_for.append((load.alias, new_files))
        if self.look_error is not None:
            raise self.look_error

    async def keep_profile(self, load: Resolved, settings: GivenOptions) -> None:
        self.kept.append((load.alias, settings))

    def watch(
        self, changed: EngineChanged, waiting: LoadsWait, in_use: InUse
    ) -> dict[str, EngineStatus]:
        self.changed, self.waiting, self.in_use = changed, waiting, in_use
        return dict(self.engines)

    def change(self, config: HostConfig) -> dict[str, EngineStatus]:
        self.changed_to.append(config)
        return {}

    def memory(self) -> dict[str, EngineMemory]:
        return {}

    def not_given_back(self) -> int:
        return self.missing

    def versions(self) -> dict[str, str | None]:
        return self.known_versions

    async def look_inside(self, limit_s: float) -> OthersNow:
        late = self.look_inside_s > limit_s
        await asyncio.sleep(min(self.look_inside_s, limit_s))
        return lambda: dict.fromkeys(self.others) if late else self.others

    def measure(self) -> None:
        """What the processes that exist take, whatever Berth believes."""
        used = sum(i.load.size.size for i in self.instances if i.state not in ("new", "gone"))
        self.most_used = max(self.most_used, used)

    def alive(self) -> list[str]:
        return [i.load.name for i in self.instances if i.state not in ("new", "gone")]
