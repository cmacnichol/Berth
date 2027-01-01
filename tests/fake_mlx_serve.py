"""A program that starts, answers and fails like `mlx-serve` 26.12.6, as docs/design.md says. The
first argument says how it behaves; the rest is Berth's command line.
"""

import base64
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import fake_chat
import fake_speech
from mlx_serve_form import read_form
from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
if ARGUMENTS == ["--version"]:
    print("[mem] MLX buffer-pool cap 8192 MB", file=sys.stderr)
    print("mlx-serve 26.12.6 (fast)\nmlx 0.33.0\nllama.cpp b13435")
    sys.exit()
READY_AT = time.monotonic() + 0.4
SPEEDS = fake_chat.SLOW if HOW == "slow" else os.environ.get("FAKE_SPEEDS", fake_chat.SPEEDS)
# Some of its options. A name is matched exactly, and a value is the next argument.
WITH_VALUE = {
    *("--model", "--host", "--port", "--ctx-size", "--log-file", "--log-level", "--timeout"),
    *("--prefix-cache-mem", "--prefix-cache-disk", "--max-tokens", "--embedding-max-length"),
    *("--drafter", "--draft-block-size", "--kv-quant", "--prefill-chunk", "--temp"),
    *("--prefix-cache-entries", "--reasoning-budget", "--api-key-env"),
}
# The longest context of the model, and its longest input for an embedding.
MODEL_MAX = 16384
SWITCHES = {"--no-drafter", "--no-plugins", "--metrics", "--no-mtp", "--no-warmup-eager"}
SWITCHES |= {"--w8a8", "--no-w8a8", "--api-key-strict"}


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


def find_draft() -> Path | None:
    """`--no-drafter` overrides `--drafter`. Without either, one in the model's folder counts."""
    if "--no-drafter" in OPTIONS:
        return None
    if "--drafter" in OPTIONS:
        return Path(OPTIONS["--drafter"])
    own = MODEL / "drafter"
    return own if own.is_dir() else None


def load_draft() -> str:
    """Which kind it has loaded. The name of a draft's folder says what the draft is. A model that
    `skips` drafts is served without one."""
    draft = find_draft()
    if draft is None or HOW == "skips":
        if draft is not None:
            print("[plugin] the drafter at", draft, "is skipped: served without it", flush=True)
        return "none"
    if draft.name.startswith("other"):
        print("Drafter checkpoint at", draft, "is incompatible with target", file=sys.stderr)
        sys.exit(1)
    return "assistant" if draft.name.startswith("assistant") else "dflash"


def own_mtp() -> bool:
    return HOW == "has-mtp" and "--no-mtp" not in OPTIONS


def chunk(
    delta: dict[str, str], model: str, reason: str | None = None, **more: dict[str, float]
) -> bytes:
    """Written without spaces, as the real one does."""
    data = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        **more,
    }
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


def event(data: dict[str, object]) -> bytes:
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


def edit_request(form: list[tuple[str, bytes]]) -> tuple[dict[str, object], str | None]:
    """The JSON it makes of a form, or why it refuses the form."""
    fields = dict(form)
    images = [data for name, data in form if name == "image" or name.startswith("image[")]
    for name, usual in (("n", b"1"), ("response_format", b"b64_json"), ("output_format", b"png")):
        if fields.get(name, b"") not in (b"", usual):
            return {}, f"{name} is not supported"
    if fields.get("mask") or fields.get("stream") == b"true":
        return {}, "mask and stream are not supported"
    if not fields.get("prompt") or not images:
        return {}, "a prompt and an image are needed"
    return {"mode": "edit", "model": fields["model"].decode()}, None


