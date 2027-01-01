"""What `berth.launcher` has to know about Splash. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What Splash does". Its command line is in
`berth.splash`.
"""

import asyncio
import json
import logging
import os
import re
import secrets
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import aiohttp

from berth.host_config import SplashEngine
from berth.instance import EngineError, PromptCacheState
from berth.inventory import PROJECTOR
from berth.plain_text import plain
from berth.profile import PromptCache
from berth.resolve import Resolved
from berth.splash import build_command
from berth.units import gb_to_bytes
from berth.versions import version_in_text

log = logging.getLogger(__name__)

HOME_NAME = "splash-home"
CACHE_NAME = "splash-prompt-cache"
"""The folder in `data_dir` of a persistent prompt cache, for all Splash engines. Splash makes it:
only when it does, it also leaves it out of Time Machine."""
KEY_VARIABLE = "SPLASH_API_KEY"
PARENT_VARIABLE = "SPLASH_APP_PID"
"""Splash stops itself when the process with this ID ends."""

_ANSWER_TIMEOUT_S = 10
_STATE_TIMEOUT_S = 1
"""For what state shows, which should not wait long for a busy engine."""

# What a program needs to run. No `SPLASH_` or `HF_` variable of Berth's is among them: they hold
# settings, keys, tokens and where it writes.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}


_SAYS_VERSION = re.compile(r"^Splash (\d[\w.+-]*)", re.MULTILINE | re.ASCII)
"""In what it prints for `--version`: `Splash 1.9.2`."""


class SplashPrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.home = data_dir / HOME_NAME
        """The engine's `HOME`. Below it, it keeps its locks, links to the model files and what it
        derives from them."""
        self.cache = data_dir / CACHE_NAME

    def environment(self) -> dict[str, str]:
        """Also makes the `HOME` when it is not there."""
        try:
            self.home.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of Splash cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        # Splash makes it for this account only, and accepts one that others can read. It is not
        # made here: see CACHE_NAME. One that cannot be changed, Splash judges itself.
        with suppress(OSError):
            self.cache.chmod(0o700)
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        return kept | {"HOME": str(self.home), PARENT_VARIABLE: str(os.getpid())}

    def version_said(self, output: str) -> str | None:
        return version_in_text(output, _SAYS_VERSION)

    def new(self, engine: SplashEngine, load: Resolved) -> "SplashProgram":
        return SplashProgram(self, engine, load)


