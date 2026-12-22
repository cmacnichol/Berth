"""Stopping processes Berth started, now or before a crash, and never any other.

A process ID alone does not say whose a process is: the system uses it again. Together with the
time the process started it does, so both are kept in `instances.json` in the data folder. A lock
on `instances.lock` beside it keeps a second Berth out.
"""

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import IO, Any, NamedTuple

import psutil

from berth.problems import ConfigError, Problem

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

FILE_NAME = "instances.json"
LOCK_NAME = "instances.lock"
STOP_TIMEOUT_S = 10
"""How long a process may take to stop when asked, before it is killed."""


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
            await asyncio.to_thread(_stop_all, processes)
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


def _stop_all(processes: list[psutil.Process]) -> None:
    for force, timeout in ((False, STOP_TIMEOUT_S), (True, 5)):
        for process in processes:
            stop_tree(process, force=force)
        gone, processes = psutil.wait_procs(processes, timeout=timeout)
        for process in gone:
            stop_rest(process.pid)
