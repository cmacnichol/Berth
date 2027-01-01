"""Measures how fast a name answers: one request of Berth's own to its load, with a prompt that is
the same everywhere. Why Berth does this, and what the values do not say: docs/design.md, "Why
Berth measures how fast a model answers".

The request goes through the scheduler like a client's. Its prompt and its answer are in no log, no
state and no file: of the answer only the times and the engine's own count of tokens are kept.
"""

import asyncio
import json
import logging
import secrets
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiohttp

from berth.answer_facts import is_output
from berth.answers import why
from berth.entries import Entries
from berth.instance import Measured
from berth.load_runner import LoadRunner, Place, RequestStopped
from berth.loads import LoadState, NotPossible, OtherWork, Phase, RequestRefused
from berth.logs import short, where

log = logging.getLogger(__name__)

PATH = "/v1/chat/completions"
ANSWER_TOKENS = 256
"""The most the engine is asked for."""
CONTEXT_NEEDED = 2048
"""Tokens. The prompt has about 1,000 in most tokenizers, and more in some."""

FEWEST_TOKENS = 16
"""With fewer, a speed says nothing: the time of one of them counts too much."""
SHORTEST_S = 0.05
"""An answer whose output took less than this from first to last came at once, and not as the engine
made it."""
SILENT_S = 600.0
"""An engine that has sent no output for this long hangs. A client would give up at some time, and a
measurement has none."""
MEMORY_EVERY_S = 2.0
"""Seldom: a look goes through all processes of the host, and what arrives meanwhile is noticed some
hundredths of a second late."""
LONGEST_LINE = 1024 * 1024
"""Bytes in one line of an answer. An engine that streams sends a few hundred."""

_CUT_OFF = "the engine stopped in the middle of its answer"
_SILENT = f"the engine sent no output for {SILENT_S / 60:g} minutes"

_TASK = (
    "Read the text about harbours below. Then retell all of it in your own words, as one "
    "continuous text without lists or headings, for a reader who has never seen a harbour."
)
_TEXT = """\
A harbour begins with shelter. Long before anybody laid a stone, sailors looked for a bay with
high ground on the windward side, a river mouth behind a bar of sand, or the quiet water in the
lee of an island. What they wanted was simple: a place where a ship could lie still for a night.
Everything that was built later, from the first wooden jetty to the longest concrete mole, serves
that one wish and makes it hold in weather that would once have driven every boat back to sea.

The first works were small. Fishermen drove rows of piles into the mud and tied planks across
them, so that a catch could be carried ashore with dry feet. Then came walls of rough stone,
filled with rubble, against which larger vessels could be moored. A wall alone does not make a
good berth, though. The water beside it has to stay deep enough at the lowest tide, and rivers
never stop bringing silt. So every old harbour town has its story of dredging: at first men with
long-handled scoops in flat boats, later a chain of iron buckets driven by steam, and today a
ship that sucks up the bottom like a vacuum cleaner and drops it far out at sea.

Tides made their own demands. Where the sea rises and falls by the height of a house, a ship at
an open quay moves up and down all day, and its ropes have to be tended by hand. The answer was
the wet dock, a basin closed by gates that open only around high water. Inside it the level stays
the same, and cargo can be moved at any hour. The price is waiting. A captain who misses the tide
lies at anchor outside for half a day, and the pilots, the tug crews and the dock workers all
have to live by a clock that is set by the moon and not by the sun.

For centuries the work itself hardly changed. Sacks, barrels, crates and bales were carried on
shoulders or swung ashore by small cranes, one sling at a time. Clerks stood beside the hatch and
counted. A ship of modest size could lie in port for two weeks and needed a hundred people to
empty it, so a harbour was as much a town as a machine: it had taverns and chapels, rope makers
and sail lofts, money changers, and lodgings where a dozen languages were spoken at one table.
Goods were stored close to the water in tall brick warehouses, whose thick walls kept tea dry,
wool cool and thieves out.

The steel container ended that world within a single generation. A box that is packed in one
country and opened in another needs no shed, no sling and very few hands. Ships grew until the
old basins could not hold them, and the port moved down the river to where the water was deep and
land was cheap. Now a crane lifts two boxes a minute, a computer decides where each one stands,
and a vessel longer than any street in the old town leaves again before its crew has seen
anything but lights. The brick warehouses became flats and offices, and the basins filled with
pleasure boats.

Yet the oldest questions are still asked every day. Somebody has to know how much room there is
at the quay, which ship may come in first and which one has to make way for it. A berth that
stands empty earns nothing, and a berth that is promised twice brings a quarrel. The harbour
master weighs the draught of one vessel against the hurry of another, keeps a place free for the
ferry that comes every evening, and watches the forecast. When the wind turns to the north and
the swell begins to run past the end of the mole, all the plans of the morning are drawn up
again. What remains is the shelter itself, and the light at the entrance, which has always said
the same thing to those outside: here is still water, and here you may rest."""


