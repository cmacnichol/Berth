"""Berth's own keys: one file for inference and one for the operator, read again when they change.
Only a digest of each is kept, and with an inference key the name of its client. `one_key` is for
the keys Berth sends: an engine's and the catalog's.

No message holds a key, anything else from a line or the path of a key file.
"""

import hashlib
import hmac
import logging
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, NamedTuple

from berth.host_config import Keys
from berth.problems import ConfigError, Problem, place

log = logging.getLogger(__name__)

RECHECK_S = 1.0
"""The files are read again at most this often, when a request needs a key."""

Access = Literal["inference", "admin"]

UNNAMED = "unnamed"
"""The client of an inference key without a name. No name may be the same."""

_CLIENT = "client="
_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")

_IN_BOTH = "this key is also in inference_file; an inference key may not give operator access"
_NO_KEY = "is not a key: it holds a space or a special character"
_NO_CLIENT = f"holds more than a key: only {_CLIENT}<name> may follow, after a space"
_NO_NAME = (
    f"has a wrong name after {_CLIENT}: 1 to 40 letters, digits, '-', '_' and '.', "
    f"but not '{UNNAMED}'"
)
_ONLY_A_NAME = f"starts with {_CLIENT}: the key comes first"


class _Holder(NamedTuple):
    """What a key file says of one key."""

    line: int
    client: str = UNNAMED


class _KeyFile:
    def __init__(self, path: Path, setting: str, *, names_clients: bool = False) -> None:
        self.setting = setting
        self.keys: dict[bytes, _Holder] = {}
        """By digest."""
        self.problems: list[str] = ["has not been read"]
        self._path = path
        self._names_clients = names_clients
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
            self.keys, self.problems = _parse(data, self._names_clients)


class KeyRing:
    """Raises ConfigError when a file holds no key, a line that is wrong, or the other's key. Later
    such a line is only ignored and logged."""

    def __init__(
        self, config: Keys, file: str, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._inference = _KeyFile(config.inference_file, "inference_file", names_clients=True)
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
        if access == "inference":
            return self.client(authorization) is not None
        given = _given(authorization)
        return given is not None and self.is_admin(given)

    def client(self, authorization: str | None) -> str | None:
        """The name of the client whose inference key this `Authorization` header holds, `UNNAMED`
        for a key without one. None when it holds no inference key."""
        self._keep_current()
        given = _given(authorization)
        holder = None if given is None else _holder(given, self._inference.keys)
        return None if holder is None else holder.client

    def admin_key(self, authorization: str | None) -> bytes | None:
        """The digest of the admin key in this header, for `is_admin` to ask about later."""
        return _given(authorization) if self.allows("admin", authorization) else None

    def is_admin(self, digest: bytes) -> bool:
        """Whether this is still an admin key."""
        self._keep_current()
        inference = _holder(digest, self._inference.keys)
        admin = _holder(digest, self._admin.keys)
        return admin is not None and inference is None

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
        problems += [
            (self._admin.setting, f"line {holder.line}: {_IN_BOTH}")
            for key, holder in self._admin.keys.items()
            if key in self._inference.keys
        ]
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


class _BadLine(Exception):
    """What is wrong with a line, without anything from it."""


def _parse(data: bytes, names_clients: bool) -> tuple[dict[bytes, _Holder], list[str]]:
    """One key per line, by digest, and what is wrong. Empty lines and lines that start with `#`
    are skipped. Of two lines that differ about one key, the first counts."""
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return {}, ["the file is not UTF-8 text"]
    keys: dict[bytes, _Holder] = {}
    problems = []
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        try:
            key, client = _key_and_client(text) if names_clients else (_key(text), UNNAMED)
        except _BadLine as problem:
            problems.append(f"line {number} {problem}")
            continue
        first = keys.setdefault(_digest(key.encode()), _Holder(number, client))
        if first.client != client:
            problems.append(
                f"line {number} has the same key as line {first.line}, but not the same name"
            )
    if not keys and not problems:
        problems.append("the file holds no key")
    return keys, problems


def _key_and_client(text: str) -> tuple[str, str]:
    """From `<key>` or `<key> client=<name>`. Raises _BadLine.

    The word is needed: a name in the place of the key would open Berth to all who can guess it.
    """
    key, _, more = text.partition(" ")
    if key.startswith(_CLIENT):
        raise _BadLine(_ONLY_A_NAME)
    key, more = _key(key), more.lstrip(" ")
    if not more:
        return key, UNNAMED
    if not more.startswith(_CLIENT):
        raise _BadLine(_NO_CLIENT)
    name = more.removeprefix(_CLIENT)
    if not _NAME.fullmatch(name) or name == UNNAMED:
        raise _BadLine(_NO_NAME)
    return key, name


def _key(text: str) -> str:
    """Raises _BadLine."""
    if not _is_key(text):
        raise _BadLine(_NO_KEY)
    return text


def _given(authorization: str | None) -> bytes | None:
    """The digest of the key in an `Authorization` header."""
    scheme, _, key = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return _digest(key.strip().encode("utf-8", "surrogateescape"))


def _digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _holder(given: bytes, keys: Mapping[bytes, _Holder]) -> _Holder | None:
    """Takes the same time whichever key matches, or none."""
    found = None
    for key, holder in keys.items():
        if hmac.compare_digest(given, key):
            found = holder
    return found
