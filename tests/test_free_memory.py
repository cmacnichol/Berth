"""What counts as free memory on macOS, with made-up readings: docs/design.md, "Free memory"."""

import ctypes
import os
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from conftest import Files
from fake_omlx import FakeOmlx
from serving import run_async
from test_launcher import free_ports
from test_omlx import omlx, quick  # noqa: F401  fixtures

from berth import processes, serve
from berth.engines import Engines
from berth.forward import new_engine_session
from berth.memory import EngineProcess, MacPages, _wired_files, free_on_macos
from berth.processes import Killed, ProcessAt, Started

GB = 1_000_000_000
MAC = 128 * GB

IDLE = MacPages(
    free=70 * GB,
    speculative=1 * GB,
    active=20 * GB,
    inactive=15 * GB,
    wired=8 * GB,
    file_backed=6 * GB,  # all of them may be among the inactive and speculative ones
    compressed=0,
)
"""Nothing is loaded, and nothing was."""


def with_file(pages: MacPages, size: int) -> MacPages:
    """A file of this size was read, and macOS calls its pages active."""
    return replace(
        pages,
        free=pages.free - size,
        active=pages.active + size,
        file_backed=pages.file_backed + size,
    )


def in_use(pages: MacPages, size: int) -> MacPages:
    """The GPU works with a file of this size."""
    return replace(pages, free=pages.free - size, wired=pages.wired + size)


def plain(pages: MacPages) -> int:
    """`available` of psutil."""
    return pages.free + pages.inactive


MAPPED = EngineProcess(resident=37 * GB, footprint=2 * GB)
"""It maps a file of 35 GB."""
NOT_MAPPED = EngineProcess(resident=38 * GB, footprint=37 * GB)


def test_the_file_of_an_unloaded_model_counts_as_free() -> None:
    hidden = 10 * GB  # file pages that may be among the inactive and speculative ones already
    assert free_on_macos(MAC, IDLE, ()) == plain(IDLE)
    pages = with_file(IDLE, 35 * GB)
    assert free_on_macos(MAC, pages, ()) == plain(pages) + 35 * GB - hidden


def test_the_file_of_a_loaded_model_does_not() -> None:
    """In use it is wired. Later it is active or inactive: then all of it comes off, as if none of
    the inactive pages were another program's own."""
    pages = in_use(IDLE, 35 * GB)
    assert free_on_macos(MAC, pages, [MAPPED]) == plain(pages)
    before = free_on_macos(MAC, IDLE, ())
    assert before is not None
    active = with_file(IDLE, 35 * GB)
    inactive = replace(active, active=20 * GB, inactive=50 * GB)
    for pages in (active, inactive):
        free = free_on_macos(MAC, pages, [MAPPED])
        assert free is not None and before - 45 * GB <= free <= before - 35 * GB


def test_two_loaded_models_and_one_that_is_gone() -> None:
    other = EngineProcess(resident=21 * GB, footprint=1 * GB)
    both = in_use(in_use(IDLE, 35 * GB), 20 * GB)
    assert free_on_macos(MAC, both, [MAPPED, other]) == plain(both)
    # The larger one is gone. The smaller one's 20 GB are still taken off.
    one = with_file(in_use(IDLE, 20 * GB), 35 * GB)
    assert free_on_macos(MAC, one, [other]) == plain(one) + 5 * GB
    none = with_file(with_file(IDLE, 20 * GB), 35 * GB)
    assert free_on_macos(MAC, none, []) == plain(none) + 45 * GB


def test_a_file_that_is_loaded_again_is_in_use_again() -> None:
    loaded, gone = in_use(IDLE, 35 * GB), with_file(IDLE, 35 * GB)
    free = [
        free_on_macos(MAC, pages, there)
        for pages, there in ((loaded, [MAPPED]), (gone, []), (loaded, [MAPPED]))
    ]
    assert free == [plain(loaded), plain(gone) + 25 * GB, plain(loaded)]


def test_speculative_pages_are_not_counted_twice() -> None:
    """They are free and file-backed."""
    pages = replace(IDLE, speculative=40 * GB, file_backed=40 * GB, inactive=0)
    assert free_on_macos(MAC, pages, ()) == plain(pages)


def test_what_is_compressed_may_hide_mapped_pages() -> None:
    """5 GB of the engine are compressed: in its footprint, and not resident."""
    pages = replace(with_file(IDLE, 35 * GB), compressed=5 * GB)
    shrunk = EngineProcess(resident=35 * GB, footprint=5 * GB)
    found = free_on_macos(MAC, pages, [shrunk])
    assert found is not None and found <= plain(pages)
    # It hides no more than is resident, and nothing when no engine is there.
    small = EngineProcess(resident=1 * GB, footprint=1 * GB)
    assert free_on_macos(MAC, pages, [small]) == plain(pages) + 24 * GB
    assert free_on_macos(MAC, pages, []) == plain(pages) + 25 * GB


