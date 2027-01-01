"""A program that starts, answers and fails like CrispASR 0.8.61, as docs/design.md says. The first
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

from fake_speech import wav
from quick_server import QuickServer

HOW, ARGUMENTS = sys.argv[1], sys.argv[2:]
if ARGUMENTS == ["--version"]:
    print("=== build info ===\n  version       : 0.8.61\n  git sha       : 1c8cfaab\n")
    sys.exit()
SWITCHES = {"--server", "--no-prints", "--no-watermark", "--accept-marking-responsibility"}
WITH_VALUE = {
    *("-m", "--host", "--port", "--cache-dir", "--punc-model", "--voice-dir", "--backend"),
    "--codec-model",
    *("--voice", "--language", "--tts-steps", "--tts-max-input-chars", "--threads"),
}
WORDS = "PRIVATE words"


def options() -> dict[str, str]:
    found = {}
    rest = list(ARGUMENTS)
    while rest:
        name = rest.pop(0)
        if name in WITH_VALUE and rest:
            found[name] = rest.pop(0)
        elif name in SWITCHES:
            found[name] = "on"
        else:
            sys.exit(f"error: unknown argument: {name}")
    if "--no-watermark" in found and "--accept-marking-responsibility" not in found:
        sys.exit("crispasr: error: requires --accept-marking-responsibility")
    return found


class Handler(BaseHTTPRequestHandler):
    def refused(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {KEY}":
            return False
        self.answer(401, {"error": {"message": "invalid or missing API key"}})
        return True

    def do_GET(self) -> None:
        if self.path == "/seen":  # for the tests, and no route of the real one
            requests = [base64.b64encode(one).decode() for one in REQUESTS]
            environment = dict(os.environ)
            seen = {"arguments": ARGUMENTS, "environment": environment, "requests": requests}
            self.answer(200, seen | {"done": len(DONE), "busy": len(BUSY)})
        elif self.path == "/finish":  # likewise: it goes on with what it held
            FINISH.set()
            self.answer(200, {})
        elif self.path == "/health":
            self.answer(200, {"status": "ok", "backend": "fake"})
        elif self.refused():
            return
        elif self.path == "/progress":
            busy = {"busy": bool(BUSY), "progress": 0 if BUSY else -1}
            self.answer(200, {} if HOW == "older" else busy)
        else:
            self.answer(404, {})

    def do_POST(self) -> None:
        """One request at a time. A transcription ends soon after its client left, and says until
        then that it is busy. Speech goes on to its end, and says nothing."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.refused():
            return
        REQUESTS.append(body)
        with ONE_AT_A_TIME:
            if self.path == "/v1/audio/speech":
                self.speak(json.loads(body))
            elif self.path == "/v1/audio/transcriptions":
                BUSY.append(1)
                try:
                    self.hold(b"slowly" in body)
                finally:
                    BUSY.pop()
                self.transcribe(body)
            DONE.append(1)

    def hold(self, held: bool) -> None:
        """Works on until a test asks for `/finish`, however slow the computer is."""
        if held:
            FINISH.wait(30)

    def speak(self, request: dict) -> None:
        if not request.get("input"):
            self.answer(400, {"error": {"message": "missing or empty 'input' field"}})
            return
        if not request.get("stream"):
            self.hold(request.get("held", False))
            kind = {"mp3": "audio/mpeg", "opus": "audio/ogg"}.get(
                request.get("response_format", "wav"), "audio/wav"
            )
            self.send(200, kind, wav(request["input"]))
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/pcm")
        self.end_headers()
        for _ in range(3):
            self.wfile.write(wav(request["input"])[44:])
            self.wfile.flush()
            self.hold(request.get("held", False))

    def transcribe(self, body: bytes) -> None:
        if b"\r\n\r\nsrt\r\n" in body:
            text = f"1\n00:00:00,000 --> 00:00:01,000\n{WORDS}\n\n".encode()
            self.send(200, "application/x-subrip; charset=utf-8", text)
        else:
            self.answer(200, {"text": WORDS})

    def answer(self, status: int, data: object) -> None:
        self.send(status, "application/json", json.dumps(data).encode())

    def send(self, status: int, kind: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            pass  # the client has left

    def log_message(self, *args: object) -> None:
        pass


OPTIONS = options()
KEY = os.environ["CRISPASR_API_KEYS"]
ONE_AT_A_TIME = threading.Lock()
REQUESTS: list[bytes] = []
BUSY: list[int] = []
DONE: list[int] = []
FINISH = threading.Event()
if HOW == "fails":
    print("crispasr-server: cannot detect backend from", OPTIONS["-m"], file=sys.stderr)
    sys.exit(1)
if HOW == "unreadable":  # as 0.8.61 said of a talker whose tensors have other names
    print("qwen3_tts: required tensor missing: talker.token_embd.weight", file=sys.stderr)
    print("crispasr[qwen3-tts]: failed to load talker", OPTIONS["-m"], file=sys.stderr)
    sys.exit(1)
if HOW == "never-ready":
    time.sleep(60)
if HOW == "bad-codec":
    print("crispasr[qwen3-tts]: failed to load codec", repr(OPTIONS["--codec-model"]))
    print(f"crispasr[qwen3-tts]: voice '{OPTIONS.get('--voice')}'", file=sys.stderr)
    sys.exit(1)
assert Path(OPTIONS.get("--codec-model", OPTIONS["-m"])).is_file()
assert Path(OPTIONS.get("--voice-dir", ".")).is_dir()
assert Path(OPTIONS["-m"]).is_file() and Path(OPTIONS["--cache-dir"]).is_dir()
QuickServer((OPTIONS["--host"], int(OPTIONS["--port"])), Handler).serve_forever()
