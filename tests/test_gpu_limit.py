"""What macOS lets the GPU use, and the warning when the memory budget is above it. The tests give
the number themselves, so that they run on every system."""

import ctypes
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import pytest
from conftest import Files
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import door, echo
from test_web_ui import part

from berth import cli, management, processes
from berth.cli import main
from berth.memory import above_gpu_limit

GB = 1_000_000_000
MIB = 1024 * 1024
MAC = 128 * 1024 * MIB
"""The memory of a Mac with 128 GB, as its maker counts them: 137.4 GB in Berth's."""


# --- When there is a warning, and what it says ---


def test_a_budget_above_the_limit_names_both_numbers_and_what_to_change() -> None:
    warning = above_gpu_limit(110 * GB, 102_400 * MIB, MAC)
    assert warning == (
        "The memory budget is 110 GB, and macOS lets the GPU use 107.3 GB (iogpu.wired_limit_mb is "
        "102400). Models may not get all of the budget. Lower memory.budget_gb, "
        "or raise iogpu.wired_limit_mb."
    )


def test_a_budget_of_the_number_shown_is_not_above_the_limit() -> None:
    """In GB, 102400 MiB are 107.37: rounded as usual that would be more than the limit."""
    assert above_gpu_limit(107_300_000_000, 102_400 * MIB, MAC) is None
    assert above_gpu_limit(107_400_000_000, 102_400 * MIB, MAC) is not None


@pytest.mark.parametrize("budget", [1, 102_400 * MIB])
def test_a_limit_at_or_above_the_budget_is_fine(budget: int) -> None:
    assert above_gpu_limit(budget, 102_400 * MIB, MAC) is None
    assert above_gpu_limit(budget, 102_400 * MIB, None) is None


def test_without_a_limit_the_default_of_the_system_is_an_estimate() -> None:
    warning = above_gpu_limit(110 * GB, 0, MAC)
    assert warning == (
        "The memory budget is 110 GB, and no limit for the GPU is set on this Mac "
        "(iogpu.wired_limit_mb is 0). Then the default of macOS applies, about three quarters of "
        "the memory. Berth estimates that at 103 GB here. Models may not get all of the budget. "
        "Lower memory.budget_gb, or set iogpu.wired_limit_mb."
    )
    assert above_gpu_limit(103 * GB, 0, MAC) is None
    assert above_gpu_limit(110 * GB, 0, None) is None  # of how much is not known


def test_a_limit_that_is_not_known_is_no_reason_to_warn() -> None:
    assert above_gpu_limit(10**15, None, MAC) is None


# --- Reading it ---


class FakeLibrary:
    """The C library of macOS, with one setting of `size` bytes."""

    def __init__(self, value: int, size: int = 4, failed: int = 0) -> None:
        self.value, self.size, self.failed = value, size, failed
        self.asked: list[bytes] = []
        self.written: list[object] = []

    def sysctlbyname(self, name: bytes, old: Any, old_size: Any, new: Any, new_size: Any) -> int:
        self.asked.append(name)
        self.written.append((new, new_size.value))
        if not self.failed:
            room = old_size._obj.value
            assert self.size <= room
            old[: self.size] = self.value.to_bytes(self.size, sys.byteorder, signed=True)
            old_size._obj.value = self.size
        return self.failed


@pytest.fixture
def on_a_mac(monkeypatch: pytest.MonkeyPatch) -> Callable[[object], None]:
    def use(library: object) -> None:
        def load(path: str) -> object:
            if isinstance(library, Exception):
                raise library
            return library

        monkeypatch.setattr(processes.sys, "platform", "darwin")
        monkeypatch.setattr(processes.ctypes, "CDLL", load)

    return use


@pytest.mark.parametrize("size", [4, 8])
def test_the_setting_is_in_mib_and_is_only_read(
    on_a_mac: Callable[[object], None], size: int
) -> None:
    library = FakeLibrary(102_400, size)
    on_a_mac(library)
    assert processes.gpu_limit() == 107_374_182_400
    assert library.asked == [b"iogpu.wired_limit_mb"]
    assert library.written == [(None, 0)]


def test_a_setting_of_zero_is_no_limit(on_a_mac: Callable[[object], None]) -> None:
    on_a_mac(FakeLibrary(0))
    assert processes.gpu_limit() == 0


