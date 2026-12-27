"""The file with the usage totals, `usage.sqlite3` in the data folder. Why SQLite: docs/design.md,
"Usage totals".

It is opened for each use and closed after it, so a file that was put back, moved away or damaged
while Berth runs is found at the next one. For one thread at a time. No message says more than what
kind of problem there is.
"""

import logging
import os
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

log = logging.getLogger(__name__)

FILE_NAME = "usage.sqlite3"
"""In the data folder."""

LABELS = ("client", "requested_model", "alias", "revision", "engine", "task")
"""What a row is for, beside its hour. Not known is an empty text: SQLite takes two NULLs in a key
for different values, so each write would add a row."""
AMOUNTS = (
    *("answered", "failed", "refused", "left", "placed"),
    *("input_tokens", "cached_tokens", "output_tokens", "tokens_unknown"),
    *("wait_s", "time_to_first_token_s", "time_to_first_token_requests", "total_s"),
)

Step = Literal["hour", "day", "month"]
Rows = dict[tuple[str, ...], list[float]]
"""AMOUNTS by what they are for: a time first, then LABELS or some of them. An hour is written as
`2026-12-23T09:00:00Z`, so hours can be compared and cut to a day or month as texts."""

BUSY_S = 1
"""How long another program may keep the file locked before a use of it is given up."""

_LENGTHS: Mapping[Step, int] = {"hour": 13, "day": 10, "month": 7}
"""Of the part of an hour that names its step."""
_REST = "0000-01-01T00:00:00Z"

_LAYOUTS: Sequence[str] = (
    """CREATE TABLE usage (
        hour TEXT NOT NULL,
        client TEXT NOT NULL,
        requested_model TEXT NOT NULL,
        alias TEXT NOT NULL,
        revision TEXT NOT NULL,
        engine TEXT NOT NULL,
        task TEXT NOT NULL,
        answered INTEGER NOT NULL,
        failed INTEGER NOT NULL,
        refused INTEGER NOT NULL,
        left INTEGER NOT NULL,
        placed INTEGER NOT NULL,
        input_tokens INTEGER NOT NULL,
        cached_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        tokens_unknown INTEGER NOT NULL,
        wait_s REAL NOT NULL,
        time_to_first_token_s REAL NOT NULL,
        time_to_first_token_requests INTEGER NOT NULL,
        total_s REAL NOT NULL,
        PRIMARY KEY (hour, client, requested_model, alias, revision, engine, task)
    ) WITHOUT ROWID""",
)
"""What makes each version of the layout out of the one before it, written out because it may never
change again: a new version is one more. The file holds the number of its own as `user_version`,
which is 0 in a new one."""

_COLUMNS = ("hour", *LABELS, *AMOUNTS)
_SUM = ", ".join(f"{name} = {name} + excluded.{name}" for name in AMOUNTS)
_ADD = (
    f"INSERT INTO usage ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))}) "
    f"ON CONFLICT DO UPDATE SET {_SUM}"
)

_WHY = {
    sqlite3.SQLITE_BUSY: "another program has it locked",
    sqlite3.SQLITE_LOCKED: "another program has it locked",
    sqlite3.SQLITE_FULL: "the disk is full",
    sqlite3.SQLITE_READONLY: "it may not be written",
    sqlite3.SQLITE_CANTOPEN: "it cannot be opened",
    sqlite3.SQLITE_IOERR: "the disk gives an error",
}


class Unusable(Exception):
    """The file cannot be used now, and is as it was. The message says why."""


class _Damaged(Exception):
    pass


def cut(hour: str, step: Step) -> str:
    """When the step that this hour is in begins."""
    length = _LENGTHS[step]
    return hour[:length] + _REST[length:]


class UsageFile:
    def __init__(self, path: Path) -> None:
        self._path = path

    def add(self, rows: Rows, keep_from: str) -> None:
        """Raise the rows that are there and add the others, and remove those of hours before
        `keep_from`. All of it or nothing. Raises Unusable."""

        def write(db: sqlite3.Connection) -> None:
            # Closing the connection takes back what was not committed.
            db.execute("BEGIN IMMEDIATE")
            db.executemany(_ADD, ((*key, *amounts) for key, amounts in rows.items()))
            db.execute("DELETE FROM usage WHERE hour < ?", (keep_from,))
            db.execute("COMMIT")

        self._use(write)

    def sums(
        self, begin: str, end: str, step: Step, by: Sequence[str], limit: int
    ) -> tuple[Rows, str | None]:
        """The sums from the hour `begin` up to and without `end`, for each step and each
        combination of the LABELS in `by`, at most `limit` of them, and the oldest hour in the file.
        Raises Unusable."""
        group = [f"substr(hour, 1, {_LENGTHS[step]})", *by]
        columns = ", ".join([*group, *(f"sum({name})" for name in AMOUNTS)])

        def read(db: sqlite3.Connection) -> tuple[Rows, str | None]:
            found = db.execute(
                f"SELECT {columns} FROM usage WHERE hour >= ? AND hour < ? "
                f"GROUP BY {', '.join(group)} LIMIT {limit}",
                (begin, end),
            )
            rows = {
                (cut(row[0], step), *row[1 : len(group)]): list(row[len(group) :]) for row in found
            }
            [(oldest,)] = db.execute("SELECT min(hour) FROM usage")
            return rows, oldest

        return self._use(read)

    def _use[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        """Do it, in a new file when the one that is there is damaged."""
        with suppress(_Damaged):
            return self._try(work)
        self._set_aside()
        try:
            return self._try(work)
        except _Damaged:
            raise Unusable("a new one is damaged too") from None

    def _try[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        try:
            # Without an isolation level Python begins no transactions of its own.
            with closing(sqlite3.connect(self._path, timeout=BUSY_S, isolation_level=None)) as db:
                db.text_factory = lambda text: text.decode(errors="replace")
                self._bring_up_to_date(db)
                return work(db)
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise _Damaged from None
            name = getattr(error, "sqlite_errorname", type(error).__name__)
            raise Unusable(_WHY.get(code, name)) from None

    @staticmethod
    def _bring_up_to_date(db: sqlite3.Connection) -> None:
        [(layout,)] = db.execute("PRAGMA user_version")
        if layout > len(_LAYOUTS):
            raise Unusable("it is from a newer Berth, which it is left for as it is")
        if layout == len(_LAYOUTS):
            if {column[1] for column in db.execute("PRAGMA table_info(usage)")} != {*_COLUMNS}:
                raise _Damaged
            return
        [(tables,)] = db.execute("SELECT count(*) FROM sqlite_schema")
        if layout < 0 or (layout == 0 and tables):
            raise _Damaged  # not one that Berth has written
        db.execute("BEGIN IMMEDIATE")
        for change in _LAYOUTS[layout:]:
            db.execute(change)
        db.execute(f"PRAGMA user_version = {len(_LAYOUTS)}")
        db.execute("COMMIT")

    def _set_aside(self) -> None:
        """Give the damaged file another name, together with what SQLite keeps beside it."""
        name = f"{self._path.name}.damaged-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
        try:
            for path, end in self._files():
                with suppress(FileNotFoundError):
                    os.replace(path, path.with_name(name + end))
        except OSError as error:
            raise Unusable(f"it is damaged, and cannot be renamed: {error.strerror}") from None
        log.warning(
            "%s in the data folder is damaged: it is now %s, and the usage totals begin anew",
            self._path.name,
            name,
        )

    def _files(self) -> Iterator[tuple[Path, str]]:
        for end in ("", "-journal", "-wal", "-shm"):
            yield self._path.with_name(self._path.name + end), end