class SplashProgram:
    def __init__(self, programs: SplashPrograms, engine: SplashEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._key = secrets.token_urlsafe(32)

    @property
    def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    def arguments(self, port: int) -> list[str]:
        load = self._load
        return build_command(
            self._engine.program,
            engine_options=self._engine.options,
            port=port,
            model=load.model,
            projector=load.needed_files.get(PROJECTOR),
            draft=load.draft.path if load.draft else None,
            # What is reserved for the load, less what the processes take beside the cap.
            max_memory=max(1, load.size.size - gb_to_bytes(self._engine.overhead_gb)),
            profile=load.profile,
            cache_dir=self._programs.cache,
            cache_bytes=gb_to_bytes(self._engine.prompt_cache_gb),
            cache_daily_writes=None
            if self._engine.prompt_cache_daily_writes_gb is None
            else gb_to_bytes(self._engine.prompt_cache_daily_writes_gb),
        )

    def environment(self) -> dict[str, str]:
        return self._programs.environment() | {KEY_VARIABLE: self._key}

    async def is_ready(self, url: str) -> bool:
        """`/ready`, not `/health`, which also says `200` while Splash starts a failed engine
        again."""
        try:
            async with (
                asyncio.timeout(1),
                self._programs.session.get(url + "/ready") as answer,
            ):
                return answer.status == 200
        except (aiohttp.ClientError, TimeoutError):
            return False

    async def running_requests(self, url: str) -> int:
        """The higher of the requests its engine holds and those its server has admitted, which
        may not have reached the engine yet. A status that is old, as while Splash starts a failed
        engine again, says nothing about now."""
        status = await self._status(url)
        transport, http = status.get("transport"), status.get("http")
        active = status.get("active_requests")
        admitted = http.get("requests") if isinstance(http, dict) else None
        admitted = admitted.get("active") if isinstance(admitted, dict) else None
        fresh = (
            isinstance(transport, dict)
            and transport.get("ready") is True
            and transport.get("status_stale") is False
        )
        if not fresh or not isinstance(active, list) or type(admitted) is not int or admitted < 0:
            raise EngineError("the engine did not say which requests are running")
        return max(len(active), admitted)

    async def uses_draft(self, url: str) -> bool:
        """It always decodes with a draft, and does not start when it cannot use the one given.

        With less memory than the model takes, it reads parts of the model from the SSD, which is
        how some of its models are meant to run. It may then also give a shorter context. That is
        no load that Berth asked for, so this, which is asked once it is ready, raises EngineError
        for it."""
        status = await self._status(url)
        context = status.get("maximum_context_tokens")
        if type(context) is not int:
            raise EngineError("the engine did not say what it has in memory")
        plan = status.get("memory_plan")
        budget = plan.get("budget") if isinstance(plan, dict) else None
        bounds = budget.get("context_bounds") if isinstance(budget, dict) else None
        cut = isinstance(bounds, dict) and bounds.get("bound") == "memory"
        asked = self._load.profile.context_length
        if cut and context < (asked or 0):
            raise EngineError(
                "the context does not fit beside the model in the memory reserved for it: state a "
                "larger memory_gb, or ask for a shorter context"
            )
        if status.get("streamed_experts") is not None:
            log.info("Splash reads parts of a model from the SSD, to stay within its memory")
        self._look_at_cache(status)
        return True

    def _look_at_cache(self, status: Mapping[str, Any]) -> None:
        """Splash starts all the same when it cannot keep the cache that it was asked for."""
        mode = self._load.profile.prompt_cache
        if mode is None or mode == "off":
            return
        found = _cache_state(mode, status)
        if found.off_reason is not None:
            log.warning("Splash keeps no prompt cache on disk: %s", found.off_reason)
        elif mode == "persistent" and found.persistent is False:
            log.warning(
                "Splash does not keep this prompt cache after it stops: another instance may hold "
                "its folder, or the folder cannot be used"
            )

    async def prompt_cache(self, url: str) -> PromptCacheState | None:
        mode = self._load.profile.prompt_cache or "off"
        status = {} if mode == "off" else await self._status(url, _STATE_TIMEOUT_S)
        return _cache_state(mode, status)

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        value = (await self._status(url)).get("maximum_context_tokens")
        return value if type(value) is int and value > 0 else None

    async def version(self, url: str) -> str | None:
        """None: no answer of it with a version was found in its source. The
        program says it."""
        return None

    async def _status(self, url: str, timeout_s: float = _ANSWER_TIMEOUT_S) -> dict[str, Any]:
        """What the engine says about itself, empty when it does not. Never to be logged."""
        try:
            async with (
                asyncio.timeout(timeout_s),
                self._programs.session.get(url + "/status", headers=self.headers) as answer,
            ):
                said = json.loads(await answer.read()) if answer.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return {}
        return said if isinstance(said, dict) else {}


def _cache_state(mode: PromptCache, status: Mapping[str, Any]) -> PromptCacheState:
    disk = status.get("disk")
    disk = disk if isinstance(disk, dict) else {}

    def size(name: str) -> int | None:
        value = disk.get(name)
        return value if type(value) is int and value >= 0 else None

    kept, reason = disk.get("persistent"), disk.get("off_reason")
    return PromptCacheState(
        setting=mode,
        used_bytes=size("used_bytes"),
        limit_bytes=size("limit_bytes"),
        persistent=kept if isinstance(kept, bool) else None,
        # Its reasons can name folders.
        off_reason=plain(reason) if isinstance(reason, str) and reason else None,
    )
