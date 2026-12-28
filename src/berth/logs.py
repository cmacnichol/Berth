"""What the parts of Berth share to write the log. What is in it: docs/configuration.md, "The log".

At every level, a request or response body, a key, an engine's command or address and a folder stay
out of it. So a name that a client sent is logged only when Berth knows it, and an error of Berth's
own by its type and place in the code: its message may quote any of these.
"""

import logging
import time
import traceback
import uuid
from dataclasses import dataclass, field

from aiohttp import web

from berth.host_config import LogLevel


def set_up(level: LogLevel) -> None:
    """For the whole process. The level is for Berth's own lines: what the libraries say at debug
    level is not Berth's to vouch for."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    set_level(level)
    logging.getLogger("berth.http").setLevel(logging.INFO)  # aiohttp's server, in Berth's name


def set_level(level: LogLevel) -> None:
    """Also while Berth runs."""
    logging.getLogger("berth").setLevel(logging.DEBUG if level == "debug" else logging.INFO)


def where(error: BaseException) -> str:
    """An unexpected error for the log: its type and where it happened, without its message."""
    return f"{type(error).__name__}\n{''.join(traceback.format_tb(error.__traceback__))}"


def short(load_id: str) -> str:
    """Enough of a load's id to find its lines, and to find it in state."""
    return load_id[:8]


@dataclass
class RequestNote:
    """What the lines about one request say."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    started: float = field(default_factory=time.monotonic)
    client: str | None = None
    """The name of the client whose inference key it came with. None without such a key."""
    name: str | None = None
    """The workload or alias it is for. Never one that Berth does not know."""
    reason: str | None = None
    """Why it failed, when Berth has a reason of its own."""

    @property
    def seconds(self) -> float:
        return time.monotonic() - self.started


REQUEST = web.RequestKey("berth_request", RequestNote)
CODE = web.ResponseKey("berth_code", str)
"""The `code` of an error that Berth answers itself."""


def request_id(request: web.Request) -> str:
    note = request.get(REQUEST)
    return note.id if note is not None else "-"


def from_client(request: web.Request) -> str:
    """Whose request it is, to put behind what it is. Empty for one without an inference key."""
    note = request.get(REQUEST)
    return f" from client {note.client}" if note is not None and note.client is not None else ""
