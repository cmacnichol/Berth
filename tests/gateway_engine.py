"""What stands behind the LLM gateway in `gateway_trial.py`: it answers a request by the name of the
model, and writes down what it saw.

It runs alone in place of Berth, and as the `llama-server` of a real Berth. A name is one of
`SCRIPTS`, `ERRORS` or `LOADS`, then `--` and anything, so that every case can have a name of its
own. The first argument is the folder for the notes, the rest is the command line of `llama-server`.
"""

import asyncio
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from fake_engine import LAST_CHUNK, STREAM_HEAD, chunk, read_head

STATUS = "status"
COMMENT = "an empty comment line, as from --sse-ping-interval"
WORD = "word"
HALF = "half of an answer that is not streamed"
SPACE = "a space before an answer that is not streamed, as from oMLX"
END = "end"
CUT = "cut"


def comments(every: int, until: int) -> list[tuple[float, str]]:
    return [(at, COMMENT) for at in range(every, until + 1, every)]


# What is sent, and how many seconds after the request has come. An answer that is not streamed has
# no comments and no words: its whole text is sent at the end.
SCRIPTS: dict[str, list[tuple[float, str]]] = {
    "answers": [(0.5, STATUS), (1, WORD), (1.5, END)],
    # Nothing at all for a while, as when Berth holds a request.
    "status-150s": [(150, STATUS), (150, WORD), (150, END)],
    "status-210s": [(210, STATUS), (210, WORD), (210, END)],
    "status-330s": [(330, STATUS), (330, WORD), (330, END)],
    # The status at once and then nothing, as when `llama-server` reads a prompt.
    "silent-30s": [(0, STATUS), (30, WORD), (30, END)],
    "silent-210s": [(0, STATUS), (210, WORD), (210, END)],
    "silent-330s": [(0, STATUS), (330, WORD), (330, END)],
    # The same with comment lines.
    "comments-5s": [(0, STATUS), *comments(5, 40), (41, WORD), (41, END)],
    "comments-20s": [(0, STATUS), *comments(20, 40), (41, WORD), (41, END)],
    "comment-once": [(0, STATUS), (5, COMMENT), (40, WORD), (40, END)],
    "comments-210s": [(0, STATUS), *comments(10, 200), (210, WORD), (210, END)],
    # In the middle of an answer.
    "words-210s": [(0, STATUS), *((at, WORD) for at in range(0, 210, 5)), (210, END)],
    "gap-210s": [(0, STATUS), (0, WORD), (210, WORD), (210, END)],
    "gap-330s": [(0, STATUS), (0, WORD), (330, WORD), (330, END)],
    # The connection is closed.
    "cut-before": [(1, CUT)],
    "cut-after-status": [(0, STATUS), (1, CUT)],
    "cut-middle": [(0, STATUS), (0, WORD), (0.5, HALF), (1, CUT)],
    # Until Berth's user stops the request. The next one for the same name gets an answer.
    "stop-before": [(150, STATUS), (150, WORD), (150, END)],
    "stop-after-status": [(0, STATUS), (0.5, SPACE), (150, WORD), (150, END)],
    "stop-middle": [(0, STATUS), (0, WORD), (0.5, HALF), (150, WORD), (150, END)],
}
# Berth's own errors: status, code and `Retry-After`.
ERRORS: dict[str, tuple[int, str | None, int | None]] = {
    "503-retry": (503, "model_not_ready", 10),
    "503-final": (503, "model_unavailable", None),
    "502": (502, "load_failed", None),
    "404": (404, "model_not_found", None),
    "400": (400, "wrong_task", None),
}
LOADS: dict[str, float | None] = {"load-3s": 3, "load-60s": 60, "load-fails": None}
"""Behind a Berth: how many seconds the load takes, or None when it fails. Then it answers."""


def script_of(name: str) -> str:
    return name.partition("--")[0]


def _event(name: str, delta: dict[str, str], finish: str | None = None) -> bytes:
    choice = {"index": 0, "delta": delta, "finish_reason": finish}
    data = {"id": "trial", "object": "chat.completion.chunk", "created": 0, "model": name}
    return chunk(b"data: " + json.dumps(data | {"choices": [choice]}).encode() + b"\n\n")


def _whole(name: str) -> bytes:
    message = {"role": "assistant", "content": "word word"}
    data = {"id": "trial", "object": "chat.completion", "created": 0, "model": name}
    choice = {"index": 0, "message": message, "finish_reason": "stop"}
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    return json.dumps(data | {"choices": [choice], "usage": usage}).encode()


