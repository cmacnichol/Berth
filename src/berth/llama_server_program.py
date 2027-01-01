"""What `berth.launcher` has to know about `llama-server`. See `berth.launcher.Program`.

What the engine does is in docs/design.md, "What `llama-server` does". Its command line is in
`berth.llama_server`.
"""

import asyncio
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp

from berth.forward import is_ready
from berth.host_config import LlamaServerEngine
from berth.instance import EngineError
from berth.inventory import PLE, PROJECTOR
from berth.llama_server import build_command
from berth.resolve import Resolved
from berth.versions import version_in

# While it reads a prompt the engine answers only between batches: 4 s was seen on a CPU.
_ANSWER_TIMEOUT_S = 30


_SAYS_VERSION = re.compile(
    r"^version: (?:\S+ \(build )?(\d+)(?:, commit | \()([0-9a-f]+)\)\s*$", re.MULTILINE | re.ASCII
)
"""In what it prints for `--version`: `version: 1.2.0 (build 13368, commit 7b923e60a)`, or
`version: 13368 (7b923e60a)` without a version of a release."""


class LlamaServerPrograms:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.simple_drafts: set[Path] = set()
        """Drafts that are an ordinary model, as seen when they were first used."""

    def environment(self) -> dict[str, str]:
        """Berth's own, without what `llama-server` reads options from, an API key among them."""
        return {name: value for name, value in os.environ.items() if not name.startswith("LLAMA_")}

    def version_said(self, output: str) -> str | None:
        """In the form of `build_info`, such as `b13368-7b923e60a`."""
        found = _SAYS_VERSION.search(output)
        return version_in({"said": f"b{found[1]}-{found[2]}"}, "said") if found else None

    def new(self, engine: LlamaServerEngine, load: Resolved) -> "LlamaServerProgram":
        return LlamaServerProgram(self, engine, load)


class LlamaServerProgram:
    """The engine has to be told when the draft is an ordinary model, and Berth does not look into
    the file. So the engine tries first, and is started once more when it did not use the draft.
    What a draft needed is remembered until Berth ends."""

    def __init__(
        self, programs: LlamaServerPrograms, engine: LlamaServerEngine, load: Resolved
    ) -> None:
        self._programs = programs
        self._engine = engine
        self._load = load
        self._draft = load.draft.path if load.draft else None
        self._simple_draft = self._draft in programs.simple_drafts

    @property
    def headers(self) -> Mapping[str, str]:
        return {}  # Berth sends this engine no key

    def arguments(self, port: int) -> list[str]:
        load = self._load
        return build_command(
            self._engine.program,
            engine_options=self._engine.options,
            port=port,
            alias=load.alias,
            model=load.model,
            projector=load.needed_files.get(PROJECTOR),
            table=load.needed_files.get(PLE),
            draft=self._draft,
            profile=load.profile,
            simple_draft=self._simple_draft,
        )

    def environment(self) -> dict[str, str]:
        return self._programs.environment()

    async def is_ready(self, url: str) -> bool:
        return await is_ready(url, self._programs.session)

    async def running_requests(self, url: str) -> int:
        slots = await self._slots(url)
        if slots is None or not all("is_processing" in slot for slot in slots):
            raise EngineError("the engine did not say which requests are running")
        return sum(slot["is_processing"] is True for slot in slots)

    async def uses_draft(self, url: str) -> bool:
        """An engine that cannot use its draft says so in its output, and serves without it."""
        slots = await self._slots(url)
        if not slots or not all(isinstance(slot.get("speculative"), bool) for slot in slots):
            raise EngineError("the engine does not say whether it uses the draft")
        uses = all(slot["speculative"] for slot in slots)
        if uses and self._simple_draft and self._draft is not None:
            self._programs.simple_drafts.add(self._draft)
        return uses

    def try_draft_again(self) -> bool:
        if self._simple_draft:
            return False
        self._simple_draft = True
        return True

    async def context_length(self, url: str) -> int | None:
        """The engine cuts the context to the length the model was trained on, and says so only
        here. Berth does not look into the file, so it cannot know before."""
        given = [slot.get("n_ctx") for slot in await self._slots(url) or []]
        lengths = [one for one in given if isinstance(one, int)]
        return min(lengths) if lengths and len(lengths) == len(given) else None

    async def prompt_cache(self, url: str) -> None:
        return None

    async def version(self, url: str) -> str | None:
        return version_in(await self._ask(url + "/props"), "build_info")

    async def _slots(self, url: str) -> list[dict[str, Any]] | None:
        """What the engine says about its slots, or None."""
        slots = await self._ask(url + "/slots")
        whole = isinstance(slots, list) and all(isinstance(slot, dict) for slot in slots)
        return slots if whole else None

    async def _ask(self, url: str) -> Any:
        """What the engine says about itself, or None. Never to be logged: a slot may hold request
        text, and other answers have paths."""
        try:
            async with (
                asyncio.timeout(_ANSWER_TIMEOUT_S),
                self._programs.session.get(url) as answer,
            ):
                return json.loads(await answer.read()) if answer.status == 200 else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None