class CannotMeasure(Exception):
    """No measurement of this name begins now. The message is the reason."""


class AlreadyMeasuring(CannotMeasure):
    """There is one at a time, because two would slow each other down."""


class NotForChat(CannotMeasure):
    """The prompt is one for chat."""


class NotRunning(Exception):
    """There is no measurement with this ID, or it has ended."""


class _NoResult(Exception):
    """The measurement came to nothing. The message is the reason, without anything that the engine
    has said."""


@dataclass(frozen=True)
class Running:
    id: str
    """Also that of its request, in state and in the log."""
    name: str
    age_s: float
    """Since the user asked for it."""


@dataclass(frozen=True)
class Speeds:
    """What a stream said of its own speed. None is not known."""

    first_token_s: float | None
    """From sending the request, which has its place in the load by then, to the first output."""
    prompt_tokens: int | None
    cached_tokens: int | None
    """Of the prompt's, those that the engine still had and did not read again."""
    prompt_tokens_per_s: float | None
    """Those it read, over the time to the first output."""
    answer_tokens: int | None
    answer_tokens_per_s: float | None
    """Those after the first one, over the time from the first output to the last."""


@dataclass(frozen=True)
class Result:
    name: str
    at: datetime
    """When it ended."""
    alias: str
    engine: str
    draft: str | None
    context_length: int | None
    """Of one request: what the engine gives, when that is less than the profile asks for."""
    was_loaded: bool
    loading_s: float | None
    """None when it was loaded already."""
    speeds: Speeds
    measured: Measured | None
    """The most that the load had in memory meanwhile, as far as the engine lets Berth measure."""
    size: int
    """What is reserved for the load."""
    other_work: OtherWork


@dataclass(frozen=True)
class Failure:
    name: str
    at: datetime
    reason: str


@dataclass
class _Run:
    name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    began: float = field(default_factory=time.perf_counter)
    cancelled: bool = False
    task: "asyncio.Task[Result] | None" = None