@pytest.mark.parametrize(
    "library",
    [
        FakeLibrary(0, failed=-1),  # a Mac without the setting
        FakeLibrary(-1),
        FakeLibrary(1, size=2),
        FakeLibrary(0, size=0),
        OSError("/private/path"),
        object(),  # without the function
    ],
)
def test_what_cannot_be_read_is_not_known(
    on_a_mac: Callable[[object], None], library: object
) -> None:
    on_a_mac(library)
    assert processes.gpu_limit() is None


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_other_systems_are_not_asked(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    def load(path: str) -> None:
        raise AssertionError("asked")

    monkeypatch.setattr(processes.sys, "platform", platform)
    monkeypatch.setattr(ctypes, "CDLL", load)
    assert processes.gpu_limit() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS has it")
def test_the_limit_on_macos() -> None:
    command = ["/usr/sbin/sysctl", "-n", "iogpu.wired_limit_mb"]
    said = subprocess.run(command, capture_output=True, text=True, timeout=10)
    expected = int(said.stdout) * MIB if said.returncode == 0 else None
    assert processes.gpu_limit() == expected


# --- `berth check` ---


def use(monkeypatch: pytest.MonkeyPatch, limit: int | None, total: int = MAC) -> None:
    monkeypatch.setattr(cli, "gpu_limit", lambda: limit)
    monkeypatch.setattr(cli, "host_memory", lambda: (total, total // 2))


@pytest.mark.usefixtures("no_child")
@pytest.mark.parametrize(
    ("limit", "says"),
    [
        (102_400 * MIB, "note: The memory budget is 110 GB, and macOS lets the GPU use 107.3 GB"),
        (0, "note: The memory budget is 110 GB, and no limit for the GPU is set"),
        (104_905 * MIB, None),
        (None, None),
    ],
)
@pytest.mark.parametrize("problem", [False, True])
def test_check_prints_it_as_a_note(
    files: Files,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    limit: int | None,
    says: str | None,
    problem: bool,
) -> None:
    files.host["memory"]["budget_gb"] = 110
    if problem:
        files.store["workloads"]["broken"] = {"alias": "gone"}
    use(monkeypatch, limit)
    assert main(["check", "--config", str(files.write())]) == (1 if problem else 0)
    output = capsys.readouterr()
    assert "iogpu" not in output.err
    notes = [line for line in output.out.splitlines() if line.startswith("note: ")]
    assert len(notes) == (0 if says is None else 1)
    assert all(note.startswith(says or "") for note in notes)
    assert output.out.endswith("4 names can be served\n")


@pytest.mark.usefixtures("no_child")
def test_check_when_the_system_says_nothing_of_its_memory(
    files: Files, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    files.host["memory"]["budget_gb"] = 110
    use(monkeypatch, 0)
    monkeypatch.setattr(cli, "host_memory", lambda: None)
    assert main(["check", "--config", str(files.write())]) == 0
    assert "note: " not in capsys.readouterr().out


# --- State ---


@run_async
async def test_state_has_the_limit_and_the_warning_and_loads_go_on(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = []

    def read() -> int:
        reads.append(1)
        return MIB

    monkeypatch.setattr(management, "gpu_limit", read)
    files.host["memory"]["budget_gb"] = 1
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 200
        state = await berth.state()
        assert state["host_memory"]["gpu_limit_bytes"] == MIB
        assert state["host_memory"]["gpu_limit_warning"] == above_gpu_limit(GB, MIB, None)
        # It is no part of any decision: the load is larger than the limit.
        [load] = state["loads"]
        assert (load["phase"], load["size_bytes"] > MIB) == ("loaded", True)
        assert state["memory"][0]["capacity_bytes"] == 996_000_000
    assert reads == [1]  # when Berth starts, and for no request


@pytest.mark.parametrize("limit", [None, 0, 100 * GB])
@run_async
async def test_state_without_a_reason_to_warn(
    files: Files, monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    monkeypatch.setattr(management, "gpu_limit", lambda: limit)
    async with door(files, FakeEngine(echo)) as berth:
        host = (await berth.state())["host_memory"]
        assert (host["gpu_limit_bytes"], host["gpu_limit_warning"]) == (limit, None)


@pytest.mark.parametrize("missing", [0, 38 * GB])
@run_async
async def test_state_has_the_memory_that_did_not_come_back(files: Files, missing: int) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.missing = missing
        host = (await berth.state())["host_memory"]
        assert host["not_given_back_bytes"] == missing
        if missing:
            assert "about 38 GB of its memory did not come back" in host["not_given_back_warning"]
        else:
            assert host["not_given_back_warning"] is None


def test_the_state_page_shows_that_memory_did_not_come_back() -> None:
    page = part("state.js", "function statePage(", "\n}\n")
    assert "    notGivenBackNotice(state.host_memory),\n" in page
    notice = part("state.js", "function notGivenBackNotice({", "\n}\n")
    assert "if (warning === null) return null;" in notice and 'h("p", null, warning)' in notice


def test_the_state_page_shows_the_same_text_as_a_notice() -> None:
    page = part("state.js", "function statePage(", "\n}\n")
    assert "    gpuLimitNotice(state.host_memory),\n" in page
    notice = part("state.js", "function gpuLimitNotice({ gpu_limit_warning: warning }) {", "\n}\n")
    assert "if (warning === null) return null;" in notice
    assert 'class: "notice attention"' in notice and 'h("p", null, warning)' in notice
