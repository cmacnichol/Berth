"""A fake engine and a raw client, both on plain sockets.

They use no HTTP library, so a test sees the bytes as they arrive and decides when each one is sent.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field

STREAM_HEAD = (
    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
)
LAST_CHUNK = b"0\r\n\r\n"


def chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


@dataclass
class Received:
    line: str
    headers: dict[str, str]
    body: bytes


@dataclass
class FakeEngine:
    """Answers each request with `script(engine, writer)`, which writes the raw response."""

    script: Callable[["FakeEngine", asyncio.StreamWriter], Awaitable[None]]
    port: int = 0
    received: list[Received] = field(default_factory=list)
    got_request: asyncio.Event = field(default_factory=asyncio.Event)
    go_on: asyncio.Event = field(default_factory=asyncio.Event)  # set by a test, awaited by scripts
    caller_left: asyncio.Event = field(default_factory=asyncio.Event)
    bytes_sent: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @asynccontextmanager
    async def running(self) -> AsyncIterator["FakeEngine"]:
        # asyncio listens with a backlog of 100. On macOS, more connections than that at once can
        # wait so long that Berth gives up connecting, as after a test that filled the sockets.
        server = await asyncio.start_server(self._answer, "127.0.0.1", 0, backlog=1024)
        self.port = server.sockets[0].getsockname()[1]
        try:
            yield self
        finally:
            self.go_on.set()
            server.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line, headers = await read_head(reader)
        body = await reader.readexactly(int(headers.get("content-length", 0)))
        self.received.append(Received(line, headers, body))
        self.got_request.set()
        watcher = asyncio.create_task(self._watch(reader))
        try:
            await self.script(self, writer)
        except ConnectionError:
            self.caller_left.set()  # the script can notice it before the watcher, and ends that
        finally:
            watcher.cancel()
            writer.close()

    async def _watch(self, reader: asyncio.StreamReader) -> None:
        with suppress(ConnectionError):
            await reader.read(1)
        self.caller_left.set()


async def read_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    """The first line and the headers, with lower-case names."""
    line, *rest = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    pairs = (header.split(":", 1) for header in rest if header)
    return line, {name.lower(): value.strip() for name, value in pairs}


@asynccontextmanager
async def post(
    port: int, path: str, body: bytes, headers: dict[str, str] | None = None
) -> AsyncIterator[asyncio.StreamReader]:
    """Send one request and give the raw answer. Leaving the block closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    sent = {"Host": "berth.example.lan", "Content-Length": str(len(body)), **(headers or {})}
    head = f"POST {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in sent.items())
    writer.write(head.encode() + b"\r\n" + body)
    try:
        await writer.drain()
        yield reader
    finally:
        writer.close()
