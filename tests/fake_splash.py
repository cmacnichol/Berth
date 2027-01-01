"""A program that starts, answers and fails like `splash serve` 1.9.2, as far as docs/design.md
says it was read. The first argument says how it behaves; the rest is Berth's command line.
"""

import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
if ARGUMENTS == ["--version"]:
    print("Splash 1.9.2")
    sys.exit()
READY_AT = time.monotonic() + 0.4
# The longest context of the model.
MODEL_MAX = 16384
# What holds the context down: the model, or the memory.
BOUND = "memory" if HOW == "context-cut-for-memory" else "model"
WITH_VALUE = {
    *("--host", "--port", "--model", "--model-dir", "--draft-model", "--mmproj"),
    *("--max-context", "--max-memory", "--max-concurrent-requests", "--max-cache-disk"),
    *("--idle-release", "--allowed-origin", "--expert-memory", "--ple-memory"),
    *("--cache-dir", "--max-cache-disk-writes"),
}
SWITCHES = {"--offline", "--no-webui", "--language-only", "--disable-ane", "--persistent-cache"}


def options() -> dict[str, str]:
    if ARGUMENTS[:1] != ["serve"]:
        print("unknown command", file=sys.stderr, flush=True)
        sys.exit(2)
    found: dict[str, str] = {}
    rest = ARGUMENTS[1:]
    while rest:
        name = rest.pop(0)
        if name in WITH_VALUE and rest:
            found[name] = rest.pop(0)
        elif name in SWITCHES:
            found[name] = "on"
        else:
            print(f"unrecognized argument: {name}", file=sys.stderr, flush=True)
            sys.exit(2)
    # As the real one refuses them.
    off = found.get("--max-cache-disk") == "0"
    if off and ("--persistent-cache" in found or "--max-cache-disk-writes" in found):
        print("needs the SSD cache --max-cache-disk 0 turns off", file=sys.stderr, flush=True)
        sys.exit(2)
    if "--cache-dir" in found and "--persistent-cache" not in found:
        print("--cache-dir needs --persistent-cache", file=sys.stderr, flush=True)
        sys.exit(2)
    return found


def disk() -> dict[str, object]:
    cap = int(OPTIONS["--max-cache-disk"])
    if HOW == "cache-off":
        reason = "its volume at /Users/someone/x has too little free space"
        return {"used_bytes": 0, "limit_bytes": 0, "persistent": False, "off_reason": reason}
    persistent = "--persistent-cache" in OPTIONS and HOW != "cache-held"
    return {"used_bytes": 1000 if cap else 0, "limit_bytes": cap, "persistent": persistent}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/seen":  # not one of the real one's
            seen = {"arguments": ARGUMENTS, "environment": dict(os.environ)}
            self.answer(200, seen | {"keys": KEYS})
            return
        if self.path == "/health":  # always fine, also while its engine is started again
            self.answer(200, {"status": "ok"})
            return
        if self.path == "/ready":
            if HOW == "never-ready":
                self.answer(503, {"status": "unavailable"})
                return
            # It listens before it can answer.
            time.sleep(max(0.0, READY_AT - time.monotonic()))
            self.answer(200, {"status": "ready"})
            return
        if not self.allowed():
            return
        if self.path == "/status":
            recovering = HOW == "recovering"
            active = [{"id": str(number), "phase": "decode"} for number in range(len(RUNNING))]
            self.answer(
                200,
                {
                    "ready": not recovering,
                    "maximum_context_tokens": min(CONTEXT, MODEL_MAX),
                    "streamed_experts": {"cap_bytes": 1} if HOW == "streams" else None,
                    "memory_plan": {"budget": {"context_bounds": {"bound": BOUND}}},
                    "active_requests": [] if recovering else active,
                    "http": {"requests": {"active": len(RUNNING), "capacity": 32}},
                    "transport": {"ready": not recovering, "status_stale": recovering},
                    "disk": disk(),
                },
            )
        else:
            self.answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(length))
        if not self.allowed():
            return
        if time.monotonic() < READY_AT:
            self.answer(503, {"error": {"message": "loading"}})
            return
        model = request.get("model")
        if model != OPTIONS["--model"] or self.path != "/v1/chat/completions":
            self.answer(404, {"error": {"message": "model not found"}})
            return
        RUNNING.append(None)
        try:
            self.work(request, model)
        finally:
            RUNNING.pop()

    def allowed(self) -> bool:
        given = self.headers.get("Authorization", "")
        KEYS.append(given)
        # As the real one, a second key in another header has to be the same.
        second = self.headers.get("x-api-key")
        key = os.environ["SPLASH_API_KEY"]
        if given == f"Bearer {key}" and second in (None, key):
            return True
        self.answer(401, {"error": {"message": "invalid API key", "type": "authentication_error"}})
        return False

    def work(self, request: dict[str, object], model: str) -> None:
        if not request.get("stream"):
            message = {"role": "assistant", "content": f"from {os.getpid()}"}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            self.answer(200, {"object": "chat.completion", "model": model, "choices": [choice]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for number in range(3):
            delta = {"content": str(number)}
            choices = [{"index": 0, "delta": delta, "finish_reason": None}]
            data = {"object": "chat.completion.chunk", "model": model, "choices": choices}
            self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
            time.sleep(0.1)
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
# Without one, the real one takes the longest that fits.
CONTEXT = int(OPTIONS.get("--max-context", MODEL_MAX))
RUNNING: list[None] = []
KEYS: list[str] = []
"""The `Authorization` of every request that needs one."""
MODEL = Path(OPTIONS["--model-dir"])
DRAFT = Path(OPTIONS["--draft-model"])
print("Model", MODEL, "draft", DRAFT, flush=True)
if not (DRAFT / "config.json").is_file() or DRAFT.name.startswith("other"):
    print("error: draft is not a DFlash2 model:", DRAFT, file=sys.stderr, flush=True)
    sys.exit(1)
if HOW == "fails":
    print("error: no supported model has this architecture:", MODEL / "config.json")
    print("looked in", os.environ["HOME"], "with", os.environ["SPLASH_API_KEY"], flush=True)
    sys.exit(1)
# The real one does not cut a context that is above the model's: it does not start.
if HOW not in ("streams", "context-cut-for-memory") and CONTEXT > MODEL_MAX:
    print(f"error: Qwen4 serves at most {MODEL_MAX} tokens of context", file=sys.stderr, flush=True)
    sys.exit(1)
if "--persistent-cache" in OPTIONS:
    # As the real one: it makes the folder, for its own account only, with a folder for the model.
    held = Path(OPTIONS["--cache-dir"])
    held.mkdir(mode=0o700, exist_ok=True)
    (held / ("0" * 32)).mkdir(mode=0o700, exist_ok=True)
if HOW == "with-engine":
    # As the real one, its engine is a process of its own in the same group.
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(MODEL)])
QuickServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
