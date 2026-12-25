"""The limit on open files, which Berth raises for itself and not for its engines. Only where the
system has one: not on Windows."""

import asyncio
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import Files
from serving import run_async
from test_serve import Berth, berth  # noqa: F401

from berth.forward import new_engine_session

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such limit")

SHOW = "import resource; print(resource.getrlimit(resource.RLIMIT_NOFILE)[0], flush=True); "


def limited(soft: int, *command: str, hard: int | None = None) -> list[str]:
    """The command line that runs `command` with this limit, as a service manager would."""
    set_hard = f"ulimit -H -n {hard}; " if hard is not None else ""
    return ["sh", "-c", f'ulimit -S -n {soft}; {set_hard}exec "$@"', "sh", *command]


def python(soft: int, code: str, hard: int | None = None) -> list[str]:
    """What a Python program with this limit prints, its log included."""
    set_up = "import logging, sys; logging.basicConfig(level=logging.INFO, stream=sys.stdout); "
    set_up += "import subprocess; from berth import open_files; "
    ran = subprocess.run(
        limited(soft, sys.executable, "-c", set_up + code, hard=hard),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout.splitlines()


def test_a_low_limit_is_raised_and_logged() -> None:
    said, now = python(256, "open_files.raise_limit(); " + SHOW)
    assert said.endswith("up to 10240 files may be open, enough for about 5120 requests at once")
    assert now == "10240"


def test_not_above_the_hard_limit() -> None:
    said, now = python(256, "open_files.raise_limit(); " + SHOW, hard=300)
    assert "up to 300 files may be open, enough for about 150 requests" in said
    assert now == "300"


def test_a_higher_limit_is_left_as_it_is() -> None:
    said, now = python(12_000, "open_files.raise_limit(); " + SHOW)
    assert "up to 12000 files may be open" in said
    assert now == "12000"


def test_another_program_gets_the_limit_from_before() -> None:
    run = "subprocess.run(open_files.with_first_limit([sys.executable, '-c', sys.argv[0]], None))"
    code = f"sys.argv = [{SHOW!r}]; {run}; open_files.raise_limit(); {run}; {SHOW}"
    before, _, after, own = python(256, code)
    assert (before, after, own) == ("256", "256", "10240")


def test_a_program_that_is_not_there() -> None:
    """The same error as without the limit, for the reason and the log."""
    code = "open_files.raise_limit()\ntry: open_files.with_first_limit(['no-such-program'], '/bin')"
    code += "\nexcept FileNotFoundError as error: print(error.strerror)"
    assert python(256, code)[-1] == "No such file or directory"


@run_async
async def test_berth_raises_it_and_its_engine_keeps_it(files: Files, berth: Berth) -> None:  # noqa: F811
    """`berth serve` as launchd starts it."""
    command = [sys.executable, "-m", "berth.cli", "serve", "--config", str(berth.files.write())]
    started = subprocess.Popen(
        limited(256, *command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    try:
        async with new_engine_session() as berth.session, asyncio.timeout(30):
            while True:
                try:
                    status, answer = await berth.chat()
                    break
                except OSError:
                    assert started.poll() is None
                    await asyncio.sleep(0.1)
            assert status == 200, answer
            assert answer["open_files"] == 256
            [one] = json.loads(berth.engine.file.read_text())["instances"]
            assert one[0] == answer["pid"]  # the process that Berth started is the engine's
    finally:
        started.send_signal(signal.SIGTERM)
        output = (await asyncio.to_thread(started.communicate, timeout=20))[0].decode()
    assert "up to 10240 files may be open" in output
    assert berth.engine.engines() == []
    assert Path(sys.executable).name not in output
