"""Stopping processes Berth started, now or before a crash, and never any other. Also how much
memory one has, and what the host has for them.

A process ID alone does not say whose a process is: the system uses it again. Together with the
time the process started it does, so both are kept in `instances.json` in the data folder. A lock
on `instances.lock` beside it keeps a second Berth out.
"""

import asyncio
import ctypes
import json
import logging
import mmap
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any, NamedTuple

import psutil

from berth.memory import EngineProcess, MacPages, free_on_macos
from berth.problems import ConfigError, Problem
from berth.units import MIB

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

FILE_NAME = "instances.json"
LOCK_NAME = "instances.lock"
MACOS_STOP_TIMEOUT_S = 60
"""Longer than elsewhere: on macOS the memory of a killed engine may not come back before the host
is restarted (docs/design.md, "Engine instances")."""
OTHER_STOP_TIMEOUT_S = 10
STOP_TIMEOUT_S = MACOS_STOP_TIMEOUT_S if sys.platform == "darwin" else OTHER_STOP_TIMEOUT_S
"""How long a process may take to stop when asked, before it is killed. While Berth itself stops it
can be less: see `berth.stopping`."""
LEFT_OVER_STOP_S = 10
"""The same for what an earlier Berth left, on every system. Berth answers nobody until then, and
such an engine has mostly been asked before."""
SEARCH_AGAIN_S = 60
"""When `ProcessAt` has found nothing."""
GIVEN_BACK_S = 10
"""How long the memory of a killed engine may take to come back before it counts as missing."""
_LEAST_MISSING = 1_000_000_000
"""Below this, what other programs do in the meantime says more than what is missing."""


class Started(NamedTuple):
    pid: int
    time: float

    @classmethod
    def of(cls, pid: int) -> "Started":
        return cls(pid, psutil.Process(pid).create_time())

    def running(self) -> psutil.Process | None:
        """The process, if it is still this one."""
        try:
            process = psutil.Process(self.pid)
            # The system may work the time out anew at each call, with a small difference.
            same = abs(process.create_time() - self.time) < 1
            return process if same and process.status() != psutil.STATUS_ZOMBIE else None
        except psutil.Error:
            return None


class InstanceFile:
    """The engine instances this Berth has running, on disk in case it crashes."""

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / FILE_NAME
        self._lock_path = data_dir / LOCK_NAME
        self._lock: IO[bytes] | None = None
        self._running: set[Started] = set()
        self.killed: Killed | None = None
        """What there was before `take_over` had to kill what was left, when all of that is gone.
        Whether the memory comes back is not looked for here."""

    async def take_over(self) -> None:
        """Keep the file for this Berth until `release`, and stop what an earlier one left running.

        Raises ConfigError while another Berth uses the data folder: its engine instances are not
        left over.
        """
        self._take_lock()
        try:
            await self._stop_left_over()
        except OSError as error:
            self.release()
            raise ConfigError(
                [Problem(FILE_NAME, f"cannot be written: {error.strerror}")]
            ) from None
        except BaseException:
            self.release()
            raise

    @contextmanager
    def while_berth_is_stopped(self) -> Iterator[None]:
        """Raises ConfigError while a Berth uses the data folder."""
        self._take_lock()
        try:
            yield
        finally:
            self.release()

    def release(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None

    def _take_lock(self) -> None:
        """The system frees the lock when Berth ends, also in a crash. No engine inherits it."""
        try:
            lock = self._lock_path.open("ab")
        except OSError as error:
            raise ConfigError([Problem(LOCK_NAME, f"cannot be opened: {error.strerror}")]) from None
        try:
            if sys.platform == "win32":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            reason = "another Berth is running with this data_dir"
            raise ConfigError([Problem(LOCK_NAME, reason)]) from None
        self._lock = lock

    async def _stop_left_over(self) -> None:
        left = self._read()
        processes = [process for started in left if (process := started.running())]
        if processes:
            log.warning("stopping %d engine instances an earlier Berth left", len(processes))
            self.killed = await asyncio.to_thread(_stop_all, processes)
            # Kept in the file, so that the next start tries again.
            self._running |= {started for started in left if started.running()}
            if self._running:
                log.error("%d of them did not stop and still use memory", len(self._running))
        self._write()

    def add(self, started: Started) -> None:
        self._running.add(started)
        self._write()

    def remove(self, started: Started) -> None:
        self._running.discard(started)
        self._write()

    def running(self) -> tuple[Started, ...]:
        """With those that are starting or stopping, and what an earlier Berth left that did not
        stop."""
        return tuple(self._running)

    def _read(self) -> list[Started]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return [Started(*each) for each in data["instances"]]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError, KeyError) as error:
            # Which processes were Berth's is not known then, so none is stopped.
            log.error("%s cannot be read (%s)", FILE_NAME, type(error).__name__)
            return []

    def _write(self) -> None:
        text = json.dumps({"instances": sorted(self._running)})
        new = self._path.with_suffix(".new")
        new.write_text(text, encoding="utf-8")
        os.replace(new, self._path)


