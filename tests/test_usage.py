"""The usage totals: counted in memory, kept in the file, asked for. Which request counts as what:
tests/test_usage_counts.py."""

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from serving import run_async

from berth import usage as usage_module
from berth import usage_file
from berth.answer_facts import Tokens
from berth.usage import Answer, BadQuestion, Ended, Question, Usage

NOW = datetime(2026, 12, 23, 20, 19, 9, 254_000, UTC)
ENDED = Ended(
    client="story-app",
    requested_model="writing",
    alias="qwen",
    revision="",
    engine="llama",
    task="chat",
    outcome="answered",
    total_s=5.5,
    wait_s=1.25,
    time_to_first_token_s=0.5,
    tokens=Tokens(100, 60, 20),
)
ONE = {
    **{"answered": 1, "failed": 0, "refused": 0, "left": 0, "placed": 1},
    **{"input_tokens": 100, "cached_tokens": 60, "output_tokens": 20, "tokens_unknown": 0},
    **{"wait_s": 1.25, "time_to_first_token_s": 0.5, "time_to_first_token_requests": 1},
    "total_s": 5.5,
}


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "usage.sqlite3"


def like(**changes: Any) -> Ended:
    fields = {name: getattr(ENDED, name) for name in Ended.__slots__}
    return Ended(**fields | changes)


def times(count: int, row: dict[str, Any] = ONE) -> dict[str, Any]:
    return {name: amount * count for name, amount in row.items()}


async def ask(usage: Usage, now: datetime = NOW, **given: str) -> Answer:
    """`from_` stands for `from`."""
    named = {name.rstrip("_"): [value] for name, value in given.items()}
    return await usage.ask(Question.read(named, now))


async def total(usage: Usage) -> Any:
    """The numbers of the one row there is without `by`, for the last 7 days."""
    [row] = (await ask(usage, step="month")).rows
    return {name: value for name, value in row.items() if name != "start"}


def in_file(path: Path, sql: str = "SELECT * FROM usage") -> list[Any]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def answered_in(path: Path) -> int:
    try:
        return in_file(path, "SELECT sum(answered) FROM usage")[0][0] or 0
    except sqlite3.OperationalError:
        return 0  # it is being begun


