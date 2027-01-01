"""A program that starts, answers and fails like Basalt 0.25.0, as docs/design.md says. The first
argument says how it behaves; the rest is Berth's command line.
"""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
if ARGUMENTS == ["--version"]:
    print("0.25.0")
    sys.exit()
READY_AT = time.monotonic() + 0.4
SWITCHES = {"--rest", "--pin-model", "--no-mtp", "--no-wired-limit", "--no-default-config"}
SWITCHES |= {"--no-cloud-fallback"}
WITH_VALUE = {
    *("--model-path", "--host", "--port", "--session-log", "--prompt-cache-mb"),
    *("--max-concurrent", "--max-tokens"),
}
MAX_QUEUE = 8


def options() -> dict[str, str]:
    """The last of an option counts."""
    if ARGUMENTS[:1] != ["serve"]:
        sys.exit(f"unknown command: {ARGUMENTS[:1]}")
    found = {"--host": "127.0.0.1", "--port": "8080", "--session-log": "full"}
    found["--max-concurrent"] = "1"
    rest = ARGUMENTS[1:]
    while rest:
        name = rest.pop(0)
        if name in WITH_VALUE and rest:
            found[name] = rest.pop(0)
        elif name in SWITCHES:
            found[name] = "on"
        else:
            print(f"Error: Unknown option '{name}'", file=sys.stderr, flush=True)
            sys.exit(64)
    return found


class Generations:
    """So many at once as `--max-concurrent` says, then a queue, then `503`."""

    def __init__(self, at_once: int) -> None:
        self.gate = threading.Semaphore(at_once)
        self.lock = threading.Lock()
        self.active = 0
        self.waiting = 0
        self.most_at_once = 0

    def enter(self) -> bool:
        if not self.gate.acquire(blocking=False):
            with self.lock:
                if self.waiting >= MAX_QUEUE:
                    return False
                self.waiting += 1
            self.gate.acquire()
            with self.lock:
                self.waiting -= 1
        with self.lock:
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
        return True

    def leave(self) -> None:
        with self.lock:
            self.active -= 1
        self.gate.release()


class Handler(BaseHTTPRequestHandler):
    def refused(self) -> bool:
        """Its guards, in its order: `Host`, `Origin`, `Content-Type`, then the key."""
        port = OPTIONS["--port"]
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        if host not in ("localhost", "127.0.0.1", "[::1]"):
            return self.refuse(403, "Host header is not allowed")
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{OPTIONS['--host']}:{port}":
            return self.refuse(403, "cross-origin requests are not allowed")
        if self.command == "POST" and self.headers.get_content_type() != "application/json":
            return self.refuse(415, "Content-Type must be application/json.")
        health = self.path in ("/api/v1/health", "/v1/health/live", "/v1/health/ready")
        given = self.headers.get("Authorization")
        if KEY and not health and given != f"Bearer {KEY}":
            return self.refuse(401, "missing or invalid API key")
        return False

    def refuse(self, status: int, why: str) -> bool:
        self.answer(status, {"error": {"message": why}})
        return True

    def do_GET(self) -> None:
        if self.path == "/seen":  # for the tests, and no route of the real one
            seen = {
                "arguments": ARGUMENTS,
                "environment": dict(os.environ),
                "most_at_once": RUNNING.most_at_once,
                "origins": ORIGINS,
                "api_keys": API_KEYS,
            }
            self.answer(200, seen)
        elif self.refused():
            return
        elif self.path == "/v1/health/ready":
            loading = HOW == "never-ready" or HOW.startswith("stub") or time.monotonic() < READY_AT
            status = {"status": "loading" if loading else "ready"}
            self.answer(503 if loading else 200, status)
        elif self.path == "/api/v1/health":
            said = {"status": "ok", "isReady": True, "version": "0.25.0", "modelId": str(MODEL)}
            self.answer(200, said)
        elif self.path == "/api/v1/stats":
            stats = {"totalRequests": 0}
            if HOW != "older":
                stats["activeRequests"] = RUNNING.active
            self.answer(200, stats)
        else:
            self.answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        """It works on the request until the end, also when the client has left. `wait` is how long
        an answer takes, which is no setting of the real one."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        ORIGINS.append(self.headers.get("Origin"))
        API_KEYS.append(self.headers.get("X-Api-Key"))
        if self.refused():
            return
        if self.path != "/v1/chat/completions":
            self.answer(404, {"error": {"message": "not found"}})
            return
        request = json.loads(body)
        if not RUNNING.enter():
            self.answer(503, {"error": {"message": "server busy"}})
            return
        try:
            self.chat(request)
        finally:
            RUNNING.leave()

    def chat(self, request: dict[str, object]) -> None:
        model = request["model"]
        if not request.get("stream"):
            time.sleep(float(request.get("wait", 0)))  # type: ignore[arg-type]
            message = {"role": "assistant", "content": f"from {os.getpid()}"}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            self.answer(200, {"object": "chat.completion", "model": model, "choices": [choice]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        time.sleep(float(request.get("wait", 0)))  # type: ignore[arg-type]
        for number in range(3):
            choice = {"index": 0, "delta": {"content": str(number)}, "finish_reason": None}
            data = {"object": "chat.completion.chunk", "model": model, "choices": [choice]}
            self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")

    def answer(self, status: int, data: object) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


OPTIONS = options()
RUNNING = Generations(int(OPTIONS["--max-concurrent"]))
ORIGINS: list[str | None] = []
"""Of every request to answer."""
API_KEYS: list[str | None] = []
KEY = os.environ.get("BASALT_API_KEY")
MODEL = Path(OPTIONS["--model-path"])
# It asks macOS for the account's home, which `CFFIXED_USER_HOME` moves and `HOME` does not.
HOME = Path(os.environ["CFFIXED_USER_HOME"])
(HOME / ".basalt" / "logs").mkdir(parents=True, exist_ok=True)
(HOME / ".basalt" / "logs" / "app.log").write_text("started\n")
print("Loading model from", MODEL, flush=True)
if HOW == "fails":
    print("[error] cannot load", MODEL / "config.json", file=sys.stderr)
    print("with key", KEY, "in", HOME / ".basalt", file=sys.stderr, flush=True)
    sys.exit(1)
if HOW.startswith("stub"):
    # The line of the real one: a coloured tag, its error text, which can hold a path, and this end.
    why = f"cannot load {MODEL / 'config.json'} with key {KEY} in {HOME / '.basalt'}"
    line = f"\x1b[33m[warn]\x1b[0m {why} — running in stub mode.\n"
    if HOW == "stub-split":  # so that the words arrive in two reads
        cut = line.index("stub mode") + 4
        sys.stderr.write(line[:cut])
        sys.stderr.flush()
        time.sleep(0.3)
        line = line[cut:]
    if HOW == "stub-chatty":  # more after it than Berth keeps of the output
        line += f"more about {MODEL.name}\n" * 500
    sys.stderr.write(line)
    sys.stderr.flush()
QuickServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
