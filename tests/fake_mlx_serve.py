"""A program that starts, answers and fails like `mlx-serve` 26.12.6, as docs/design.md says. The
first argument says how it behaves; the rest is Berth's command line.
"""

import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
READY_AT = time.monotonic() + 0.4
# Some of its options. A name is matched exactly, and a value is the next argument.
WITH_VALUE = {
    *("--model", "--host", "--port", "--ctx-size", "--log-file", "--log-level", "--timeout"),
    *("--prefix-cache-mem", "--prefix-cache-disk", "--max-tokens"),
}
# The longest context of the model.
MODEL_MAX = 16384
SWITCHES = {"--no-drafter", "--no-plugins", "--metrics", "--no-mtp", "--no-warmup-eager"}


def options() -> dict[str, str]:
    found = {"--host": "0.0.0.0", "--port": "11234"}
    rest = list(ARGUMENTS)
    while rest:
        name = rest.pop(0)
        if name in WITH_VALUE and rest:
            found[name] = rest.pop(0)
        elif name in SWITCHES:
            found[name] = "on"
        else:
            print(f"unrecognized argument: {name}", file=sys.stderr, flush=True)
            sys.exit(1)
    return found


def chunk(delta: dict[str, str], model: str, reason: str | None = None) -> bytes:
    """Written without spaces, as the real one does."""
    data = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
    }
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


class Requests:
    """Counted now and then, as the real one does every 2 s: until then it gives the last count.
    `frozen` stops counting once it is ready."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.now = 0
        self.gauges = {"requests_running": 0, "requests_waiting": 0, "live_sampled_ms": 1}

    def change(self, by: int) -> None:
        with self.lock:
            self.now += by

    def count(self) -> None:
        while HOW != "frozen":
            time.sleep(0.4)
            with self.lock:
                self.gauges = {
                    "requests_running": min(self.now, 1),
                    "requests_waiting": max(self.now - 1, 0),
                    "live_sampled_ms": self.gauges["live_sampled_ms"] + 400,
                }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            loading = HOW == "never-ready" or time.monotonic() < READY_AT
            status = {"status": "loading" if loading else "ok"}
            self.answer(503 if loading else 200, status)
        elif self.path == "/metrics.json" and "--metrics" in OPTIONS:
            self.answer(200, {"counters": {}, "gauges": REQUESTS.gauges})
        elif self.path == "/props":
            asked = int(OPTIONS["--ctx-size"])
            given = {"n_ctx": min(asked, MODEL_MAX)}
            settings = {"ctx_size": asked}
            self.answer(200, {"default_generation_settings": given, "settings": settings})
        elif self.path == "/seen":
            seen = {
                "arguments": ARGUMENTS,
                "environment": dict(os.environ),
                "home": sorted(str(path) for path in HOME.rglob("*")),
            }
            self.answer(200, seen)
        else:
            self.answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        """It works on the request until the end, also when the client has left. The real one
        cancels it, but only after some seconds while it reads the prompt."""
        REQUESTS.change(1)
        try:
            self.work()
        finally:
            REQUESTS.change(-1)

    def work(self) -> None:
        """Any name is answered, and the answer carries the name that was sent. `wait` is how long
        the prompt takes, which is no setting of the real one."""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = request["model"]
        if self.path != "/v1/chat/completions":
            self.answer(404, {"error": {"message": "not found"}})
            return
        if not request.get("stream"):
            time.sleep(request.get("wait", 0))
            message = {"role": "assistant", "content": f"from {os.getpid()}"}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            self.answer(200, {"object": "chat.completion", "model": model, "choices": [choice]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        # The role comes at once, before the prompt is read.
        self.wfile.write(chunk({"role": "assistant", "content": ""}, model))
        time.sleep(request.get("wait", 0))
        for number in range(3):
            self.wfile.write(chunk({"content": str(number)}, model))
            time.sleep(0.1)
        self.wfile.write(chunk({}, model, "stop") + b"data: [DONE]\n\n")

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
REQUESTS = Requests()
HOME = Path(os.environ.get("HOME", "/tmp"))
MODEL = Path(OPTIONS["--model"])
if OPTIONS.get("--log-file") not in ("off", "none"):
    folder = HOME / ".mlx-serve" / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"mlx-serve-{OPTIONS['--port']}.log").write_text("started")
print("[args] model:", MODEL, flush=True)
if (MODEL / "drafter").is_dir() and "--no-drafter" not in OPTIONS:
    print("loading the drafter", flush=True)
if HOW == "fails":
    print("error: cannot load", MODEL / "config.json", file=sys.stderr)
    print("looked in", HOME / ".mlx-serve" / "models", file=sys.stderr, flush=True)
    sys.exit(1)
if HOW == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
threading.Thread(target=REQUESTS.count, daemon=True).start()
ThreadingHTTPServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