def own_group() -> dict[str, Any]:
    """Options for starting a process that `stop_tree` can stop.

    They also keep a Ctrl-C meant for Berth from reaching the engine.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def stop_tree(process: psutil.Process, *, force: bool) -> None:
    """Stop a process started with `own_group`, and those it started itself.

    Without `force` it may first finish what it does. Windows has no request to stop that
    `llama-server` answers, so there it is always ended at once.
    """
    if sys.platform != "win32":
        _signal_group(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        return
    with suppress(psutil.Error):
        for each in (process, *process.children(recursive=True)):
            with suppress(psutil.Error):
                each.kill()


def stop_rest(pid: int) -> None:
    """Stop what a process that is gone had started itself.

    Not on Windows: its process ID may be another program's by now. A process group keeps its ID
    for as long as anything is in it.
    """
    if sys.platform != "win32":
        _signal_group(pid, signal.SIGKILL)


def _signal_group(pid: int, number: int) -> None:
    # Nobody may be left in the group. macOS says "not permitted" when only a zombie is.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, number)


def listens_on(pid: int, port: int) -> bool:
    """Whether the process, or one it started, is what listens on the port."""
    try:
        process = psutil.Process(pid)
        return any(
            connection.status == psutil.CONN_LISTEN and connection.laddr.port == port
            for each in (process, *process.children(recursive=True))
            for connection in each.net_connections("tcp")
        )
    except psutil.AccessDenied:
        return True  # The system does not say.
    except psutil.Error:
        return False


def memory_of(pid: int) -> int | None:
    """The bytes that a process, and those it started, have in memory now. None when the system
    does not say. It can be too low: docs/design.md, "Measured memory".

    Looks through all processes of the host, so call it in a thread.
    """
    try:
        process = psutil.Process(pid)
        total = _memory_of_one(process)
        for each in process.children(recursive=True):
            with suppress(psutil.NoSuchProcess):  # it has just ended
                total += _memory_of_one(each)
        return total
    except psutil.Error:
        return None


class Killed(NamedTuple):
    """What there was just before engines were killed, to see whether their memory comes back."""

    footprint: int
    available: int

    def missing(self) -> int:
        """The bytes that the host does not have back now, or 0 when it has at least half. Others
        may have taken some, so it is a sign and no proof."""
        memory = host_memory()  # without file pages: those of the engine would hide what is missing
        if memory is None:
            return 0
        missing = self.footprint - (memory[1] - self.available)
        return missing if missing > max(self.footprint // 2, _LEAST_MISSING) else 0


def before_a_kill(processes: Iterable[psutil.Process]) -> Killed | None:
    """None where it cannot be told, which is everywhere but on macOS. Looks through all processes
    of the host, so call it in a thread."""
    footprints = [_footprint_with_children(process) for process in processes]
    known = [one for one in footprints if one is not None]
    memory = host_memory()
    return Killed(sum(known), memory[1]) if known and memory is not None else None


def _footprint_with_children(process: psutil.Process) -> int | None:
    """Without the pages of a mapped model file. Once nobody uses them, macOS may still not count
    them as available, although nothing is lost."""
    if sys.platform != "darwin":
        return None
    try:
        each = [process, *process.children(recursive=True)]
    except psutil.Error:
        return None
    return sum(_footprint(one.pid) or 0 for one in each)


def host_memory(
    engines: Callable[[], Collection[EngineProcess] | None] | None = None,
) -> tuple[int, int] | None:
    """The bytes of memory the host has, and how many of them it can still give to programs. None
    when the system does not say.

    macOS leaves out file pages that nobody may need any more. With `engines`, which gives the
    processes of all engines or None when one is not known, they are counted too, as far as it is
    certain that no engine has them: docs/design.md, "File pages on macOS". It can then look through
    all processes of the host, so call it in a thread."""
    try:
        memory = psutil.virtual_memory()
    except (psutil.Error, OSError):
        return None
    free = None
    if sys.platform == "darwin" and engines is not None:
        # The pages first: what an engine maps in between is then taken off, and not missed.
        pages = _pages_of_macos()
        there = engines() if pages is not None else None
        if pages is not None and there is not None:
            free = free_on_macos(memory.total, pages, there)
    return memory.total, memory.available if free is None else free


def engine_processes(started: Iterable[Started]) -> list[EngineProcess] | None:
    """What these processes, and those they started, have on macOS. One that is gone is left out.
    None when the system does not say it of one that is there."""
    found: dict[int, EngineProcess] = {}
    for one in started:
        try:
            process = psutil.Process(one.pid)
            if abs(process.create_time() - one.time) >= 1:
                continue  # another program has its ID by now
            family = [process, *process.children(recursive=True)]
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            return None
        for each in family:
            try:
                resident: int = each.memory_info().rss
                footprint = _footprint(each.pid)
                if footprint is None:
                    if each.is_running() and each.status() != psutil.STATUS_ZOMBIE:
                        return None
                    continue
            except psutil.NoSuchProcess:  # also a zombie, which has no memory
                continue
            except psutil.Error:
                return None
            found[each.pid] = EngineProcess(resident, footprint)
    return list(found.values())


class ProcessAt:
    """The process of a multi-model engine, which Berth did not start: what listens on its port."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._found: tuple[Started, ...] = ()
        self._search_from = 0.0
        self._told = False

    def find(self) -> tuple[Started, ...]:
        """Empty when there is none, or the system does not say, as for one of another account.
        Looks through all processes of the host, so call it in a thread."""
        if self._found and all(one.running() for one in self._found):
            return self._found
        if not self._found and time.monotonic() < self._search_from:
            return ()
        found = []
        for pid in psutil.pids():
            with suppress(psutil.Error, OSError):
                if any(
                    connection.status == psutil.CONN_LISTEN and connection.laddr.port == self._port
                    for connection in psutil.Process(pid).net_connections("tcp")
                ):
                    found.append(Started.of(pid))
        self._found, self._search_from = tuple(found), time.monotonic() + SEARCH_AGAIN_S
        if not found and not self._told:
            self._told = True
            log.info(
                "the process on port %d cannot be seen, so file pages that no engine needs any "
                "more may not count as free memory",
                self._port,
            )
        return self._found