def test_an_engine_with_memory_that_is_not_resident_may_have_mapped_all_that_is() -> None:
    pages = with_file(IDLE, 35 * GB)
    engine = EngineProcess(resident=16 * GB, footprint=17 * GB)
    assert free_on_macos(MAC, pages, [engine]) == plain(pages) + 25 * GB - 16 * GB


def test_an_unmapped_model_takes_little_off() -> None:
    pages = with_file(replace(IDLE, free=33 * GB, wired=45 * GB), 30 * GB)
    assert free_on_macos(MAC, pages, [NOT_MAPPED]) == plain(pages) + 20 * GB - 1 * GB


def read(*gb: float) -> MacPages:
    return MacPages(*(round(one * GB) for one in gb))


BEFORE = read(100.35, 0.12, 7.10, 25.71, 3.39, 27.84, 0.15)
LARGE = EngineProcess(round(41.50 * GB), round(0.63 * GB))
SMALL = EngineProcess(round(1.16 * GB), round(0.30 * GB))


@pytest.mark.parametrize(
    ("pages", "engines", "system", "free"),
    [
        (BEFORE, [], 126.06, 128.07),
        (read(57.32, 0.15, 7.80, 26.65, 44.77, 29.38, 0.15), [LARGE], 83.97, 83.97),
        (read(57.33, 0.15, 9.77, 66.01, 3.43, 70.30, 0.15), [LARGE], 123.34, 86.61),
        (read(56.61, 0.06, 9.24, 59.44, 11.25, 62.90, 0.15), [LARGE], 116.05, 78.58),
        (read(58.15, 0.15, 9.00, 66.01, 3.38, 70.29, 0.15), [], 124.16, 128.29),
        (read(57.62, 0.12, 7.37, 67.20, 4.35, 69.50, 0.15), [SMALL], 124.82, 125.99),
    ],
    ids=[
        "before",
        "in use",
        "idle for 5 minutes",
        "idle beside another program on the GPU",
        "gone",
        "gone beside another",
    ],
)
def test_what_was_read_on_a_mac(
    pages: MacPages, engines: list[EngineProcess], system: float, free: float
) -> None:
    """With a real llama-server that maps its file: docs/design.md, "File pages on macOS". Once it
    is idle its pages are inactive, and the system says that they are free."""
    total = round(137.44 * GB)
    found = free_on_macos(total, pages, engines)
    assert found is not None
    assert abs(plain(pages) - system * GB) < 0.02 * GB
    assert abs(found - free * GB) < 0.03 * GB


def test_which_engines_have_their_files_wired() -> None:
    """All of a model is wired, or none of it."""
    large, small = MAPPED, EngineProcess(resident=11 * GB, footprint=1 * GB)
    for size, expected in [
        (0, 0),
        (10 * GB, 0),
        (16 * GB, 10 * GB),
        (40 * GB, 35 * GB),  # the smaller one would leave 29 GB unexplained
        (52 * GB, 45 * GB),
    ]:
        assert _wired_files([small, large], size, 4 * GB) == expected
    assert _wired_files([large, NOT_MAPPED], 42 * GB, 4 * GB) == 1 * GB  # it can be either
    assert _wired_files([large] * 30, 10**15, 4 * GB) == 350 * GB
    assert _wired_files([], 5 * GB, 4 * GB) == 0


def test_it_is_never_more_than_the_engines_leave() -> None:
    """The pages of a loaded model can be inactive too."""
    pages = replace(IDLE, free=40 * GB, active=10 * GB, inactive=55 * GB, file_backed=40 * GB)
    assert plain(pages) == 95 * GB
    not_resident = EngineProcess(resident=1 * GB, footprint=37 * GB)
    assert free_on_macos(MAC, pages, [not_resident]) == MAC - 37 * GB
    assert free_on_macos(MAC, pages, [EngineProcess(200 * GB, 0)]) == 0


@pytest.mark.parametrize(
    "wrong",
    [
        {"free": -1},
        {"wired": 100 * GB},
        {"speculative": 71 * GB},
        {"file_backed": 37 * GB},
        {"compressed": -1},
        {"free": 0, "speculative": 0, "active": 0, "inactive": 0, "file_backed": 0},
    ],
)
def test_numbers_that_make_no_sense_are_not_used(wrong: dict[str, int]) -> None:
    assert free_on_macos(MAC, replace(IDLE, **wrong), ()) is None


