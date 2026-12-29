"""Asks the catalog which models there are (inventory) and to make one's files ready (prepare). The
other two hooks, which the catalog calls, are in `berth.hooks`.

What the two hooks take and answer is in docs/hook-contract.md. Anything but the answers listed
there means that the catalog does not answer. The token goes only to the loopback address in the
settings, and neither it nor a body is logged or shown.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Container, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, Self

import aiohttp
from pydantic import Field

from berth.host_config import Catalog as CatalogConfig
from berth.inventory import (
    Answer,
    Bytes,
    Inventory,
    InventoryProblem,
    Revision,
    ServingPath,
    Word,
    read_answer,
    read_inventory,
)
from berth.keys import BadKey, KeyRing, is_key, key_in_file
from berth.logs import where
from berth.plain_text import LEFT_OUT, plain
from berth.problems import ConfigError, Problem, place
from berth.resolve import Resolved

log = logging.getLogger(__name__)

INVENTORY_S = 60.0
"""ModelHarbor's agent asks its service, one question at a time, and gives each 30 s."""
PREPARE_S = 60.0
PREPARE_WITH_CACHE_S = 10.0
"""The same when the inventory already has every path: there is no use in waiting longer then."""
LONGEST_INVENTORY = 64 * 1024 * 1024
LONGEST_ANSWER = 1024 * 1024
RETRY_S = 5.0
"""How long until a question that got no answer is asked again."""
LONGEST_REASON = 300

NO_ANSWER = "the catalog does not answer"


class NoAnswer(Exception):
    """The catalog does not answer. The message says why and may be shown to a client."""


class Refused(Exception):
    """The catalog cannot make a file ready. The message is its reason, as anybody may see it."""


_MOVED = "the catalog's address was changed meanwhile"


@dataclass(frozen=True)
class Ready:
    """Where the files are and which revisions they are, both by role."""

    files: Mapping[str, Path]
    revisions: Mapping[str, str]


@dataclass(frozen=True)
class Copying:
    """The files are not ready yet. The catalog goes on, whether Berth asks or not. It may be
    copying or waiting for its turn."""

    done_bytes: int
    total_bytes: int
    retry_after_s: float
    waits_for_unload: bool = False
    """It can replace the files only once another revision of them is out of memory, and waits for
    nothing else."""


@dataclass(frozen=True)
class CatalogStatus:
    answers: bool
    problem: str | None


class FileSource(Protocol):
    """What the scheduler's runner needs from the catalog."""

    async def prepare(self, load: Resolved, request_id: str) -> Ready | Copying:
        """Ask for all files of a load. Raises Refused, or NoAnswer."""
        ...

    async def refresh(self) -> None:
        """Ask for the inventory, and return once it is in use."""
        ...


class _ReadyForm(Answer):
    state: Literal["ready"]
    files: dict[Word, ServingPath]
    revisions: dict[Word, Revision]


class _CopyingForm(Answer):
    state: Literal["preparing"]
    done_bytes: Bytes
    total_bytes: Bytes
    retry_after_s: Annotated[float, Field(ge=0)]
    waits_for_unload: bool = False


class _RefusedForm(Answer):
    state: Literal["refused"]
    reason: str


