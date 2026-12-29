"""Takes the command lines that `berth videos` gives to `ffmpeg`, and writes text for a video: the
size, and what it was given of pictures and sound. `BROKEN` in the environment makes it fail."""

import json
import os
import sys
from pathlib import Path

ARGUMENTS = sys.argv[1:]


def after(name: str) -> str | None:
    return ARGUMENTS[ARGUMENTS.index(name) + 1] if name in ARGUMENTS else None


def main() -> int:
    if "-encoders" in ARGUMENTS:
        print(" V....D libx264" if os.environ.get("BROKEN") != "encoders" else " V....D mpeg4")
        return 0
    if ARGUMENTS[-1] == "pipe:1":
        sys.stdout.buffer.write(b"PNG of " + sys.stdin.buffer.read()[-4:])
        return 0
    if os.environ.get("BROKEN") == "encode":
        print(f"cannot write {ARGUMENTS[-1]}", file=sys.stderr)
        return 3
    out = Path(ARGUMENTS[-1])
    if "rawvideo" in ARGUMENTS:
        made = {"size": after("-video_size"), "pictures": len(sys.stdin.buffer.read())}
    else:
        made = json.loads(Path(after("-i") or "").read_text())
        sound = out.with_name("sound.pcm")
        made["sound"] = [
            after("-ar"),
            after("-ac"),
            sound.stat().st_size if "-ar" in ARGUMENTS else 0,
        ]
        made["seconds"] = after("-t")
    out.write_text(json.dumps(made))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
