"""Send a client's request to an engine and pass the answer back, with the client's model name.
What the answer says about itself, such as its token counts, is noted on the way.

aiohttp is both the server and the client. Why, and what was measured: docs/design.md,
"Transport". Request and response bodies are never stored or logged here.
"""

import asyncio
import logging
import re
import string
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from types import MappingProxyType
from urllib.parse import quote

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy

from berth.answer_facts import AnswerFacts
from berth.answer_model import Answer, StreamedAnswer, Untouched, WholeAnswer
from berth.logs import CODE, from_client, request_id

log = logging.getLogger(__name__)

# aiohttp refuses bodies over 1 MiB by default; one chat request with images is larger.
MAX_REQUEST_BYTES = 128 * 1024 * 1024

# These describe one connection, not the message, so they are not passed on.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# aiohttp sets the first two for the engine, has already answered `Expect` and has already
# decompressed the body. `Authorization` holds Berth's own inference key, and `llama-server` also
# reads a key from `X-Api-Key`, where some clients send theirs a second time. `Content-Type` is
# replaced: Berth has read the body as JSON whatever the client called it, and oMLX refuses one that
# is not marked as JSON and writes it, prompt included, to its log. Only a form keeps its own.
# `Accept-Encoding` is replaced too: Berth cannot read a compressed answer.
_NOT_TO_ENGINE = {
    "host",
    "content-type",
    "content-length",
    "expect",
    "content-encoding",
    "authorization",
    "x-api-key",
    "accept-encoding",
    "x-berth-reservation",
}

ALIAS_HEADER = "Berth-Alias"
RESERVATION_HEADER = "X-Berth-Reservation"
"""Where a request names the reservation of the host that it belongs to. It holds a secret."""


# Events that are no output, whenever they come. An engine sends them while it still reads the
# prompt. `llama-server`: its progress, when the request asks for that, and the first two of
# `/v1/responses`. oMLX: those too, chunks with empty text, at once and every 10 s, and a chat chunk
# with a role and nothing else. Text in an answer cannot look like these, because JSON escapes its
# quotes.
_NO_OUTPUT = re.compile(
    rb'"prompt_progress"\s*:|"type"\s*:\s*"response\.(?:created|in_progress)"'
    rb'|"delta"\s*:\s*\{\s*"role"\s*:\s*"assistant"\s*,\s*"content"\s*:\s*""\s*\}'
    rb'\s*,\s*"finish_reason"\s*:\s*null'
    rb'|"delta"\s*:\s*\{\s*"role"\s*:\s*"assistant"\s*\}'
    rb'|"text"\s*:\s*""\s*,\s*"logprobs"\s*:\s*null\s*,\s*"finish_reason"\s*:\s*null'
)
_LONGEST_STATUS_EVENT = 4096
_line_end = re.compile(rb"[\r\n]")


