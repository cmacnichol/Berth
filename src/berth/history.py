"""The requests that ended last and the generation rate of each load, in memory only. No I/O here.

`FrontDoor._count` adds each request that it counts, and `berth.management` shows them. Nothing of
a request or an answer is kept but numbers, names, times and how it ended. What each field means:
docs/http-api.md, "Recent requests".
"""

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from berth.profile import MEDIA_TASKS, Task
from berth.usage import BadQuestion, Ended, Outcome

MAX_REQUESTS = 1_000
_DEFAULT_REQUESTS = 100
_MAX_RATES = 1_000
"""Of loads whose rate is kept. A load that is gone keeps its place until newer ones need it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Record:
    """One request, as the management API shows it."""

    seq: int
    """Counts up from 1 since Berth started."""
    id: str
    ended_at: str
    client: str
    requested_model: str
    alias: str | None
    revision: str | None
    engine: str | None
    task: Task
    outcome: Outcome
    total_s: float
    wait_s: float | None
    time_to_first_token_s: float | None
    input_tokens: int | None
    cached_tokens: int | None
    output_tokens: int | None
    output_tokens_per_s: float | None


@dataclass(frozen=True, slots=True)
class Page:
    limit: int = _DEFAULT_REQUESTS
    before: int | None = None
    """Only records with a lower `seq`."""

    @classmethod
    def read(cls, given: Mapping[str, Sequence[str]]) -> "Page":
        """From the parameters of a request, each with all its values. Raises BadQuestion."""
        numbers: dict[str, int] = {}
        for name, values in given.items():
            if name not in ("limit", "before"):
                raise BadQuestion(f"there is no parameter {name!r}, only limit and before")
            if len(values) > 1:
                raise BadQuestion(f"'{name}' is given more than once")
            numbers[name] = _positive(name, values[0])
        limit = numbers.get("limit", _DEFAULT_REQUESTS)
        if limit > MAX_REQUESTS:
            raise BadQuestion(f"'limit' must be a whole number from 1 to {MAX_REQUESTS}")
        return cls(limit, numbers.get("before"))


def _positive(name: str, text: str) -> int:
    number = 0
    if text.isascii() and text.isdigit() and len(text) <= 18:
        number = int(text)
    if number < 1:
        allowed = f"from 1 to {MAX_REQUESTS}" if name == "limit" else "of 1 or more"
        raise BadQuestion(f"'{name}' must be a whole number {allowed}")
    return number


class History:
    def __init__(self) -> None:
        self._records: deque[Record] = deque(maxlen=MAX_REQUESTS)
        self._seq = 0
        self._rates: dict[str, float] = {}
        """By load id, the one set last at the end."""

    def add(
        self,
        ended: Ended,
        *,
        request_id: str,
        ended_at: str,
        load_id: str | None,
        output_s: float | None,
    ) -> None:
        """`load_id` is of the load that got the request, and `output_s` the time from the first
        output of a streamed answer to the end. Each None when there was none."""
        counted = ended.wait_s is not None and ended.task not in MEDIA_TASKS
        tokens = ended.tokens if counted else None
        rate = None
        if (
            ended.task == "chat"
            and ended.outcome == "answered"
            and tokens is not None
            and tokens.output > 1
            and output_s is not None
            and output_s > 0
        ):
            rate = round((tokens.output - 1) / output_s, 2)
            if load_id is not None:
                self._rates.pop(load_id, None)
                self._rates[load_id] = rate
                if len(self._rates) > _MAX_RATES:
                    del self._rates[next(iter(self._rates))]
        self._seq += 1
        self._records.append(
            Record(
                seq=self._seq,
                id=request_id,
                ended_at=ended_at,
                client=ended.client,
                requested_model=ended.requested_model,
                alias=ended.alias or None,
                revision=ended.revision or None,
                engine=ended.engine or None,
                task=ended.task,
                outcome=ended.outcome,
                total_s=round(ended.total_s, 3),
                wait_s=_seconds(ended.wait_s),
                time_to_first_token_s=_seconds(ended.time_to_first_token_s),
                input_tokens=tokens.input if tokens else None,
                cached_tokens=tokens.cached if tokens else None,
                output_tokens=tokens.output if tokens else None,
                output_tokens_per_s=rate,
            )
        )

    def page(self, page: Page) -> tuple[list[Record], int | None]:
        """Newest first, and the `before` of the next older page, or None without one."""
        found: list[Record] = []
        for record in reversed(self._records):
            if page.before is not None and record.seq >= page.before:
                continue
            if len(found) == page.limit:
                return found, found[-1].seq
            found.append(record)
        return found, None

    def rate(self, load_id: str) -> float | None:
        """The output tokens per second of the last request of this load that had a rate."""
        return self._rates.get(load_id)


def _seconds(time: float | None) -> float | None:
    return None if time is None else round(time, 3)