class SpeedMeter:
    """One measurement at a time, and the last result of each name for as long as Berth runs."""

    def __init__(self, entries: Entries, loads: LoadRunner, session: aiohttp.ClientSession) -> None:
        self._entries = entries
        self._loads = loads
        self._session = session
        self._run: _Run | None = None
        self._results: dict[str, Result] = {}
        self._failures: dict[str, Failure] = {}

    @property
    def running(self) -> Running | None:
        run = self._run
        return None if run is None else Running(run.id, run.name, time.perf_counter() - run.began)

    @property
    def results(self) -> list[Result]:
        """The last one of each name that came to one, also when a later measurement did not."""
        return [self._results[name] for name in sorted(self._results)]

    @property
    def failures(self) -> list[Failure]:
        """For each name whose last measurement came to no result."""
        return [self._failures[name] for name in sorted(self._failures)]

    def start(self, name: str) -> Running:
        """Returns at once. Raises CannotMeasure, or RequestRefused as for a request."""
        self._loads.check(name)
        profile = self._entries.checked.names[name].profile
        if profile.task != "chat":
            raise NotForChat(
                f"only a name for chat can be measured, and {name} is for {profile.task}"
            )
        if problem := _too_short(profile.context_length):
            raise CannotMeasure(problem)
        if self._run is not None:
            raise AlreadyMeasuring(
                f"only one name is measured at a time, and that is {self._run.name} now"
            )
        self._run = run = _Run(name)
        log.info("measurement %s of %s begins", run.id, name)
        run.task = asyncio.create_task(self._measure(run))
        run.task.add_done_callback(lambda task: self._ended(run, task))
        running = self.running
        assert running is not None
        return running

    def cancel(self, measurement_id: str) -> Running:
        """End it. Its load stays, as after any request. Raises NotRunning."""
        run, running = self._run, self.running
        if run is None or running is None or run.id != measurement_id:
            raise NotRunning
        if not run.cancelled:
            run.cancelled = True
            try:
                self._loads.stop_request(run.id)
            except NotPossible:  # it has no place yet, or has left it
                assert run.task is not None
                run.task.cancel()
        return running

    async def close(self) -> None:
        """Berth is stopping, and nobody will read the result."""
        if self._run is not None and self._run.task is not None:
            self._run.task.cancel()
            await asyncio.wait([self._run.task])

    def _ended(self, run: _Run, task: "asyncio.Task[Result]") -> None:
        """Called whatever became of the task, also when it was cancelled before it began."""
        self._run = None
        error = asyncio.CancelledError() if task.cancelled() else task.exception()
        if error is None:
            self._results[run.name] = task.result()
            self._failures.pop(run.name, None)
            log.info("measurement %s of %s is done", run.id, run.name)
            return
        if run.cancelled:
            reason = "it was cancelled"
        elif isinstance(error, RequestStopped):
            reason = "its request was stopped by hand"
        elif isinstance(error, RequestRefused):
            reason = why(error)
        elif isinstance(error, _NoResult):
            reason = str(error)
        elif isinstance(error, asyncio.CancelledError):
            reason = "Berth is stopping"
        else:
            log.error("measurement %s: Berth itself failed: %s", run.id, where(error))
            reason = "Berth itself failed, and its log says where"
        self._failures[run.name] = Failure(run.name, datetime.now(UTC), reason)
        log.info("measurement %s of %s came to no result: %s", run.id, run.name, reason)

    async def _measure(self, run: _Run) -> Result:
        loaded = {load.id for load in self._loads.state().loads if load.phase is Phase.LOADED}
        other_work = OtherWork()
        async with self._loads.place(
            run.name,
            run.id,
            f"POST {PATH}",
            measurement=other_work,
            size=len(request_body(run.name)),
        ) as place:
            log.debug("measurement %s has a place: load %s", run.id, short(place.load_id))
            load = self._find(place.load_id)
            context_length = load.context_cut_to or load.context_length
            if problem := _too_short(context_length):
                place.free_at_once = True  # nothing has gone to the engine
                raise _NoResult(problem)
            memory = _Memory(self._loads, place.load_id)
            await memory.look()  # before the clock starts, because it would slow the first token
            began = time.perf_counter()
            with memory.watched():
                answer = await self._ask(place)
            await memory.look()  # while the place still keeps the load
        return Result(
            name=run.name,
            at=datetime.now(UTC),
            alias=load.alias,
            engine=load.engine,
            draft=load.draft,
            context_length=context_length,
            was_loaded=load.id in loaded,
            loading_s=None if load.id in loaded else load.times.loading_s,
            speeds=answer.speeds(began),
            measured=memory.most,
            size=load.size,
            other_work=other_work,
        )

    def _find(self, load_id: str) -> LoadState:
        return next(load for load in self._loads.state().loads if load.id == load_id)

    async def _ask(self, place: Place) -> "AnswerReader":
        """Send the prompt and read the answer to its end. Raises _NoResult."""
        reader = AnswerReader()
        try:
            async with (
                asyncio.timeout(SILENT_S) as silence,
                self._session.post(
                    place.url + PATH,
                    data=request_body(place.model),
                    headers={
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                        **place.headers,
                    },
                    allow_redirects=False,
                ) as answer,
            ):
                if answer.status != 200 or answer.content_type != "text/event-stream":
                    place.free_at_once = True  # it has answered, so it works on nothing
                if answer.status != 200:
                    raise _NoResult(f"the engine answered with status {answer.status}")
                if answer.content_type != "text/event-stream":
                    raise _NoResult("the engine did not stream its answer")
                async for data in answer.content.iter_any():
                    if reader.feed(data, time.perf_counter()):
                        silence.reschedule(asyncio.get_running_loop().time() + SILENT_S)
                        place.free_at_once = True
                        place.output_came()
        except (aiohttp.ClientError, TimeoutError) as error:
            # The type only: the message of some errors quotes what the engine sent.
            log.debug("load %s: a measurement ends: %s", short(place.load_id), type(error).__name__)
            if silence.expired():
                raise _NoResult(_SILENT) from None
            raise _NoResult(_CUT_OFF if reader.began else "the engine did not answer") from None
        place.free_at_once = True
        if reader.failed:
            raise _NoResult("the engine reported an error in the middle of its answer")
        if not reader.complete:
            raise _NoResult(_CUT_OFF)
        return reader


class _Memory:
    """The most memory that one load had while it was looked at."""

    def __init__(self, loads: LoadRunner, load_id: str) -> None:
        self._loads, self._load_id = loads, load_id
        self.most: Measured | None = None

    async def look(self) -> None:
        now = await self._loads.measure_load(self._load_id)
        if now is not None and (self.most is None or now.size > self.most.size):
            self.most = now

    @contextmanager
    def watched(self) -> Iterator[None]:
        async def keep_looking() -> None:
            while True:
                await asyncio.sleep(MEMORY_EVERY_S)
                await self.look()

        looking = asyncio.create_task(keep_looking())
        try:
            yield
        finally:
            looking.cancel()