def test_the_pages_of_loaded_models_never_count_whatever_is_loaded() -> None:
    """A Mac made up page by page."""
    chance = random.Random(189)
    added = lowered = 0
    for _ in range(3000):
        pages = dict.fromkeys(("free", "active", "inactive", "wired", "speculative"), 0)
        file_backed = compressed = not_needed = hidden = 0
        engines = []
        for kind in chance.choices(("engine", "gone", "other"), k=chance.randrange(6)):
            mapped = {queue: chance.randrange(8) for queue in ("active", "inactive", "wired")}
            own = {queue: chance.randrange(4) for queue in ("active", "inactive", "wired")}
            away = chance.choice((0, 0, chance.randrange(4)))
            if kind != "engine":
                mapped["wired"] = 0
                # Of another program this is a mistake that is accepted.
                not_needed += mapped["active"] + mapped["inactive"]
            for queue, size in mapped.items():
                pages[queue] += size
                file_backed += size if queue != "wired" else 0
            if kind == "gone":
                continue
            compressed += away
            for queue, size in own.items():
                pages[queue] += size
            not_needed += own["inactive"]  # as the system has it
            if kind == "engine":
                has = sum(own.values())
                engines.append(EngineProcess(sum(mapped.values()) + has, has + away))
                hidden += away
        pages["speculative"] = chance.randrange(5)
        pages["free"] = pages["speculative"] + chance.randrange(20)
        file_backed += pages["speculative"]
        total = sum(pages.values()) - pages["speculative"] + 2
        given = MacPages(**pages, file_backed=file_backed, compressed=compressed)
        free = free_on_macos(total, given, engines)
        if free is None:
            assert not any((given.free, given.active, given.inactive))
            continue
        assert free <= total - sum(one.memory for one in engines)
        # A model that is not in use can be taken for what others, or other engines, have wired.
        assert free <= given.free + not_needed + given.wired + hidden
        if not engines:
            assert plain(given) <= free
        added += free > plain(given)
        lowered += free < plain(given)
    assert min(added, lowered) > 100


# The system's calls.


def test_the_macos_statistics_have_the_form_of_the_real_ones() -> None:
    """Of `vm_statistics64` up to `swapped_count`, which is `HOST_VM_INFO64_REV1_COUNT`."""
    form = processes._VmStatistics
    assert ctypes.sizeof(form) == 152
    assert (form.speculative.offset, form.external.offset) == (92, 136)
    assert form.uncompressed_in_compressor.offset == 144


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS has it")
def test_the_pages_of_macos() -> None:
    """Against `vm_stat`, which leaves the speculative pages out of the free ones. Both move."""
    pages = processes._pages_of_macos()
    assert pages is not None
    text = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, check=True).stdout
    size = int(re.findall(r"page size of (\d+) bytes", text)[0])
    shown = {
        name: int(count) * size for name, count in re.findall(r'"?([^"\n]+)"?: +(\d+)\.', text)
    }
    for name, ours in {
        "Pages free": pages.free - pages.speculative,
        "Pages active": pages.active,
        "Pages inactive": pages.inactive,
        "Pages wired down": pages.wired,
        "File-backed pages": pages.file_backed,
        "Pages stored in compressor": pages.compressed,
    }.items():
        assert abs(ours - shown[name]) < 1.5 * GB, name
    assert free_on_macos(psutil.virtual_memory().total, pages, ()) is not None
    [own] = processes.engine_processes([Started.of(os.getpid())]) or []
    assert 0 < own.footprint < 10**12


def on_a_mac(monkeypatch: pytest.MonkeyPatch, pages: MacPages | None) -> None:
    monkeypatch.setattr(processes.sys, "platform", "darwin")
    monkeypatch.setattr(processes, "_pages_of_macos", lambda: pages)
    shown = SimpleNamespace(total=MAC, available=plain(IDLE) - 1)  # read a moment before
    monkeypatch.setattr(processes.psutil, "virtual_memory", lambda: shown)


Ask = Callable[[], Collection[EngineProcess] | None]


@pytest.mark.parametrize(
    ("pages", "engines", "free"),
    [
        (with_file(IDLE, 35 * GB), lambda: [], plain(IDLE) - 10 * GB),
        (with_file(IDLE, 35 * GB), None, plain(IDLE) - 1),
        (with_file(IDLE, 35 * GB), lambda: None, plain(IDLE) - 1),
        (None, lambda: [], plain(IDLE) - 1),
        (replace(IDLE, file_backed=MAC), lambda: [], plain(IDLE) - 1),
    ],
    ids=["known", "not asked", "an engine is not known", "no reading", "a senseless reading"],
)
def test_the_lower_number_when_something_is_not_known(
    monkeypatch: pytest.MonkeyPatch, pages: MacPages | None, engines: Ask | None, free: int
) -> None:
    on_a_mac(monkeypatch, pages)
    assert processes.host_memory(engines) == (MAC, free)