def _piece(what: str, name: str, stream: bool) -> bytes:
    if what == STATUS:
        kind = b"text/event-stream" if stream else b"application/json"
        return STREAM_HEAD.replace(b"text/event-stream", kind)
    if stream:
        return {
            COMMENT: chunk(b":\n\n"),
            WORD: _event(name, {"content": "word "}),
            END: _event(name, {}, "stop") + chunk(b"data: [DONE]\n\n") + LAST_CHUNK,
        }.get(what, b"")
    if what == HALF:
        return chunk(_whole(name)[:40])
    if what == SPACE:
        return chunk(b" ")
    return chunk(_whole(name)) + LAST_CHUNK if what == END else b""


def _json(status: int, data: object, retry_after: int | None = None) -> bytes:
    body = json.dumps(data).encode()
    more = "" if retry_after is None else f"Retry-After: {retry_after}\r\n"
    head = f"HTTP/1.1 {status} Trial\r\nContent-Type: application/json\r\n{more}"
    return f"{head}Content-Length: {len(body)}\r\n\r\n".encode() + body


class Engine:
    def __init__(self, notes: Path, alias: str = "", context: int = 4096) -> None:
        self._notes = notes
        self._context = context
        self._ready_at = time.monotonic() + (LOADS.get(script_of(alias)) or 0)
        self._running = 0
        self._to_stop: set[str] = set()

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with suppress(ConnectionError, asyncio.IncompleteReadError):
            line, headers = await read_head(reader)
            method, path, _ = line.split(" ")
            if method == "GET":
                writer.write(self._about_itself(path))
            else:
                body = await reader.readexactly(int(headers["content-length"]))
                await self._infer(json.loads(body), reader, writer)
            await writer.drain()
        writer.close()

    def _about_itself(self, path: str) -> bytes:
        if path == "/slots":
            slot = {"id": 0, "is_processing": self._running > 0, "n_ctx": self._context}
            return _json(200, [slot])
        return _json(200 if time.monotonic() >= self._ready_at else 503, {})

    async def _infer(
        self, request: dict[str, Any], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        name, stream = request["model"], request.get("stream") is True
        began, asked = time.monotonic(), f"{os.getpid()}-{time.monotonic_ns()}"

        def note(what: str) -> None:
            # The names of the fields only: this file is for reading what the gateway changes.
            seen = {"id": asked, "name": name, "stream": stream, "at": time.time(), "what": what}
            with self._notes.open("a", encoding="utf-8") as file:
                file.write(json.dumps(seen | {"fields": sorted(request)}) + "\n")

        note("asked")
        self._running += 1
        left = asyncio.create_task(reader.read(1))
        try:
            script = script_of(name)
            if name in self._to_stop:
                script = "answers"
            elif script.startswith("stop-"):
                self._to_stop.add(name)
            if script in ERRORS:
                status, code, retry_after = ERRORS[script]
                error = {"message": "Made up.", "type": "server_error", "param": None, "code": code}
                writer.write(_json(status, {"error": error}, retry_after))
                return note(f"answered {status}")
            for at, what in SCRIPTS.get(script, SCRIPTS["answers"]):
                await asyncio.wait({left}, timeout=max(0, began + at - time.monotonic()))
                if left.done():
                    return note("caller left")
                writer.write(_piece(what, name, stream))
                await writer.drain()
            note("cut" if what == CUT else "answered")
        except ConnectionError:
            note("caller left")
        finally:
            self._running -= 1
            left.cancel()


async def serve(engine: Engine, port: int) -> None:
    server = await asyncio.start_server(engine.answer, "127.0.0.1", port, backlog=1024)
    async with server:
        await server.serve_forever()


def main() -> None:
    folder, arguments = Path(sys.argv[1]), sys.argv[2:]

    def value(option: str, default: str) -> str:
        return arguments[arguments.index(option) + 1] if option in arguments else default

    port, alias = int(value("--port", "")), value("--alias", "")
    if LOADS.get(script_of(alias), 0) is None:
        sys.exit("error loading model")
    context = int(value("--ctx-size", "4096"))
    engine = Engine(folder / f"{port}.jsonl", alias, context)
    asyncio.run(serve(engine, port))


if __name__ == "__main__":
    main()
