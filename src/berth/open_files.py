"""The system's limit on how many files a program may have open. A connection counts as one, and
each request that Berth forwards takes two: the client's and the one to the engine.

launchd on macOS gives a service 256, which is about 120 requests, and systemd 1024. That is the
soft limit, which a program may raise by itself up to the hard one, so Berth does. Its engines get
the limit it was started with. Windows has no such limit. Why this way: docs/design.md, "The limit
on open files".
"""

import errno
import logging
import os
import shutil
import sys

if sys.platform != "win32":
    import resource

log = logging.getLogger(__name__)

WANTED = 10_240
"""More than Berth needs. macOS refuses some higher numbers although its hard limit is none."""

_AT_FIRST = 0 if sys.platform == "win32" else resource.getrlimit(resource.RLIMIT_NOFILE)[0]
"""The soft limit when this was imported, so before `raise_limit`."""

_SET_AND_RUN = """
import os, resource, sys
files = resource.RLIMIT_NOFILE
resource.setrlimit(files, (int(sys.argv[1]), resource.getrlimit(files)[1]))
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as error:
    sys.exit(f"cannot be started: {error.strerror}")
"""


def raise_limit() -> None:
    """For the whole process, once at its start. Also writes the limit in force to the log."""
    if sys.platform == "win32":
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = WANTED if hard == resource.RLIM_INFINITY else min(WANTED, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (OSError, ValueError) as error:
            log.warning("the limit on open files cannot be raised: %s", type(error).__name__)
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY:
        log.info("any number of files may be open")
    else:
        about = "up to %d files may be open, enough for about %d requests at once"
        log.info(about, soft, soft // 2)


def with_first_limit(command: list[str], path: str | None) -> list[str]:
    """The command line that runs `command` with the limit Berth was started with. The process
    keeps its ID: another Python sets the limit and then becomes the program. `path` is the `PATH`
    that the program gets.

    Raises FileNotFoundError when there is no such program, which starting it would do otherwise.
    """
    if sys.platform == "win32" or resource.getrlimit(resource.RLIMIT_NOFILE)[0] == _AT_FIRST:
        return command
    if shutil.which(command[0], path=path) is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))
    return [sys.executable, "-I", "-S", "-c", _SET_AND_RUN, str(_AT_FIRST), *command]
