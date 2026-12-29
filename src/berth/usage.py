"""Usage totals: how many requests and tokens there were, for each hour, client, model and engine.

`Usage.count` is the one place where a request that has ended is counted. It only adds numbers in
memory. A thread of its own writes them to `berth.usage_file` every `WRITE_EVERY_S`, and answers
questions about them, so no request waits for the file or fails because of it. What counts as what:
docs/http-api.md, "Usage totals".
"""

import asyncio
import logging
import queue
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self, cast, get_args

from berth.answer_facts import Tokens
from berth.logs import where
from berth.profile import MEDIA_TASKS, Task
from berth.usage_file import AMOUNTS, LABELS, Rows, Step, Unusable, UsageFile, cut

log = logging.getLogger(__name__)

WRITE_EVERY_S = 10
MAX_ROWS = 10_000
"""In memory, while the file cannot be written. Also in an answer to a question."""
LAST_WRITE_S = 3
"""How long the last write may take when Berth stops. The engines are stopped meanwhile, so it adds
nothing to that. A file on a disk that hangs is given up."""

Outcome = Literal["answered", "failed", "refused", "left"]
State = Literal["ok", "not_written", "off"]

_HOUR = timedelta(hours=1)
_DEFAULT_TIME = timedelta(days=7)


@dataclass(frozen=True, slots=True, kw_only=True)
class Ended:
    """A request to an inference endpoint that has ended. What is not known is an empty text."""

    client: str
    requested_model: str
    alias: str
    revision: str
    engine: str
    task: Task
    outcome: Outcome
    total_s: float
    """From its arrival to its end."""
    wait_s: float | None
    """From its arrival to its place in a load. None when it got none."""
    time_to_first_token_s: float | None
    """From its place to the first output of a streamed answer. None when there was none."""
    tokens: Tokens | None
    """None when the answer gave no counts."""


def _amounts(ended: Ended) -> list[float]:
    """In the order of AMOUNTS."""
    placed = ended.wait_s is not None
    with_tokens = placed and ended.task not in MEDIA_TASKS
    tokens = (ended.tokens if with_tokens else None) or Tokens(0, 0, 0)
    first = ended.time_to_first_token_s
    return [
        *(int(ended.outcome == outcome) for outcome in get_args(Outcome)),
        int(placed),
        *(tokens.input, tokens.cached, tokens.output),
        int(with_tokens and ended.tokens is None),
        ended.wait_s or 0.0,
        first or 0.0,
        int(first is not None),
        ended.total_s if ended.outcome == "answered" else 0.0,
    ]


# --- Questions ---


class BadQuestion(ValueError):
    """Names the parameter."""


@dataclass(frozen=True, slots=True)
class Question:
    begin: datetime
    end: datetime
    """Not included. Both are whole hours in UTC."""
    step: Step
    by: Sequence[str]
    """Some of LABELS, in their order."""

    @classmethod
    def read(cls, given: Mapping[str, Sequence[str]], now: datetime) -> Self:
        """From the parameters of a request, each with all its values. Raises BadQuestion."""
        for name, values in given.items():
            if name not in ("from", "to", "step", "by"):
                raise BadQuestion(f"there is no parameter {name!r}, only from, to, step and by")
            if len(values) > 1:
                raise BadQuestion(f"'{name}' is given more than once")
        one = {name: values[0] for name, values in given.items()}

        try:
            # Until now includes now, also at the first moment of an hour.
            end = _time("to", one["to"]) if "to" in one else now + timedelta.resolution
            begin = _time("from", one["from"]) if "from" in one else end - _DEFAULT_TIME
            if begin >= end:
                raise BadQuestion("'from' must be a time before 'to'")
            begin, end = _whole_hour(begin), _whole_hour(end + _HOUR - timedelta.resolution)
        except OverflowError:
            raise BadQuestion("'from' and 'to' must be in the years 1 to 9999") from None

        step = one.get("step", "day")
        if step not in get_args(Step):
            raise BadQuestion(f"'step' must be one of {', '.join(get_args(Step))}")

        by = [name.strip() for name in one.get("by", "").split(",")]
        if by == [""]:
            by = []
        if not set(by) <= set(LABELS) or len(set(by)) < len(by):
            raise BadQuestion(f"'by' must be some of {', '.join(LABELS)}, each once, with commas")
        return cls(begin, end, cast(Step, step), [name for name in LABELS if name in by])


def _time(name: str, text: str) -> datetime:
    try:
        time = datetime.fromisoformat(text)
    except ValueError:
        time = None
    if time is None or time.tzinfo is None:
        raise BadQuestion(f"'{name}' must be a time with a zone, such as 2026-12-23T00:00:00Z")
    return time.astimezone(UTC)


def _whole_hour(time: datetime) -> datetime:
    return time.replace(minute=0, second=0, microsecond=0)


def as_text(time: datetime) -> str:
    return f"{time.replace(tzinfo=None).isoformat(timespec='seconds')}Z"


@dataclass(frozen=True, slots=True)
class Answer:
    state: State
    since: str | None
    """The oldest hour that is kept."""
    rows: Sequence[Mapping[str, Any]]


# --- The totals ---


