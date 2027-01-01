"""What `berth.launcher` has to know about `mlx-serve`. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What `mlx-serve` does". Its command line is in
`berth.mlx_serve`.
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

from berth.forward import is_ready
from berth.host_config import MlxServeEngine
from berth.instance import EngineError
from berth.mlx_serve import KEY_VARIABLE, build_command
from berth.resolve import Resolved
from berth.versions import version_in, version_in_text

log = logging.getLogger(__name__)

HOME_NAME = "mlx-serve-home"

_ANSWER_TIMEOUT_S = 10
# The engine counts its requests about every 2 s, and gives the last count until then.
COUNT_TIMEOUT_S = 10.0
LOOK_AGAIN_S = 0.25

# It reads more than 100 variables, not all with a prefix of its own: options, keys, tokens and a
# file to write requests to. So it is given only what a program needs to run, and none of those.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}


_SAYS_VERSION = re.compile(r"^mlx-serve (\d[\w.+-]*)", re.MULTILINE | re.ASCII)
"""In what it prints for `--version`: `mlx-serve 26.12.6 (fast)`."""


class MlxServePrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.home = data_dir / HOME_NAME
        """The engine's `HOME`. Below it, it looks for models, plugins, settings that go before its
        arguments, and cloud providers, so it never gets the one of Berth's account."""

    def environment(self) -> dict[str, str]:
        """Also makes the `HOME` when it is not there. Without one the engine takes `/tmp`, which
        everybody can write to."""
        try:
            self.home.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of mlx-serve cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        return kept | {"HOME": str(self.home)}

    def version_said(self, output: str) -> str | None:
        return version_in_text(output, _SAYS_VERSION)

    def new(self, engine: MlxServeEngine, load: Resolved) -> "MlxServeProgram":
        return MlxServeProgram(self, engine, load)


class MlxServeProgram:
    def __init__(self, programs: MlxServePrograms, engine: MlxServeEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._key = secrets.token_urlsafe(32)
        """Without one, whoever reaches the engine's port can use it, and have it load and download
        other models."""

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
            draft=load.draft.path if load.draft else None,
            profile=load.profile,
        )

    def environment(self) -> dict[str, str]:
        return self._programs.environment() | {KEY_VARIABLE: self._key}

    async def is_ready(self, url: str) -> bool:
        return await is_ready(url, self._programs.session)  # which it answers without the key

    async def running_requests(self, url: str) -> int:
        """From a count the engine has made since this was called. The one it has when asked can be
        2 s old: it may miss a request that runs, and have one that is over. Embeddings are in no
        count: see `finishes_unseen` in `berth.host_config`."""
        try:
            async with asyncio.timeout(COUNT_TIMEOUT_S):
                _, old = await self._count(url)
                while True:
                    await asyncio.sleep(LOOK_AGAIN_S)
                    running, counted_at = await self._count(url)
                    if counted_at != old:
                        return running
        except TimeoutError:
            raise EngineError("the engine does not count its requests any more") from None

    async def _count(self, url: str) -> tuple[int, int]:
        """The requests it had, those in its own queue included, and when it counted them."""
        gauges = (await self._ask(url + "/metrics.json")).get("gauges")
        found = [
            gauges.get(name) if isinstance(gauges, dict) else None
            for name in ("requests_running", "requests_waiting", "live_sampled_ms")
        ]
        if not all(type(number) is int and number >= 0 for number in found):
            raise EngineError("the engine did not say which requests are running")
        running, waiting, counted_at = found
        return running + waiting, counted_at

    async def uses_draft(self, url: str) -> bool:
        """The engine says which kind of draft it has loaded. It uses a DFlash draft then. It can
        have a Gemma assistant in memory and leave it to each request to ask for it. That is no
        load with a draft either."""
        settings = (await self._ask(url + "/props")).get("settings")
        settings = settings if isinstance(settings, dict) else {}
        kind = settings.get("drafter")
        if kind in ("none", "dflash"):
            return kind == "dflash"
        if kind == "assistant":
            mtp = settings.get("mtp")
            own_mtp = mtp.get("default_on") if isinstance(mtp, dict) else None
            experts = (await self._about_model(url)).get("is_moe")
            if own_mtp is True:
                raise EngineError("the engine drafts with the model's own MTP, not with the draft")
            if experts is True:
                raise EngineError(
                    "the engine does not use this kind of draft with a mixture-of-experts model"
                )
            if own_mtp is False and experts is False:
                return True
        raise EngineError("the engine does not say whether it uses the draft")

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        """The engine cuts a context above the model's own. `n_ctx` is what it gives; its
        `ctx_size` stays what it was asked for. Embeddings have a limit of their own, which it says
        in its list of models, but only for a model that it takes for an embedding model. Any other
        is cut at the same length, the model's own, and its `context_length` says that. A load for
        images, video or sound has none to ask about."""
        if self._load.profile.context_length is None:
            return None
        if self._load.profile.task == "embeddings":
            about = await self._about_model(url)
            own = _length(about.get("embedding_max_length"))
            return own if own is not None else _length(about.get("context_length"))
        given = (await self._ask(url + "/props")).get("default_generation_settings")
        return _length(given.get("n_ctx")) if isinstance(given, dict) else None

    async def prompt_cache(self, url: str) -> None:
        return None

    async def version(self, url: str) -> str | None:
        return version_in(await self._ask(url + "/props"), "server_version")

    async def _about_model(self, url: str) -> dict[str, Any]:
        """What its list of models says about the one it has loaded."""
        listed = (await self._ask(url + "/v1/models")).get("data")
        for one in listed if isinstance(listed, list) else []:
            if isinstance(one, dict) and one.get("loaded") is True:  # there is one at most
                about = one.get("meta")
                return about if isinstance(about, dict) else {}
        return {}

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


def _length(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None
