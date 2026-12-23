"""What `berth.launcher` has to know about `mlx-serve`. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What `mlx-serve` does". Its command line is in
`berth.mlx_serve`.
"""

import logging
import os
from pathlib import Path

import aiohttp

from berth.forward import is_ready
from berth.host_config import MlxServeEngine
from berth.instance import EngineError
from berth.mlx_serve import build_command
from berth.resolve import Resolved

log = logging.getLogger(__name__)

HOME_NAME = "mlx-serve-home"

# It reads more than 100 variables, not all with a prefix of its own: options, keys, tokens and a
# file to write requests to. So it is given only what a program needs to run, and none of those.
_PASSED_ON = {
    *("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"),
    *("USER", "LOGNAME", "LANG", "TZ"),
}


class MlxServePrograms:
    def __init__(self, session: aiohttp.ClientSession, data_dir: Path) -> None:
        self.session = session
        self.home = data_dir / HOME_NAME
        """The engine's `HOME`. Below it, it looks for models, plugins, settings that go before its
        arguments, and cloud providers, so it never gets the one of Berth's account."""

    def new(self, engine: MlxServeEngine, load: Resolved) -> "MlxServeProgram":
        return MlxServeProgram(self, engine, load)


class MlxServeProgram:
    def __init__(self, programs: MlxServePrograms, engine: MlxServeEngine, load: Resolved) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load

    def arguments(self, port: int) -> list[str]:
        load = self._load
        return build_command(
            self._engine.command, port=port, model=load.model, profile=load.profile
        )

    def environment(self) -> dict[str, str]:
        """Also makes the `HOME` when it is not there. Without one the engine takes `/tmp`, which
        everybody can write to."""
        try:
            self._programs.home.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            log.error("the home folder of mlx-serve cannot be made: %s", error.strerror)
            raise EngineError("the data folder cannot be written") from None
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _PASSED_ON or name.startswith("LC_")
        }
        return kept | {"HOME": str(self._programs.home)}

    async def is_ready(self, url: str) -> bool:
        return await is_ready(url, self._programs.session)

    async def running_requests(self, url: str) -> int:
        """Not known yet: the engine has a number, and nobody has seen what it counts. So it is
        never taken for idle while a dropped request may still run (issue 56)."""
        raise EngineError("Berth cannot see yet which requests mlx-serve is running")

    async def uses_draft(self, url: str) -> bool:
        raise EngineError("Berth gives mlx-serve no draft yet")  # refused before any load

    def try_draft_again(self) -> bool:
        return False

    async def context_length(self, url: str) -> int | None:
        """It cuts a context above the model's own, and where it says so has not been seen yet
        (issue 56)."""
        return None
