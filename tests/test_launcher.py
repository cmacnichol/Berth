"""The launcher with a fake `llama-server`: a real child process, but no model."""

import asyncio
import contextlib
import ctypes
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import psutil
import pytest
from conftest import Files
from serving import run_async

from berth import launcher as launcher_module
from berth import load_runner as load_runner_module
from berth import loads as loads_module
from berth import processes as processes_module
from berth import stopping as stopping_module
from berth.forward import new_engine_session
from berth.instance import EngineError, EngineInstance, Launcher
from berth.launcher import OneModelLauncher
from berth.load_runner import LoadRunner
from berth.problems import ConfigError
from berth.processes import FILE_NAME, Started, own_group, stop_tree
from berth.stopping import Stop

TESTS = Path(__file__).parent
FAKE = TESTS / "fake_llama_server.py"
GB = 1_000_000_000


_GIVEN: set[int] = set()
"""What `free_ports` has given out. No engine need have started there yet."""


def free_ports(count: int) -> int:
    """The first of some free ports, outside the range systems hand out to connections. Free as
    Berth means it: on Windows a probe of 0.0.0.0 alone does not see a program on 127.0.0.1."""
    while True:
        first = random.randrange(20000, 30000)
        ports = range(first, first + count)
        if _GIVEN.isdisjoint(ports) and all(
            launcher_module._is_free("127.0.0.1", port) for port in ports
        ):
            _GIVEN.update(ports)
            return first


class Host:
    """A host config whose engine is the fake."""

    def __init__(self, files: Files) -> None:
        self.files = files
        self.engine = files.host["engines"]["llama"]
        self.port = free_ports(3)
        self.engine["start_timeout_s"] = 20
        self.use(ports=1)
        self.behaves("well")

    def use(self, ports: int) -> None:
        self.engine["ports"] = f"{self.port}-{self.port + ports - 1}"

    def behaves(self, how: str) -> None:
        self.engine["program"] = f'"{sys.executable}" "{FAKE}" {how}'

    @property
    def file(self) -> Path:
        return self.files.root / "data" / FILE_NAME

    def on_file(self) -> list[Started]:
        return [Started(*each) for each in json.loads(self.file.read_text())["instances"]]

    @contextlib.asynccontextmanager
    async def launcher(self, stop: Stop | None = None) -> AsyncIterator[OneModelLauncher]:
        config = self.files.check().config
        async with (
            new_engine_session() as session,
            OneModelLauncher(config, session, stop) as launcher,
        ):
            yield launcher

    def new(self, launcher: Launcher) -> EngineInstance:
        return launcher.new_instance(self.files.check().names["coder"])

    def running(self) -> list[psutil.Process]:
        """This test's fakes and what they started: their command line names its folder."""
        found = []
        # Else it gives a process it saw before for a new one that has got the same ID.
        psutil.process_iter.cache_clear()
        for process in psutil.process_iter(["cmdline"]):
            line = " ".join(process.info["cmdline"] or [])
            berth = "crashing_berth" in line or "berth.cli" in line
            if str(self.files.root) in line and not berth:
                found.append(process)
        return found

    def engines(self) -> list[str]:
        """The alias of each engine instance. On Windows, the Python of a virtual environment runs
        as two processes with the same command line, so only the first of them counts."""
        found = self.running()
        own = {process.pid for process in found}
        lines = [process.cmdline() for process in found if process.ppid() not in own]
        return [line[line.index("--alias") + 1] for line in lines]


@pytest.fixture
def host(files: Files) -> Iterator[Host]:
    host = Host(files)
    yield host
    left = host.running()
    for process in left:
        process.kill()
    assert not left, "processes were left running"


async def ask(instance: EngineInstance, path: str) -> Any:
    async with (
        new_engine_session() as session,
        session.get(instance.url + path) as answer,
    ):
        return json.loads(await answer.read())


