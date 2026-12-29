"""A program that starts, answers and fails like Rapid-MLX 1.2.4, as docs/design.md says. The first
argument says how it behaves; the rest is Berth's command line.
"""

import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
READY_AT = time.monotonic() + 0.4
SWITCHES = {"--disable-disk-caches", "--disable-model-downloads", "--disable-prefix-cache"}
SWITCHES |= {"--enable-auto-tool-choice", "--no-thinking", "--no-spec-decode"}
WITH_VALUE = {
    *("--host", "--port", "--served-model-name", "--context-length", "--cache-memory-mb"),
    *("--max-tokens", "--tool-call-parser"),
}
MODEL_MAX = 32768
COMMIT = "a" * 40
"""The one it has chosen for every model."""


def options() -> dict[str, str]:
    if ARGUMENTS[:1] != ["serve"]:
        sys.exit(f"unknown command: {ARGUMENTS[:1]}")
    found = {"model": ARGUMENTS[1]}
    rest = ARGUMENTS[2:]
    while rest:
        name = rest.pop(0)
        if name in WITH_VALUE and rest:
            found[name] = rest.pop(0)
        elif name in SWITCHES:
            found[name] = "on"
        else:
            print(f"unrecognized arguments: {name}", file=sys.stderr, flush=True)
            sys.exit(2)
    return found


class Work:
    """Every request that is no GET counts until its work is done."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.in_flight = 0

    def change(self, by: int) -> None:
        with self.lock:
            self.in_flight += by


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/seen":  # for the tests, and no route of the real one
            seen = {
                "arguments": ARGUMENTS,
                "environment": dict(os.environ),
                "bodies": BODIES,
            }
            self.answer(200, seen)
        elif self.path == "/health/ready":
            loading = HOW == "never-ready" or time.monotonic() < READY_AT
            self.answer(503 if loading else 200, {"ready": not loading})
        elif self.path == "/metrics":
            line = f'rapid_mlx_build_info{{version="1.2.4",model="{NAME}"}} 1\n'
            self.send(200, "text/plain", b"# TYPE rapid_mlx_build_info gauge\n" + line.encode())
        elif not self.allowed():
            return
        elif self.path == "/v1/models/residency":
            activity = {} if HOW == "older" else {"in_flight": WORK.in_flight}
            self.answer(200, {"object": "model.residency", "activity": activity})
        elif self.path == "/v1/models":
            length = min(int(OPTIONS.get("--context-length", MODEL_MAX)), MODEL_MAX)
            if HOW == "cuts":
                length = 1024
            self.answer(200, {"data": [{"id": NAME, "max_model_len": length}]})
        else:
            self.answer(404, {"error": {"message": "not found"}})

    def allowed(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {os.environ['RAPID_MLX_API_KEY']}":
            return True
        self.answer(401, {"error": {"message": "invalid API key"}})
        return False

    def do_POST(self) -> None:
        """`wait` is how long an answer takes, which is no setting of the real one. A picture is
        made to the end, also when the client has left."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self.allowed():
            return
        BODIES.append(base64.b64encode(body).decode())
        WORK.change(1)
        try:
            if self.path == "/v1/images/edits":
                self.picture()
                return
            request = json.loads(body)
            if request["model"] != NAME:
                self.answer(404, {"error": {"code": "model_not_found"}})
                return
            time.sleep(float(request.get("wait", 0)))
            if self.path == "/v1/images/generations":
                self.picture()
            else:
                message = {"role": "assistant", "content": f"from {os.getpid()}"}
                choice = {"index": 0, "message": message, "finish_reason": "stop"}
                self.answer(200, {"object": "chat.completion", "model": NAME, "choices": [choice]})
        finally:
            WORK.change(-1)

    def picture(self) -> None:
        data = [{"b64_json": base64.b64encode(b"a picture").decode()}]
        self.answer(200, {"created": 1, "data": data, "cancelled": False})

    def answer(self, status: int, data: object) -> None:
        self.send(status, "application/json", json.dumps(data).encode())

    def send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


OPTIONS = options()
NAME = OPTIONS["--served-model-name"]
WORK = Work()
BODIES: list[str] = []
MODEL = Path(OPTIONS["model"])
if "/" in OPTIONS["model"] and not MODEL.is_absolute():  # a name, looked up in the cache only
    owner, _, name = OPTIONS["model"].partition("/")
    MODEL = Path(os.environ["HF_HUB_CACHE"]) / f"models--{owner}--{name}" / "snapshots" / COMMIT
print("Loading model from", MODEL.resolve(), flush=True)
if not MODEL.is_dir():
    sys.exit(f"Error: {OPTIONS['model']} is not cached and the network is unavailable")
if HOW == "too-long":
    print(
        "--context-length 4096 exceeds this model's declared 2048-token context window",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)
QuickServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