def video(request: dict) -> dict[str, object]:
    """Grey pictures of the size that was asked for, and silence, with the fields in the order of
    the real one."""
    shape = {
        "frames": request.get("num_frames", 1),
        "height": request.get("height", 1),
        "width": request.get("width", 1),
    }
    pictures = b"\x80" * (shape["frames"] * shape["height"] * shape["width"] * 3)
    return {
        **shape,
        **{"fps": 24, "format": "rgb8", "data": base64.b64encode(pictures).decode()},
        **{"audio_sample_rate": 16000, "audio_channels": 2, "audio_format": "pcm_s16le"},
        "audio_data": base64.b64encode(bytes(shape["frames"] * 64000 // 24 // 4 * 4)).decode(),
    }


def transcript(
    form: list[tuple[str, bytes]],
) -> tuple[int, str | dict[str, object]]:
    """The status, and a text or JSON. What it hears is the part `heard`, which is no setting of
    the real one. It knows the times of words only when it `has-times`: by itself the real one has
    them for some models, and for the others with a second model that Berth does not give it."""
    fields = dict(form)
    kind = fields.get("response_format", b"json").decode()
    if fields.get("stream") == b"true":
        return 400, "streaming is not supported for this transcription model"
    if not fields.get("file", b"").startswith(b"RIFF"):
        return 400, "only WAV is supported"
    if kind in ("srt", "vtt", "diarized_json") and HOW != "has-times":
        return 400, f"response_format={kind} needs another model"
    text = fields.get("heard", b"hello").decode()
    if kind == "text":
        return 200, text + "\n"
    if kind == "srt":
        return 200, f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n\n"
    if kind == "verbose_json":
        return 200, {"task": "transcribe", "language": "en", "duration": 1.0, "text": text}
    return 200, {"text": text}


class Requests:
    """Counted now and then, as the real one does every 2 s: until then it gives the last count.
    `frozen` stops counting once it is ready."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.now = 0
        self.most_at_once = 0
        self.gauges = {"requests_running": 0, "requests_waiting": 0, "live_sampled_ms": 1}

    def change(self, by: int) -> None:
        with self.lock:
            self.now += by
            self.most_at_once = max(self.most_at_once, self.now)

    def count(self) -> None:
        while HOW != "frozen":
            time.sleep(0.4)
            with self.lock:
                self.gauges = {
                    "requests_running": min(self.now, 1),
                    "requests_waiting": max(self.now - 1, 0),
                    "live_sampled_ms": self.gauges["live_sampled_ms"] + 400,
                }


class Images:
    """One is made at a time. They are in no count of requests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.now = 0
        self.most_at_once = 0
        self.received: list[dict[str, str]] = []

    def change(self, by: int) -> None:
        with self.lock:
            self.now += by
            self.most_at_once = max(self.most_at_once, self.now)


class Embeddings:
    """One request is worked on at a time, to its end, also when the client has left. They are in
    no count of requests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.done = 0


def longest_input() -> int:
    """`--ctx-size` does not matter for it."""
    return min(int(OPTIONS.get("--embedding-max-length", MODEL_MAX)), MODEL_MAX)


class Handler(BaseHTTPRequestHandler):
    def is_refused(self) -> bool:
        """Without the option a key counts for other hosts only. Any one of the places is enough
        for the real one. Here a second key is refused, as it would be the client's."""
        key = os.environ.get(OPTIONS.get("--api-key-env", ""))
        if not key or "--api-key-strict" not in OPTIONS:
            return False
        if self.headers.get("Authorization") == f"Bearer {key}" and "x-api-key" not in self.headers:
            return False
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.answer(401, {"error": {"message": "Invalid API key", "type": "invalid_request_error"}})
        return True

    def do_GET(self) -> None:
        if self.path not in ("/health", "/seen") and self.is_refused():
            return
        if self.path not in ("/health", "/seen"):
            ASKED.append(self.path)
        if self.path == "/health":
            loading = HOW == "never-ready" or time.monotonic() < READY_AT
            status = {"status": "loading" if loading else "ok"}
            self.answer(503 if loading else 200, status)
        elif self.path == "/metrics.json" and "--metrics" in OPTIONS:
            self.answer(200, {"counters": {}, "gauges": REQUESTS.gauges})
        elif self.path == "/props":
            asked = int(OPTIONS.get("--ctx-size", MODEL_MAX))  # an engine for media has none
            given = {"n_ctx": min(asked, MODEL_MAX)}
            settings: dict[str, object] = {"ctx_size": asked}
            if HOW != "older":
                settings |= {
                    "drafter": DRAFT,
                    "mtp": {"loaded": own_mtp(), "default_on": own_mtp()},
                }
            props = {"default_generation_settings": given, "settings": settings}
            if HOW != "older":
                props |= {"server_version": "26.12.6", "model_path": "/private/model"}
            self.answer(200, props)
        elif self.path == "/v1/models":
            asked = int(OPTIONS.get("--ctx-size", MODEL_MAX))
            meta: dict[str, object] = {"context_length": min(asked, MODEL_MAX)}
            meta["context_source"] = "launch_flag_clamped" if asked > MODEL_MAX else "launch_flag"
            # Only for a model whose files say that it is for embeddings. It answers them, and has
            # the same limit, without that too.
            meta["embedding_max_length"] = longest_input() if HOW == "for-embeddings" else None
            meta |= {"is_moe": HOW == "has-experts", "drafter_loaded": DRAFT != "none"}
            row = {"id": MODEL.name, "object": "model", "loaded": True, "meta": meta}
            others = [{"id": "found", "object": "model", "loaded": False}]
            self.answer(200, {"object": "list", "data": [*others, row]})
        elif self.path == "/seen":
            seen = {
                "arguments": ARGUMENTS,
                "environment": dict(os.environ),
                "home": sorted(str(path) for path in HOME.rglob("*")),
                "asked": ASKED,
                "requests": len(POSTS),
                "draft": DRAFT,
                "images": IMAGES.received,
                "most_images_at_once": IMAGES.most_at_once,
                "recordings": RECORDINGS,
                "most_requests_at_once": REQUESTS.most_at_once,
                "embeddings_done": EMBEDDINGS.done,
            }
            self.answer(200, seen)
        else:
            self.answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        """It works on the request until the end, also when the client has left. The real one
        cancels it, but only after some seconds while it reads the prompt."""
        if self.is_refused():
            return
        POSTS.append(self.path)
        if self.path.startswith(("/v1/images/", "/v1/video/")):
            IMAGES.change(1)
            try:
                self.make_image()
            finally:
                IMAGES.change(-1)
            return
        if self.path == fake_speech.PATH:
            IMAGES.change(1)
            try:
                self.speak()
            finally:
                IMAGES.change(-1)
            return
        if self.path == "/v1/embeddings":
            self.embed()
            return
        REQUESTS.change(1)
        try:
            if self.path == "/v1/audio/transcriptions":
                self.transcribe()
            else:
                self.work()
        finally:
            REQUESTS.change(-1)

    def work(self) -> None:
        """Any name is answered, and the answer carries the name that was sent. `wait` is how long
        the prompt takes, which is no setting of the real one. A client that asks for the number of
        tokens gets `fake_chat`."""
        began = time.perf_counter()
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
        if fake_chat.wants_usage(request):
            for due, piece in fake_chat.answer(request, SPEEDS):
                fake_chat.wait_until(began + due)
                self.wfile.write(piece)
            return
        time.sleep(request.get("wait", 0))
        for number in range(3):
            self.wfile.write(chunk({"content": str(number)}, model))
            time.sleep(0.1)
        timings = {"prompt_n": 10, "cached_n": 4, "prompt_ms": 1.5, "predicted_n": 3}
        self.wfile.write(chunk({}, model, "stop", timings=timings) + b"data: [DONE]\n\n")

    def embed(self) -> None:
        """A word is a token here. An input that is too long is refused before any work."""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        texts = request["input"] if isinstance(request["input"], list) else [request["input"]]
        for index, text in enumerate(texts):
            if (tokens := len(text.split())) > longest_input():
                why = f"Input at index {index} exceeds the maximum embedding input length: "
                why += f"{tokens} tokens given, {longest_input()} allowed"
                self.answer(400, {"error": {"message": why, "type": "invalid_request_error"}})
                return
        with EMBEDDINGS.lock:
            time.sleep(request.get("wait", 0))
            EMBEDDINGS.done += 1
        data = [
            {"object": "embedding", "embedding": [float(os.getpid())], "index": index}
            for index in range(len(texts))
        ]
        self.answer(200, {"object": "list", "data": data, "model": request["model"]})

    def transcribe(self) -> None:
        """Among its running requests, unlike an image."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        kind = self.headers["Content-Type"]
        RECORDINGS.append({"type": kind, "body": base64.b64encode(body).decode()})
        form = read_form(body, kind)
        time.sleep(float(dict(form).get("wait", 0)))
        status, said = transcript(form)
        if status != 200:
            self.answer(status, {"error": {"message": said, "type": "invalid_request_error"}})
        elif isinstance(said, dict):
            self.answer(200, said)
        else:
            text = said.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

    def make_image(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        kind = self.headers["Content-Type"]
        IMAGES.received.append(
            {"path": self.path, "type": kind, "body": base64.b64encode(body).decode()}
        )
        if self.path == "/v1/images/edits":
            request, refused = edit_request(read_form(body, kind))
        else:
            request, refused = json.loads(body), None
        if "--ctx-size" in OPTIONS:
            refused = "this model does not make images"
        if refused is not None:
            self.answer(400, {"error": {"message": refused, "type": "invalid_request_error"}})
            return
        picture = base64.b64encode(f"from {os.getpid()}".encode()).decode()
        done: dict[str, object] = {"created": 0, "data": [{"b64_json": picture}]}
        if self.path == "/v1/video/generations":
            done = video(request)
        if not request.get("stream"):
            time.sleep(request.get("wait", 0))
            self.answer(200, done)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        progress = {"type": "progress", "stage": "denoise", "step": 1, "total": 1}
        self.wfile.write(b": keepalive\n\n" + event(progress))
        time.sleep(request.get("wait", 0))
        done.pop("created", None)  # only an answer in one piece has it
        self.wfile.write(event({"type": "complete", **done}))

    def speak(self) -> None:
        """Queued and counted as a picture is. The real one has no settings `wait` and `fails`."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        IMAGES.received.append(
            {
                "path": self.path,
                "type": self.headers["Content-Type"],
                "body": base64.b64encode(body).decode(),
            }
        )
        request = json.loads(body)
        refused = fake_speech.refused_by_mlx_serve(request)
        if "--ctx-size" in OPTIONS:
            refused = "this model does not speak"
        if refused is not None:
            self.answer(400, {"error": {"message": refused, "type": "invalid_request_error"}})
            return
        text = request["input"]
        if not request.get("stream"):
            time.sleep(request.get("wait", 0))
            sound = fake_speech.wav(text)
            if request.get("response_format") == "pcm":
                self.send(200, "audio/pcm", sound[44:])
            else:  # also for `mp3`
                self.send(200, "audio/wav", sound)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b": keepalive\n\n" + fake_speech.PROGRESS)
        time.sleep(request.get("wait", 0))
        last = fake_speech.FAILED if request.get("fails") else fake_speech.complete(text)
        self.wfile.write(last)

    def answer(self, status: int, data: object) -> None:
        self.send(status, "application/json", json.dumps(data).encode())

    def send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


OPTIONS = options()
REQUESTS = Requests()
IMAGES = Images()
EMBEDDINGS = Embeddings()
RECORDINGS: list[dict[str, str]] = []
ASKED: list[str] = []
"""What it was asked about itself, other than whether it is ready."""
POSTS: list[str] = []
"""Every request to answer, by its path."""
HOME = Path(os.environ.get("HOME", "/tmp"))
MODEL = Path(OPTIONS["--model"])
if OPTIONS.get("--log-file") not in ("off", "none"):
    folder = HOME / ".mlx-serve" / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"mlx-serve-{OPTIONS['--port']}.log").write_text("started")
print("[args] model:", MODEL, flush=True)
DRAFT = load_draft()
if HOW == "fails":
    print("the key is", os.environ.get(OPTIONS.get("--api-key-env", "")))
    print("error: cannot load", MODEL / "config.json", file=sys.stderr)
    print("looked in", HOME / ".mlx-serve" / "models", file=sys.stderr, flush=True)
    sys.exit(1)
if HOW == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
threading.Thread(target=REQUESTS.count, daemon=True).start()
QuickServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