async def until(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not true():
            await asyncio.sleep(0.005)


# --- Counting ---


@run_async
async def test_what_each_request_adds(path: Path) -> None:
    async with Usage(path, 400, Clock()) as usage:
        for ended in (
            ENDED,
            like(outcome="failed", tokens=None),  # unknown, whatever the outcome
            like(outcome="refused", wait_s=None, time_to_first_token_s=None, tokens=None),
            like(outcome="left", time_to_first_token_s=None, tokens=Tokens(7, 0, 1)),
            like(task="images", time_to_first_token_s=None, tokens=None, total_s=30),
            like(task="images", time_to_first_token_s=None),
        ):
            usage.count(ended)
        rows = {row["task"]: row for row in (await ask(usage, by="task")).rows}
    assert rows["chat"] == {
        **{"start": "2026-12-23T00:00:00Z", "task": "chat"},
        **{"answered": 1, "failed": 1, "refused": 1, "left": 1, "placed": 3},
        **{"input_tokens": 107, "cached_tokens": 60, "output_tokens": 21, "tokens_unknown": 1},
        **{"wait_s": 3.75, "time_to_first_token_s": 1.0, "time_to_first_token_requests": 2},
        "total_s": 5.5,  # of the answered one only
    }
    assert rows["images"] == {
        **{"start": "2026-12-23T00:00:00Z", "task": "images"},
        **{"answered": 2, "failed": 0, "refused": 0, "left": 0, "placed": 2},
        **{"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "tokens_unknown": 0},
        **{"wait_s": 2.5, "time_to_first_token_s": 0, "time_to_first_token_requests": 0},
        "total_s": 35.5,
    }


@run_async
async def test_a_request_counts_in_the_hour_in_which_it_ended(path: Path) -> None:
    clock = Clock(datetime(2026, 12, 23, 20, 59, 59, 999_999, UTC))
    async with Usage(path, 400, clock) as usage:
        usage.count(ENDED)
        clock.now += timedelta(microseconds=1)
        usage.count(ENDED)
        usage.count(ENDED)
        answer = await ask(usage, clock.now, step="hour")
    assert [(row["start"], row["answered"]) for row in answer.rows] == [
        ("2026-12-23T20:00:00Z", 1),
        ("2026-12-23T21:00:00Z", 2),
    ]


@run_async
async def test_a_second_write_raises_the_row_that_is_there(path: Path) -> None:
    """With the local model source, whose empty revision may not make each write a new row."""
    async with Usage(path, 400, Clock()) as usage:
        for count in (1, 2, 3):
            usage.count(ENDED)
            assert await total(usage) == times(count)  # a question writes first
            assert len(in_file(path)) == 1
        usage.count(like(alias="", engine="", outcome="refused", wait_s=None))
        usage.count(like(alias="", engine="", outcome="refused", wait_s=None))
        await total(usage)
    assert len(in_file(path)) == 2
    assert None not in in_file(path)[0]


@run_async
async def test_a_restart_keeps_the_totals_and_counts_nothing_twice(path: Path) -> None:
    for count in (1, 2, 3):
        async with Usage(path, 400, Clock()) as usage:
            if count > 1:
                assert await total(usage) == times(count - 1)
            usage.count(ENDED)
        assert in_file(path, "SELECT answered, input_tokens FROM usage") == [(count, 100 * count)]


@run_async
async def test_they_are_written_every_few_seconds(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert usage_module.WRITE_EVERY_S == 10
    monkeypatch.setattr(usage_module, "WRITE_EVERY_S", 0.02)
    async with Usage(path, 400, Clock()) as usage:
        for count in (1, 2):
            usage.count(ENDED)
            async with asyncio.timeout(5):
                while answered_in(path) != count:
                    await asyncio.sleep(0.005)


@run_async
async def test_questions_and_writes_at_the_same_time_miss_nothing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_module, "WRITE_EVERY_S", 0)
    async with Usage(path, 400, Clock()) as usage:
        for count in range(1, 101):
            usage.count(ENDED)
            if count % 3 == 0:
                assert (await total(usage))["answered"] == count
            elif count % 3 == 1:
                await asyncio.sleep(0)
        assert await total(usage) == times(100)


# --- A file that cannot be used ---


def said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@run_async
async def test_a_locked_file(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(usage_file, "BUSY_S", 0.01)
    # Only the questions write here: a regular write could get in between the two locks.
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        await total(usage)
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")  # it can still be read
            usage.count(ENDED)
            answer = await ask(usage)
            assert (answer.state, answer.since) == ("not_written", "2026-12-23T20:00:00Z")
            assert await total(usage) == times(2)
            other.execute("COMMIT")
            other.execute("BEGIN EXCLUSIVE")  # and now it cannot
            usage.count(ENDED)
            for _ in range(5):
                assert (await ask(usage)).state == "not_written"
            assert await total(usage) == times(2)  # those in memory
            other.execute("COMMIT")
        assert (await ask(usage)).state == "ok"
        assert await total(usage) == times(3)
    assert in_file(path, "SELECT answered FROM usage") == [(3,)]
    assert len(said(caplog)) == 1  # however often it was tried
    assert "another program has it locked" in said(caplog)[0]


@run_async
async def test_a_file_that_works_again_is_ok_although_there_is_nothing_to_write(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_file, "BUSY_S", 0.01)
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        await total(usage)
        with closing(sqlite3.connect(path, isolation_level=None)) as other:
            other.execute("BEGIN EXCLUSIVE")
            assert (await ask(usage)).state == "not_written"
        assert (await ask(usage)).state == "ok"
        assert await total(usage) == ONE


@run_async
async def test_a_full_disk(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SQLite says the same when the file may have no more pages as when the disk has no room."""
    connect = sqlite3.connect
    full = True

    def limited(*args: Any, **options: Any) -> sqlite3.Connection:
        db = connect(*args, **options)
        if full:
            db.execute("PRAGMA max_page_count = 3")
        return db

    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        await total(usage)
        monkeypatch.setattr(sqlite3, "connect", limited)
        for number in range(200):
            usage.count(like(requested_model=f"model-{number}"))
        assert (await ask(usage)).state == "not_written"
        assert await total(usage) == times(201)
        full = False
        assert await total(usage) == times(201)
        assert (await ask(usage)).state == "ok"
    assert len(in_file(path)) == 201
    [warning] = said(caplog)
    assert "the disk is full" in warning


@run_async
async def test_a_folder_that_is_not_there(path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with Usage(path.parent / "PRIVATE" / path.name, 400, Clock()) as usage:
        usage.count(ENDED)
        answer = await ask(usage)
        assert (answer.state, answer.since) == ("not_written", "2026-12-23T20:00:00Z")
        assert await total(usage) == ONE
    [warning] = said(caplog)
    assert "it cannot be opened" in warning
    assert "PRIVATE" not in caplog.text


def _garbage(path: Path) -> None:
    path.write_bytes(b"PRIVATE, and no database at all. " * 100)


def _broken_page(path: Path) -> None:
    """The beginning is as it should be, so only a use of the table finds it."""
    with path.open("r+b") as file:
        file.seek(4096)
        file.write(b"\xff" * 4096)


def _another_programs(path: Path) -> None:
    path.unlink()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE other (x)")


def _other_columns(path: Path) -> None:
    path.unlink()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE usage (hour, client)")
        db.execute("PRAGMA user_version = 1")


@pytest.mark.parametrize("running", [False, True], ids=["at the start", "while it runs"])
@pytest.mark.parametrize(
    "damage",
    [_garbage, _broken_page, _another_programs, _other_columns],
    ids=lambda one: one.__name__,
)
@run_async
async def test_a_damaged_file_is_set_aside(
    path: Path, damage: Callable[[Path], None], running: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        await total(usage)
        if running:
            damage(path)
            damaged = path.read_bytes()
            usage.count(ENDED)
            assert await total(usage) == ONE
            assert (await ask(usage)).state == "ok"
    if not running:
        damage(path)
        damaged = path.read_bytes()
        async with Usage(path, 400, Clock()) as usage:
            usage.count(ENDED)
            assert await total(usage) == ONE
            assert (await ask(usage)).state == "ok"
    [aside] = [one for one in path.parent.iterdir() if one != path]
    assert aside.name.startswith("usage.sqlite3.damaged-2")
    assert aside.read_bytes() == damaged
    assert in_file(path, "SELECT answered FROM usage") == [(1,)]
    [warning] = said(caplog)
    assert aside.name in warning
    assert "PRIVATE" not in caplog.text


@run_async
async def test_what_sqlite_left_beside_a_damaged_file_goes_with_it(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else it could take that for a part of the new one. Mostly it has removed it by then."""
    connect = sqlite3.connect

    def once(*_: Any, **__: Any) -> sqlite3.Connection:
        monkeypatch.setattr(sqlite3, "connect", connect)
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise error

    _garbage(path)
    path.with_name("usage.sqlite3-journal").write_bytes(b"old")
    monkeypatch.setattr(sqlite3, "connect", once)
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        assert await total(usage) == ONE
    names = sorted(one.name for one in path.parent.iterdir())
    assert len(names) == 3
    assert [names[1] + "-journal"] == names[2:]


@run_async
async def test_a_damaged_file_that_cannot_be_renamed(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*_: Any) -> None:
        raise PermissionError(13, "Access is denied", "PRIVATE")

    _garbage(path)
    before = path.read_bytes()
    monkeypatch.setattr("os.replace", refuse)
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        assert await total(usage) == ONE
        assert (await ask(usage)).state == "not_written"
    assert path.read_bytes() == before
    [warning] = said(caplog)
    assert "it is damaged, and cannot be renamed: Access is denied" in warning


@run_async
async def test_a_file_from_a_newer_berth_is_left_as_it_is(
    path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE usage (hour, something_new)")
        db.execute("INSERT INTO usage VALUES ('2020-01-01T00:00:00Z', 1)")
        db.execute("PRAGMA user_version = 2")
        db.commit()
    before = path.read_bytes()
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        answer = await ask(usage)
        assert (answer.state, answer.since) == ("not_written", "2026-12-23T20:00:00Z")
        assert await total(usage) == ONE
    assert path.read_bytes() == before
    assert [one.name for one in path.parent.iterdir()] == [path.name]
    [warning] = said(caplog)
    assert "from a newer Berth" in warning


@run_async
async def test_an_older_file_is_brought_up_to_date(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
    assert in_file(path, "PRAGMA user_version") == [(1,)]
    # As a later version could be: the table under another name for a moment.
    newer = (*usage_file._LAYOUTS, "UPDATE usage SET engine = 'was ' || engine")
    monkeypatch.setattr(usage_file, "_LAYOUTS", newer)
    async with Usage(path, 400, Clock()) as usage:
        assert await total(usage) == ONE
        assert [row["engine"] for row in (await ask(usage, by="engine")).rows] == ["was llama"]
    assert in_file(path, "PRAGMA user_version") == [(2,)]
    async with Usage(path, 400, Clock()) as usage:  # and only once
        assert [row["engine"] for row in (await ask(usage, by="engine")).rows] == ["was llama"]


@run_async
async def test_the_memory_has_a_limit(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert usage_module.MAX_ROWS == 10_000
    monkeypatch.setattr(usage_module, "MAX_ROWS", 5)
    folder = path.parent / "later"
    async with Usage(folder / path.name, 400, Clock()) as usage:
        for number in range(8):
            usage.count(like(requested_model=f"model-{number}"))
            await total(usage)  # each time it is tried again
        usage.count(like(requested_model="model-0"))  # one of those that are there
        rows = (await ask(usage, by="requested_model")).rows
        assert [(row["requested_model"], row["answered"]) for row in rows] == [
            ("model-0", 2),
            *((f"model-{number}", 1) for number in range(1, 5)),
        ]
        assert [("not counted" in line) for line in said(caplog)] == [False, True]
        folder.mkdir()
        assert (await ask(usage)).state == "ok"
        usage.count(like(requested_model="model-7"))
        assert (await total(usage))["answered"] == 7
    assert [("not counted" in line) for line in said(caplog)] == [False, True]


@run_async
async def test_a_disk_that_hangs_holds_up_nothing(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(usage_module, "LAST_WRITE_S", 0.05)
    hangs, go_on = threading.Event(), threading.Event()

    def add(*_: Any) -> None:
        hangs.set()
        go_on.wait(10)

    monkeypatch.setattr(usage_file.UsageFile, "add", add)
    try:
        async with asyncio.timeout(5):
            async with Usage(path, 400, Clock()) as usage:
                await until(hangs.is_set)
                usage.count(ENDED)
        assert "was not written in time" in said(caplog)[0]
    finally:
        go_on.set()


@run_async
async def test_a_mistake_of_berths_own_does_not_end_the_counting(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    add = usage_file.UsageFile.add

    def fail(*_: Any) -> None:
        raise KeyError(path.name + " and more")

    monkeypatch.setattr(usage_file.UsageFile, "add", fail)
    async with Usage(path, 400, Clock()) as usage:
        usage.count(ENDED)
        assert (await ask(usage)).state == "not_written"
        monkeypatch.setattr(usage_file.UsageFile, "add", add)
        assert await total(usage) == ONE
        assert (await ask(usage)).state == "ok"
    assert "KeyError" in said(caplog)[0]
    assert f"{path.name} and more" not in caplog.text  # what the error says


# --- How long they are kept ---


@run_async
async def test_rows_are_removed_when_they_are_too_old(path: Path) -> None:
    clock = Clock()
    async with Usage(path, 2, clock) as usage:
        usage.count(ENDED)
        clock.now += timedelta(hours=1)
        usage.count(ENDED)
        clock.now += timedelta(hours=47)  # 2 days after the first, which is just kept
        assert (await ask(usage, clock.now)).since == "2026-12-23T20:00:00Z"
        clock.now += timedelta(hours=1)
        answer = await ask(usage, clock.now, step="month")  # also without anything to write
        assert (answer.since, answer.rows[0]["answered"]) == ("2026-12-23T21:00:00Z", 1)
        clock.now += timedelta(hours=1)
        answer = await ask(usage, clock.now)
        assert (answer.state, answer.since, answer.rows) == ("ok", None, [])
    assert in_file(path) == []


@run_async
async def test_a_file_that_is_turned_off_is_not_touched(path: Path) -> None:
    async with Usage(path, 0) as usage:
        usage.count(ENDED)
        assert await ask(usage) == Answer("off", None, [])
    assert not path.exists()
    _garbage(path)
    before = path.read_bytes()
    async with Usage(path, 0) as usage:
        usage.count(ENDED)
        assert await ask(usage) == Answer("off", None, [])
    assert path.read_bytes() == before


# --- Questions ---


@run_async
async def test_steps_and_columns(path: Path) -> None:
    clock = Clock(datetime(2026, 11, 30, 23, 30, tzinfo=UTC))
    async with Usage(path, 400, clock) as usage:
        usage.count(ENDED)
        for client in ("a", "b", "b"):
            clock.now = datetime(2026, 12, 1, 0, 10, tzinfo=UTC)
            usage.count(like(client=client))
            clock.now = datetime(2026, 12, 1, 5, 10, tzinfo=UTC)
            usage.count(like(client=client, revision="r1", alias=""))
            if client == "a":  # so some are written, and some are not
                await ask(usage)

        async def rows(**given: str) -> list[tuple[Any, ...]]:
            answer = await ask(
                usage, from_="2026-11-01T00:00:00Z", to="2026-12-24T00:00:00Z", **given
            )
            assert all(set(row) >= {"start", *ONE} for row in answer.rows)
            return [
                (*(value for name, value in row.items() if name not in ONE), row["answered"])
                for row in answer.rows
            ]

        assert await rows(step="month") == [
            ("2026-11-01T00:00:00Z", 1),
            ("2026-12-01T00:00:00Z", 6),
        ]
        assert await rows() == [("2026-11-30T00:00:00Z", 1), ("2026-12-01T00:00:00Z", 6)]
        assert await rows(step="hour") == [
            ("2026-11-30T23:00:00Z", 1),
            ("2026-12-01T00:00:00Z", 3),
            ("2026-12-01T05:00:00Z", 3),
        ]
        assert await rows(step="month", by="client") == [
            ("2026-11-01T00:00:00Z", "story-app", 1),
            ("2026-12-01T00:00:00Z", "a", 2),
            ("2026-12-01T00:00:00Z", "b", 4),
        ]
        assert await rows(step="month", by="revision,alias") == [
            ("2026-11-01T00:00:00Z", "qwen", None, 1),
            ("2026-12-01T00:00:00Z", None, "r1", 3),
            ("2026-12-01T00:00:00Z", "qwen", None, 3),
        ]


@run_async
async def test_the_first_hour_is_included_and_the_last_is_not(path: Path) -> None:
    clock = Clock()
    async with Usage(path, 400, clock) as usage:
        for hour in range(4):
            clock.now = datetime(2026, 12, 23, hour, 30, tzinfo=UTC)
            usage.count(ENDED)

        async def hours(begin: str, end: str) -> list[int]:
            answer = await ask(usage, from_=begin, to=end, step="hour")
            return [int(row["start"][11:13]) for row in answer.rows]

        for _ in range(2):
            assert await hours("2026-12-23T01:00:00Z", "2026-12-23T03:00:00Z") == [1, 2]
            assert await hours("2026-12-23T01:59:59.999Z", "2026-12-23T02:00:00.001Z") == [1, 2]
            assert await hours("2026-12-23T02:00:00+01:00", "2026-12-23T03:30:00+01:00") == [1, 2]


def read(**given: str) -> Question:
    return Question.read({name.rstrip("_"): [value] for name, value in given.items()}, NOW)


def test_what_a_question_without_parameters_asks_for() -> None:
    assert read() == Question(
        datetime(2026, 12, 16, 20, tzinfo=UTC), datetime(2026, 12, 23, 21, tzinfo=UTC), "day", []
    )
    assert read(by="") == read()
    # Only one end is given: the 7 days before the other.
    assert read(to="2026-06-08T00:00:00Z").begin == datetime(2026, 6, 1, tzinfo=UTC)


@pytest.mark.parametrize("name", ["from_", "to"])
@pytest.mark.parametrize(
    ("text", "hour"),
    [
        ("2026-12-23T14:00:00Z", 14),
        ("2026-12-23T14:00:00.000Z", 14),
        ("2026-12-23T13:30:00.254Z", 14),
        ("2026-12-23T13:30:00.254123456Z", 14),
        ("2026-12-23T15:30:00+02:00", 14),
        ("2026-12-23T08:00:00.5-05:00", 14),
    ],
)
def test_usable_times(name: str, text: str, hour: int) -> None:
    whole = text.startswith("2026-12-23T14")
    if name == "to":
        assert read(to=text).end == datetime(2026, 12, 23, hour, tzinfo=UTC)
    else:
        begin = hour if whole else hour - 1
        assert read(from_=text).begin == datetime(2026, 12, 23, begin, tzinfo=UTC)


BAD = [
    *(
        ({name: [text]}, name)
        for name in ("from", "to")
        for text in (
            *("", "yesterday", "2026-12-23", "2026-12-23T00:00:00", "2026-13-01T00:00:00Z"),
            *("1766448000", "2026-12-23T00:00:00 01:00", "0001-01-01T00:00:00+14:00"),
        )
    ),
    ({"to": ["9999-12-31T23:30:00Z"]}, "to"),
    ({"from": ["2026-12-23T20:19:09.255Z"]}, "from"),  # later than now
    ({"from": ["2026-12-02T00:00:00Z"], "to": ["2026-12-01T00:00:00Z"]}, "from"),
    ({"from": ["2026-12-01T00:00:00Z"] * 2}, "from"),
    *(({"step": [text]}, "step") for text in ("", "week", "Day", "1h")),
    *(({"by": [text]}, "by") for text in ("name", "client,", "client,client", "client;task", "*")),
    ({"by": ["client", "task"]}, "by"),
    ({"form": ["2026-12-23T00:00:00Z"]}, "form"),
]


@pytest.mark.parametrize(("given", "name"), BAD)
def test_what_cannot_be_used_is_named(given: dict[str, list[str]], name: str) -> None:
    with pytest.raises(BadQuestion, match=f"'{name}'"):
        Question.read(given, NOW)


@pytest.mark.parametrize("step", ["hour", "day", "month"])
def test_usable_steps(step: str) -> None:
    assert read(step=step).step == step


@pytest.mark.parametrize("name", usage_file.LABELS)
def test_each_column_can_be_kept_apart(name: str) -> None:
    assert read(by=name).by == [name]


def test_columns_come_in_one_order_with_or_without_spaces() -> None:
    assert read(by="task, client").by == ["client", "task"]


@pytest.mark.parametrize("written", [True, False])
@run_async
async def test_an_answer_that_is_too_long(
    path: Path, written: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Usage(path if written else path / "no", 400, Clock()) as usage:
        for number in range(6):
            usage.count(like(requested_model=f"model-{number}"))
        monkeypatch.setattr(usage_module, "MAX_ROWS", 6)
        assert len((await ask(usage, by="requested_model")).rows) == 6
        monkeypatch.setattr(usage_module, "MAX_ROWS", 5)
        with pytest.raises(BadQuestion, match="more than 5 rows"):
            await ask(usage, by="requested_model")
        assert (await total(usage))["answered"] == 6