def test_other_systems_ask_for_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    on_a_mac(monkeypatch, IDLE)
    monkeypatch.setattr(processes.sys, "platform", "linux")
    assert processes.host_memory(lambda: pytest.fail("asked")) == (MAC, plain(IDLE) - 1)


def test_what_a_killed_engine_had_mapped_does_not_hide_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its footprint did not come back. Its file pages are nobody's now, and say nothing of that."""
    on_a_mac(monkeypatch, with_file(IDLE, 35 * GB))
    assert Killed(footprint=10 * GB, available=plain(IDLE) - 1).missing() == 10 * GB


def test_the_processes_of_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = (
        "import subprocess, sys; child = subprocess.Popen([sys.executable, '-c',"
        " 'print(1, flush=True); input()'], stdin=subprocess.PIPE); input()"
    )
    sizes: dict[int, int | None] = {}
    monkeypatch.setattr(processes, "_footprint", lambda pid: sizes.get(pid, 5))
    with subprocess.Popen(
        [sys.executable, "-c", parent], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            assert process.stdout.readline().strip() == b"1"
            started = Started.of(process.pid)
            found = processes.engine_processes([started, started])
            count = 1 + len(psutil.Process(process.pid).children(recursive=True))
            assert found is not None and len(found) == count >= 2
            assert all(one.resident > 1_000_000 and one.footprint == 5 for one in found)
            # Another program that has the ID now is no engine.
            assert processes.engine_processes([Started(started.pid, started.time - 100)]) == []
            sizes[process.pid] = None
            assert processes.engine_processes([started]) is None
        finally:
            process.stdin.close()
    assert processes.engine_processes([started]) == []


def test_a_process_that_the_system_does_not_show_is_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(_: Any) -> None:
        raise psutil.AccessDenied

    monkeypatch.setattr(processes, "_footprint", lambda _: 5)
    own = Started.of(os.getpid())
    for name in ("memory_info", "children", "create_time"):
        with monkeypatch.context() as patch:
            patch.setattr(psutil.Process, name, lambda *_, **__: refused(None))
            assert processes.engine_processes([own]) is None
    assert processes.engine_processes([own])


def test_the_process_at_a_port(monkeypatch: pytest.MonkeyPatch) -> None:
    port = free_ports(1)
    at = ProcessAt(port)
    there = [os.getpid()]  # all processes would take a minute on Windows
    monkeypatch.setattr(processes.psutil, "pids", lambda: there)
    assert at.find() == ()
    listening = (
        f"import socket; s = socket.create_server(('127.0.0.1', {port}));"
        " print(1, flush=True); input()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", listening], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdout.readline()
            there += [process.pid, *(one.pid for one in psutil.Process(process.pid).children())]
            assert at.find() == ()  # it does not look through all processes each time
            at._search_from = time.monotonic()
            [found] = at.find()
            assert found.running()
            there.clear()
            assert at.find() == (found,)  # it is remembered while it runs
        finally:
            process.stdin.close()
    assert at.find() == ()


# What Berth counts as an engine.


@run_async
async def test_an_omlx_counts_as_an_engine(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[Started] | None] = []

    def read(engines: Callable[[], Any]) -> tuple[int, int]:
        asked.append(engines())
        return MAC, GB

    monkeypatch.setattr("berth.engines.host_memory", read)
    monkeypatch.setattr("berth.engines.engine_processes", lambda started: started)
    files.host["engines"]["omlx"]["endpoint"] = f"http://127.0.0.1:{free_ports(1)}"
    checked = files.check()
    async with (
        new_engine_session() as session,
        Engines(checked.config, session, checked.keys) as engines,
    ):
        left, there = Started(1, 2.0), Started(3, 4.0)
        monkeypatch.setattr(engines._one_model.file, "running", lambda: (left,))
        [attached] = engines._attached.values()
        await attached.look()
        assert attached.not_running
        monkeypatch.setattr(attached.process, "find", lambda: ())
        assert await engines.host_memory() == (MAC, GB)
        assert asked.pop() == [left]
        async with omlx.running():
            attached.url = omlx.url
            await attached.look()
            assert not attached.not_running
            await engines.host_memory()
            assert asked.pop() is None
            monkeypatch.setattr(attached.process, "find", lambda: (there,))
            await engines.host_memory()
            assert asked.pop() == [left, there]


@run_async
async def test_berth_serves_with_the_number_that_knows_the_engines(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Built(Exception):
        pass

    def built(*_: Any, host_memory: Any) -> None:
        assert host_memory.__func__ is Engines.host_memory
        raise Built

    monkeypatch.setattr(serve, "LoadRunner", built)
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    with pytest.raises(Built):
        await serve.run(files.check(), "berth.yml", serve.Stop())
