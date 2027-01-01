"""An engine for the demo (`demo_berth.py`): one of the fake engines. It behaves by the name of its
model, takes longer to load a larger one and is slower with it, and ends when Berth is gone.

The arguments are Berth's process ID, which fake it is, and Berth's command line.
"""

import os
import runpy
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import psutil

BERTH, FAKE, ARGUMENTS = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
if ARGUMENTS == ["--version"]:
    sys.argv = [FAKE, "well", *ARGUMENTS]
    runpy.run_path(str(Path(__file__).with_name(f"fake_{FAKE}.py")), run_name="__main__")
MODEL = Path(ARGUMENTS[ARGUMENTS.index("--model") + 1])
HOW = {"damaged-7b-q4.gguf": "fails", "phi-4-14b-q4.gguf": "short"}
"""How `fake_llama_server.py` behaves for a model. For any other it works."""
TAKES = {"minilm-l6-f16.gguf": 150_000_000}
"""Memory it really takes, for the model that has more than Berth reserves for it."""
BYTES_A_SECOND = 4_000_000_000
READS, MAKES = 20_000, 1_200
"""Tokens per second with a model of 1 GB: of the prompt, and of the answer."""


def end_with_berth() -> None:
    """Berth stops its engines, but not when it is killed. Nobody would clean up after a demo."""
    with suppress(psutil.NoSuchProcess):
        psutil.Process(BERTH).wait()
    os._exit(1)


threading.Thread(target=end_with_berth, daemon=True).start()
taken = b"x" * TAKES.get(MODEL.name, 0)
if MODEL.is_file():
    size = MODEL.stat().st_size
    os.environ["FAKE_SPEEDS"] = f"{READS * 1e9 / size:.0f},{MAKES * 1e9 / size:.0f}"
    time.sleep(size / BYTES_A_SECOND)
script = str(Path(__file__).with_name(f"fake_{FAKE}.py"))
sys.argv = [script, HOW.get(MODEL.name, "well"), *ARGUMENTS]
runpy.run_path(script, run_name="__main__")
