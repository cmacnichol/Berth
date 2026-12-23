"""Berth's own keys: one file for inference and one for the operator, read again when they change.
Only a digest of each is kept. `one_key` is for the keys Berth sends: an engine's and the catalog's.

No message holds a key or the path of a key file.
"""

import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from berth.host_config import Keys
from berth.problems import ConfigError, Problem, place

log = logging.getLogger(__name__)

RECHECK_S = 1.0
"""The files are read again at most this often, when a request needs a key."""

Access = Literal["inference", "admin"]

_IN_BOTH = "this key is also in inference_file; an inference key may not give operator access"


class _KeyFile:
    def __init__(self, path: Path, setting: str) -> None:
        self.setting = setting
        self.keys: frozenset[bytes] = frozenset()
        self.problems: list[str] = ["has not been read"]
        self._path = path
        self._seen: bytes | None = None

    def read(self) -> None:
        """A file that cannot be read leaves the keys as they were: it may be being replaced."""
        try:
            data = self._path.read_bytes()
        except OSError as error:
            self.problems = [f"the file cannot be read: {error.strerror}"]
            self._seen = None
            return
        seen = _digest(data)
        if seen != self._seen:
            self._seen = seen
            self.keys, self.problems = _parse(data)


class KeyRing:
    """Raises ConfigError when a file holds no key, a line that is no key, or the other's key."""

    def __init__(
        self, config: Keys, file: str, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._inference = _KeyFile(config.inference_file, "inference_file")
        self._admin = _KeyFile(config.admin_file, "admin_file")
        self._clock = clock
        self._read_at = 0.0
        self._problems = self._read()
        if self._problems:
            raise ConfigError(
                Problem(place(file, "keys", setting), problem)
                for setting, problem in self._problems
            )

    def allows(self, access: Access, authorization: str | None) -> bool:
        """Whether this `Authorization` header holds a key for `access`. One never gives both."""
        self._keep_current()
        given = _given(authorization)
        if given is None:
            return False
        if access == "admin":
            return self.is_admin(given)
        return _is_one_of(given, self._inference.keys)

    def admin_key(self, authorization: str | None) -> bytes | None:
        """The digest of the admin key in this header, for `is_admin` to ask about later."""
        return _given(authorization) if self.allows("admin", authorization) else None

    def is_admin(self, digest: bytes) -> bool:
        """Whether this is still an admin key."""
        self._keep_current()
        inference = _is_one_of(digest, self._inference.keys)
        admin = _is_one_of(digest, self._admin.keys)
        return admin and not inference

    def _keep_current(self) -> None:
        if self._clock() - self._read_at >= RECHECK_S:
            problems = self._read()
            for setting, problem in problems:
                if (setting, problem) not in self._problems:
                    log.error("keys.%s: %s", setting, problem)
            self._problems = problems

    def _read(self) -> list[tuple[str, str]]:
        """Gives what is wrong now, by setting."""
        self._read_at = self._clock()
        problems = []
        for file in (self._inference, self._admin):
            file.read()
            problems += [(file.setting, problem) for problem in file.problems]
        if self._inference.keys & self._admin.keys:
            problems.append(("admin_file", _IN_BOTH))
        return problems


class BadKey(Exception):
    """Why a key that Berth has to send cannot be used."""


def one_key(text: str) -> str:
    """The only key in a file or an environment variable. Raises BadKey."""
    key = text.strip()
    if not key:
        raise BadKey("it holds no key")
    if not _is_key(key):
        raise BadKey("it must hold one key and nothing else, without spaces or special characters")
    return key


def is_key(authorization: str | None, key: str) -> bool:
    """Whether this `Authorization` header holds this key."""
    given = _given(authorization)
    return given is not None and hmac.compare_digest(given, _digest(key.encode()))


def key_in_file(path: Path) -> str:
    """Raises BadKey."""
    try:
        return one_key(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        raise BadKey("its key file cannot be read") from None


def _is_key(text: str) -> bool:
    return text.isascii() and text.isprintable() and " " not in text


def _parse(data: bytes) -> tuple[frozenset[bytes], list[str]]:
    """One key per line. Empty lines and lines that start with `#` are skipped."""
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return frozenset(), ["the file is not UTF-8 text"]
    keys, problems = set(), []
    for number, line in enumerate(lines, 1):
        key = line.strip()
        if not key or key.startswith("#"):
            continue
        if _is_key(key):
            keys.add(_digest(key.encode()))
        else:
            problems.append(f"line {number} is not a key: it holds a space or a special character")
    if not keys and not problems:
        problems.append("the file holds no key")
    return frozenset(keys), problems


def _given(authorization: str | None) -> bytes | None:
    """The digest of the key in an `Authorization` header."""
    scheme, _, key = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return _digest(key.strip().encode("utf-8", "surrogateescape"))


def _digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _is_one_of(given: bytes, keys: frozenset[bytes]) -> bool:
    """Takes the same time whichever key matches, or none."""
    found = False
    for key in keys:
        found |= hmac.compare_digest(given, key)
    return found