def gpu_limit() -> int | None:
    """The bytes that macOS lets the GPU use, by its setting `iogpu.wired_limit_mb`, and 0 when none
    is set. None on another system, and when the setting is not there or makes no sense.

    Berth never changes it: docs/design.md, "The GPU limit of macOS"."""
    if sys.platform != "darwin":
        return None
    limit = _setting_of_macos(b"iogpu.wired_limit_mb")
    return limit * MIB if limit is not None and limit >= 0 else None


def _setting_of_macos(name: bytes) -> int | None:
    """What `sysctl -n` shows for a setting that is a whole number, of 32 or 64 bits."""
    value, size = (ctypes.c_uint8 * 8)(), ctypes.c_size_t(8)
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.dylib")
        # The last two are for a new value: there is none.
        failed = library.sysctlbyname(name, value, ctypes.byref(size), None, ctypes.c_size_t(0))
    except (OSError, AttributeError):
        return None
    if failed or size.value not in (4, 8):
        return None
    return int.from_bytes(bytes(value)[: size.value], sys.byteorder, signed=True)


def _memory_of_one(process: psutil.Process) -> int:
    resident: int = process.memory_info().rss
    if sys.platform != "darwin":
        return resident
    # Each leaves out what the other has: the pages of a mapped model file, or GPU buffers.
    return max(resident, _footprint(process.pid) or 0)