class Catalog:
    """Use it with `async with`. `watch` starts to ask for the inventory.

    Raises ConfigError when its token cannot be used. `file` is the host config's name.
    """

    def __init__(
        self, config: CatalogConfig, session: aiohttp.ClientSession, keys: KeyRing, file: str
    ) -> None:
        self._config = config
        self._session = session
        self._use: Callable[[Inventory, str | None], Awaitable[None]] | None = None
        self._watching: asyncio.Task[None] | None = None
        self._asking = asyncio.Lock()
        self._questions = 0
        """For the inventory, so far."""
        self._soon = asyncio.Event()
        self._problem: str | None = "it has not answered yet"
        self._aliases: frozenset[str] = frozenset()
        """Of the models in the last inventory. A reason may name them."""
        self._logged: dict[str, str] = {}
        """By hook: the problem that is in the log already."""
        self._keys = keys
        self._token = ""
        if (problem := self._read_token()) is not None:
            raise ConfigError([Problem(place(file, "catalog", "token_file"), problem)])

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._watching is not None:
            self._watching.cancel()
            await asyncio.gather(self._watching, return_exceptions=True)

    @property
    def status(self) -> CatalogStatus:
        """As of the last question, whichever it was."""
        return CatalogStatus(self._problem is None, self._problem)

    def use(self, config: CatalogConfig) -> None:
        """Go by these settings from now on, and ask for the inventory with them."""
        if config != self._config:
            self._config = config
            self._soon.set()

    # Inventory.

    def watch(self, use: Callable[[Inventory, str | None], Awaitable[None]]) -> None:
        """Ask for the inventory now, on a timer and after each prepare. `use` gets each one, with
        the address it came from: that may have been changed before it can use it."""
        self._use = use
        self._watching = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        while True:
            self._soon.clear()
            try:
                await self.refresh()
            except Exception as error:
                log.error("the catalog's inventory cannot be used: %s", where(error))
            with suppress(TimeoutError):
                async with asyncio.timeout(self._config.inventory_poll_s):
                    await self._soon.wait()

    async def refresh(self) -> None:
        """One question at a time. One that was asked after this call will do for it."""
        before = self._questions
        async with self._asking:
            if self._use is None or self._questions > before:
                return
            self._questions += 1
            url = self._config.url
            try:
                status, data = await self._call(
                    "GET", "/v1/inventory", INVENTORY_S, LONGEST_INVENTORY
                )
                if status != 200:
                    raise _unlisted(status)
                try:
                    inventory = await asyncio.to_thread(read_inventory, data)
                except InventoryProblem as problem:
                    raise NoAnswer(f"the catalog's inventory cannot be used: {problem}") from None
                if url != self._config.url:
                    raise NoAnswer(_MOVED)
            except NoAnswer as problem:
                self._note("inventory", str(problem))
                return
            self._note("inventory", None)
            self._aliases = frozenset(inventory.models)
            await self._use(inventory, url)

    # Prepare.

    async def prepare(self, load: Resolved, request_id: str) -> Ready | Copying:
        body = {
            "alias": load.alias,
            "draft": load.draft.alias if load.draft is not None else None,
            "request_id": request_id,
        }
        limit_s = PREPARE_WITH_CACHE_S if load.has_files else PREPARE_S
        try:
            status, data = await self._call("POST", "/v1/prepare", limit_s, LONGEST_ANSWER, body)
            answer = _read_prepare(status, data, self._aliases.union(load.aliases.values()))
        except NoAnswer as problem:
            self._note("prepare", str(problem))
            raise
        except Refused:
            self._note("prepare", None)
            self._soon.set()
            raise
        self._note("prepare", None)
        if isinstance(answer, Ready) or load.has_files:
            self._soon.set()  # it has changed, or the last one was wrong about this model
        return answer

    # The hooks the catalog calls, which are in `berth.hooks`.

    def is_calling(self, authorization: str | None) -> bool:
        """Whether this `Authorization` header holds the token that is in the file now."""
        self._keep_token_current()
        return is_key(authorization, self._token) and not self._is_own_key(authorization)

    # Calls.

    async def _call(
        self,
        method: str,
        path: str,
        limit_s: float,
        longest: int,
        body: Mapping[str, Any] | None = None,
    ) -> tuple[int, bytes]:
        self._keep_token_current()
        url = self._config.url
        if url is None:
            raise NoAnswer("Berth has no address of the catalog that it can use")
        try:
            async with (
                asyncio.timeout(limit_s),
                self._session.request(
                    method,
                    url + path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._token}"},
                    allow_redirects=False,
                ) as answer,
            ):
                if answer.status not in (200, 202, 409):
                    return answer.status, b""
                data = bytearray()
                async for part in answer.content.iter_any():
                    data += part
                    if len(data) > longest:
                        raise NoAnswer("the catalog's answer is too long")
                if url != self._config.url:
                    raise NoAnswer(_MOVED)
                return answer.status, bytes(data)
        except TimeoutError:
            raise NoAnswer(f"{NO_ANSWER} in time") from None
        except (aiohttp.ClientError, ValueError):
            raise NoAnswer(NO_ANSWER) from None

    def _keep_token_current(self) -> None:
        problem = self._read_token()
        if problem is None:
            self._logged.pop("token", None)
        elif self._logged.get("token") != problem:
            self._logged["token"] = problem
            log.warning("catalog.token_file: %s; Berth goes on with the token it had", problem)

    def _read_token(self) -> str | None:
        """Gives what is wrong, and then leaves the token as it was: the file may be being
        replaced."""
        assert self._config.token_file is not None  # which the check of the config requires
        try:
            self._token = token_in(self._config.token_file, self._keys)
        except BadKey as problem:
            return str(problem)
        return None

    def _is_own_key(self, authorization: str | None) -> bool:
        return _is_own_key(self._keys, authorization)

    def _note(self, hook: str, problem: str | None) -> None:
        if problem is None:
            if self._logged.pop(hook, None) is not None:
                log.info("the catalog answers %s again", hook)
        elif self._logged.get(hook) != problem:
            self._logged[hook] = problem
            log.warning("%s: %s", hook, problem)
        self._problem = problem