class _WithoutDetails(logging.Filter):
    """aiohttp logs a request it cannot parse with an error that quotes it, a key included."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            kind = record.exc_info[0]
            if kind is not None and issubclass(kind, ConnectionError):
                return False  # The client left, or `forward` has logged why it cut the answer off.
            record.msg = f"{record.msg}: {kind.__name__ if kind else 'unknown'}"
            record.exc_info = record.exc_text = None
        return True


_aiohttp_log = logging.getLogger("berth.http")
_aiohttp_log.addFilter(_WithoutDetails())


def new_app() -> web.Application:
    return web.Application(client_max_size=MAX_REQUEST_BYTES)


def new_runner(app: web.Application, shutdown_timeout: float = 60) -> web.AppRunner:
    """Runs an app so that a client that leaves cancels its handler, which is off by default.

    Work that must outlive the client, such as a load, needs a task of its own.
    """
    return web.AppRunner(
        app,
        handler_cancellation=True,
        access_log=None,
        logger=_aiohttp_log,
        shutdown_timeout=shutdown_timeout,
    )


def new_engine_session() -> aiohttp.ClientSession:
    """The one session for calls to engines. aiohttp's defaults are wrong for this use:

    - It gives up after 5 minutes. An answer may take longer, so only connecting is limited.
    - It allows 100 connections. Berth limits the requests in parallel itself.
    - It reuses connections. `llama-server` closes idle ones, and a request sent on one that is
      closing fails and cannot safely be sent again. A new loopback connection costs little.
    - It decompresses answers and adds headers of its own.
    """
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0, force_close=True),
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
        auto_decompress=False,
        skip_auto_headers=("Accept", "Accept-Encoding", "User-Agent"),
        cookie_jar=aiohttp.DummyCookieJar(),
    )


async def forward(
    request: web.Request,
    body: bytes,
    engine_url: str,
    session: aiohttp.ClientSession,
    name: str,
    alias: str,
    output_came: Callable[[], None] = lambda: None,
    engine_headers: Mapping[str, str] = MappingProxyType({}),
    content_type: str = "application/json",
    left: Callable[[Awaitable[None]], None] | None = None,
    facts: AnswerFacts | None = None,
) -> web.StreamResponse:
    """Forward `request` with `body` to the same path on the engine.

    Nothing is sent to the client until the engine answers. If the client leaves, this is
    cancelled, which closes the connection to the engine.

    The answer's `model` becomes `name`, the one the client asked for. `alias` is that of the load,
    for the `Berth-Alias` header.

    `output_came` is called each time a streamed answer has brought output. `llama-server` sends the
    status long before the first of it, and pings and progress while it reads the prompt. An answer
    that is not streamed has none before it is complete, so it is not called for one.

    `engine_headers` are added to the client's: the engine's own key. `content_type` is what the
    body has been read as.

    `left` is for an engine that would go on without the client and not say so. When the client
    leaves before the engine has answered, its request there stays open, and `left` is given what
    ends once the engine is done with it.

    `facts` learns what the answer says about itself, and how far it came.
    """
    if facts is None:
        facts = AnswerFacts(request.path)
    headers = _passed_on(request.headers, _NOT_TO_ENGINE)
    headers["Content-Type"] = content_type
    headers["Accept-Encoding"] = "identity"
    headers.update(engine_headers)
    asked = session.post(
        engine_url + request.path_qs,
        data=body,
        headers=headers,
        allow_redirects=False,
    )
    try:
        answer = await (asked if left is None else _kept_open(asked, left))
    except (aiohttp.ClientError, TimeoutError) as error:
        facts.broken = True
        # The type only: the message of some errors quotes what the engine sent.
        log.warning(
            "request %s, for %s%s: engine did not answer: %s",
            request_id(request),
            alias,
            from_client(request),
            type(error).__name__,
        )
        return error_response(502, "The engine did not answer.", "engine_error")

    async with answer:
        facts.broken = answer.status >= 400
        response = web.StreamResponse(
            status=answer.status,
            reason=answer.reason,
            headers=_passed_on(answer.headers, {ALIAS_HEADER.lower()}),
        )
        response.headers[ALIAS_HEADER] = _header_value(alias)
        streamed = answer.content_type == "text/event-stream"
        passing = _reader(answer, streamed, name, facts)

        async def begin() -> None:
            """Send the status. How long the answer will be is known here only if it stays as it
            is; one that is held until it is complete gets its length then."""
            if not response.prepared:
                if not passing.unchanged:
                    response.content_length = None
                await response.prepare(request)

        if streamed or passing.unchanged:
            await begin()
        try:
            output = _Output() if streamed else None
            async for data in answer.content.iter_any():
                if output is not None and output.is_in(data):
                    output_came()
                if ready := passing.feed(data):
                    await begin()
                    await response.write(ready)
                    facts.whole_sent = facts.finished
        except (
            aiohttp.ClientPayloadError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ClientOSError,
        ) as error:
            facts.broken = True
            # The status has mostly gone out, so the only way to report a cut-off answer is to cut
            # the connection. Ending normally would make it look complete.
            log.warning(
                "request %s, for %s%s: engine stopped in the middle of an answer: %s",
                request_id(request),
                alias,
                from_client(request),
                type(error).__name__,
            )
            # A `Content-Length` of the engine's stays: then the client sees that too little came.
            with suppress(ConnectionError):
                if not response.prepared:
                    await response.prepare(request)
                if held := passing.held():
                    await response.write(held)
            if request.transport is not None:
                # Not `abort`, which drops what was written a moment ago.
                request.transport.close()
            raise ConnectionResetError("engine stopped in the middle of an answer") from None
        rest = passing.end()
        if not response.prepared:
            response.content_length = len(rest)
            await response.prepare(request)
        await response.write_eof(rest)
        facts.whole_sent = True
        return response


async def _kept_open(
    asked: Awaitable[aiohttp.ClientResponse], left: Callable[[Awaitable[None]], None]
) -> aiohttp.ClientResponse:
    """The engine's answer. Its request outlives this, when the client leaves before it has come."""
    answer = asyncio.ensure_future(asked)
    try:
        return await asyncio.shield(answer)
    except asyncio.CancelledError:
        left(_until_answered(answer))
        raise


