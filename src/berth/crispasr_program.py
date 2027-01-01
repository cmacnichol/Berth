"""What `berth.launcher` has to know about CrispASR. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What CrispASR does". Its command line is in
`berth.crispasr`.
"""

import asyncio
import json
import logging
import os
import re
import secrets
from collections.abc import Mapping
from pathlib import Path

import aiohttp

from berth.crispasr import build_command
from berth.host_config import CrispasrEngine
from berth.instance import EngineError
from berth.inventory import CODEC
from berth.resolve import Resolved
from berth.versions import version_in_text
from berth.voices import FOLDER, LEADS_OUT, leads_out, make_folder

log = logging.getLogger(__name__)

HOME_NAME = "crispasr-home"
HELPERS = "helper-models"
KEY_VARIABLE = "CRISPASR_API_KEYS"

_ANSWER_TIMEOUT_S = 10

# It reads hundreds of variables, some with a key, some that save what it hears.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}


_SAYS_VERSION = re.compile(r"^\s*version\s*: (\d[\w.+-]*)\s*$", re.MULTILINE | re.ASCII)
"""In what it prints for `--version`: `  version       : 0.8.61`."""


class CrispasrPrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.data_dir = data_dir
        self.home = data_dir / HOME_NAME
        self.helpers = self.home / HELPERS
        """Where the engine keeps the small models that some features need. It downloads one when it
        is first needed, once, and looks for no newer one."""

    def environment(self) -> dict[str, str]:
        """Also makes the home folder, and in it the one for helper models."""
        home = self.home
        try:
            home.mkdir(mode=0o700, exist_ok=True)
            self.helpers.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of CrispASR cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        return kept | {"HOME": str(home)}

    def version_said(self, output: str) -> str | None:
        return version_in_text(output, _SAYS_VERSION)

    def new(self, engine: CrispasrEngine, load: Resolved) -> "CrispasrProgram":
        return CrispasrProgram(self, engine, load)


class CrispasrProgram:
    def __init__(self, programs: CrispasrPrograms, engine: CrispasrEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._key = secrets.token_urlsafe(32)
        """Without one, whoever reaches the engine's port can use it, and have it load other
        files."""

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
            codec=load.needed_files.get(CODEC),
            helpers=self._programs.helpers,
            voices=self._programs.data_dir / FOLDER,
            profile=load.profile,
        )

    def environment(self) -> dict[str, str]:
        """Also makes the home folder, in it the one for helper models, and the voice folder."""
        environment = self._programs.environment()
        if self._load.profile.task == "speech":
            self._look_at_voices()
        return environment | {KEY_VARIABLE: self._key}

    def _look_at_voices(self) -> None:
        try:
            folder = make_folder(self._programs.data_dir)
        except OSError as error:
            log.error("the voice folder cannot be used: %s", error.strerror)
            raise EngineError("the voice folder in data_dir cannot be used") from None
        if any(leads_out(folder, name) for name in self._engine.private_words(self._load.profile)):
            raise EngineError(LEADS_OUT)

    async def is_ready(self, url: str) -> bool:
        """It listens once the model is loaded."""
        try:
            async with asyncio.timeout(1), self._programs.session.get(url + "/health") as answer:
                return answer.status == 200
        except (aiohttp.ClientError, TimeoutError):
            return False

    async def running_requests(self, url: str) -> int:
        """Whether it transcribes, which it does one at a time. Speech is in no count: see
        `finishes_unseen` in `berth.host_config`."""
        try:
            async with (
                asyncio.timeout(_ANSWER_TIMEOUT_S),
                self._programs.session.get(url + "/progress", headers=self.headers) as answer,
            ):
                said = json.loads(await answer.read()) if answer.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            said = None
        busy = said.get("busy") if isinstance(said, dict) else None
        if not isinstance(busy, bool):
            raise EngineError("the engine did not say whether it is working")
        return int(busy)

    async def uses_draft(self, url: str) -> bool:
        raise EngineError("CrispASR has no drafting")

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        return None  # it has none

    async def prompt_cache(self, url: str) -> None:
        return None

    async def version(self, url: str) -> str | None:
        return None  # its server does not say, only the program
