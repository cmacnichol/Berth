"""Send a client's request to an engine and stream the answer back unbuffered.

aiohttp is both the server and the client. Why, and what was measured: docs/design.md,
"Transport". Request and response bodies are never stored or logged here.
"""

import asyncio
import logging
from collections.abc import Callable

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy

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
# reads a key from `X-Api-Key`, where some clients send theirs a second time.
_NOT_TO_ENGINE = {
    "host",
    "content-length",
    "expect",
    "content-encoding",
    "authorization",
    "x-api-key",
}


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
    streaming: Callable[[], None] = lambda: None,
) -> web.StreamResponse:
    """Forward `request` with `body` to the same path on the engine.

    Nothing is sent to the client until the engine answers. If the client leaves, this is
    cancelled, which closes the connection to the engine.

    `streaming` is called when the first data of a streamed answer has come. `llama-server` sends
    the status long before that, while it still reads the prompt.
    """
    try:
        answer = await session.post(
            engine_url + request.path_qs,
            data=body,
            headers=_passed_on(request.headers, _NOT_TO_ENGINE),
            allow_redirects=False,
        )
    except (aiohttp.ClientError, TimeoutError) as error:
        # The type only: the message of some errors quotes what the engine sent.
        log.warning("engine did not answer: %s", type(error).__name__)
        return error_response(502, "The engine did not answer.", "engine_error")

    async with answer:
        response = web.StreamResponse(
            status=answer.status,
            reason=answer.reason,
            headers=_passed_on(answer.headers, frozenset()),
        )
        await response.prepare(request)
        try:
            streamed = answer.content_type == "text/event-stream"
            async for data in answer.content.iter_any():
                if streamed:
                    streaming()
                    streamed = False
                await response.write(data)
        except (
            aiohttp.ClientPayloadError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ClientOSError,
        ) as error:
            # The status has gone out, so the only way to report a cut-off answer is to cut the
            # connection. Ending normally would make it look complete.
            log.warning("engine stopped in the middle of an answer: %s", type(error).__name__)
            if request.transport is not None:
                request.transport.abort()
            raise ConnectionResetError("engine stopped in the middle of an answer") from None
        await response.write_eof()
        return response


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
    return web.json_response(
        {"error": {"message": message, "type": kind, "param": None, "code": code}}, status=status
    )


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