@run_async
async def test_start_use_and_stop(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLAMA_API_KEY", "very-secret-key")
    monkeypatch.setenv("LLAMA_ARG_KV_UNIFIED", "1")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        before = time.monotonic()
        await instance.start()
        assert time.monotonic() - before > 0.4  # it answered 503 until then
        assert instance.url == f"http://127.0.0.1:{host.port}"

        seen = await ask(instance, "/seen")
        model = host.files.path("coder.gguf")
        assert seen["arguments"][:8] == [
            *(
                "--host",
                "127.0.0.1",
                "--port",
                str(host.port),
                "--model",
                model,
                "--alias",
                "coder",
            ),
        ]
        assert seen["environment"] == []
        assert [each.running() is not None for each in host.on_file()] == [True]

        exited = asyncio.create_task(instance.wait_exited())
        await instance.stop()
        assert await exited is None
        assert host.running() == []
        assert host.on_file() == []
        await instance.stop()  # again is harmless

        # The only port is free again at once.
        second = host.new(launcher)
        await second.start()
    # Leaving the launcher stops what still runs.
    assert await second.wait_exited() is None
    assert host.running() == []


@run_async
async def test_the_files_that_a_model_needs_reach_the_engine_as_they_are(host: Host) -> None:
    folder = host.files.root / "other, folder"
    needed = {"mmproj": folder / "eyes.gguf", "ple": folder / "table.gguf"}
    async with host.launcher() as launcher:
        load = replace(host.files.check().names["coder"], needed_files=needed)
        instance = launcher.new_instance(load)
        await instance.start()
        arguments = (await ask(instance, "/seen"))["arguments"]
        assert arguments[arguments.index("--mmproj") + 1] == str(needed["mmproj"])
        # A list for this engine, so a path with a comma is in quotes.
        assert arguments[arguments.index("--ple") + 1] == f'"{needed["ple"]}"'
        # And their folders stay out of the log.
        assert instance._without_folders(f"no {needed['ple']}").endswith("table.gguf")
        assert "other, folder" not in instance._without_folders(f"no {needed['ple']}")
        await instance.stop()


@run_async
async def test_a_failed_start_gives_the_reason_and_the_next_one_may_work(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    host.behaves("fails")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        with pytest.raises(EngineError, match="ended with exit code 3") as error:
            await instance.start()
        # What the engine wrote is for the log, not for a client.
        assert "error loading model" in caplog.text
        assert caplog.text.count("coder.gguf") == 2
        logged = [record.getMessage() for record in caplog.records]
        assert host.files.root.name not in "".join(logged)
        assert str(host.port) not in "".join(logged)
        assert "error loading model" not in str(error.value)
        assert await instance.wait_exited() == str(error.value)
        assert host.on_file() == []
    host.behaves("well")
    async with host.launcher() as launcher:
        await host.new(launcher).start()


@run_async
async def test_a_program_that_is_not_there(host: Host, caplog: pytest.LogCaptureFixture) -> None:
    host.engine["program"] = host.engine["program"].replace(sys.executable, "no-such-program")
    async with host.launcher() as launcher:
        for _ in range(2):  # the port was given back
            with pytest.raises(EngineError, match="could not be started") as error:
                await host.new(launcher).start()
    assert "no-such-program" not in str(error.value) + caplog.text


@run_async
async def test_start_timeout(host: Host) -> None:
    host.behaves("never-ready")
    host.engine["start_timeout_s"] = 1.5
    async with host.launcher() as launcher:
        with pytest.raises(EngineError, match="not ready within 1.5 s"):
            await host.new(launcher).start()
        assert host.running() == []


@pytest.mark.parametrize("wait", [0, 0.01, 0.7])
@pytest.mark.parametrize("how", ["cancel", "stop"])
@run_async
async def test_giving_up_on_a_start(host: Host, how: str, wait: float) -> None:
    host.behaves("never-ready")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        start = asyncio.create_task(instance.start())
        await asyncio.sleep(wait)
        if how == "cancel":
            start.cancel()
            with pytest.raises(asyncio.CancelledError):
                await start
        else:
            await instance.stop()
            assert host.running() == []
            with pytest.raises(EngineError, match="stopped"):
                await start
        assert host.running() == []


@run_async
async def test_stop_before_start(host: Host) -> None:
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.stop()
        assert await instance.wait_exited() is None
        with pytest.raises(EngineError, match="stopped"):
            await instance.start()


@run_async
async def test_an_unexpected_exit_is_noticed_and_the_next_start_works(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        waiting = asyncio.create_task(instance.wait_exited())
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await ask(instance, "/exit?7")
        assert await waiting == await instance.wait_exited() == "the engine ended with exit code 7"
        assert host.on_file() == []
        await host.new(launcher).start()
    # The engine wrote part of a request just before it ended.
    assert "PRIVATE" not in caplog.text


def with_draft(host: Host, name: str) -> None:
    host.files.add_file(name, 200_000)
    host.files.store["models"]["coder"]["drafts"] = {"fast": host.files.path(name)}
    host.files.store["model_defaults"]["coder"] = {"profile": {"drafting": True}}


@pytest.mark.parametrize(
    ("draft", "starts", "simple"), [("mtp.gguf", [1, 1], False), ("small.gguf", [2, 1], True)]
)
@run_async
async def test_the_engine_is_started_so_that_it_uses_the_draft(
    host: Host, monkeypatch: pytest.MonkeyPatch, draft: str, starts: list[int], simple: bool
) -> None:
    started = []
    create = asyncio.create_subprocess_exec

    async def count(*arguments: str, **options: Any) -> asyncio.subprocess.Process:
        if arguments[-1] != "--version":
            started.append(arguments)
        return await create(*arguments, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", count)
    with_draft(host, draft)
    async with host.launcher() as launcher:
        for expected in starts:  # what the draft needs is remembered
            started.clear()
            instance = host.new(launcher)
            await instance.start()
            assert len(started) == expected
            seen = await ask(instance, "/seen")
            assert host.files.path(draft) in seen["arguments"]
            assert ("draft-simple" in seen["arguments"]) is simple
            assert len(host.on_file()) == 1
            exited = asyncio.create_task(instance.wait_exited())
            await asyncio.sleep(0.05)
            assert not exited.done()  # the first process's end is not the instance's
            await instance.stop()
            assert await exited is None


@pytest.mark.parametrize(
    ("how", "draft", "expected"),
    [
        ("well", "other.gguf", "cannot use the draft with this model"),
        ("older", "mtp.gguf", "does not say whether it uses the draft"),
    ],
)
@run_async
async def test_an_engine_without_its_draft_is_a_failed_load(
    host: Host, caplog: pytest.LogCaptureFixture, how: str, draft: str, expected: str
) -> None:
    host.behaves(how)
    with_draft(host, draft)
    async with host.launcher() as launcher:
        for _ in range(2):  # the port was given back
            instance = host.new(launcher)
            with pytest.raises(EngineError, match=expected):
                await instance.start()
            assert host.running() == []
            assert host.on_file() == []
            assert await instance.wait_exited() is None
    assert ("vocabs are not compatible" in caplog.text) is (draft == "other.gguf")


@pytest.mark.parametrize("wait", [0.45, 0.6, 0.75, 0.9, 1.1])
@pytest.mark.parametrize("how", ["cancel", "stop"])
@run_async
async def test_giving_up_while_the_engine_is_started_again(
    host: Host, how: str, wait: float
) -> None:
    with_draft(host, "small.gguf")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        start = asyncio.create_task(instance.start())
        await asyncio.sleep(wait)
        if how == "cancel":
            start.cancel()
        else:
            await instance.stop()
        await asyncio.wait({start})
        if how == "cancel" and not start.cancelled():
            await instance.stop()  # it was ready before
        assert host.running() == []
        assert host.on_file() == []
        # The only port is free again.
        await host.new(launcher).start()


@pytest.mark.parametrize(
    ("how", "asked", "cut_to"),
    [("short", 8192, 2048), ("short", 2048, None), ("well", 8192, None), ("older", 8192, None)],
)
@run_async
async def test_a_context_the_engine_cuts(
    host: Host, caplog: pytest.LogCaptureFixture, how: str, asked: int, cut_to: int | None
) -> None:
    host.behaves(how)
    host.engine["context_length"]["max"] = 8192
    host.files.store["model_defaults"]["coder"] = {
        "profile": {"context_length": asked, "parallel": 2}
    }
    checked = host.files.check()
    async with (
        new_engine_session() as session,
        OneModelLauncher(checked.config, session) as launcher,
        LoadRunner(checked.config, checked.names, checked.rejected, launcher) as runner,
    ):
        for _ in range(2):  # said once for a load, not for a request
            async with runner.place("coder"):
                pass
        [load] = runner.state().loads
        assert (load.context_length, load.context_cut_to) == (asked, cut_to)
    said = [one.getMessage() for one in caplog.records if "context" in one.getMessage()]
    assert len(said) == (cut_to is not None)
    if cut_to:
        assert "coder" in said[0] and "2048" in said[0] and "8192" in said[0]


@run_async
async def test_running_requests(host: Host) -> None:
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        assert await instance.running_requests() == 0
        await ask(instance, "/busy?3")
        assert await instance.running_requests() == 3
        await ask(instance, "/busy?-1")  # it answers 500 from here on
        with pytest.raises(EngineError, match="did not say"):
            await instance.running_requests()
        await instance.stop()
        with pytest.raises(EngineError, match="did not say"):
            await instance.running_requests()


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_these_tests_take_no_port_in_use(monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    with socket.socket() as other, socket.socket() as unused:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as the fake engines do
        other.bind((address, 0))
        other.listen()
        unused.bind(("127.0.0.1", 0))
        taken, free = other.getsockname()[1], unused.getsockname()[1]
        unused.close()
        tries = iter([taken, free])
        monkeypatch.setattr(random, "randrange", lambda *_: next(tries))
        assert free_ports(1) == free


def test_these_tests_take_no_port_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two engines of one host config cannot have the same port."""
    monkeypatch.setattr(launcher_module, "_is_free", lambda address, port: True)
    tries = iter([5, 5, 3, 7, 8])
    monkeypatch.setattr(random, "randrange", lambda *_: next(tries))
    assert [free_ports(3), free_ports(3)] == [5, 8]


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
@run_async
async def test_ports_in_use_are_skipped(host: Host, address: str) -> None:
    host.use(ports=3)
    with socket.socket() as other:
        other.bind((address, host.port))
        other.listen()
        async with host.launcher() as launcher:
            instances = [host.new(launcher) for _ in range(3)]
            results = await asyncio.gather(
                *(instance.start() for instance in instances), return_exceptions=True
            )
            assert results[:2] == [None, None]
            assert [i.url for i in instances[:2]] == [
                f"http://127.0.0.1:{host.port + n}" for n in (1, 2)
            ]
            assert str(results[2]) == "every port in the engine's range is in use"


@run_async
async def test_another_programs_answer_is_not_the_engines(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program takes the port just after Berth found it free, and answers 200."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        writer.close()

    monkeypatch.setattr(launcher_module, "_is_free", lambda address, port: True)
    host.behaves("deaf")
    host.engine["start_timeout_s"] = 1.5
    async with await asyncio.start_server(answer, "127.0.0.1", host.port), host.launcher() as own:
        with pytest.raises(EngineError, match="not ready"):
            await host.new(own).start()


@run_async
async def test_what_the_engine_started_is_stopped_too(host: Host) -> None:
    host.behaves("parent")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        assert len([p for p in host.running() if "time.sleep" in " ".join(p.cmdline())]) >= 1
        await instance.stop()
        psutil.wait_procs(host.running(), timeout=2)
        assert host.running() == []


@run_async
async def test_an_exit_is_noticed_while_what_the_engine_started_runs_on(host: Host) -> None:
    host.behaves("parent")  # what it starts keeps the engine's output open
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        started = [p for p in host.running() if "time.sleep" in " ".join(p.cmdline())]
        assert started
        await ask(instance, "/exit?7")
        async with asyncio.timeout(5):
            assert await instance.wait_exited() == "the engine ended with exit code 7"
            await instance.stop()
        assert host.on_file() == []
        if sys.platform == "win32":  # It cannot be told there whose they are once it is gone.
            for process in started:
                process.kill()
        psutil.wait_procs(started, timeout=5)
        assert host.running() == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows always ends a process at once")
@run_async
async def test_an_engine_that_will_not_stop_is_killed(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 0.5)
    host.behaves("stubborn")
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        await instance.stop()
        assert host.running() == []


def will_not_stop(monkeypatch: pytest.MonkeyPatch, *available: int, footprint: int | None) -> None:
    """Engines end only when they are killed. The host has the first of `available` before that,
    and then one after the other. The last one stays."""

    def stop(process: psutil.Process, *, force: bool) -> None:
        if force:
            stop_tree(process, force=True)

    left = list(available)
    for module in (launcher_module, processes_module):
        monkeypatch.setattr(module, "STOP_TIMEOUT_S", 0.2)
        monkeypatch.setattr(module, "stop_tree", stop)
        monkeypatch.setattr(module, "GIVEN_BACK_S", 0.3)
    monkeypatch.setattr(processes_module, "LEFT_OVER_STOP_S", 0.2)
    monkeypatch.setattr(processes_module, "_footprint_with_children", lambda _: footprint)
    monkeypatch.setattr(
        processes_module, "host_memory", lambda: (128 * GB, left.pop(0) if left[1:] else left[0])
    )


@pytest.mark.parametrize(
    ("available", "footprint", "missing"),
    [
        ((20 * GB, 22 * GB), 40 * GB, 38 * GB),
        ((20 * GB, 20 * GB, 60 * GB), 40 * GB, 0),  # counted late
        ((20 * GB, 45 * GB), 40 * GB, 0),  # others have taken some
        ((20 * GB, 20 * GB), GB // 2, 0),  # too little to tell
        ((20 * GB, 20 * GB), None, 0),  # not macOS
    ],
)
@run_async
async def test_memory_that_a_killed_engine_does_not_give_back_is_noticed(
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    available: tuple[int, ...],
    footprint: int | None,
    missing: int,
) -> None:
    will_not_stop(monkeypatch, *available, footprint=footprint)
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        await asyncio.gather(instance.stop(), instance.stop())  # counted once
        assert host.running() == []
        assert launcher.not_given_back() == missing
    assert ("did not come back" in caplog.text) is (missing > 0)


@run_async
async def test_nobody_who_stops_an_engine_goes_on_before_its_memory_was_looked_for(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else another load starts meanwhile, and its memory looks like what is missing."""
    will_not_stop(monkeypatch, 20 * GB, footprint=None)
    lived = []

    def slow(process: psutil.Process) -> int:
        time.sleep(0.5)
        lived.append(process.is_running())
        return 40 * GB

    monkeypatch.setattr(processes_module, "_footprint_with_children", slow)
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        calls = [asyncio.create_task(instance.stop()) for _ in range(2)]
        await asyncio.wait(calls, return_when=asyncio.FIRST_COMPLETED)
        assert launcher.not_given_back() == 40 * GB
        await asyncio.gather(*calls)
        assert lived == [True]  # it was measured once, and before the kill
        assert launcher.not_given_back() == 40 * GB


@run_async
async def test_an_engine_that_stops_when_asked_is_not_looked_at(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(processes_module, "_footprint_with_children", lambda _: 40 * GB)
    monkeypatch.setattr(processes_module, "host_memory", lambda: (128 * GB, 20 * GB))
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        await instance.stop()
        assert launcher.not_given_back() == 0


@run_async
async def test_memory_that_an_engine_left_by_a_crash_does_not_give_back_is_noticed(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    will_not_stop(monkeypatch, 20 * GB, footprint=40 * GB)
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **own_group())
    try:
        host.file.write_text(json.dumps({"instances": [Started.of(left.pid)]}))
        async with host.launcher() as launcher:
            assert launcher.not_given_back() == 0  # Berth does not wait for it
            instance = host.new(launcher)
            starting = asyncio.create_task(instance.start())
            await asyncio.sleep(0.1)
            # What another engine takes meanwhile would look like what is missing.
            assert host.running() == []
            await starting
            assert launcher.not_given_back() == 40 * GB
    finally:
        left.kill()
        left.wait()


@run_async
async def test_an_engine_has_its_time_to_stop_only_once(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else a second call that stops it, such as when Berth ends, would start the time anew."""
    will_not_stop(monkeypatch, 20 * GB, footprint=None)
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 1.5)
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        await instance.start()
        first = asyncio.create_task(instance.stop())
        await asyncio.sleep(1)
        first.cancel()
        began = time.monotonic()
        await instance.stop()
        assert time.monotonic() - began < 1.2


@pytest.mark.parametrize("asked_to_stop", ["before the unload", "during it", "while it is killed"])
@run_async
async def test_an_unload_is_held_to_the_time_that_berth_has_to_stop(
    host: Host, monkeypatch: pytest.MonkeyPatch, asked_to_stop: str
) -> None:
    will_not_stop(monkeypatch, 20 * GB, footprint=40 * GB)
    late = asked_to_stop == "while it is killed"
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 0.2 if late else 60)
    monkeypatch.setattr(launcher_module, "GIVEN_BACK_S", 60)
    monkeypatch.setattr(stopping_module, "WHOLE_S", 2)  # so it is killed after 1 s
    stop = Stop()
    async with host.launcher(stop) as launcher:
        instance = host.new(launcher)
        await instance.start()
        if asked_to_stop == "before the unload":
            stop.ask()
        unloading = asyncio.create_task(instance.stop())
        await asyncio.sleep(0.7)
        assert (host.running() == []) is late
        began = time.monotonic()
        stop.ask()
        stop.ask()  # gives no more time
        await unloading
        assert time.monotonic() - began < 5
        assert host.running() == []
        assert launcher.not_given_back() == 0  # not looked for


@run_async
async def test_a_process_that_cannot_be_killed_does_not_keep_berth(
    host: Host, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(stopping_module, "WHOLE_S", 1.5)
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 60)
    monkeypatch.setattr(launcher_module, "stop_tree", lambda process, *, force: None)
    stop = Stop()
    async with host.launcher(stop) as launcher:
        await host.new(launcher).start()
        stop.ask()
        began = time.monotonic()
    assert time.monotonic() - began < 5
    assert "the engine of coder is still there" in caplog.text
    [left] = host.on_file()  # for the next start
    process = left.running()
    assert process is not None
    stop_tree(process, force=True)
    psutil.wait_procs([process], timeout=5)


def test_macos_gives_every_engine_a_minute_to_stop() -> None:
    assert (processes_module.STOP_TIMEOUT_S == 60) is (sys.platform == "darwin")


@run_async
async def test_after_a_crash_only_berths_own_processes_are_stopped(host: Host) -> None:
    # The same program with the same arguments, but not started by Berth.
    other = subprocess.Popen(
        [sys.executable, FAKE, "deaf", str(host.files.root)], stdout=subprocess.DEVNULL
    )
    try:
        crashed = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, TESTS / "crashing_berth.py", host.files.write()],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert crashed.stdout.strip() == f"http://127.0.0.1:{host.port}", crashed.stderr
        [left] = host.on_file()
        assert left.running()

        # The system has given a process ID on file to another program since.
        data = json.loads(host.file.read_text())
        data["instances"].append([other.pid, Started.of(other.pid).time - 100])
        host.file.write_text(json.dumps(data))

        async with host.launcher() as launcher:
            assert not left.running()
            assert host.on_file() == []
            assert other.poll() is None
            await host.new(launcher).start()  # on the same port
    finally:
        for process in psutil.Process(other.pid).children(recursive=True):
            process.kill()
        other.kill()
        other.wait()


def with_second_engine(host: Host) -> int:
    """Another engine with a port of its own, which cuts the context. It serves `other`."""
    second = free_ports(1)
    host.behaves("short")
    host.files.host["engines"]["second"] = {**host.engine, "ports": f"{second}-{second}"}
    host.behaves("well")
    host.files.store["models"]["other"] = {
        "format": "gguf",
        "files": {"model": host.files.path("draft.gguf")},
    }
    host.files.store["model_defaults"]["other"] = {"engine": "second"}
    return second


@run_async
async def test_two_one_model_engines_run_in_one_berth(host: Host) -> None:
    second = with_second_engine(host)
    checked = host.files.check()
    assert not checked.problems
    async with (
        new_engine_session() as session,
        OneModelLauncher(checked.config, session) as launcher,
        LoadRunner(checked.config, checked.names, checked.rejected, launcher) as runner,
    ):
        async with runner.place("coder") as coder, runner.place("other") as other:
            assert coder.url == f"http://127.0.0.1:{host.port}"
            assert other.url == f"http://127.0.0.1:{second}"
            assert sorted(host.engines()) == ["coder", "other"]
            for place in (coder, other):
                async with session.get(place.url + "/seen") as answer:
                    assert answer.status == 200
        cut = {load.engine: load.context_cut_to for load in runner.state().loads}
        assert cut == {"llama": None, "second": 2048}  # each has its own command
        assert len(host.on_file()) == 2
    assert host.running() == []
    assert host.on_file() == []


@run_async
async def test_after_a_crash_the_processes_of_every_one_model_engine_are_stopped(
    host: Host,
) -> None:
    second = with_second_engine(host)
    crashed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, TESTS / "crashing_berth.py", host.files.write(), "coder", "other"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    urls = [f"http://127.0.0.1:{port}" for port in (host.port, second)]
    assert crashed.stdout.split() == urls, crashed.stderr
    left = host.on_file()
    assert [each.running() is not None for each in left] == [True, True]
    async with host.launcher():
        assert not any(each.running() for each in left)
        assert host.on_file() == []


@run_async
async def test_a_data_folder_another_berth_uses(host: Host) -> None:
    async with host.launcher() as first:
        instance = host.new(first)
        await instance.start()
        with pytest.raises(ConfigError, match="another Berth is running"):
            async with host.launcher():
                pass
        assert [each.running() is not None for each in host.on_file()] == [True]
        assert await instance.running_requests() == 0
    async with host.launcher():  # free again
        pass


@run_async
async def test_a_second_berth_is_kept_out_while_the_first_cleans_up(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **own_group())
    try:
        host.file.write_text(json.dumps({"instances": [Started.of(left.pid)]}))
        cleaning, go_on = threading.Event(), threading.Event()

        def slow(processes: list[psutil.Process]) -> int:
            cleaning.set()
            go_on.wait(10)
            return stop_all(processes)

        stop_all = processes_module._stop_all
        monkeypatch.setattr(processes_module, "_stop_all", slow)

        async def enter() -> None:
            async with host.launcher():
                pass

        first = asyncio.create_task(enter())
        await asyncio.to_thread(cleaning.wait, 10)
        with pytest.raises(ConfigError, match="another Berth is running"):
            await enter()
        go_on.set()
        await first
    finally:
        left.kill()
        left.wait()


@pytest.mark.parametrize("text", ["", "[]", '{"instances": 1}', '{"instances": [[1]]}'])
@run_async
async def test_a_damaged_file_stops_nothing(host: Host, text: str) -> None:
    host.file.write_text(text)
    async with host.launcher():
        assert host.on_file() == []


@run_async
async def test_a_data_folder_that_cannot_be_written(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with host.launcher() as launcher:

        def refuse(*args: object) -> None:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(os, "replace", refuse)
        with pytest.raises(EngineError, match="data folder cannot be written"):
            await host.new(launcher).start()
        assert host.running() == []


@run_async
async def test_loads_on_real_processes(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler with this launcher; tests/test_load_runner.py has every rule with a fake."""
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.1)
    monkeypatch.setattr(loads_module, "SETTLE_S", 0.1)
    host.use(ports=2)
    store = host.files.store
    store["models"]["other"] = {"format": "gguf", "files": {"model": host.files.path("draft.gguf")}}
    # 6 MB are left beside the pool, so there is room for one of them.
    size = {"profile": {"memory_gb": 0.004}}
    store["model_defaults"] = {"coder": size, "other": size}
    checked = host.files.check()
    assert not checked.problems

    async with (
        new_engine_session() as session,
        OneModelLauncher(checked.config, session) as launcher,
        LoadRunner(checked.config, checked.names, checked.rejected, launcher) as runner,
    ):

        async def request(name: str, path: str) -> str:
            async with runner.place(name) as place, session.get(place.url + path) as answer:
                assert answer.status == 200
                await answer.read()
                return place.url

        # Two names of one load share its process.
        first, second = await asyncio.gather(request("coder", "/seen"), request("coding", "/seen"))
        assert first == second
        assert host.engines() == ["coder"]

        # A model that does not fit beside it takes its place.
        await request("other", "/seen")
        assert host.engines() == ["other"]

        # An engine that ends is started again by the next request, not before.
        await request("other", "/exit?7")
        async with asyncio.timeout(5):
            while runner.state().loads:
                await asyncio.sleep(0.02)
        assert runner.state().failed == {"other": "the engine ended with exit code 7"}
        assert host.engines() == []
        await request("other", "/seen")
        assert runner.state().failed == {}

        # A dropped request keeps its model loaded until the engine is done with it.
        working: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def long_request() -> None:
            async with runner.place("other") as place:
                async with session.get(place.url + "/busy?1"):
                    working.set_result(place.url)
                await asyncio.sleep(60)

        client = asyncio.create_task(long_request())
        url = await working
        client.cancel()
        waiting = asyncio.create_task(request("coder", "/seen"))
        await asyncio.sleep(0.5)
        assert host.engines() == ["other"]
        assert [load.in_flight for load in runner.state().loads if load.alias == "other"] == [1]
        async with session.get(url + "/busy?0"):
            pass
        await waiting
        assert host.engines() == ["coder"]
    assert host.running() == []


# --- Measured memory ---


@run_async
async def test_an_instance_is_measured_while_its_process_runs(host: Host) -> None:
    async with host.launcher() as launcher:
        instance = host.new(launcher)
        assert await instance.measure() is None
        await instance.start()
        measured = await instance.measure()
        assert measured is not None and measured.when == "now"
        assert 1_000_000 < measured.size < 1_000_000_000  # a Python program
        await instance.stop()
        assert await instance.measure() is None


def test_memory_counts_the_processes_that_one_started() -> None:
    block = "import sys; held = bytearray(b'x' * 60_000_000)"
    child = f"{block}; print('ready', flush=True); sys.stdin.read()"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    with subprocess.Popen(
        [sys.executable, "-c", parent], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            assert process.stdout.readline().strip() == b"ready"
            alone = psutil.Process(process.pid).memory_info().rss
            assert processes_module.memory_of(process.pid) > max(alone, 60_000_000)
        finally:
            process.stdin.close()  # ends the child, and so the parent
    assert processes_module.memory_of(process.pid) is None


def test_the_macos_structure_has_the_size_and_place_of_the_real_one() -> None:
    assert ctypes.sizeof(processes_module._Usage) == 96
    assert processes_module._Usage.physical_footprint.offset == 72


def test_on_macos_the_larger_number_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    resident = psutil.Process().memory_info().rss
    monkeypatch.setattr(processes_module.sys, "platform", "darwin")
    for footprint, larger in ((10**15, True), (1, False), (None, False)):
        monkeypatch.setattr(processes_module, "_footprint", lambda pid, size=footprint: size)
        size = processes_module._memory_of_one(psutil.Process())
        assert size == 10**15 if larger else resident / 2 < size < 10**12


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS has it")
def test_the_footprint_on_macos() -> None:
    held = bytearray(b"x" * 100_000_000)
    size = processes_module._footprint(os.getpid())
    assert size is not None and len(held) < size < 10**12
    assert processes_module._footprint(2**30) is None
