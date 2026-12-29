"""What `berth.launcher` has to know about Rapid-MLX. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What Rapid-MLX does". Its command line is in
`berth.rapid_mlx`.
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

from berth.forward import MAX_REQUEST_BYTES
from berth.host_config import RapidMlxEngine
from berth.instance import EngineError
from berth.rapid_mlx import MODEL_NAME, NOT_IN_CACHE, build_command, in_cache
from berth.resolve import Resolved

log = logging.getLogger(__name__)

HOME_NAME = "rapid-mlx-home"
KEY_VARIABLE = "RAPID_MLX_API_KEY"

_ANSWER_TIMEOUT_S = 10
_VERSION = re.compile(rb'^rapid_mlx_build_info\{[^}\n]*\bversion="([0-9A-Za-z.+-]{1,40})"', re.M)

# It reads more than 100 variables, and those of the libraries it uses: options, keys, tokens and
# where to get models. So it is given only what a program needs to run, and the ones below.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}
_ALWAYS = {
    "RAPID_MLX_TELEMETRY": "0",
    "DO_NOT_TRACK": "1",
    "RAPID_MLX_DISABLE_VERSION_CHECK": "1",
    "RAPID_MLX_NO_BANNER": "1",
    "HF_HUB_OFFLINE": "1",
    # A model's folder can hold program code, which would run with Berth's rights.
    "RAPID_MLX_TRUST_REMOTE_CODE": "0",
    # A client could otherwise name a file on this host as the picture to read.
    "RAPID_MLX_DISABLE_LOCAL_MEDIA_PATHS": "1",
    # It takes 8 MiB of its own accord, which a request with pictures is soon above.
    "RAPID_MLX_MAX_REQUEST_BYTES": str(MAX_REQUEST_BYTES),
}


class RapidMlxPrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.home = data_dir / HOME_NAME
        """The engine's `HOME`. Below it, it looks for models, adapters, names that a user gave to
        models and settings, so it never gets the one of Berth's account."""

    def new(self, engine: RapidMlxEngine, load: Resolved) -> "RapidMlxProgram":
        return RapidMlxProgram(self, engine, load)


class RapidMlxProgram:
    def __init__(self, programs: RapidMlxPrograms, engine: RapidMlxEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._key = secrets.token_urlsafe(32)
        """Without one, whoever reaches the engine's port can also have it load models."""

    @property
    def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._key}"}

    def arguments(self, port: int) -> list[str]:
        load = self._load
        if load.profile.task == "images" and in_cache(load.model) is None:
            raise EngineError(NOT_IN_CACHE)
        return build_command(
            self._engine.program,
            engine_options=self._engine.options,
            port=port,
            model=load.model,
            profile=load.profile,
        )

    def environment(self) -> dict[str, str]:
        """Also makes the `HOME` when it is not there."""
        try:
            self._programs.home.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of Rapid-MLX cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        cached = in_cache(self._load.model)
        cache = {"HF_HUB_CACHE": str(cached[1])} if cached else {}
        home = str(self._programs.home)
        return kept | _ALWAYS | cache | {"HOME": home, KEY_VARIABLE: self._key}

    async def is_ready(self, url: str) -> bool:
        """`/health/ready`, not `/health`, which also says `200` while it loads the model."""
        try:
            async with (
                asyncio.timeout(1),
                self._programs.session.get(url + "/health/ready") as answer,
            ):
                return answer.status == 200
        except (aiohttp.ClientError, TimeoutError):
            return False

    async def running_requests(self, url: str) -> int:
        """It counts each request until its work is done, a picture too whose client has left."""
        activity = (await self._ask(url + "/v1/models/residency")).get("activity")
        running = activity.get("in_flight") if isinstance(activity, dict) else None
        if type(running) is not int or running < 0:
            raise EngineError("the engine did not say which requests are running")
        return running

    async def uses_draft(self, url: str) -> bool:
        raise EngineError("Berth gives Rapid-MLX no draft")

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        if self._load.profile.context_length is None:
            return None
        listed = (await self._ask(url + "/v1/models")).get("data")
        for one in listed if isinstance(listed, list) else []:
            if isinstance(one, dict) and one.get("id") == MODEL_NAME:
                length = one.get("max_model_len")
                return length if type(length) is int and length > 0 else None
        return None

    async def prompt_cache(self, url: str) -> None:
        return None

    async def version(self, url: str) -> str | None:
        """Only its metrics have it."""
        found = _VERSION.search(await self._read(url + "/metrics"))
        return found[1].decode() if found else None

    async def _ask(self, url: str) -> dict[str, Any]:
        """What the engine says about itself, empty when it does not. Never to be logged."""
        try:
            said = json.loads(await self._read(url))
        except ValueError:
            return {}
        return said if isinstance(said, dict) else {}

    async def _read(self, url: str) -> bytes:
        try:
            async with (
                asyncio.timeout(_ANSWER_TIMEOUT_S),
                self._programs.session.get(url, headers=self.headers) as answer,
            ):
                return await answer.read() if answer.status == 200 else b""
        except (aiohttp.ClientError, TimeoutError):
            return b""