class _VmStatistics(ctypes.Structure):
    """`vm_statistics64` of macOS, from <mach/vm_statistics.h>, without `swapped_count` at its end,
    which older systems do not have. All but the counts of events are numbers of pages."""

    _fields_ = [
        ("free", ctypes.c_uint32),
        ("active", ctypes.c_uint32),
        ("inactive", ctypes.c_uint32),
        ("wired", ctypes.c_uint32),
        ("zero_fills", ctypes.c_uint64),
        ("reactivations", ctypes.c_uint64),
        ("page_ins", ctypes.c_uint64),
        ("page_outs", ctypes.c_uint64),
        ("faults", ctypes.c_uint64),
        ("copy_on_write_faults", ctypes.c_uint64),
        ("lookups", ctypes.c_uint64),
        ("hits", ctypes.c_uint64),
        ("purges", ctypes.c_uint64),
        ("purgeable", ctypes.c_uint32),
        ("speculative", ctypes.c_uint32),
        ("decompressions", ctypes.c_uint64),
        ("compressions", ctypes.c_uint64),
        ("swap_ins", ctypes.c_uint64),
        ("swap_outs", ctypes.c_uint64),
        ("compressor", ctypes.c_uint32),
        ("throttled", ctypes.c_uint32),
        ("external", ctypes.c_uint32),
        ("internal", ctypes.c_uint32),
        ("uncompressed_in_compressor", ctypes.c_uint64),
    ]


_HOST_VM_INFO64 = 4
"""From <mach/host_info.h>."""


def _pages_of_macos() -> MacPages | None:
    """What `vm_stat` shows. psutil leaves out the file-backed pages. None when the system does not
    say it."""
    statistics = _VmStatistics()
    size = ctypes.sizeof(statistics) // ctypes.sizeof(ctypes.c_int)
    count = ctypes.c_uint32(size)
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.dylib")
        library.mach_host_self.restype = ctypes.c_uint32
        host = ctypes.c_uint32(library.mach_host_self())
        try:
            failed = library.host_statistics64(
                host, ctypes.c_int(_HOST_VM_INFO64), ctypes.byref(statistics), ctypes.byref(count)
            )
        finally:
            own = ctypes.c_uint32.in_dll(library, "mach_task_self_")
            library.mach_port_deallocate(own, host)
    except (OSError, AttributeError, ValueError):
        return None
    if failed or count.value < size:
        return None
    return MacPages(
        free=statistics.free * mmap.PAGESIZE,
        speculative=statistics.speculative * mmap.PAGESIZE,
        active=statistics.active * mmap.PAGESIZE,
        inactive=statistics.inactive * mmap.PAGESIZE,
        wired=statistics.wired * mmap.PAGESIZE,
        file_backed=statistics.external * mmap.PAGESIZE,
        compressed=statistics.uncompressed_in_compressor * mmap.PAGESIZE,
    )


class _Usage(ctypes.Structure):
    """`rusage_info_v0` of macOS, from <sys/resource.h>."""

    _fields_ = [
        ("uuid", ctypes.c_uint8 * 16),
        ("user_time", ctypes.c_uint64),
        ("system_time", ctypes.c_uint64),
        ("package_idle_wakeups", ctypes.c_uint64),
        ("interrupt_wakeups", ctypes.c_uint64),
        ("page_ins", ctypes.c_uint64),
        ("wired_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("physical_footprint", ctypes.c_uint64),
        ("started", ctypes.c_uint64),
        ("ended", ctypes.c_uint64),
    ]


def _footprint(pid: int) -> int | None:
    """What Activity Monitor on macOS shows as a process's memory. psutil does not have it."""
    usage = _Usage()
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        failed = libproc.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(0), ctypes.byref(usage))
    except (OSError, AttributeError):
        return None
    return None if failed else usage.physical_footprint


def _stop_all(processes: list[psutil.Process]) -> Killed | None:
    """What there was before the kill, if one was needed and worked."""
    killed = None
    for force, timeout in ((False, LEFT_OVER_STOP_S), (True, 5)):
        if force and processes:
            killed = before_a_kill(processes)
        for process in processes:
            stop_tree(process, force=force)
        gone, processes = psutil.wait_procs(processes, timeout=timeout)
        for process in gone:
            stop_rest(process.pid)
    return None if processes else killed  # one that is still there has not given back anything
