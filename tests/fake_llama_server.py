"""A program that starts, answers and fails like `llama-server`. The launcher tests run it.

The first argument says how it behaves; the rest is Berth's command line.
"""

import json
import os
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler

import fake_chat
from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
if ARGUMENTS == ["--version"]:
    if os.environ.get("FAKE_VERSION") == "none":
        sys.exit("error: invalid argument: --version")
    if os.environ.get("FAKE_VERSION") == "late":
        time.sleep(60)
    print("version: 1.2.0 (build 13368, commit 0123456789)\nbuilt with a fake", file=sys.stderr)
    sys.exit()
READY_AT = time.monotonic() + 0.4
SPEEDS = fake_chat.SLOW if HOW == "slow" else os.environ.get("FAKE_SPEEDS", fake_chat.SPEEDS)
busy = 0
posts = 0


def drafting() -> bool:
    """As seen with a real one: it finds out by itself only about a draft of a special kind, and
    serves without a draft that it cannot use. The draft's name says here what it is."""
    if "--model-draft" not in ARGUMENTS:
        return False
    draft = os.path.basename(ARGUMENTS[ARGUMENTS.index("--model-draft") + 1])
    if draft.startswith("other"):
        print("the target and draft vocabs are not compatible", flush=True)
        return False
    return draft.startswith("mtp") != ("--spec-type" in ARGUMENTS)


def context() -> int:
    """What one request gets. As the real one does, it cuts this to the model's own length without
    a word; `short` has a model of 2048."""
    total = int(ARGUMENTS[ARGUMENTS.index("--ctx-size") + 1])
    share = total // int(ARGUMENTS[ARGUMENTS.index("--parallel") + 1])
    return min(share, 2048) if HOW == "short" else share


def open_files_limit() -> int | None:
    if sys.platform == "win32":
        return None
    import resource

    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        global busy
        path, _, value = self.path.partition("?")
        if path == "/health":
            loading = HOW == "never-ready" or time.monotonic() < READY_AT
            self.answer(503 if loading else 200, {})
        elif path == "/slots":
            slot = {"speculative": DRAFTING, "prompt": "PRIVATE", "n_ctx": context()}
            if HOW == "older":
                del slot["speculative"], slot["n_ctx"]
            slots = [{"id": n, "is_processing": n < busy, **slot} for n in range(4)]
            self.answer(500 if busy < 0 else 200, slots)
        elif path == "/props":
            build = os.environ.get("FAKE_BUILD", "b13368-0123456789")
            if build == "late":
                time.sleep(60)
            props = {"build_info": build, "model_path": "/private/model.gguf"}
            self.answer(500 if build == "error" else 200, props)
        elif path == "/busy":
            busy = int(value)
            self.answer(200, {})
        elif path == "/seen":
            names = [name for name in os.environ if name.upper().startswith("LLAMA")]
            seen = {"arguments": ARGUMENTS, "environment": names, "requests": posts}
            self.answer(200, seen)
        elif path == "/exit":
            # As the real one does, the output quotes requests. More than a pipe holds.
            print("PRIVATE " * 50_000, flush=True)
            self.answer(200, {})
            os._exit(int(value))

    def do_POST(self) -> None:
        """Gives the request back. With `stream`, five events a fifth of a second apart. `wait` is
        how long it takes before that, and `pause` how long after each event. The real one has
        neither. A client that asks for the number of tokens gets `fake_chat`."""
        global posts
        posts += 1
        began = time.perf_counter()
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        # As the real one does, it quotes requests.
        print(request, flush=True)
        time.sleep(request.get("wait", 0))
        if not request.get("stream"):
            headers = {name.lower(): value for name, value in self.headers.items()}
            seen = {"pid": os.getpid(), "path": self.path, "request": request, "headers": headers}
            seen["open_files"] = open_files_limit()
            self.answer(200, seen)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if fake_chat.wants_usage(request):
            for due, piece in fake_chat.answer(request, SPEEDS):
                fake_chat.wait_until(began + due)
                self.wfile.write(piece)
            return
        for number in range(5):
            self.wfile.write(b"data: %d\n\n" % number)
            self.pause(request.get("pause", 0.2))
        self.wfile.write(b"data: [DONE]\n\n")

    def pause(self, seconds: float) -> None:
        """As the real one does, it sends comment lines while there is no output."""
        while seconds > 1:
            time.sleep(1)
            seconds -= 1
            self.wfile.write(b":\n\n")
        time.sleep(seconds)

    def answer(self, status: int, data: object) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


print("loading the model", flush=True)
if HOW == "fails":
    model = ARGUMENTS[ARGUMENTS.index("--model") + 1]
    print("error loading model", model, json.dumps(model), file=sys.stderr, flush=True)
    sys.exit(3)
if HOW == "deaf":
    time.sleep(60)
if HOW == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if HOW == "parent":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *ARGUMENTS])
DRAFTING = drafting()
port = int(ARGUMENTS[ARGUMENTS.index("--port") + 1])
QuickServer(("127.0.0.1", port), Handler).serve_forever()