class Usage:
    """Without a path, or with `keep_days` 0, nothing is kept."""

    def __init__(
        self,
        path: Path | None = None,
        keep_days: int = 0,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._file = UsageFile(path) if path is not None and keep_days else None
        self._name = path.name if path is not None else ""
        self._keep = timedelta(days=keep_days)
        self._now = now
        self._lock = threading.Lock()
        """Around the rows in memory. Never held while the file is used."""
        self._rows: Rows = {}
        """What is not in the file and not being written."""
        self._being_written: Rows = {}
        self._dropping = False
        """New combinations are dropped, and the log says so."""
        self._problem = False
        """The file could not be used the last time, and the log says why."""
        self._cleared_at = ""
        """The hour in which rows that are too old were last removed."""
        self._work: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        self._writing: asyncio.Task[None] | None = None
        self._last: asyncio.Task[None] | None = None
        self._give_up_at = 0.0

    def count(self, ended: Ended) -> None:
        """Count this request, in the hour that it is now."""
        if self._file is None:
            return
        hour = as_text(_whole_hour(self._now()))
        key = (hour, *(getattr(ended, label) for label in LABELS))
        with self._lock:
            self._add(key, _amounts(ended))

    def _add(self, key: tuple[str, ...], amounts: Sequence[float]) -> None:
        """With the lock."""
        if (row := self._rows.get(key)) is not None:
            _raise(row, amounts)
        elif len(self._rows) + len(self._being_written) < MAX_ROWS or key in self._being_written:
            self._rows[key] = list(amounts)
        elif not self._dropping:
            self._dropping = True
            log.warning(
                "there are %d usage totals that are not written: what needs a new one is not "
                "counted until %s can be written",
                MAX_ROWS,
                self._name,
            )

    async def ask(self, question: Question) -> Answer:
        """What is not written yet is included. Raises BadQuestion when it is too much."""
        if self._file is None:
            return Answer("off", None, [])
        return await self._in_thread(lambda: self._answer(question))

    # The thread. It never keeps Berth from ending, even when the disk hangs.

    async def __aenter__(self) -> Self:
        if self._file is not None:
            threading.Thread(target=self._run, name="usage", daemon=True).start()
            self._writing = asyncio.create_task(self._write_regularly())
        return self

    def write_last(self) -> None:
        """Begin the last write, once the last request has ended. Leaving the block waits for it."""
        if self._writing is not None and self._last is None:
            self._writing.cancel()
            self._last = asyncio.create_task(self._in_thread(self._write))
            self._give_up_at = asyncio.get_running_loop().time() + LAST_WRITE_S

    async def __aexit__(self, *_: object) -> None:
        self.write_last()
        if self._writing is None or self._last is None:
            return
        left_s = max(0, self._give_up_at - asyncio.get_running_loop().time())
        await asyncio.wait([self._last], timeout=left_s)
        if not self._last.done():
            self._last.cancel()
            log.warning("%s was not written in time: the last usage totals are lost", self._name)
        await asyncio.wait([self._writing, self._last])
        self._work.put(None)

    async def _write_regularly(self) -> None:
        while True:  # at once, so that the log says at the start what is wrong with the file
            await self._in_thread(self._write)
            await asyncio.sleep(WRITE_EVERY_S)

    async def _in_thread[T](self, work: Callable[[], T]) -> T:
        result: Future[T] = Future()

        def run() -> None:
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(work())
                except BaseException as error:
                    result.set_exception(error)

        self._work.put(run)
        return await asyncio.wrap_future(result)

    def _run(self) -> None:
        while (work := self._work.get()) is not None:
            work()

    # In the thread, one after the other.

    def _write(self) -> None:
        assert self._file is not None
        hour = _whole_hour(self._now())
        with self._lock:
            if not self._rows and not self._problem and self._cleared_at == as_text(hour):
                return
            self._being_written, self._rows = self._rows, {}
        written = False
        try:
            self._file.add(self._being_written, as_text(hour - self._keep))
            written = True
            self._cleared_at = as_text(hour)
        except Unusable as problem:
            self._not_usable(str(problem))
        except Exception as error:  # A mistake of Berth's own must not end the counting either.
            self._not_usable(where(error))
        with self._lock:
            kept, self._being_written = self._being_written, {}
            if not written:
                newer, self._rows = self._rows, kept
                for key, amounts in newer.items():
                    self._add(key, amounts)
            else:
                self._dropping = False
        if written and self._problem:
            self._problem = False
            log.info("%s is written again, with the usage totals since then", self._name)

    def _not_usable(self, why: str) -> None:
        if not self._problem:
            self._problem = True
            log.warning(
                "%s in the data folder cannot be used, so usage totals are kept in memory and "
                "Berth tries again: %s",
                self._name,
                why,
            )

    def _answer(self, question: Question) -> Answer:
        assert self._file is not None
        self._write()
        begin, end = as_text(question.begin), as_text(question.end)
        rows: Rows = {}
        since = None
        try:
            rows, since = self._file.sums(begin, end, question.step, question.by, MAX_ROWS + 1)
        except Unusable as problem:
            self._not_usable(str(problem))
        places = [1 + LABELS.index(name) for name in question.by]
        with self._lock:
            for key, amounts in self._rows.items():
                since = min(since or key[0], key[0])
                if begin <= key[0] < end:
                    start = (cut(key[0], question.step), *(key[place] for place in places))
                    _raise(rows.setdefault(start, [0] * len(AMOUNTS)), amounts)
        if len(rows) > MAX_ROWS:
            raise BadQuestion(
                f"the answer has more than {MAX_ROWS} rows: give a larger 'step', a shorter time "
                "between 'from' and 'to', or fewer columns in 'by'"
            )
        return Answer(
            "not_written" if self._problem else "ok",
            since,
            [
                {"start": key[0]}
                | {name: value or None for name, value in zip(question.by, key[1:], strict=True)}
                | {
                    name: round(amount, 3) if name.endswith("_s") else amount
                    for name, amount in zip(AMOUNTS, rows[key], strict=True)
                }
                for key in sorted(rows)
            ],
        )


def _raise(row: list[float], amounts: Sequence[float]) -> None:
    for place, amount in enumerate(amounts):
        row[place] += amount