class AnswerReader:
    """Reads the event stream of a chat answer for its times and token counts, and keeps nothing
    else of it. Pure: the caller gives the time."""

    def __init__(self) -> None:
        self._unfinished = b""
        self._usage: dict[str, Any] = {}
        self._first: float | None = None
        self._last: float | None = None
        self.began = False
        """Something has come, output or not."""
        self.complete = False
        """The engine has said that this is the whole answer."""
        self.failed = False
        """The engine has reported an error in the stream, where the status could not any more."""

    def feed(self, data: bytes, now: float) -> bool:
        """Whether this piece had output in it. A piece can end anywhere."""
        self.began = True
        *lines, self._unfinished = (self._unfinished + data).replace(b"\r", b"\n").split(b"\n")
        if len(self._unfinished) > LONGEST_LINE:
            raise _NoResult("the engine's answer cannot be read")
        came = [self._is_output(line) for line in lines]
        if not any(came):
            return False
        self._first = now if self._first is None else self._first
        self._last = now
        return True

    def _is_output(self, line: bytes) -> bool:
        if not line.startswith(b"data:"):
            return False
        event = line.removeprefix(b"data:").strip()
        if event == b"[DONE]":
            self.complete = True
            return False
        try:
            said = json.loads(event)
        except ValueError:  # one for bytes that are no text, too
            return is_output(line)
        if not isinstance(said, dict):
            return is_output(line)
        if said.get("error"):
            self.failed = True
            return False
        if isinstance(usage := said.get("usage"), dict):
            self._usage = usage  # some engines send it more than once, and the last one is whole
        choices = said.get("choices")
        if not isinstance(choices, list) or not choices:
            return False  # such as the one that only has the usage
        if any(isinstance(one, dict) and one.get("finish_reason") for one in choices):
            self.complete = True
            # It can come a while after the last token, and is one only when it has text of its own.
            return any(_has_text(one) for one in choices)
        return is_output(line)

    def speeds(self, sent: float) -> Speeds:
        prompt, answer = (_count(self._usage, f"{one}_tokens") for one in ("prompt", "completion"))
        details = self._usage.get("prompt_tokens_details")
        cached = _count(details if isinstance(details, dict) else {}, "cached_tokens", least=0)
        read = None if prompt is None else prompt - (cached or 0)
        first = None if self._first is None else self._first - sent
        lasted = None
        if self._first is not None and self._last is not None:
            lasted = self._last - self._first
        return Speeds(
            first_token_s=first,
            prompt_tokens=prompt,
            cached_tokens=cached,
            prompt_tokens_per_s=_per_second(read, first, at_least_s=0),
            answer_tokens=answer,
            answer_tokens_per_s=_per_second(
                None if answer is None else answer - 1, lasted, at_least_s=SHORTEST_S
            ),
        )


def request_body(model: str) -> bytes:
    """What the engine is asked. The beginning is another one each time, so that no engine has the
    prompt in its cache from the time before. The answer is prose, because a draft model guesses a
    list of numbers far better than what models are used for."""
    prompt = f"Measurement {secrets.randbelow(10**8):08}. {_TASK}\n\n{_TEXT}"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": ANSWER_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    return json.dumps(body).encode()


def _has_text(choice: Any) -> bool:
    """Whether its `delta` has more than the role, such as an answer, thinking or a tool call."""
    delta = choice.get("delta") if isinstance(choice, dict) else None
    return isinstance(delta, dict) and any(delta[name] for name in delta if name != "role")


def _too_short(context_length: int | None) -> str | None:
    if context_length is None or context_length >= CONTEXT_NEEDED:
        return None
    return (
        f"a measurement needs a context length of {CONTEXT_NEEDED:,} tokens, and this name has "
        f"{context_length:,}"
    )


def _count(usage: dict[str, Any], name: str, least: int = 1) -> int | None:
    """An engine that counts nothing may say 0, which is as good as saying nothing."""
    value = usage.get(name)
    whole = isinstance(value, int) and not isinstance(value, bool)
    return value if whole and value >= least else None


def _per_second(tokens: int | None, seconds: float | None, at_least_s: float) -> float | None:
    if tokens is None or seconds is None or tokens < FEWEST_TOKENS:
        return None
    return tokens / seconds if seconds > 0 and seconds >= at_least_s else None
