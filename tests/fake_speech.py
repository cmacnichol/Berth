"""What the two engines for speech answer, as their source says: `mlx-serve` 26.12.6 and oMLX 0.8.9.
Nothing here has met a real one."""

import base64
import json

PATH = "/v1/audio/speech"
OMLX_TYPES = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "pcm": "audio/pcm",
}

SAMPLES = b'{"model":"small-mlx","error":1}\r\n\r\ndata: {"type":"error"}\n\n' + bytes(range(256))
"""With all that Berth looks for in the other answers. In a sound it means nothing."""


def wav(text: str) -> bytes:
    """A sound that differs with the text, and has a kilobyte or so for each of its characters."""
    samples = SAMPLES * 3 * len(text) + text.encode()
    samples += b"\0" * (len(samples) % 2)
    head = b"RIFF" + (36 + len(samples)).to_bytes(4, "little") + b"WAVEfmt \x10\0\0\0\x01\0\x01\0"
    rate = (24_000).to_bytes(4, "little") + (48_000).to_bytes(4, "little") + b"\x02\0\x10\0"
    return head + rate + b"data" + len(samples).to_bytes(4, "little") + samples


def event(data: dict[str, object]) -> bytes:
    return b"data: " + json.dumps(data, separators=(",", ":")).encode() + b"\n\n"


PROGRESS = event({"type": "progress", "stage": "Generating audio", "step": 8, "total": 0})
FAILED = event({"type": "error", "code": "generation_failed", "message": "PRIVATE"})


def complete(text: str) -> bytes:
    data = base64.b64encode(wav(text)).decode()
    return event({"type": "complete", "format": "wav", "data": data})


def refused_by_mlx_serve(request: dict) -> str | None:
    if not request.get("input"):
        return "'input' is required"
    if request.get("stream") and request.get("response_format") == "pcm":
        return "a streamed answer is WAV"
    return None