def token_in(path: Path, keys: KeyRing) -> str:
    """The catalog's token. Raises BadKey."""
    token = key_in_file(path)
    if _is_own_key(keys, f"Bearer {token}"):
        raise BadKey("this is also one of Berth's own keys; the catalog's token is another")
    return token


def _is_own_key(keys: KeyRing, authorization: str | None) -> bool:
    return any([keys.allows(each, authorization) for each in ("inference", "admin")])


def _read_prepare(status: int, data: bytes, aliases: Container[str]) -> Ready | Copying:
    """Raises Refused, or NoAnswer. A reason may name these aliases."""
    try:
        match status:
            case 200:
                ready = read_answer(data, _ReadyForm, "prepare")
                if ready.revisions.keys() != ready.files.keys():
                    raise ValueError("files and revisions do not have the same roles")
                return Ready(ready.files, ready.revisions)
            case 202:
                copying = read_answer(data, _CopyingForm, "prepare")
                return Copying(
                    copying.done_bytes,
                    copying.total_bytes,
                    copying.retry_after_s,
                    copying.waits_for_unload,
                )
            case 409:
                refusal = read_answer(data, _RefusedForm, "prepare")
                raise Refused(_shown(refusal.reason, aliases))
    except ConfigError as error:
        raise NoAnswer(f"the catalog's answer cannot be used: {error.problems[0]}") from None
    except ValueError as error:
        raise NoAnswer(f"the catalog's answer cannot be used: {error}") from None
    raise _unlisted(status)


def _unlisted(status: int) -> NoAnswer:
    match status:
        case 401 | 403:
            what = ": it does not accept the token Berth has for it"
        case 404:
            what = ": it has no such hook, so its version or setup is another than Berth expects"
        case 400 | 415 | 422:
            what = ": it does not take Berth's question, so its version is another than expected"
        case _:
            what = ""
    return NoAnswer(f"the catalog gives no answer but status {status}{what}")


def _shown(reason: str, aliases: Container[str]) -> str:
    """The catalog's reason as the log, state and a client have it. It can be the raw text of an
    error on the catalog's side, so only what is known to be harmless is taken from it."""
    text = plain(reason.rstrip().rstrip("."), aliases)
    if not any(c.isalnum() for c in text):
        if LEFT_OUT in text:
            return "the catalog gives a reason that Berth does not show"
        return "the catalog gives no reason"
    if len(text) > LONGEST_REASON:
        text = text[:LONGEST_REASON].rstrip() + "..."
    return text
