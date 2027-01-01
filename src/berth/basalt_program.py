"""What `berth.launcher` has to know about Basalt. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What Basalt does". Its command line is in
`berth.basalt`.
"""

import asyncio
import json
import logging
import os
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp

from berth.basalt import build_command
from berth.host_config import BasaltEngine
from berth.instance import EngineError
from berth.resolve import Resolved
from berth.versions import version_in, version_in_text

log = logging.getLogger(__name__)

HOME_NAME = "basalt-home"
KEY_VARIABLE = "BASALT_API_KEY"

_ANSWER_TIMEOUT_S = 10

# It reads many variables, not all with a prefix of its own: keys, tokens and where to get models.
# So it is given only what a program needs to run.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}


_SAYS_VERSION = re.compile(r"^(\d[\w.+-]*)\s*$", re.MULTILINE | re.ASCII)
"""In what it prints for `--version`: `0.24.0`."""


class BasaltPrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.home = data_dir / HOME_NAME
        """The engine's home folder. Below it, it reads its settings and keeps its logs, so it never
        gets the one of Berth's account."""

    def environment(self) -> dict[str, str]:
        """Also makes the home folder when it is not there."""
        home = self.home
        try:
            home.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of Basalt cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        # Basalt asks macOS for the account's home, not `HOME`: only `CFFIXED_USER_HOME` moves that.
        return kept | {"HOME": str(home), "CFFIXED_USER_HOME": str(home)}

    def version_said(self, output: str) -> str | None:
        return version_in_text(output, _SAYS_VERSION)

    def new(self, engine: BasaltEngine, load: Resolved) -> "BasaltProgram":
        return BasaltProgram(self, engine, load)


class BasaltProgram:
    def __init__(self, programs: BasaltPrograms, engine: BasaltEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._key = secrets.token_urlsafe(32)
        """Without one, whoever reaches the engine's port can use it, its admin routes too."""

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
            profile=load.profile,
        )

    def environment(self) -> dict[str, str]:
        return self._programs.environment() | {KEY_VARIABLE: self._key}

    async def is_ready(self, url: str) -> bool:
        try:
            async with (
                asyncio.timeout(1),
                self._programs.session.get(url + "/v1/health/ready") as answer,
            ):
                return answer.status == 200
        except (aiohttp.ClientError, TimeoutError):
            return False

    async def running_requests(self, url: str) -> int:
        running = (await self._ask(url + "/api/v1/stats")).get("activeRequests")
        if type(running) is not int or running < 0:
            raise EngineError("the engine did not say which requests are running")
        return running

    async def uses_draft(self, url: str) -> bool:
        raise EngineError("drafting with Basalt is not supported")

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        return None  # it has no setting for one

    async def prompt_cache(self, url: str) -> None:
        return None

    async def version(self, url: str) -> str | None:
        return version_in(await self._ask(url + "/api/v1/health"), "version")

    async def _ask(self, url: str) -> dict[str, Any]:
        """What the engine says about itself, empty when it does not. Never to be logged."""
        try:
            async with (
                asyncio.timeout(_ANSWER_TIMEOUT_S),
                self._programs.session.get(url, headers=self.headers) as answer,
            ):
                said = json.loads(await answer.read()) if answer.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return {}
        return said if isinstance(said, dict) else {}