async def _until_answered(answer: asyncio.Future[aiohttp.ClientResponse]) -> None:
    with suppress(aiohttp.ClientError, TimeoutError):
        (await answer).close()


def _reader(
    answer: aiohttp.ClientResponse, streamed: bool, name: str, facts: AnswerFacts
) -> Answer:
    encodings = ",".join(answer.headers.getall("Content-Encoding", []))
    if encodings.strip().lower() not in ("", "identity"):
        return Untouched()  # Compressed, although Berth asked for it not to be.
    return StreamedAnswer(name, facts) if streamed else WholeAnswer(name, facts)


def _header_value(alias: str) -> str:
    """Visible ASCII as it is, and the rest, `%` too, percent-encoded as UTF-8. The aliases Berth
    accepts today need no encoding."""
    return quote(alias, safe=string.punctuation.replace("%", ""), errors="replace")


def is_output(line: bytes) -> bool:
    """Whether this whole line of an event stream brings output."""
    return line.startswith(b"data:") and not _NO_OUTPUT.search(line)


class _Output:
    """Tells output from the rest of an event stream, which comes in pieces of any size. Every piece
    of every streamed answer goes through here."""

    def __init__(self) -> None:
        self._unfinished = b""
        """The unfinished line. Of a long one only enough to know what it is."""

    def is_in(self, data: bytes) -> bool:
        """Whether a line of output has ended in `data`, or a long one goes on."""
        *lines, self._unfinished = _line_end.split(self._unfinished + data)
        found = any(is_output(line) for line in lines)
        if len(self._unfinished) <= _LONGEST_STATUS_EVENT:
            return found
        if not self._unfinished.startswith(b"data:"):
            self._unfinished = b":"  # as a comment, which is no output either
            return found
        # The first events of `/v1/responses` can be long: they may repeat the client's tools.
        status = _NO_OUTPUT.search(self._unfinished)
        self._unfinished = b"data:" + (status[0] if status is not None else b"")
        return found or status is None


async def is_ready(engine_url: str, session: aiohttp.ClientSession) -> bool:
    """Whether the engine's health endpoint says it can answer.

    `llama-server` refuses connections at first, then answers `503` while it loads the model, then
    `200`. An engine that has died looks like one that has not started: watch its process too.
    """
    try:
        async with asyncio.timeout(1), session.get(engine_url + "/health") as answer:
            return answer.status == 200
    except (aiohttp.ClientError, TimeoutError):
        return False


def error_response(status: int, message: str, kind: str, code: str | None = None) -> web.Response:
    response = web.json_response(
        {"error": {"message": message, "type": kind, "param": None, "code": code}}, status=status
    )
    if code is not None:
        response[CODE] = code
    return response


def _passed_on(
    headers: CIMultiDictProxy[str], leave_out: set[str] | frozenset[str]
) -> CIMultiDict[str]:
    named = {
        name.strip().lower()
        for value in headers.getall("Connection", [])
        for name in value.split(",")
    }
    drop = _HOP_BY_HOP | leave_out | named
    return CIMultiDict((name, value) for name, value in headers.items() if name.lower() not in drop)
