"""Which loads are in memory and who may use them: admission, eviction, draining, queues and idle
unloading. Pure: no I/O, no tasks, and the caller gives the time.

`Loads` is told what happened (a request arrived, a load is ready, an instance stopped) and `decide`
answers what to do now. `berth.load_runner` carries that out. The rules and their reasons are in
docs/design.md, "Decisions" and "How loads are scheduled".
"""

import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from itertools import count
from typing import Literal

from berth.events import Event, Events, called
from berth.host_config import Engine, HostConfig
from berth.instance import EngineStatus, profile_key
from berth.memory import (
    ContextSizing,
    HostMemory,
    SharedLoad,
    loads_that_never_fit,
    residents_that_do_not_fit,
    sizes_to_reserve,
)
from berth.profile import GivenOptions, KeepLoaded, Task, strongest, weaker
from berth.reservation import Reservation
from berth.resolve import (
    Resolved,
    memory_limits,
    memory_maxima,
    memory_rooms,
    with_paths_of,
)
from berth.units import gb_to_bytes, show_gb
from berth.use import TokensPerByte, Use

SETTLE_S = 1.0
"""How long after its place was given a request is sure to have reached the engine."""
MEASURE_EVERY_S = 2.0
"""How often the host's memory is measured while a load waits for it."""
LOOK_FOR_ROOM_EVERY_S = 10.0
"""The same while only models that come back by themselves wait for it."""
LOOK_AT_USE_EVERY_S = 1.0
"""How often it is measured what loads use, while a request is in flight."""
LOOK_AT_IDLE_USE_EVERY_S = 10.0
"""The same while none is, and a load has other memory reserved than when it was loaded."""
LOOK_AT_FREE_EVERY_S = 5.0
"""How often the host's memory is measured while nothing waits and an idle model could go for it."""
UNLOAD_HANGS_AFTER_S = 120.0
"""An unload that takes longer no longer keeps other idle models from going for free memory. An
engine that Berth started is killed well before that."""
MOST_ROUNDS = 5
"""How often `decide` looks again at once, because what it found lets something else go on."""
ANSWER_TOKENS = 8192
"""What a context has to have beside the prompt when it is chosen for a request. Berth does not know
how long an answer gets."""

WORTH_LOADING_AGAIN = 1.5
"""So many times as long a context has to be when the model is loaded again for a request that may
not fit in that either."""

BESIDE_A_PROCESS = 2 * 10**9
"""How much free memory of the host stays when a context is chosen by it. The host loses more than
the process of an engine shows: 1.2 to 2.3 GB on macOS. Without this it had less than it is to keep
at once, and the model was unloaded again as soon as it was idle for a while."""

COUNTED_AFTER_S = 2.0
"""How long after a model is gone the system may not count all of its memory as free yet."""

# --- Why a request gets no answer. The text is for the client. ---


class RequestRefused(Exception):
    """The request is not forwarded. The message is the reason."""


class UnknownName(RequestRefused):
    """There is no workload or alias with this name."""


class Rejected(RequestRefused):
    """The name exists and cannot be served, its load can never fit, or the catalog refuses to make
    its files ready. Trying again is no use until somebody changes something."""


class HoldExpired(RequestRefused):
    """The hold limit passed. What the request waited for goes on, so a later one may succeed."""

    def __init__(self, reason: str, retry_after_s: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after_s = retry_after_s
        """When it is worth asking again, as far as the catalog has said."""


class CannotLoadNow(RequestRefused):
    """The engine can load nothing, and that can last longer than any hold."""


class LoadFailed(RequestRefused):
    """The engine instance did not start, or ended. The next request tries again."""


class HostReserved(RequestRefused):
    """Somebody has reserved the host, and the request does not name that reservation."""

    def __init__(self, reservation: Reservation, now: float) -> None:
        super().__init__(
            f"the host is reserved for {reservation.holder}, and no other requests are taken "
            "meanwhile"
        )
        self.retry_after_s = reservation.seconds_left(now)
        """When the reservation ends, unless it is renewed or ended before."""


class AlreadyReserved(Exception):
    """There is a reservation, and only one at a time."""

    def __init__(self, reservation: Reservation) -> None:
        super().__init__(f"the host is reserved for {reservation.holder} already")
        self.reservation = reservation


class NoReservation(Exception):
    """This reservation is over, or there never was one."""


class NotPossible(Exception):
    """An unload, reload, cancel or stop by hand, or a release, that cannot be done now. The message
    is the reason."""


# --- Loads and requests ---


@dataclass
class OtherWork:
    """What went on beside a measurement, from its place in the load until it left. Only Berth's own
    loads are looked at: nothing here knows what other programs do."""

    in_load: bool = False
    """Its load had another request in flight."""
    on_host: bool = False
    """Another load was loading or had a request in flight."""


class Phase(StrEnum):
    PREPARING = "preparing"
    """Only with the catalog source: until the catalog says where the files are. Nothing is evicted
    or drained for it yet, and it takes no memory."""
    WAITING = "waiting"
    """For room in memory. Nothing is reserved or started."""
    LOADING = "loading"
    LOADED = "loaded"
    UNLOADING = "unloading"
    """Its memory and files stay in use until the engine instance is gone."""


NOT_IN_MEMORY = (Phase.PREPARING, Phase.WAITING)

Turn = tuple[int, float, int]
"""The place in the one order in which memory is given: a rank, when it came, and a number that
tells apart what came at the same time. The lowest goes first. See `Loads._turn`."""

ByHand = Literal["unload", "reload"]

_RESIDENT_STAYS = (
    "the engine can look for this new model only while it has none in memory, and a resident model "
    "stays there"
)


_LONGER = (
    "the model is loaded again with a longer context for a request, once those that run are over"
)
_SHORTER = (
    "the model is loaded again with a shorter context, which leaves room for another one, once "
    "the requests that run are over"
)


@dataclass(frozen=True)
class Preparation:
    """What the catalog last said about files it makes ready."""

    done_bytes: int | None = None
    total_bytes: int | None = None
    problem: str | None = None
    """Why there is no answer yet."""
    retry_after_s: float | None = None
    waits_for_unload: bool = False
    """The catalog can replace the files only once another revision of them is out of memory."""


@dataclass(eq=False)
class Request:
    """One client's request, or a measurement of Berth's own. It waits in its group's queue, then
    has a place in a load."""

    group: "Group"
    arrived: float
    deadline: float
    """Endless for a measurement."""
    name: str
    """The workload or alias it asked for. Several can share the load."""
    id: str
    """The one in the lines of the log. Only reported, as is the endpoint."""
    endpoint: str
    given: Resolved
    """What its name stood for when it came. It gets the request settings of that, whatever an edit
    has changed since."""
    size: int = 0
    """Of its body in bytes, by which the memory for its context is estimated."""
    number: int = 0
    """In the order of arrival, for those that came at the same time."""
    load: "Load | None" = None
    placed: float = 0
    last_output: float | None = None
    """When its engine last sent output, as `output_came` was told."""
    first_output: float = math.inf
    client_left: bool = False
    """Its client is gone. It keeps its place, because the engine may still be working on it."""
    stopped: bool = False
    """The user has ended it. What follows is as if its client had left."""
    dropped: bool = False
    """The same, and the engine is asked whether it still works on it. False when something else
    says that it is done."""
    measurement: OtherWork | None = None
    """None for a client's. Otherwise what goes on beside it, which `decide` keeps up to date."""


@dataclass(eq=False)
class Load:
    id: str
    group: "Group"
    given: Resolved
    """The files and settings the engine is given, whatever its alias points to later."""
    base: int
    """What it has reserved when it is loaded. For speech and transcription that is the peak while
    there is a request, and for the others the least."""
    phase: Phase
    entered: float
    """When its phase began."""
    size: int = 0
    """What is reserved for it now: `base`, and what it uses above that."""
    took: dict[Phase, float] = field(default_factory=dict)
    """Seconds in each phase that it has left, all its turns in one added up."""
    preparation: Preparation = Preparation()
    context: int | None = None
    """Tokens one request gets, as its engine is asked for when it is started. With a `sizing` that
    is by the memory that is free then, and until then what it needs at the least."""
    sized_for: Request | None = None
    """The request that its context was chosen for. It goes to the engine whatever is estimated by
    then, so that no model is loaded for nothing."""
    longer_for: Request | None = None
    """This request needs a longer context, and there is memory for that: once the load is idle, it
    is unloaded and loaded again."""
    longer_by: int = 0
    """How much more memory it needs for that than it has. Later ones leave it, also while the load
    still has running requests."""
    shorter: bool = False
    """It is resident and its context keeps another load out, so it is loaded again with less."""
    context_cut_to: int | None = None
    """Tokens one request gets, when the engine gives less than the profile asks for."""
    in_flight: list[Request] = field(default_factory=list)
    first: set[Request] = field(default_factory=set)
    """The request that was the first in its queue when it became ready, until that is forwarded. It
    goes before those for other loads, so that no load is made for nothing."""
    engine_at_most: int | None = None
    """While there are dropped requests: how many the engine can be working on, from its last
    answer and what was forwarded since. An answer that ends does not lower it, because the engine
    may have been done with that one before."""
    last_used: float = 0
    asked_for: set[Hashable] = field(default_factory=set)
    """The request settings, by `profile_key`, that its engine is being asked to give to single
    requests."""
    look: Literal["no", "asked", "done"] = "no"
    """Whether its multi-model engine has said if it knows the model. It is asked before anything
    is unloaded for the load: a catalog can put a model there at any time, and an engine that
    cannot say what it knows cannot load it."""
    new_files: bool = False
    """The catalog has just had to copy its files, and the engine has not been asked since."""
    needs_empty: bool = False
    """It can start only while its multi-model engine has nothing else in memory."""
    short_of_memory: str | None = None
    """Why it is not started although the budget may have room: the host has too little free."""
    no_room: str | None = None
    """Why it cannot have the room in the budget that it needs: an engine that shares the budget
    gives none back now."""
    told_short: bool = False
    """That has been logged, and is an event."""
    told_no_room: bool = False
    """That it waits for room in the budget is an event."""
    keeps_turn: bool = True
    """While it waits: nothing that came later takes memory that it needs. Not while it could not
    have the memory whatever Berth unloads, which can last. See `Loads._claims_before`."""
    wanted_since: float | None = None
    """Its group's when it was started, for when it has to wait again."""
    by_hand: ByHand | None = None
    """The user drains it."""
    in_reservation: bool = False
    """That was asked while the host was reserved. A resident model that is unloaded then is loaded
    again when the reservation is over."""
    room_for: "Load | None" = None
    """Berth drains it, because this load waits for its room, or is loaded and a request there
    waits for it. Never set for a resident load, unless that stands in for this one."""
    room_turn: Turn = (0, 0.0, 0)
    """With `room_for`: whose turn that is. Requests that came before it still go on here."""
    unloaded_for: str = ""
    """Why it is being unloaded, for the log."""

    def __post_init__(self) -> None:
        self.size = self.size or self.base

    def enter(self, phase: Phase, now: float) -> None:
        self.took = self.seconds(now)
        self.phase, self.entered = phase, now

    def seconds(self, now: float) -> dict[Phase, float]:
        """How long it has been in each phase so far. One that it has not been in is left out."""
        # A timer can fire a little early, and `now` is then a little ahead of the clock.
        this_turn = max(0.0, now - self.entered)
        return self.took | {self.phase: self.took.get(self.phase, 0) + this_turn}

    @property
    def draining(self) -> bool:
        return self.by_hand is not None or self.room_for is not None

    @property
    def waits_for_profile(self) -> bool:
        """A request has a place in it as soon as its engine has the settings for it."""
        return bool(self.asked_for and self.group.load is self and self.group.queue)

    @property
    def keep_loaded(self) -> KeepLoaded:
        return self.group.share.keep_loaded

    @property
    def resident(self) -> bool:
        return self.group.share.resident

    @property
    def goes_after(self) -> tuple[bool, float]:
        """In this order idle loads are unloaded for room: first those that nobody asked to keep,
        the least recently used first."""
        return self.keep_loaded == "when_possible", self.last_used

    @property
    def stands_in(self) -> bool:
        """Its names need other load settings since its engine can give requests their own again, or
        cannot any more. As a resident load it stays until one with those is needed."""
        return self.resident and not self.group.names


@dataclass(eq=False)
class Group:
    """The names that share one load, their queue, and the load they have or wait for.

    It outlives its loads, and it outlives its names while requests given to it are unanswered.
    """

    spec: Resolved
    """What the next load is given."""
    share: SharedLoad
    names: list[str] = field(default_factory=list)
    size: int = 0
    """What its next load has reserved when it is loaded."""
    whole: Hashable = None
    """What it shares with the groups that it would be one with if its engine could give each
    request settings of its own. A change of the engine makes another one."""
    parallel: int = 1
    idle_unload_s: float = 0
    never_fits: str | None = None
    kept_out: str | None = None
    """Why it can have no load: a resident one of the same model stays, and its engine cannot give
    these requests their settings in that."""
    queue: list[Request] = field(default_factory=list)
    wanted_since: float | None = None
    """Loaded without a request: a resident mark was set, or the user asked for a reload. While the
    host is reserved, nothing is loaded for this alone: it waits until the reservation is over."""
    commands: dict[str, float] = field(default_factory=dict)
    """Loaded without a request because the user asked for it: by which of its names, and since
    when. Apart from `wanted_since`, because these can be taken back and end with their name. They
    stay until the load is in memory or has failed, for when it has to wait again."""
    wants_back: bool = False
    """It is to be kept loaded when possible and is not in memory: it is loaded without a request
    once there is room for it, and nothing is unloaded for that. Not after an unload by hand or a
    failure, until the next request."""
    at_once: bool = False
    """With `wants_back`: the mark is new, as at the start, so the room need not have been free for
    a while. Over once there was no room."""
    room_since: float | None = None
    """Since when there has been room for it to come back."""
    back_at: float | None = None
    """When that has been long enough, if it is not yet."""
    empties_engine: bool = False
    """Its multi-model engine can look for its model only while it has nothing else in memory. Kept
    from the last try to come back."""
    why_not_back: str = ""
    """Why it does not come back now, as the last `decide` found."""
    load: Load | None = None
    """Not one that is unloading."""
    failure: str | None = None
    """Why its last load failed. Set it with `failed_for`."""
    failed_at: datetime | None = None
    """The time of day of that, which the `decide` after it gives."""
    refused: bool = False
    """`failure` is the catalog's reason not to make the files ready."""
    last_request_at: datetime | None = None

    def failed_for(self, reason: str | None) -> None:
        """None once a load has worked."""
        self.failure, self.failed_at = reason, None

    @property
    def unservable(self) -> str | None:
        """Why no request for it can ever be served. A model that is in memory is served there, also
        when it would not fit again."""
        return None if self.in_memory else self.kept_out or self.never_fits

    @property
    def in_memory(self) -> bool:
        return self.load is not None and self.load.phase not in NOT_IN_MEMORY

    @property
    def is_asked_for(self) -> bool:
        """Something asks for a load, which others make room for. Otherwise a load that is not in
        memory is there only to use room that is free."""
        return bool(self.queue or self.commands) or self.wanted_since is not None

    @property
    def came(self) -> tuple[float, int]:
        """When the first of what asks for a load now came."""
        starts = [(request.arrived, request.number) for request in self.queue[:1]]
        if self.wanted_since is not None:
            starts.append((self.wanted_since, 0))
        starts += [(since, 0) for since in self.commands.values()]
        return min(starts)


# --- What `decide` asks for ---


@dataclass(frozen=True)
class Prepare:
    """Have the catalog make the files ready. Tell `Loads` with `prepared` or `refused`."""

    load: Load


@dataclass(frozen=True)
class Drop:
    """Nobody needs this load's files any more."""

    load: Load


@dataclass(frozen=True)
class Start:
    load: Load


@dataclass(frozen=True)
class Stop:
    load: Load


@dataclass(frozen=True)
class Failed:
    """Only to be logged: the load could not be loaded, or its engine instance ended by itself."""

    load: Load
    reason: str


@dataclass(frozen=True)
class Drain:
    """Only to be logged: the load gets no new requests, because another one needs its room."""

    load: Load


@dataclass(frozen=True)
class ReservationExpired:
    """Only to be logged: nobody has renewed or ended it, and its time is up."""

    reservation: Reservation


@dataclass(frozen=True)
class Look:
    """Ask the multi-model engine whether it knows this load's model, and tell `Loads.looked`."""

    load: Load
    new_files: bool
    """The catalog has had to copy its files since the last question."""


@dataclass(frozen=True)
class KeepProfile:
    """Have the multi-model engine give these settings to single requests in this load. Its status
    then says how. Tell `Loads.profile_answered` when that is over."""

    load: Load
    settings: GivenOptions


@dataclass(frozen=True)
class Measure:
    """Measure the host's memory and what the loads have of it, and tell `Loads.measured`. When
    the host has to keep memory free, no load is started before."""


@dataclass(frozen=True)
class Short:
    """Only to be logged: the load waits because the host has too little free memory."""

    load: Load
    reason: str


@dataclass(frozen=True)
class Forward:
    """The request has a place in this load."""

    request: Request
    load: Load
    profile: str | None = None
    """The name its engine has for the model with the settings of this request. None for the
    model's own."""


@dataclass(frozen=True)
class Refuse:
    request: Request
    error: RequestRefused


Action = (
    Prepare
    | Drop
    | Look
    | KeepProfile
    | Measure
    | Short
    | Start
    | Stop
    | Failed
    | Drain
    | ReservationExpired
    | Forward
    | Refuse
)


# --- What state reports ---

UNKNOWN = "unknown"
"""Reported in place of `loaded` while the engine is away: nobody can say if the model is still in
its memory. No phase of its own, because every rule goes on as if it were."""


@dataclass(frozen=True)
class Times:
    """How many seconds a load has been in each phase so far. None for one it has not been in."""

    preparing_s: float | None
    waiting_s: float | None
    loading_s: float | None
    """From the start on the engine until it could answer. Only the last start counts: one that has
    to be repeated with the engine empty is forgotten."""


@dataclass(frozen=True)
class RequestState:
    """A request in flight. Nothing that was in the request or the answer belongs here, nor who sent
    it."""

    id: str
    name: str
    endpoint: str
    age_s: float
    """Since it got its place in the load."""
    last_output_s: float | None
    """Since the engine last sent output. None as long as there was none. An answer that is not
    streamed has none until it is complete."""
    client_left: bool
    """It has its place only because the engine may still be working on it."""
    stopped: bool
    """The user has ended it, so its client gets no answer."""
    measurement: bool
    """It is Berth's own, to measure how fast the load answers. It has no client."""


@dataclass(frozen=True)
class LoadState:
    id: str
    names: list[str]
    alias: str
    engine: str
    task: Task
    draft: str | None
    dependencies: Mapping[str, str]
    """By role, the alias of each file the model always needs."""
    files: Mapping[str, str]
    """By role, the alias of every file it uses: the model, its dependencies and the draft."""
    revisions: Mapping[str, str]
    """By role, of the files the engine was given. They stay when the alias moves."""
    phase: Phase
    """By the rules, and what the catalog is told: files that may be in use stay protected."""
    reported: Phase | Literal["unknown"]
    """What operators and clients are told: the phase, or `UNKNOWN`."""
    preparation: Preparation | None
    waits_for: str | None
    """Why a load that waits has not been started yet, or why requests for a loaded one wait for
    memory. With the models that they wait for."""
    times: Times
    by_command: bool
    """The user has asked for it and it is not started yet, so `Loads.cancel` can take that back."""
    size: int
    """What is reserved for it now."""
    context_size: int
    """How much of that is for the context of its requests, above the fixed part."""
    size_stated: bool
    context_length: int | None
    """What its profile asks for, or once it is loaded, what the engine has picked."""
    context_cut_to: int | None
    """What the engine gives, when that is less."""
    context_now: int | None
    """What a request gets in this load, once that is known. Less than `context_length` too when
    there was no memory for more at the start: a request that needs more has it loaded again."""
    in_flight: int
    """Dropped requests the engine may still be working on are included, so for a short time it can
    be above the parallel limit."""
    running_requests: list[RequestState]
    """Those in flight, the one that got its place first at the front."""
    queued: int
    last_request_at: datetime | None
    unloads_in_s: float | None
    """Until it is unloaded because no request has come. None for a load that is not idle, is not
    unloaded for that, or whose engine is away."""
    keep_loaded: KeepLoaded
    draining: Literal["unload", "reload", "room"] | None
    outdated: bool
    """Its alias has moved to other files since it was loaded. A reload gives it those."""

    @property
    def resident(self) -> bool:
        return self.keep_loaded == "always"


@dataclass(frozen=True)
class NotLoaded:
    """A model that is to be kept loaded when possible, and has no load now."""

    names: list[str]
    alias: str
    engine: str
    size: int
    size_stated: bool
    reason: str


@dataclass(frozen=True)
class RoomState:
    engine: str | None
    """The engine whose pool this is, or None for the part of the budget outside all pools."""
    capacity: int
    used: int
    """Reserved by loads that are loading, loaded or unloading."""


@dataclass(frozen=True)
class MaximumState:
    """What a multi-model engine without a pool may take of the budget. It is no part of its own:
    its loads are in the room of all engines without a pool."""

    engine: str
    capacity: int
    used: int
    """Reserved by its loads that are loading, loaded or unloading."""
    counts_in_full: bool
    """It may have models in memory that Berth did not load, so other engines get none of it."""


@dataclass(frozen=True)
class State:
    loads: list[LoadState]
    rooms: list[RoomState]
    maxima: list[MaximumState]
    rejected: dict[str, list[str]]
    """Names that cannot be served, with the reasons."""
    failed: dict[str, str]
    """Names whose last load failed. The next request tries again."""
    failed_at: dict[str, datetime]
    """When, for each name in `failed`."""
    engines: dict[str, EngineStatus]
    """The multi-model engines."""
    requests: dict[tuple[str, str], int]
    """How many each of the catalog's artifacts has had, by alias and revision."""
    events: list[Event]
    """The last ones, newest first."""
    not_loaded: list[NotLoaded] = field(default_factory=list)
    reservation: Reservation | None = None


# --- The scheduler ---


@dataclass(frozen=True)
class _Growth:
    """A request for a loaded model that is not forwarded yet, because what the model may take for
    it is not there."""

    request: Request
    load: Load
    size: int
    """How much more has to be reserved."""
    asks: bool = False
    """What the host has free is being measured, so nothing is decided."""
    above_all: bool = False
    """It is more than there can ever be, so the request only waits until its engine has no other.
    Later ones for the same engine wait behind it, or that might never be."""


@dataclass(frozen=True)
class _Claim:
    """Memory that something waits for. What comes later gets only what this leaves."""

    load: Load
    """That waits for room, or that the request is for."""
    size: int
    turn: Turn


@dataclass
class _WentForMemory:
    """An idle model that was unloaded because the host was short of memory. Once it is gone, a
    measurement shows whether that has helped."""

    load: Load
    had: int
    available: int
    """What the host had before."""
    others: frozenset[str]
    """The other loads that had all their memory then, by ID. One that came since, or was still
    loading, has taken some meanwhile."""
    judged_until: float = math.inf
    """Later the host's memory says nothing of it any more. Known once it is gone."""


@dataclass
class _LowMemory:
    """What was seen of free memory that is below what has to stay free, while nothing waits."""

    looked_at: float = -math.inf
    """The measurement that was last looked at."""
    since: float | None = None
    gone: _WentForMemory | None = None
    given_up: bool = False
    """Unloading has not helped. It is not tried again until there was enough memory once."""


@dataclass
class _HostRoom:
    """What the host's memory has for loads that wait, in one `decide`. Endless when the host
    config does not ask for this, or the system does not say what is free."""

    free: float = math.inf
    """Now. Without what the loads in memory may still take of what is reserved for them."""
    available: float = math.inf
    """Once what is being unloaded or drained is gone."""


@dataclass
class _Room:
    """The part of the budget outside all pools, a pool, or the maximum of an engine, in one
    `decide`."""

    engines: Collection[str]
    """Whose loads give room in it when they are unloaded."""
    free: int
    """Now."""
    available: int
    """Once what is being unloaded or was chosen to be drained is gone, and without what earlier
    loads have a claim to."""

    def total(self, loads: Iterable[Load]) -> int:
        return _total(load for load in loads if load.given.engine in self.engines)


@dataclass(frozen=True)
class _Need:
    """A load, and each room that it has to fit in."""

    load: Load
    rooms: Sequence[_Room]
    gone: tuple[Load, ...] = ()
    """What is taken to be unloaded."""

    def without(self, loads: Iterable[Load]) -> "_Need":
        return _Need(self.load, self.rooms, (*self.gone, *loads))

    def met(self, gone: Iterable[Load] = ()) -> bool:
        """Whether there is enough room once these are unloaded too."""
        gone = (*self.gone, *gone)
        return all(self.load.size <= room.available + room.total(gone) for room in self.rooms)


class Loads:
    def __init__(
        self, config: HostConfig, new_id: Callable[[], str] = lambda: uuid.uuid4().hex
    ) -> None:
        self._engines: dict[str, Engine] = {}
        """Also those that were removed, as they were last: they may still have loads."""
        self._status: dict[str, EngineStatus] = {}
        """By multi-model engine, which are the ones with a pool or a maximum."""
        self._in_trouble: set[str] = set()
        """The multi-model engines whose trouble is an event, so that its end is one too."""
        self._unanswered: set[str] = set()
        """The multi-model engines that have not answered since Berth began to watch them. What
        their first answer has is no change."""
        self._removed: frozenset[str] = frozenset()
        self._shut_engines: frozenset[str] = frozenset()
        """Nothing is started on these: see `close_engines`."""
        self._low = _LowMemory()
        self._took: dict[tuple[str, str], int] = {}
        """What a model really had when it went because free memory was low, by engine and alias,
        until it is loaded again. With less than that it does not come back by itself."""
        self._keep_free: int | None = None
        self._steady_after_s = 0.0
        """How long there has to be room, or too little free memory, before anything is done
        although nothing waits."""
        self._use_settings(config)
        self._host: HostMemory | None = None
        """As last measured. None when it has to be measured before anything is decided by it."""
        self._measured_at = 0.0
        self._measured_loads: frozenset[str] = frozenset()
        """The loads that were in memory then."""
        self._measuring = False
        self._measured_too_early = False
        """A model has come or gone since the measurement that is under way was asked for."""
        self._looks_for_room = False
        """A model would come back if the host has the memory."""
        self._just_freed = False
        """A model has gone since the last `decide`."""
        self._counted_from = 0.0
        """From when on a measurement has all the memory of the models that are gone."""
        self._arrivals = count(1)
        self._now = 0.0
        """Of the last `decide`."""
        self._asked_at = 0.0
        """When the measurement that is under way was asked for."""
        self._use: dict[str, Use] = {}
        """What loads use, by load ID on a one-model engine, and by engine on a multi-model one."""
        self._use_from: dict[str, float] = {}
        """By multi-model engine, from when on a measurement has nothing of what has left it."""
        self._unseen_since: float | None = None
        """Since when something has happened that what loads use was not measured after."""
        self._tokens = TokensPerByte()
        self._growing: dict[Group, _Growth] = {}
        """The first request in the queue of each, in the order they were found."""
        self._first_phase = Phase.PREPARING if config.models.source == "catalog" else Phase.WAITING
        self._new_id = new_id
        self._given: Mapping[str, Resolved] = {}
        """What `set_names` was given last."""
        self._refused: Mapping[str, list[str]] = {}
        """The same, for the names that cannot be served."""
        self._names: dict[str, Group] = {}
        self._rejected: dict[str, list[str]] = {}
        """`_refused`, and the names that no load can be had for while names cannot share one."""
        self._groups: dict[Hashable, Group] = {}
        self._loads: dict[str, Load] = {}
        self._actions: list[Action] = []
        self._requests: Counter[tuple[str, str]] = Counter()
        self._events = Events()
        self._reservation: Reservation | None = None

    def _use_settings(self, config: HostConfig) -> None:
        """Those that can change while Berth runs."""
        self._engines = {**self._engines, **config.engines}
        self._removed = frozenset(self._engines.keys() - config.engines.keys())
        self._shut_engines = frozenset()
        self._rooms = memory_rooms(config)
        self._maxima = memory_maxima(config)
        """By multi-model engine without a pool. Its loads are in the room of the other engines."""
        # What is still loaded on an engine that was removed takes room of the budget.
        self._limits = [
            replace(limit, engines=frozenset(self._engines) - self._rooms.keys())
            if limit.engine is None
            else limit
            for limit in memory_limits(config)
        ]
        multi_model = [name for name in config.engines if name in {*self._rooms, *self._maxima}]
        self._status = {name: self._status.get(name, EngineStatus()) for name in multi_model}
        self._in_trouble &= self._status.keys()
        self._unanswered &= self._status.keys()
        self._hold_s = config.hold_s
        # A request never waits longer than the hold, so at or above it this is never done.
        self._evict_for_free_after_s = (
            config.drain_after_s if config.drain_after_s < config.hold_s else None
        )
        before = self._keep_free, self._steady_after_s
        self._steady_after_s = config.drain_after_s
        keep_free = config.memory.keep_free_gb
        self._keep_free = None if keep_free is None else gb_to_bytes(keep_free)
        if before != (self._keep_free, self._steady_after_s):
            self._low = _LowMemory()

    # What happened. Each is followed by `decide`.

    def set_names(
        self,
        names: Mapping[str, Resolved],
        rejected: Mapping[str, Sequence[str]],
        now: float,
        config: HostConfig | None = None,
    ) -> None:
        """Use these names from now on. Requests already given to a load stay with it, and all of
        them keep the settings that their name had when they came.

        `config` has new settings, when they have changed too. What is loaded stays when it does not
        fit any more, until it is idle. A request that waits keeps its hold.

        Raises ValueError, and changes nothing, when the resident loads do not fit together.
        """
        engines = self._engines if config is None else config.engines
        whole = self._whole(names, engines)
        for limit in self._limits if config is None else memory_limits(config):
            here = [
                share for share in whole.values() if names[share.names[0]].engine in limit.engines
            ]
            if (problem := residents_that_do_not_fit(here, limit.capacity)) is not None:
                raise ValueError(problem)
        if config is not None:
            self._refuse_for_another_type(config)
            self._use_settings(config)
        self._given = dict(names)
        self._refused = {name: list(reasons) for name, reasons in rejected.items()}
        self._set_groups(now, edited=True)

    def _refuse_for_another_type(self, config: HostConfig) -> None:
        """The requests that wait for a load on an engine that is now of another type: what they
        were given is not for that. It has none in memory (`close_engines`)."""
        for group in self._groups.values():
            name = group.spec.engine
            new, old = config.engines.get(name), self._engines[name]
            if new is not None and new.type != old.type and not group.in_memory:
                self._refuse_queue(group, Rejected(f"engine {name} was replaced by another one"))
                group.commands.clear()

    def close_engines(self, config: HostConfig) -> None:
        """Before Berth takes these engines into use: start nothing more on those that become
        another program, until `set_names` or `open_engines`. Their loads would be lost: Berth could
        not reach them any more. Raises NotPossible, and closes none, when one has a load in memory.

        A one-model engine that is changed or removed is none of them. Its instances are Berth's own
        and go on until they are idle.
        """
        others = set()
        for name, old in self._engines.items():
            new = config.engines.get(name)
            address = getattr(old, "endpoint", None)
            moved = name in self._status and getattr(new, "endpoint", None) != address
            if moved or (new is not None and new.type != old.type):
                others.add(name)
        used = {
            load.given.engine for load in self._loads.values() if load.phase not in NOT_IN_MEMORY
        }
        if here := sorted(others & used):
            raise NotPossible(
                f"engine {', '.join(here)} has a model in memory: unload its models before you "
                "change its type or address, or remove an oMLX"
            )
        self._shut_engines = frozenset(others)

    def open_engines(self) -> None:
        """The change was not made."""
        self._shut_engines = frozenset()

    def _whole(
        self, names: Mapping[str, Resolved], engines: Mapping[str, Engine] | None = None
    ) -> dict[Hashable, SharedLoad]:
        """The loads that these names share as long as each request can have its own settings."""
        engines = engines or self._engines
        shares: dict[Hashable, SharedLoad] = {}
        for name, resolved in names.items():
            key = resolved.load_key(engines[resolved.engine])
            shares.setdefault(key, SharedLoad()).add(
                name, resolved.size, resolved.profile.keep_loaded
            )
        return shares

    def _shares(self, resolved: Resolved) -> bool:
        """Whether its engine can give it its request settings now, as far as that is known."""
        status = self._status.get(resolved.engine)
        if status is None or not self._engines[resolved.engine].request_options(resolved.profile):
            return True
        return not (status.no_profiles or self._is_refused(resolved))

    def _key(self, resolved: Resolved) -> Hashable:
        return resolved.load_key(self._engines[resolved.engine], shares=self._shares(resolved))

    def _whole_key(self, resolved: Resolved) -> Hashable:
        return resolved.load_key(self._engines[resolved.engine])

    def _parts(self) -> tuple[dict[Hashable, list[Resolved]], dict[Hashable, SharedLoad]]:
        """The names by the load they share now, and those loads.

        When not all that could share one do, each part takes as much memory as the whole would, so
        whatever was found to fit still does. A multi-model engine holds a model once: when the
        whole is resident, one part is, and the names of the others are left out here.
        """
        members: dict[Hashable, list[Resolved]] = {}
        shares: dict[Hashable, SharedLoad] = {}
        for whole_key, whole in self._whole(self._given).items():
            parts: dict[Hashable, list[Resolved]] = {}
            for name in whole.names:
                parts.setdefault(self._key(self._given[name]), []).append(self._given[name])
            if len(parts) == 1:
                members |= parts
                shares |= dict.fromkeys(parts, whole)
                continue
            if whole.resident:
                stays = self._part_that_stays(whole_key, parts)
                parts = {stays: parts[stays]}
            for key, some in parts.items():
                members[key] = some
                keep = strongest(one.profile.keep_loaded for one in some)
                shares[key] = whole.part(
                    [one.name for one in some], "always" if whole.resident else keep
                )
        return members, shares

    def _part_that_stays(
        self, whole: Hashable, parts: Mapping[Hashable, list[Resolved]]
    ) -> Hashable:
        """Which part of a resident load is resident now: that of the first name with the mark. Not
        for settings that the engine refuses, as long as other names can be served: most likely it
        does not load the model with them either."""
        served = [key for key, some in parts.items() if not self._is_refused(some[0])]
        marked = [key for key in served or parts if any(one.profile.resident for one in parts[key])]
        return next(iter(marked or [whole] * (whole in served) or served))

    def _is_refused(self, resolved: Resolved) -> bool:
        settings = self._engines[resolved.engine].request_options(resolved.profile)
        status = self._status.get(resolved.engine)
        key = profile_key(resolved.alias, settings)
        return status is not None and status.profiles.get(key, "") is None

    def _set_groups(self, now: float, *, edited: bool) -> None:
        """Put the names, and the requests that wait, into the groups that share a load now.

        Without `edited` only what the engine can do has changed. Then nothing is loaded that was
        not wanted before, and what is in memory stays until something needs other settings.
        """
        members, shares = self._parts()
        self._names = {}
        for key, group in self._groups.items():
            if key not in shares:
                group.names = []
                group.commands.clear()
                if edited:
                    group.wants_back = False
                    if group.share.resident:
                        group.wanted_since = None
        for key, share in shares.items():
            self._set_group(key, share, members[key], now if edited else None)
        for group in self._groups.values():
            if not group.names:
                self._hand_over(group, edited=edited)
        self._move_requests()

        self._rejected = {name: list(reasons) for name, reasons in self._refused.items()}
        for name in self._given.keys() - self._names.keys():
            if (reason := self._why_kept_out(self._given[name])) is not None:
                self._rejected[name] = [reason]
        reasons: dict[Hashable, str] = {}
        sizes = {key: group.share.size for key, group in self._groups.items()}
        for limit in self._limits:
            here = {
                # One that stands in does not come on top of the one that it stands in for.
                key: group.share if group.names else replace(group.share, keep_loaded="no")
                for key, group in self._groups.items()
                if group.spec.engine in limit.engines
            }
            reasons = loads_that_never_fit(here, limit.capacity, limit.note) | reasons
            for key, size in sizes_to_reserve(here, limit.capacity).items():
                sizes[key] = min(sizes[key], size)
        for key, group in self._groups.items():
            group.size = sizes[key]
            # An estimate made from other files says nothing about the load it has.
            load = group.load if group.names else None
            if load and (group.share.stated or _files(load.given) == _files(group.spec)):
                sizing = group.spec.sizing
                if group.share.stated or not load.context or load.phase in NOT_IN_MEMORY:
                    load.base = group.size
                elif load.given.sizing is None:  # else it has what it was started with
                    load.base = sizing.size(load.context) if sizing else group.size
            group.never_fits = reasons.get(key)
            if group.spec.engine in self._removed:
                group.never_fits = f"engine {group.spec.engine} was removed"
            group.kept_out = None if group.names else self._why_kept_out(group.spec)

    def _regroup(self, now: float) -> None:
        """An engine can give requests their own settings again, or cannot any more. What the user
        has asked to be loaded stays asked for, and what is to come back still is."""
        come_back = {
            name: group.at_once
            for group in self._groups.values()
            if group.wants_back
            for name in group.names
        }
        commands = {
            name: at
            for group in self._groups.values()
            if not group.in_memory
            for name, at in group.commands.items()
        }
        self._set_groups(now, edited=False)
        for name, at in commands.items():
            group = self._names.get(name)
            if group is not None and (group.load is None or group.load.phase is not Phase.LOADED):
                group.commands.setdefault(name, at)
        for name, at_once in come_back.items():
            group = self._names.get(name)
            if group is None or group.in_memory or group.share.keep_loaded != "when_possible":
                continue
            if not group.wants_back:
                group.wants_back, group.at_once = True, at_once

    def _heir(self, group: Group) -> Group | None:
        """The group itself while it has names. Otherwise the one, if any, that its names are in
        since its engine can give requests their own settings again, or cannot any more."""
        if group.names:
            return group
        heirs = [one for one in self._names.values() if one.whole == group.whole]
        return next((one for one in heirs if one.share.resident), next(iter(heirs), None))

    def _hand_over(self, group: Group, *, edited: bool) -> None:
        """What was wanted of a group that has no names any more is wanted of its heir. Its load
        is kept as its heir's would be, as long as it stands in for that."""
        heir = self._heir(group)
        if heir is not None:
            if group.wanted_since is not None:
                heir.wanted_since, group.wanted_since = group.wanted_since, None
            if heir.failure is None and not edited:
                heir.failure, heir.failed_at = group.failure, group.failed_at
                heir.refused = group.refused
            if group.wants_back and heir.share.keep_loaded == "when_possible":
                heir.wants_back = not heir.in_memory
        group.wants_back = False
        keep = heir.share.keep_loaded if heir is not None and group.in_memory else "no"
        group.share.keep_loaded = weaker(group.share.keep_loaded, keep)

    def _why_kept_out(self, resolved: Resolved) -> str | None:
        """Why there can be no load for this one, whose names or requests would share a resident
        one if the engine could give each request settings of its own."""
        whole, own = self._whole_key(resolved), self._key(resolved)
        for name, group in self._names.items():
            one = self._given[name]
            if group.share.resident and self._whole_key(one) == whole and self._key(one) != own:
                break
        else:
            return None
        why = "each request settings of its own now"
        if self._is_refused(resolved):
            settings = self._engines[resolved.engine].request_options(resolved.profile)
            why = f"single requests this {', '.join(name for name, _ in settings)}"
        return (
            f"its load settings differ from those of {'/'.join(group.names)}, which is resident, "
            f"and this engine cannot hold one model twice; the engine cannot give {why}, and its "
            "problems say why"
        )

    def _move_requests(self) -> None:
        """What a request was given says which load it needs, and that changes only when its engine
        can give requests their own settings, or cannot any more. Its hold goes on."""
        for key, group in list(self._groups.items()):
            if group.in_memory and group.whole != self._whole_key(group.spec):
                continue  # its engine was changed since, and the load it has goes on for them
            for request in list(group.queue):
                needs = self._key(request.given)
                if needs == key:
                    continue
                group.queue.remove(request)
                if group.load is not None:
                    group.load.first.discard(request)
                if (other := self._groups.get(needs)) is None:
                    other = self._groups[needs] = self._group_without_names(request)
                request.group = other
                other.queue.append(request)
                other.queue.sort(key=lambda one: (one.arrived, one.number))
                times = [at for at in (group.last_request_at, other.last_request_at) if at]
                other.last_request_at = max(times, default=None)

    def _group_without_names(self, request: Request) -> Group:
        """For a request whose name stands for something else by now, or that nothing can be loaded
        for. It needs as much memory as in the group it was in: the files are the same."""
        given = request.given
        return Group(
            self._spec(given),
            request.group.share.part([request.name], "no", given.size),
            whole=self._whole_key(given),
            parallel=given.profile.parallel,
            idle_unload_s=given.profile.idle_unload_s,
        )

    def _spec(self, resolved: Resolved) -> Resolved:
        """What the engine is given for its load."""
        if not self._shares(resolved):
            return resolved
        return resolved.for_load(self._engines[resolved.engine])

    def _set_group(
        self, key: Hashable, share: SharedLoad, members: list[Resolved], edited: float | None
    ) -> None:
        """`edited` is the time when an edit is the reason, which can have a load wanted."""
        spec = self._spec(members[0])
        group = self._groups.setdefault(key, Group(spec, SharedLoad()))
        was_resident, was_kept = group.share.resident, group.share.keep_loaded
        may_be_ready_now = group.refused and group.spec != spec
        group.spec, group.share, group.names = spec, share, share.names
        group.whole = self._whole_key(spec)
        group.commands = {name: at for name, at in group.commands.items() if name in group.names}
        group.parallel = max(member.profile.parallel for member in members)
        idle_unload_s = max(member.profile.idle_unload_s for member in members)
        if edited is None:  # the longest may be that of a name that needs another load now
            idle_unload_s = max(idle_unload_s, group.idle_unload_s)
        group.idle_unload_s = idle_unload_s
        self._names |= dict.fromkeys(group.names, group)

        load = group.load
        if load is not None:
            if load.phase is Phase.WAITING and self._first_phase is Phase.PREPARING:
                if load.given.revisions == group.spec.revisions:
                    load.given = with_paths_of(group.spec, load.given)
                elif edited is not None:  # so have the files since the catalog made them ready
                    self._prepare(load, edited)
            elif load.phase in NOT_IN_MEMORY:
                if _files(load.given) != _files(group.spec):
                    load.look = "no"  # what the engine says of the old files is worth nothing
                load.given = group.spec
            if share.resident:
                # It may have been drained until now. `_make_room` does not look at it any more.
                load.room_for = None
        if share.keep_loaded != "when_possible":
            group.wants_back = False
        if edited is None:
            return
        is_new = was_kept != "when_possible" or may_be_ready_now
        if share.keep_loaded == "when_possible" and is_new and not group.in_memory:
            group.wants_back = group.at_once = True
        if share.resident and (not was_resident or may_be_ready_now):
            if load is None or load.phase in NOT_IN_MEMORY:
                group.wanted_since = edited
        elif was_resident and not share.resident:
            group.wanted_since = None

    def arrive(
        self,
        name: str,
        now: float,
        at: datetime,
        request_id: str = "-",
        endpoint: str = "-",
        *,
        measurement: OtherWork | None = None,
        reservation_id: str | None = None,
        size: int = 0,
    ) -> Request:
        """A request for `name`. `at` is the time of day. That, `request_id` and `endpoint` are only
        reported. `reservation_id` is what the request gives as such, and need not be one. `size`
        is that of its body, in bytes.

        With `measurement` it is Berth's own, which learns there what went on beside it. The same
        rules hold for it, with two differences: like a load by hand it waits without a limit, and
        it is no request that anybody is told the time of.
        """
        group = self._group_of(name)
        self._keep_out(group, reservation_id, now)
        deadline = now + self._hold_s if measurement is None else math.inf
        request = Request(
            group,
            now,
            deadline,
            name,
            request_id,
            endpoint,
            self._given[name],
            size,
            next(self._arrivals),
            measurement=measurement,
        )
        group.queue.append(request)
        if group.share.keep_loaded == "when_possible" and not group.in_memory:
            group.wants_back = True  # also when this one leaves before there is room
        if measurement is None:
            group.last_request_at = at
        return request

    def check(self, name: str, now: float) -> None:
        """Raises what a request for this name would be refused with at once, when it names no
        reservation."""
        self._keep_out(self._servable(name), None, now)

    def _keep_out(self, group: Group, reservation_id: str | None, now: float) -> None:
        """Raises HostReserved for a request that does not name the reservation there is."""
        self._expire_reservation(now)
        reserved = self._reservation
        # A model that can never be served is refused for that: trying again is of no use.
        if (
            reserved is not None
            and group.unservable is None
            and not reserved.is_named_by(reservation_id)
        ):
            raise HostReserved(reserved, now)

    def _servable(self, name: str) -> Group:
        group = self._group_of(name)
        if group.unservable is not None:
            raise Rejected(group.unservable)
        return group

    def _group_of(self, name: str) -> Group:
        group = self._names.get(name)
        if group is None:
            if name in self._rejected:
                raise Rejected("; ".join(self._rejected[name]))
            raise UnknownName(f"there is no workload or model named {name}")
        return group

    def handed_over(self, request: Request) -> None:
        """The request goes to its engine now, which is what counts as one use of the files its load
        was given. A `Forward` is not enough: the client may have left by then. `decide` does not
        need to know.

        A registered model has no revision, so it is not counted: only the catalog asks for this.
        """
        assert request.load is not None
        given = request.load.given
        # A set: a draft that is bundled with its model has the same alias and revision.
        self._requests.update(
            {
                (alias, given.revisions[role])
                for role, alias in given.aliases.items()
                if role in given.revisions
            }
        )

    def output_came(self, request: Request, now: float) -> None:
        """Its engine has just sent output. Only reported, so `decide` does not need to know."""
        if request.last_output is None:
            request.first_output = now
        request.last_output = now

    def had_tokens(self, request: Request, tokens: int) -> None:
        """The engine has said how many tokens the prompt had. The estimates for the next requests
        go by it, so `decide` does not need to know."""
        self._tokens.saw(request.given.alias, request.size, tokens)

    def client_left(self, request: Request) -> None:
        """Its client is gone, and it keeps its place until `leave`. Only reported, as above."""
        request.client_left = True

    def leave(self, request: Request, now: float, *, engine_may_work_on: bool = False) -> None:
        """The request is over: answered, or its client left. Safe to call again.

        `engine_may_work_on` keeps its place taken until `engine_reports` finds it free.
        """
        if request in request.group.queue:
            request.group.queue.remove(request)
            if request.group.load is not None:
                request.group.load.first.discard(request)
        elif request.load is not None and request in request.load.in_flight:
            if engine_may_work_on:
                request.client_left = request.dropped = True
            else:
                self._free(request, now)

    def engine_reports(self, load: Load, working_on: int, asked: float, now: float) -> None:
        """The engine, asked at `asked`, says how many requests it is working on.

        It does not say which. An answer Berth is still passing on proves nothing: the engine may be
        done with it while its client reads slowly. So a dropped request is over only when the
        number is too low for all of them. Until then the number shows whether the engine has a
        place free, which `_forward` uses.
        """
        settled = asked - SETTLE_S
        dropped = [r for r in load.in_flight if r.dropped and r.placed <= settled]
        for request in dropped[: max(0, len(dropped) - working_on)]:
            self._free(request, now)
        if any(request.dropped for request in load.in_flight):
            on_the_way = sum(request.placed > settled for request in load.in_flight)
            load.engine_at_most = working_on + on_the_way
        else:
            load.engine_at_most = None

    def preparing(self, load: Load, preparation: Preparation) -> None:
        load.preparation = preparation

    def prepared(self, load: Load, given: Resolved, now: float, *, new_files: bool = False) -> None:
        """Its files are ready. `given` is the load as it was, with their paths. `new_files` when
        the catalog has had to copy them for this."""
        if self._is_preparing(load):
            load.given = given
            load.new_files = new_files
            load.enter(Phase.WAITING, now)
            load.keeps_turn = True
            load.group.refused = False

    def refused(self, load: Load, reason: str) -> None:
        """The catalog cannot make its files ready. That stands: nothing else is loaded instead,
        and the next request asks again. `reason` is shown as it comes, so nothing private may be
        left in it."""
        if self._is_preparing(load):
            del self._loads[load.id]
            load.group.load = load.group.wanted_since = None
            load.group.wants_back = False
            load.group.commands.clear()
            load.group.refused = True
            load.group.failed_for(reason)
            self._refuse_queue(load.group, Rejected(reason))
            text = f"{_called(load)} is refused by the catalog: {reason}"
            # A size or a time in it may be another one each time it is asked.
            self._happened(load, text, same=re.sub(r"\d+", "", text))

    def _is_preparing(self, load: Load) -> bool:
        return load.id in self._loads and load.phase is Phase.PREPARING

    def looked(
        self, load: Load, given: Resolved, *, needs_empty: bool = False, failure: str | None = None
    ) -> None:
        """What the engine said about a load as it was `given`. `failure` is why it cannot start,
        whatever else is unloaded."""
        waits = load.id in self._loads and load.phase is Phase.WAITING and load.look == "asked"
        if not waits or _files(given) != _files(load.given):
            return
        load.look = "done"
        load.needs_empty = load.group.empties_engine = needs_empty
        if failure is not None:
            self.failed(load, failure)
            load.group.wanted_since = None

    def profile_answered(self, load: Load, settings: GivenOptions) -> None:
        """What `KeepProfile` asked for is over, and what came of it is in the engine's status. If
        it is not, or not any more, it is asked for again."""
        load.asked_for.discard(profile_key(load.given.alias, settings))

    def in_use(self, engine: str) -> list[Resolved]:
        """What each name on this engine stands for, and what the requests that are not over were
        given."""
        requests = [
            *(request for group in self._groups.values() for request in group.queue),
            *(request for load in self._loads.values() for request in load.in_flight),
        ]
        given = [*self._given.values(), *(request.given for request in requests)]
        return [one for one in given if one.engine == engine]

    def _look_again(self, engine: str, *, had_trouble: bool = False) -> None:
        """The engine may have looked at its folders: a new model of the catalog's that waits there
        may be known now. After trouble, what it said before is worth nothing for any load."""
        for group in self._groups.values():
            if group.spec.engine == engine:
                group.empties_engine = False
        for load in self._loads.values():
            if load.phase is not Phase.WAITING or load.given.engine != engine:
                continue
            if had_trouble or load.given.revisions:
                load.look, load.needs_empty = "no", False

    def ready(self, load: Load, now: float, context_cut_to: int | None = None) -> None:
        load.enter(Phase.LOADED, now)
        self._took.pop((load.given.engine, load.given.alias), None)
        seconds = f"{load.took[Phase.LOADING]:.1f} s"
        self._happened(load, f"{_called(load)} is loaded after {seconds}", same="loaded")
        load.context_cut_to = context_cut_to
        load.last_used = now
        self._look_at_use(load, now)
        load.first = set(load.group.queue[:1])
        load.needs_empty = False
        self._look_again(load.given.engine)
        self._memory_changed()
        load.group.failed_for(None)
        load.group.wants_back = False
        load.group.commands.clear()

    def failed(self, load: Load, reason: str) -> None:
        """The instance did not start, and nothing of it is left."""
        if load.phase is Phase.LOADING:
            self._look_again(load.given.engine)
            self._memory_changed(freed=True)
        del self._loads[load.id]
        load.group.load = None
        load.group.wants_back = False
        load.group.commands.clear()
        self._happened(load, f"{_called(load)} could not be loaded: {reason}")
        self._fail(load, reason)

    def needs_empty_engine(self, load: Load, reason: str, now: float) -> None:
        """The instance could not start beside the other models of its engine, and nothing of it is
        left. The load waits until they are unloaded. When it was alone already, it has failed."""
        if load.needs_empty:
            return self.failed(load, reason)
        load.enter(Phase.WAITING, now)
        load.keeps_turn = True
        del load.took[Phase.LOADING]
        load.needs_empty = load.group.empties_engine = True
        (self._heir(load.group) or load.group).wanted_since = load.wanted_since
        self._memory_changed(freed=True)
        return None

    def exited(self, load: Load, reason: str, now: float) -> None:
        """The instance of a loaded load ended by itself."""
        if load.phase is Phase.LOADED:
            self._fail(load, reason)
            self._unload(load, now, "its engine instance is gone", event=reason, back=False)

    def stopped(self, load: Load) -> None:
        """The instance is gone and its memory is free."""
        del self._loads[load.id]
        self._use.pop(load.id, None)
        self._memory_changed(freed=True)

    def _memory_changed(self, *, freed: bool = False) -> None:
        self._just_freed = self._just_freed or freed
        if freed:
            self._low.since = None
        self._host = None
        self._measured_too_early = self._measuring

    def measured(self, host: HostMemory, now: float) -> None:
        """The answer to `Measure`."""
        self._measuring = False
        if self._measured_too_early:
            self._measured_too_early = False
            self._unseen_since = now
            return  # `decide` asks again
        self._host, self._measured_at = host, now
        self._use_was_measured(host)
        self._measured_loads = frozenset(
            load.id for load in self._loads.values() if load.phase not in NOT_IN_MEMORY
        )

    def engine_is(
        self,
        engine: str,
        status: EngineStatus,
        lost: Iterable[Load],
        now: float,
        *,
        at_start: bool = False,
    ) -> None:
        """What Berth sees of a multi-model engine now. The model of each load in `lost` has left
        its memory without Berth.

        When the engine was away, it has most likely been started again: the requests that wait
        stay, and the model is loaded for them, or because it is resident. Otherwise something
        else unloaded it, and loading it again at once could go on for ever.

        `at_start` is for what is known when Berth begins to watch it, which is no event.
        """
        before = self._status[engine]
        was_away = before.away is not None
        had_trouble = _trouble(before) is not None
        if at_start:
            self._unanswered.add(engine)
        else:
            self._tell_of_engine(engine, before, status)
        self._status[engine] = status
        if status.away is None:
            self._unanswered.discard(engine)  # after the telling, which goes by it
        if had_trouble and _trouble(status) is None:
            # It has most likely looked at its folders when it started, or could not say before
            # what it knows.
            self._look_again(engine, had_trouble=True)
        for load in lost:
            if load.phase is not Phase.LOADED:
                continue
            if not was_away:
                self.exited(load, "its engine no longer has it in memory", now)
                continue
            wanted = load.resident and load.by_hand is None
            self._unload(load, now, "its engine was away and has it no longer")
            if wanted:
                (self._heir(load.group) or load.group).wanted_since = now
        if _cannot_share(before) != _cannot_share(status):
            self._regroup(now)

    def _tell_of_engine(self, engine: str, before: EngineStatus, now: EngineStatus) -> None:
        trouble = _trouble(now)
        if trouble is not None and trouble != _trouble(before):
            self._in_trouble.add(engine)
            self._events.happened(trouble, engine)
        elif trouble is None and engine in self._in_trouble:
            self._in_trouble.remove(engine)
            ended = "answers again" if before.away is not None else "can load models again"
            self._events.happened(f"engine {engine} {ended}", engine)
        hard = now.memory_pressure == "hard" and before.memory_pressure != "hard"
        if hard and engine not in self._unanswered:
            text = f"engine {engine} is so short of memory that it can abort requests"
            self._events.happened(text, engine)

    def waits_in(self, engine: str) -> bool:
        """Whether a load waits for room in this multi-model engine."""
        return any(
            load.phase is Phase.WAITING and load.given.engine == engine
            for load in self._loads.values()
        )

    def find(self, load_id: str) -> Load | None:
        return self._loads.get(load_id)

    # What the user asks for.

    def load(self, name: str, now: float) -> tuple[Load, bool]:
        """Load what `name` stands for, without a request. Gives its load, and whether there was
        none before. One that is in memory is left as it is, also when it is being drained.

        Raises what a request for this name would get. It is no request: it counts nowhere, and no
        hold ends it. What ends it is `cancel`, or that `name` no longer leads to this load.
        """
        group = self._servable(name)
        load, is_new = group.load, group.load is None
        if load is None or load.phase is not Phase.LOADED:
            group.commands.setdefault(name, now)
            self._renew(group, now)
        assert group.load is not None
        return group.load, is_new

    def unload(self, load_id: str) -> None:
        """Drain the load, resident or not, and unload it."""
        self._drain_by_hand(load_id, "unload")

    def reload(self, load_id: str) -> None:
        """Drain the load, unload it, and load what its alias points to by then."""
        self._drain_by_hand(load_id, "reload")

    def cancel(self, load_id: str) -> None:
        """Take back an unload or reload that still waits for running requests, or what `load` was
        asked while the load is not started. It then ends, unless something else needs it."""
        load = self._loads.get(load_id)
        if load is not None and load.phase is Phase.LOADING:
            raise NotPossible("the model is loading already, and that cannot be stopped")
        if load is not None and load.phase in NOT_IN_MEMORY and load.group.commands:
            load.group.commands.clear()
        elif load is not None and load.phase is Phase.LOADED and load.by_hand is not None:
            load.by_hand = None
        else:
            raise NotPossible("nothing was asked of this load by hand that could be taken back")

    def _drain_by_hand(self, load_id: str, action: ByHand) -> None:
        load = self._loads.get(load_id)
        if load is None or load.phase is Phase.UNLOADING:
            raise NotPossible("this load is not in memory any more")
        if load.phase is not Phase.LOADED:
            raise NotPossible("this load is not ready yet")
        if action == "reload" and (blocked := self._status_of(load).blocked) is not None:
            raise NotPossible(f"it could not be loaded again now: {blocked}")
        load.by_hand = action
        load.in_reservation = self._reservation is not None

    def reserve(
        self, reservation_id: str, holder: str, seconds: float, now: float, at: datetime
    ) -> Reservation:
        """From now on take only the requests that give this id, and load nothing by itself. What
        has arrived or begun before goes on. `at` is the time of day, which is only reported.

        Raises AlreadyReserved.
        """
        self._expire_reservation(now)
        if self._reservation is not None:
            raise AlreadyReserved(self._reservation)
        self._reservation = Reservation.begin(reservation_id, holder, seconds, now, at)
        return self._reservation

    def renew_reservation(
        self, reservation_id: str, seconds: float, now: float, at: datetime
    ) -> Reservation:
        """Have it end so long from now. Raises NoReservation when it is over, so what is renewed
        has held without a gap."""
        self._expire_reservation(now)
        reserved = self._reservation
        if reserved is None or not reserved.is_named_by(reservation_id):
            raise NoReservation
        self._reservation = reserved.renewed(seconds, now, at)
        return self._reservation

    def end_reservation(self, reservation_id: str | None, now: float) -> Reservation:
        """Ends the one with this id, or whichever there is for None. Gives it as it was. Raises
        NoReservation."""
        self._expire_reservation(now)
        reserved = self._reservation
        if reserved is None or not (reservation_id is None or reserved.is_named_by(reservation_id)):
            raise NoReservation
        self._end_reservation()
        return reserved

    def _expire_reservation(self, now: float) -> None:
        if self._reservation is not None and now >= self._reservation.until:
            self._actions.append(ReservationExpired(self._reservation))
            self._end_reservation()

    def _end_reservation(self) -> None:
        self._reservation = None
        for load in self._loads.values():
            if load.in_reservation and load.by_hand == "unload" and load.keep_loaded != "no":
                load.by_hand = None  # it would be loaded again as soon as it is gone

    def stop_request(self, request_id: str) -> Request:
        """End one that has a place. Gives it, for the caller to end what passes its answer on:
        that tells `leave`, as when its client leaves. Raises NotPossible."""
        in_flight = [request for load in self._loads.values() for request in load.in_flight]
        request = next((one for one in in_flight if one.id == request_id), None)
        if request is None:
            raise NotPossible("this request is not running any more")
        if request.stopped:
            raise NotPossible("this request has been stopped already")
        if request.client_left:
            raise NotPossible("its client has left already, so there is nothing to stop")
        request.stopped = True
        return request

    # What the catalog asks for.

    def release(self, alias: str, now: float) -> list[Load]:
        """Unload every load that uses this alias's files, as its model or as a dependency. Gives
        them, with those that were being unloaded already; each is gone once `stopped`.

        All or none: the catalog can do nothing while one is left, so the others go on answering.
        A load that still waits for the catalog has no files and is not one of them. Raises
        NotPossible, and never drains a load.
        """
        using = [
            load
            for load in self._loads.values()
            if load.phase is not Phase.PREPARING and alias in load.given.aliases.values()
        ]
        kept = [f"{one.given.alias} {why}" for one in using if (why := self._why_kept(one))]
        if kept:
            raise NotPossible("; ".join(dict.fromkeys(kept)))
        for load in using:
            if load.phase is Phase.LOADED:
                self._unload(load, now, "the catalog asked for it")
        return using

    def _why_kept(self, load: Load) -> str | None:
        """Why the catalog cannot have this load unloaded now."""
        if load.phase is Phase.UNLOADING:
            return None
        if load.resident:
            return "is resident"
        if load.phase is not Phase.LOADED:
            return "is loading"
        if load.in_flight or load.waits_for_profile:
            return "has a request in flight"
        if self._away(load):
            return f"cannot be unloaded: {self._status_of(load).away}"
        return None

    # What to do.

    @property
    def keeps_free(self) -> bool:
        """Whether the host has to keep memory free, so that what it has left is needed."""
        return self._keep_free is not None

    def decide(self, now: float, at: datetime) -> list[Action]:
        """Everything to do now. Call it after each event and at `next_time`. `at` is the time of
        day, which is only reported: of what has failed or happened, in that event or in this."""
        self._now = now
        if self._just_freed:
            self._just_freed = False
            going = {
                load.given.engine for load in self._loads.values() if load.phase is Phase.UNLOADING
            }
            for engine, since in self._use_from.items():
                if since == math.inf and engine not in going:
                    self._use_from[engine] = now
            self._counted_from = now + COUNTED_AFTER_S
            gone = self._low.gone
            is_gone = gone is not None and gone.load.id not in self._loads
            if gone is not None and is_gone and gone.judged_until == math.inf:
                gone.judged_until = self._counted_from + 2 * LOOK_AT_FREE_EVERY_S
        self._expire_reservation(now)
        self._count()
        for group in self._groups.values():
            self._expire_holds(group, now)
            self._renew(group, now)
        for load in self._loads.values():
            self._set_least_context(load)
        for load in self._loads.values():
            load.shorter = self._keeps_others_out(load)
        self._growing = {}
        self._forward_all(now)
        if self._has_to_measure(now):
            self._measure()
        self._shrink(now)
        self._shrink_for_host(now)
        self._look_at_free(now)
        for _ in range(MOST_ROUNDS):
            before = self._settled()
            for room in self._rooms:
                self._make_room(room, now)
            self._use_free_room(now)
            self._make_room_for_requests(now)
            self._forward_all(now)  # a drain that is no longer needed has been taken back
            if self._settled() == before:
                break
        for load in list(self._loads.values()):
            if load.phase is Phase.LOADED and not load.in_flight:
                if self._away(load):
                    continue  # nobody can be asked to unload it
                if load.by_hand is not None:
                    event = "by hand" if load.by_hand == "unload" else "by hand, to load it again"
                    self._unload(load, now, f"{load.by_hand} by hand", event=event)
                elif load.longer_for is not None:
                    self._load_again(load, now, "a request needs a longer context")
                elif load.room_for is not None:
                    if self._has_before(load, load.room_turn):
                        continue
                    event = self._why_it_makes_way(load, load.room_for)
                    self._unload(load, now, "its room is needed", event=event)
                elif load.shorter:
                    self._load_again(load, now, "its context leaves another model no room")
                elif load.group.queue or not self._is_idle(load):
                    continue
                elif (other := self._waits_for_its_files(load)) is not None:
                    why = "the catalog can replace its files only once it is gone"
                    event = f"{why}, and {_called(other)} needs the new ones"
                    self._unload(load, now, f"{why}, for {other.given.alias}", event=event)
                elif (idle_until := self._idle_until(load)) is not None and now >= idle_until:
                    self._unload(load, now, f"idle for {load.group.idle_unload_s:g} s")
        for key, group in list(self._groups.items()):
            self._renew(group, now)
            if group.failure is not None and group.failed_at is None:
                group.failed_at = at
            if not group.names and not group.queue and group.load is None:
                del self._groups[key]
        self._note_other_work()
        if self._measure_every() is None:
            self._host = None  # the next load to wait gets a measurement of its own
        self._events.at(at)
        actions, self._actions = self._actions, []
        return actions

    def _settled(self) -> Hashable:
        """What one round of `decide` may change for the next one."""
        return (
            len(self._actions),
            frozenset(load.id for load in self._loads.values() if load.room_for),
            frozenset((one.load.id, one.request.number) for one in self._growing.values()),
        )

    def next_time(self) -> float | None:
        """When `decide` has something to do if nothing happens before."""
        times = []
        if not self._measuring and (every := self._measure_every()) is not None:
            next_look = 0 if self._host is None else every
            times.append(self._measured_at + next_look)
        if not self._measuring and (look_at := self._look_at_use_at()) is not None:
            times.append(look_at)
        if not self._measuring and (look_at := self._look_at_free_at()) is not None:
            times.append(look_at)
        if self._reservation is not None:
            times.append(self._reservation.until)
        for group in self._groups.values():
            # In order of arrival, so the first that has a limit is the next one due.
            times += [one.deadline for one in group.queue if one.measurement is None][:1]
            if group.back_at is not None:
                times.append(group.back_at)
            load = group.load
            if load is None:
                continue
            if self._status_of(load).away is not None:
                continue  # `engine_is` tells when it is back
            if load.phase is Phase.WAITING and self._waits_for_room(load):
                due_at = self._evicts_for_free_at(load)
                times += [due_at] if due_at is not None and due_at > self._now else []
            elif not group.queue and (idle_until := self._idle_until(load)) is not None:
                times.append(idle_until)
        return min(times, default=None)

    def state(self, now: float) -> State:
        return State(
            loads=[
                _load_state(
                    load,
                    now,
                    self._waits_for(load),
                    self._idle_until(load),
                    away=self._away(load),
                )
                for load in self._loads.values()
            ],
            rooms=[
                RoomState(room, capacity, sum(load.size for load in self._in_memory(room)))
                for room, capacity in self._rooms.items()
            ],
            maxima=[
                MaximumState(
                    engine,
                    capacity,
                    _total(one for one in self._in_memory(None) if one.given.engine == engine),
                    self._status[engine].may_have_others,
                )
                for engine, capacity in self._maxima.items()
            ],
            rejected=self._rejected
            | {
                name: [group.never_fits]
                for name, group in self._names.items()
                if group.never_fits is not None
            },
            failed={
                name: group.failure
                for name, group in self._names.items()
                if group.failure is not None
            },
            failed_at={
                name: group.failed_at
                for name, group in self._names.items()
                if group.failed_at is not None
            },
            engines=dict(self._status),
            requests=dict(self._requests),
            events=self._events.newest_first(),
            not_loaded=[
                NotLoaded(
                    list(group.names),
                    group.spec.alias,
                    group.spec.engine,
                    group.size,
                    group.share.stated,
                    self._why_not_loaded(group),
                )
                for group in self._groups.values()
                if group.share.keep_loaded == "when_possible"
                and group.names
                and group.load is None
                and group.unservable is None
            ],
            reservation=self._reservation,
        )

    # The rules.

    def _note_other_work(self) -> None:
        """At the end of each `decide`, so nothing that got a place or began to load is missed,
        however short it was."""
        for load in self._loads.values():
            for request in load.in_flight:
                if (seen := request.measurement) is None:
                    continue
                seen.in_load |= len(load.in_flight) > 1
                seen.on_host |= any(
                    other.phase is Phase.LOADING or bool(other.in_flight)
                    for other in self._loads.values()
                    if other is not load
                )

    def _idle_until(self, load: Load) -> float | None:
        """When it is unloaded because nobody uses it, if no request comes before. None when it is
        not idle, or something else decides how long it stays."""
        if not self._is_idle(load) or load.keep_loaded != "no":
            return None
        return load.last_used + load.group.idle_unload_s

    def _is_idle(self, load: Load) -> bool:
        """Whether nobody uses it and nothing has been decided about it yet. Never for a resident
        one."""
        idle = load.phase is Phase.LOADED and not load.in_flight and not load.waits_for_profile
        return idle and not (load.resident or load.draining or self._away(load))

    def _waits_for_its_files(self, load: Load) -> Load | None:
        """The load that gets its files only once this one, with another revision of one of them, is
        gone. Without this, two names for one model with other load settings could keep each other
        out: the catalog replaces no file that is in memory.

        Only when the catalog says that it waits for that. A copy can take an hour, and a model
        that answers does not go for one."""
        for other in self._loads.values():
            if (
                other.phase is Phase.PREPARING
                and other.group.is_asked_for
                and other.preparation.waits_for_unload
                and _have_other_revisions(load.given, other.given)
            ):
                return other
        return None

    def _expire_holds(self, group: Group, now: float) -> None:
        for request in [request for request in group.queue if now >= request.deadline]:
            why = self._waiting_for(group)
            self.leave(request, now)
            retry_after_s = None
            if group.load is not None and group.load.phase is Phase.PREPARING:
                retry_after_s = group.load.preparation.retry_after_s
            error = HoldExpired(why, retry_after_s)
            self._actions.append(Refuse(request, error))

    def _renew(self, group: Group, now: float) -> None:
        """Have a load preparing or waiting for room exactly while something needs one."""
        load = group.load
        if group.unservable is not None:
            self._refuse_queue(group, Rejected(group.unservable))
            group.wanted_since = None
            group.commands.clear()
        by_itself = group.wanted_since is not None and self._reservation is None
        needed = bool(group.queue or group.commands) or by_itself
        if load is None and needed:
            load = self._new_load(group, now)
        elif load is not None and load.phase in NOT_IN_MEMORY and not needed:
            may_use_free_room = group.wants_back and group.unservable is None
            if not may_use_free_room or self._reservation is not None:
                self._drop(load)

    def _new_load(self, group: Group, now: float) -> Load:
        load = group.load = Load(
            self._new_id(), group, group.spec, group.size, self._first_phase, now
        )
        self._loads[load.id] = load
        self._set_least_context(load)
        if self._first_phase is Phase.PREPARING:
            self._prepare(load, now)
        return load

    def _drop(self, load: Load) -> None:
        """Nothing needs it, and it is not in memory."""
        if load.phase is Phase.PREPARING:
            self._actions.append(Drop(load))
        del self._loads[load.id]
        load.group.load = None

    def _prepare(self, load: Load, now: float) -> None:
        load.given = load.group.spec
        load.enter(Phase.PREPARING, now)
        load.preparation = Preparation()
        load.look, load.new_files, load.needs_empty = "no", False, False
        load.short_of_memory = None
        self._actions.append(Prepare(load))

    def _forward_all(self, now: float) -> None:
        """The request that came first goes first, across all models: memory can be short."""
        for load in self._loads.values():
            load.longer_for, load.longer_by = None, 0
        waiting = [(one, group) for group in self._groups.values() for one in group.queue]
        kept: Counter[Group] = Counter()
        """Places for the requests before that wait for their profile."""
        held: set[Group] = set()
        """One of its requests has to wait, and so do those behind it."""
        for request, group in sorted(waiting, key=lambda one: self._turn(one[0])):
            if group not in held and not self._forward(group, request, kept, now):
                held.add(group)

    def _forward(self, group: Group, request: Request, kept: Counter[Group], now: float) -> bool:
        """Whether the one behind it in the queue can be looked at."""
        load = group.load
        if load is None or load.phase is not Phase.LOADED or self._away(load):
            return False
        if load.by_hand or load.shorter:
            return False
        if load.room_for and self._turn(request) >= load.room_turn:
            return False  # it is drained, and only what came before goes on
        if len(load.in_flight) + kept[group] >= group.parallel and (
            load.engine_at_most is None or load.engine_at_most + kept[group] >= group.parallel
        ):
            return False
        if self._has_to_be_longer(group, request, load):
            return False
        if (context := self._room_for_request(group, request, load)) is None:
            return False
        profile = None
        if settings := _own_settings(request, load):
            key = profile_key(load.given.alias, settings)
            profile = self._status_of(load).profiles.get(key)
            if profile is None:
                if key not in load.asked_for:
                    load.asked_for.add(key)
                    self._actions.append(KeepProfile(load, settings))
                kept[group] += 1
                return True
        group.queue.remove(request)
        load.first.discard(request)
        self._growing.pop(group, None)
        request.load, request.placed = load, now
        load.in_flight.append(request)
        if load.engine_at_most is not None:
            load.engine_at_most += 1
        load.last_used = now
        together = [load]
        if load.given.engine in self._status:
            together = [o for o in self._loads.values() if self._is_in(load.given.engine, o)]
        files = sum(_files_of(one) for one in together)
        self._use_of(load).expect(request, context, files)
        self._look_at_use(load, now)
        self._count()
        self._actions.append(Forward(request, load, profile))
        return True

    def _shrink(self, now: float) -> None:
        """Evict idle loads while more is reserved than there is: after the budget was lowered, or
        when loads use more than they had reserved when they were loaded. A busy one goes once it
        is idle, if that is still so: nothing is drained for it.

        When only the use is too much, the load that was used last stays. It would be loaded again
        and take as much."""
        for limit in self._limits:
            stay = [
                load
                for load in self._loads.values()
                if load.given.engine in limit.engines
                and load.phase not in NOT_IN_MEMORY
                and load.phase is not Phase.UNLOADING
                and not (load.by_hand is not None and not load.resident)
            ]
            over = _total(stay) - limit.capacity
            if limit.engine is not None:
                by_hand = [
                    load
                    for load in self._loads.values()
                    if self._is_in(limit.engine, load)
                    and load.phase is not Phase.UNLOADING
                    and load not in stay
                ]
                reserved = self._reserves(limit.engine, going=False) - _total(by_hand)
                over = max(over, reserved - limit.capacity)
            if over <= 0:
                continue
            least = sum(_least(load, known=self._use_of(load).seen) for load in stay)
            by_use = least <= limit.capacity
            last = max(stay, key=lambda load: (bool(load.in_flight), load.last_used), default=None)
            idle = [
                load
                for load in sorted(stay, key=lambda load: load.goes_after)
                if load.phase is Phase.LOADED
                and not (load.resident or load.in_flight or load.waits_for_profile)
                and not (load.group.queue or self._away(load))
                and not (by_use and load is last)
            ]
            for load in _least_recent(idle, lambda some, over=over: _total(some) >= over) or idle:
                if by_use:
                    grown = max(stay, key=lambda load: load.size - load.base)
                    self._make_way_for_use(load, grown, f"the {limit.name} has no more", now)
                else:
                    self._unload(load, now, f"more memory is reserved than the {limit.name} has")

    def _shrink_for_host(self, now: float) -> None:
        """Evict idle loads when those in use have taken more than they had reserved when they were
        loaded, and the host has too little free memory left. Only as much as that: when other
        programs take the memory, that may pass by itself."""
        if self._host is None or self._measured_at < self._counted_from:
            return
        in_use = [load for load in self._loads.values() if load.in_flight]
        grown = sum(max(0, load.size - load.base) for load in in_use)
        short = min(grown, -self._room_on_host().available)
        if short <= 0:
            return
        idle = self._idle_loads()
        enough = _least_recent(idle, lambda some: self._give_back(some) >= short)
        largest = max(in_use, key=lambda load: load.size - load.base)
        for load in enough or idle:
            self._make_way_for_use(load, largest, "the host has too little free memory", now)

    def _make_way_for_use(self, load: Load, grown: Load, why: str, now: float) -> None:
        event = f"{_called(grown)} takes more memory for its requests, and {why}"
        self._unload(load, now, "another model takes more memory for its requests", event=event)

    def _look_at_free_at(self) -> float | None:
        """When free memory is measured next although nothing waits. None when nothing could be
        unloaded for it."""
        if self._keep_free is None or not self._idle_loads():
            return None
        return self._measured_at + LOOK_AT_FREE_EVERY_S

    def _look_at_free(self, now: float) -> None:
        """Unload an idle model when the host has had too little free memory for a while, although
        nothing waits: another program may have grown, or a cache of an engine. One at a time, and
        no more once that has not helped."""
        low, host = self._low, self._host
        if self._keep_free is None or host is None or host.available is None:
            return
        if self._measured_at == low.looked_at or self._measured_at < self._counted_from:
            return
        if any(
            load.phase is Phase.UNLOADING and now < load.entered + UNLOAD_HANGS_AFTER_S
            for load in self._loads.values()
        ):
            return
        if self._measured_at > low.looked_at + 2 * LOOK_AT_FREE_EVERY_S:
            low.since = None  # nobody knows what was free meanwhile
        low.looked_at = self._measured_at
        gone, low.gone = low.gone, None
        if host.available >= self._keep_free:
            low.since, low.given_up = None, False
            return
        if (
            gone is not None
            and gone.load.id not in self._loads
            and self._measured_at <= gone.judged_until
            and self._in_memory_now() <= gone.others
            and host.available - gone.available < gone.had / 2
        ):
            low.given_up = True
            why = "that has not helped against too little free memory"
            self._happened(
                gone.load,
                f"{_called(gone.load)} was unloaded and {why}, so no other model goes for it until "
                "there has been enough once",
            )
        if self._measure_every() == MEASURE_EVERY_S:
            low.since = None  # what waits has rules of its own
            return
        if low.since is None:
            low.since = self._measured_at
        idle = [load for load in self._idle_loads() if not load.group.queue]
        if low.given_up or not idle or self._measured_at < low.since + self._steady_after_s:
            return
        load = idle[0]
        # Nobody knows what one model of a multi-model engine really has. What is reserved for it
        # can be far more, and an unload would then look useless.
        had = host.loads.get(load.id, _files_of(load))
        loaded = {one.id for one in self._loads.values() if one.phase is Phase.LOADED}
        low.gone = _WentForMemory(load, had, host.available, frozenset(loaded - {load.id}))
        self._took[load.given.engine, load.given.alias] = had
        why = (
            f"the host has had less than {show_gb(self._keep_free)} of free memory for "
            f"{self._steady_after_s:g} s"
        )
        self._unload(load, now, why)

    def _in_memory_now(self) -> frozenset[str]:
        return frozenset(one.id for one in self._loads.values() if one.phase not in NOT_IN_MEMORY)

    def _idle_loads(self) -> list[Load]:
        """Those that can be unloaded at once for room, the first to go first. One with a request
        that waits for memory is among them."""
        return [
            load
            for load in sorted(self._loads.values(), key=lambda load: load.goes_after)
            if load.phase is Phase.LOADED
            and not (load.resident or load.in_flight or load.by_hand or self._away(load))
            and not (load.waits_for_profile or load.first)
        ]

    def _give_back(self, loads: Iterable[Load]) -> int:
        return sum(self._gives_back(load) for load in loads)

    def _make_room(self, part: str | None, now: float) -> None:
        """Start the loads that fit, in the order of `_turn`, and make room for the others.

        A load that waits keeps its turn: what comes later gets only the memory that it leaves.
        Idle loads are evicted for it at once, and busy ones drained when that is not enough.
        Nothing is unloaded unless it is enough. For the free memory of the host it is less sure
        what helps: idle loads go for that alone only once it has waited, and nothing is drained.

        A multi-model engine holds a model once. A load that needs it with other load settings has
        to have the one in memory unloaded, whatever room there is, and starts when it is gone. The
        same goes for one that needs the engine empty and all that is in it.

        A load keeps no turn while it could not have its memory whatever Berth unloads, or others
        would wait for nothing: when the host has too little free memory for it, when resident
        models have the room, and when it needs room of an engine that gives none back now.
        """
        loads = self._in_memory(part)
        if part is not None and _trouble(self._status[part]) is not None:
            for load in loads:
                load.room_for = None
            if self._status[part].refuses:
                self._refuse_waiting(part)
            return
        shut = self._shut(part)
        for engine in self._maxima if part is None else ():
            if self._status[engine].refuses:
                self._refuse_waiting(engine)
        for load in loads:
            if load.given.engine in shut:
                load.room_for = None
        here = [load for load in loads if load.given.engine not in shut]
        going = [load for load in here if _is_going(load)]
        rooms = self._rooms_now(part, loads, shut, going, ())
        others = [
            load
            for load in sorted(here, key=lambda load: load.goes_after)
            if load.phase is Phase.LOADED
            and (not load.resident or load.stands_in)
            and load.by_hand is None
        ]

        drained: set[Load] = set()
        """Those that make way for what was looked at so far."""
        waiting = [
            load
            for load in self._loads.values()
            if self._waits_for_room(load) and self._room(load.given) == part
        ]
        for load in waiting:
            load.no_room = None
            if load.given.engine not in self._status:
                load.look = "done"
            elif load.look == "no":
                load.look = "asked"
                self._actions.append(Look(load, load.new_files))
                load.new_files = False
        if waiting and self._measuring and self._keep_free is not None:
            return  # what is free is known in a moment, and what is being drained goes on
        requests = self._claims_of_requests()
        for_requests = [one for one in loads if one.room_for and one.room_for.phase is Phase.LOADED]
        held: set[str] = set()
        """Engines where a load keeps its turn from all that come after it."""
        asking = False
        """An engine is being asked about an earlier load, so nobody knows yet what it takes."""
        for load in sorted(waiting, key=self._turn):
            engine, group, turn = load.given.engine, load.group, self._turn(load)
            for one in [one for one in requests if one.turn < turn]:
                requests.remove(one)
                _leave(rooms, one.load, one.size)
            for one in [one for one in for_requests if one.room_turn < turn and one in others]:
                for_requests.remove(one)
                drained.add(one)
                for room in rooms:
                    room.available += room.total([one])
            load.keeps_turn, load.short_of_memory = True, None
            need = _Need(load, [room for room in rooms if engine in room.engines])
            if engine in held:
                _leave(rooms, load, load.size)
                continue
            if load.look != "done":
                held.add(engine)  # the engine's answer comes soon
                asking = True
                _leave(rooms, load, load.size)
                continue
            if load.needs_empty and any(
                self._excludes(other, load)
                and other.resident
                and not self._stands_in_for(other, load)
                and other.by_hand is None
                and other.phase is not Phase.UNLOADING
                for other in loads
            ):
                self.failed(load, _RESIDENT_STAYS)
                group.wanted_since = None
                continue
            if not self._can_have_room(load, part, loads, shut):
                why = "; ".join(_trouble(self._status[one]) or "" for one in sorted(shut))
                why = why or "resident models have it"
                load.no_room = f"the model is waiting for room that it cannot have now: {why}"
                self._tell_of_no_room(load, why)
                load.keeps_turn = False
                continue
            same_model = [other for other in loads if self._excludes(other, load)]
            replaced = [
                other
                for other in same_model
                if other not in going
                and other.phase is not Phase.UNLOADING
                and other not in drained
            ]
            if any(one.resident and not self._stands_in_for(one, load) for one in replaced):
                load.keeps_turn = False
                continue
            # One with a request that came before this load is not idle, whatever that waits for.
            there = [one for one in others if one.phase is Phase.LOADED and one not in drained]
            busy = [
                one
                for one in there
                if one.in_flight or one.waits_for_profile or self._has_before(one, turn)
            ]
            idle = [one for one in there if one not in busy]
            idle.sort(key=lambda one: one.room_for is not load)  # drained for it until now
            in_use = [other for other in replaced if other not in idle]
            if any(other not in busy for other in in_use):
                if load.needs_empty:
                    held.add(engine)  # else later ones could keep something loading there for ever
                _leave(rooms, load, load.size - _total(replaced))
                continue
            fits = need.met()
            if asking and (replaced or not fits):
                # What is unloaded for this one depends on what the earlier one takes.
                _leave(rooms, load, load.size - _total(replaced))
                continue
            evicted: list[Load] = []
            for_host: list[Load] | None = []
            if replaced or not fits:
                others_idle = [
                    victim for victim in idle if victim not in replaced and not victim.resident
                ]
                more = need.without(replaced)
                evicted = _least_recent(others_idle, more.met)
                if not in_use and (evicted or more.met()):
                    evicted += replaced
                    for_host = self._idle_for_host(load, evicted, drained)
                else:
                    if not fits:
                        self._tell_of_no_room(load)
                    evicted = []
                    # The idle ones are evicted once this is done, if it still takes them.
                    chosen = _to_drain(
                        [one for one in busy if one not in replaced and not one.resident],
                        more.without(others_idle).met,
                    )
                    if chosen or more.met(others_idle):
                        later = _least_recent(others_idle, more.without(chosen).met)
                        gone = [*chosen, *replaced, *later]
                        for_host = self._idle_for_host(load, gone, drained) and []
                        # One that is done stays drained, or later requests would keep it busy
                        # until the others are done.
                        chosen += [*in_use, *(one for one in later if one.room_for is load)]
                    if for_host is None:  # a drain that goes on is not taken back for a moment
                        chosen = [one for one in busy if one.room_for is load and load.keeps_turn]
                    drained.update(chosen)
                    for room in rooms:
                        room.available += room.total(chosen)
                    for one in chosen:
                        if one.room_for is None:
                            self._actions.append(Drain(one))
                        one.room_for, one.room_turn = load, turn
            else:
                for_host = self._idle_for_host(load, (), drained)
            if for_host is None:
                if load.keeps_turn:
                    still = [one for one in replaced if one not in drained]
                    _leave(rooms, load, load.size - _total(still))
                continue
            for victim in evicted:
                event = self._why_it_makes_way(victim, load)
                self._unload(victim, now, f"its room is needed for {load.given.alias}", event=event)
            for victim in for_host:
                why = "the host has too little free memory for"
                self._unload(
                    victim, now, f"{why} {load.given.alias}", event=f"{why} {_called(load)}"
                )
            for room in rooms:
                room.available += room.total([*evicted, *for_host])
            _leave(rooms, load, load.size + self._first_context(load))
            replaces_one = bool(same_model) or any(
                other.phase is Phase.UNLOADING and other.group is group for other in loads
            )
            free = self._spare(turn, load, need.rooms, drained)
            if fits and load.size <= free and not replaces_one:
                before = load.size
                self._choose_context(load, free)
                _leave(rooms, load, load.size - before)
                for room in need.rooms:
                    room.free -= load.size
                loads.append(load)  # for the next one, which may need the same model
                self._start(load, now)
            elif load.needs_empty:
                held.add(engine)
        for load in others:
            other = load.room_for
            if load not in drained and other is not None and other.phase is not Phase.LOADED:
                load.room_for = None  # `_make_room_for_requests` sees to those for a request

    def _can_have_room(
        self, load: Load, part: str | None, loads: Sequence[Load], shut: Collection[str]
    ) -> bool:
        """Whether there is room for it once all that may be unloaded is gone, whoever waits for
        it too."""
        give = [
            other
            for other in loads
            if other.given.engine not in shut
            and (not other.resident or _is_going(other) or self._stands_in_for(other, load))
        ]
        return all(
            load.size <= room.free + room.total(give)
            for room in self._rooms_now(part, loads, shut, (), ())
            if load.given.engine in room.engines
        )

    # The order in which memory is given.

    def _turn(self, what: Request | Load) -> Turn:
        """By arrival, across all models. Before all others goes the request that a load was made
        for, so that it answers one at least. Then a resident load: the others were only promised
        what it leaves."""
        if isinstance(what, Load):
            return (0 if what.resident else 1, *what.group.came)
        load = what.group.load
        was_first = load is not None and what in load.first
        return (-1 if was_first else 1, what.arrived, what.number)

    def _has_before(self, load: Load, turn: Turn) -> bool:
        """Whether a request waits there that goes before this turn."""
        queue = load.group.queue if load.group.load is load else []
        return bool(queue) and self._turn(queue[0]) < turn

    def _waits_for_room(self, load: Load) -> bool:
        return (
            load.phase is Phase.WAITING
            and load.group.is_asked_for
            and load.given.engine not in self._shut_engines
            and _trouble(self._status_of(load)) is None
        )

    def _claims_before(self, turn: Turn) -> list[_Claim]:
        """What waits for memory and goes before this turn: requests whose context does not fit
        yet, and loads that keep their turn."""
        claims = self._claims_of_requests()
        for load in self._loads.values():
            if load.keeps_turn and self._waits_for_room(load):
                replaced = _total(one for one in self._loads.values() if self._replaces(load, one))
                size = max(0, load.size - replaced) + self._first_context(load)
                claims.append(_Claim(load, size, self._turn(load)))
        return sorted((one for one in claims if one.turn < turn), key=lambda one: one.turn)

    def _claims_of_requests(self) -> list[_Claim]:
        """Of those for loaded models, which grow or are loaded again with a longer context, and
        the first one for each that is loading."""
        claims = [
            _Claim(one.load, one.size, self._turn(one.request)) for one in self._growing.values()
        ]
        claims += [
            _Claim(load, load.longer_by, self._turn(load.longer_for))
            for load in self._loads.values()
            if load.longer_for is not None
        ]
        for load in self._loads.values():
            if load.phase is Phase.LOADING and (size := self._first_context(load)):
                claims.append(_Claim(load, size, self._turn(load.group.queue[0])))
        return claims

    def _first_context(self, load: Load) -> int:
        """How much the first request of a load that is not loaded yet is expected to take above
        the size of that, at most what there can be. The load itself does not wait for it, but what
        comes later leaves it."""
        queue = load.group.queue if load.group.load is load else []
        if not queue or not (context := self._context_of(queue[0], load)):
            return 0
        part = self._room(load.given)
        loads = self._in_memory(part)
        give = [one for one in loads if one is not load and not one.resident]
        its_own = 0 if load in loads else load.size
        most = min(
            (
                room.free + room.total(give) - its_own
                for room in self._rooms_now(part, loads, self._shut(part), (), ())
                if load.given.engine in room.engines
            ),
            default=0,
        )
        return max(0, min(_files_of(load) + context - load.base, most))

    def _spare(
        self,
        turn: Turn,
        load: Load,
        rooms: Iterable[_Room],
        drained: Collection[Load] | None = None,
        *,
        host: bool = True,
    ) -> float:
        """How much this load can take now, so that each claim that goes before this turn can still
        be met in its time: by then only the loads that make way for it, or for one before, are
        gone. `drained` are those that make way in the room, when that is not as they are marked."""
        claims = self._claims_before(turn)
        leaving = [
            one
            for one in self._loads.values()
            if one.phase not in NOT_IN_MEMORY
            and one is not load
            and (
                _is_going(one)
                or one.room_for
                and (
                    drained is None
                    or one in drained
                    or self._room(one.given) != self._room(load.given)
                )
            )
        ]

        def spare(free: float, claims: list[_Claim], gives: Callable[[Load], int]) -> float:
            least, left = free, free
            for claim in claims:
                left -= claim.size
                gone = [one for one in leaving if _is_going(one) or one.room_turn <= claim.turn]
                least = min(least, left + sum(gives(one) for one in gone))
            return least

        spares = [
            spare(
                room.free,
                [one for one in claims if one.load.given.engine in room.engines],
                lambda one, room=room: room.total([one]),
            )
            for room in rooms
        ]
        if host:
            spares.append(spare(self._room_on_host().free, claims, self._gives_back))
        return min(spares)

    def _replaces(self, load: Load, other: Load) -> bool:
        """Whether the other one has to go for it, and nothing has been done for that yet."""
        return (
            other.phase not in NOT_IN_MEMORY
            and not (_is_going(other) or other.room_for)
            and self._excludes(other, load)
        )

    def _start(self, load: Load, now: float) -> None:
        group = load.group
        by_itself = "" if group.is_asked_for else ", to be kept loaded when possible"
        load.enter(Phase.LOADING, now)
        if load.given.engine in self._status:
            self._use_of(load).comes(load.base)
        load.wanted_since, group.wanted_since = group.wanted_since, None
        self._actions.append(Start(load))
        self._happened(load, f"{_called(load)} is loading on {load.given.engine}{by_itself}")

    def _use_free_room(self, now: float) -> None:
        """Load the models that are to be kept loaded when possible and are not in memory, as far
        as there is room. Nothing is unloaded or drained for one, so two of them never take turns,
        and it comes only once its room has been free for as long as a load waits before others are
        drained for it. That holds for the budget and for the free memory of the host.

        The room of what something has asked for is not free, also while that is not loading yet.

        A model that waits for room here has no load: one that waits would look like a use of its
        files, and the catalog could not replace them."""
        self._looks_for_room = False
        groups = []
        for group in self._groups.values():
            group.back_at = None
            if not group.wants_back:
                group.at_once, group.room_since = False, None
            elif group.in_memory or group.is_asked_for or group.unservable is not None:
                group.room_since = None
            else:
                groups.append(group)
        if not groups:
            return
        asked_for = [
            load
            for load in self._loads.values()
            if load.phase in NOT_IN_MEMORY and load.group.is_asked_for
        ]
        host = self._room_on_host()
        on_host = min(host.free, host.available) - _total(asked_for)
        on_host -= sum(one.size for one in self._growing.values())
        rooms: dict[str | None, list[_Room]] = {}
        for group in sorted(groups, key=lambda group: group.load is None):
            engine, part = group.spec.engine, self._room(group.spec)
            loads, shut = self._in_memory(part), self._shut(part)
            status = self._status.get(engine, EngineStatus())
            held_up = None
            """Why nothing comes back now, whatever room there is."""
            if self._reservation is not None:
                held_up = "the host is reserved"
            elif engine in self._shut_engines:
                held_up = f"engine {engine} is being changed"
            elif (trouble := _trouble(status)) is not None:
                held_up = trouble
            elif engine in shut:
                held_up = f"engine {engine} may have models in memory that Berth did not load"
            if held_up is not None:
                self._stays_away(group, held_up, in_preparation=True)
                continue
            if (why := self._why_kept_apart(group)) is not None:
                self._stays_away(group, why)
                group.at_once = False
                continue
            if part not in rooms:
                rooms[part] = self._rooms_now(part, loads, shut, ())
                for room in rooms[part]:
                    room.free -= room.total(asked_for)
            its_rooms = [room for room in rooms[part] if engine in room.engines]
            size, free = group.size, min(room.free for room in its_rooms)
            if size > free:
                self._stays_away(group, _too_little(size, free, "of the memory budget"))
                group.at_once = False
                continue
            on_host_size = max(size, self._took.get((engine, group.spec.alias), 0))
            if self._keep_free is not None:
                self._looks_for_room = True
                if self._measuring or self._host is None:
                    self._measure()
                    for room in its_rooms:
                        room.free -= size
                    continue  # what is free is known in a moment, and until then nothing changes
                if on_host_size > on_host:
                    why = _too_little(on_host_size, int(on_host), "of the host's memory")
                    self._stays_away(group, why, in_preparation=True)
                    group.at_once = False
                    continue
            for room in its_rooms:
                room.free -= size
            if group.room_since is None:
                group.room_since = now
            group.why_not_back = (
                f"there is room for it, and it is loaded once that has been so for "
                f"{self._steady_after_s:g} s"
            )
            back_at = group.room_since + self._steady_after_s
            if group.load is None and not group.at_once and now < back_at:
                group.back_at = back_at
                continue
            if self._keep_free is not None and now >= self._measured_at + MEASURE_EVERY_S:
                self._measure()
                continue
            if group.spec.sizing is not None and self._counts_too_little():
                continue
            more = max(0, min([on_host - on_host_size, *(room.free for room in its_rooms)]))
            if self._come_back(group, now, more):
                extra = group.load.size - size if group.load is not None else 0
                on_host -= on_host_size + extra
                for room in its_rooms:
                    room.free -= extra

    def _come_back(self, group: Group, now: float, more: float) -> bool:
        """There is room for it, and `more`. One step further to having it loaded, and whether it is
        now loading."""
        load = group.load or self._new_load(group, now)
        if load.phase is Phase.PREPARING:
            return False
        if load.given.engine not in self._status:
            load.look = "done"
        elif load.look == "no":
            load.look = "asked"
            self._actions.append(Look(load, load.new_files))
            load.new_files = False
        if load.look != "done":
            return False
        self._choose_context(load, load.size + more)
        self._start(load, now)
        return True

    def _stays_away(self, group: Group, why: str, *, in_preparation: bool = False) -> None:
        """With `in_preparation` the catalog may go on with its files: this may pass before they
        are ready."""
        group.room_since, group.why_not_back = None, why
        load = group.load
        if load is not None and not (in_preparation and load.phase is Phase.PREPARING):
            self._drop(load)

    def _why_kept_apart(self, group: Group) -> str | None:
        """Why this group can have no load beside those in memory now, whatever room there is."""
        engine = group.spec.engine
        others = [
            one
            for one in self._loads.values()
            if one.phase not in NOT_IN_MEMORY and one.given.engine == engine
        ]
        if any(one.group is group for one in others):
            return "it is still being unloaded"
        if engine not in self._status:
            return None
        if others and group.empties_engine:
            return "the engine can look for this new model only once its others are unloaded"
        if any(one.needs_empty for one in others):
            return "another model needs the engine for itself"
        if any(group.spec.is_same_model(one.given) for one in others):
            return "its engine holds a model once, and has this one with other load settings"
        return None

    def _why_not_loaded(self, group: Group) -> str:
        """For one that is to be kept loaded when possible."""
        if group.wants_back:
            return group.why_not_back or "the model is waiting for room in memory"
        if group.failure is not None:
            return "it failed the last time, and the next request tries again"
        if (why := self._why_kept_apart(group)) is not None:
            return why
        return "it was unloaded by hand, and the next request loads it again"

    def _stands_in_for(self, one: Load, load: Load) -> bool:
        return one.stands_in and self._heir(one.group) is load.group

    def _shut(self, part: str | None) -> set[str]:
        """The engines that share the budget and give the others no room now, whatever is unloaded
        there: nobody can ask them to, or their whole maximum counts."""
        if part is not None:
            return set()
        status = {engine: self._status[engine] for engine in self._maxima}
        return {name for name, one in status.items() if one.away or one.may_have_others}

    def _rooms_now(
        self,
        part: str | None,
        loads: Sequence[Load],
        shut: Collection[str],
        going: Sequence[Load],
        claims: Iterable[_Claim | _Growth] | None = None,
    ) -> list[_Room]:
        """The part of the budget itself, and in it the maximum of each engine that has one. What
        `claims` is for is not free. Without it that is what all requests wait for that there are.
        """
        claims = list(self._growing.values() if claims is None else claims)

        def room(engines: Collection[str], capacity: int) -> _Room:
            one = _Room(engines, 0, 0)
            one.free = capacity - one.total(loads)
            one.free -= sum(each.size for each in claims if each.load.given.engine in engines)
            one.available = one.free + one.total(going)
            return one

        capacity = self._rooms[part]
        if part is not None:
            return [room({part}, capacity)]
        for engine in shut:
            reserved = _total(load for load in loads if load.given.engine == engine)
            whole = self._maxima[engine] if self._status[engine].may_have_others else 0
            capacity -= max(reserved, whole)
        sharing = [name for name in self._engines if name not in self._rooms and name not in shut]
        maxima = {name: most for name, most in self._maxima.items() if name not in shut}
        return [room(sharing, capacity), *(room({name}, most) for name, most in maxima.items())]

    # The context of a load that has the memory for all of it from the start.

    def _counts_too_little(self) -> bool:
        """Whether a model is just gone, and the system may not count its memory as free yet."""
        return self._keep_free is not None and self._measured_at < self._counted_from

    def _sizing(self, load: Load) -> ContextSizing | None:
        """Not when a name that shares it says what it takes. The catalog may have sent the numbers
        only since it was loaded."""
        group = load.group
        if group.share.stated:
            return None
        same_files = group.names and _files(load.given) == _files(group.spec)
        return load.given.sizing or (group.spec.sizing if same_files else None)

    def _wants(self, load: Load, sizing: ContextSizing, request: Request | None) -> int:
        """The context length that is enough for this request."""
        if request is None:
            return sizing.first
        tokens = self._tokens.tokens(load.given.alias, request.size, None)
        return min(sizing.most, tokens + ANSWER_TOKENS)

    def _set_least_context(self, load: Load) -> None:
        """What it needs at the least when it is started, and room is made for that. It is never
        more than there can be, or it would wait for ever, and an estimate alone is no reason for
        less than what it would get without a request."""
        if load.phase not in NOT_IN_MEMORY:
            return
        sizing = self._sizing(load)
        if sizing is None:
            load.context = load.given.profile.context_length
            return
        group = load.group
        request = group.queue[0] if group.load is load and group.queue else None
        wants, most = self._wants(load, sizing, request), self._most_for(load)
        load.context = max(min(wants, sizing.fits(most)), min(wants, sizing.first))
        load.base = load.size = max(sizing.least, min(sizing.size(load.context), most))

    def _choose_context(self, load: Load, free: float) -> None:
        """It is started now, and `free` is there for it: it gets all the context that fits in that.
        What other models that are not loaded yet were asked for is not free, as far as both fit."""
        sizing = self._sizing(load)
        queue = load.group.queue
        load.sized_for = queue[0] if sizing is not None and queue else None
        if sizing is None or load.context is None:
            return
        before = {claim.load for claim in self._claims_before(self._place(load))}
        others = [
            (one.size, one.given.engine)
            for one in sorted(self._loads.values(), key=lambda one: one.entered)
            if one is not load
            and one not in before
            and one.phase in NOT_IN_MEMORY
            and one.group.is_asked_for
        ]
        others += [
            (group.size, group.spec.engine)
            for group in self._groups.values()
            if group.wants_back
            and group is not load.group
            and group.load is None
            and group.unservable is None
        ]
        on_host = self._spare(self._place(load), load, ()) - BESIDE_A_PROCESS
        left = min(free, on_host, self._most_beside_others(load))
        for size, engine in others:
            elsewhere = engine in self._rooms and self._keep_free is None
            if not elsewhere and load.size + size <= left:
                left -= size
        length = sizing.spare(int(left))
        if length > load.context:
            load.context = length
            load.base = load.size = max(load.size, sizing.size(length))

    def _place(self, load: Load) -> Turn:
        """Its turn. One that only comes back goes after all others."""
        return self._turn(load) if load.group.is_asked_for else (2, 0.0, 0)

    def _most_for(self, load: Load) -> int:
        """The most memory it can have once all that may be unloaded is gone."""
        part = self._room(load.given)
        loads, shut = self._in_memory(part), self._shut(part)
        others = [
            one
            for one in self._loads.values()
            if one is not load
            and one.phase not in NOT_IN_MEMORY
            and (not one.resident or _is_going(one))
            and not self._away(one)
        ]
        its_own = load.size if load in loads else 0
        rooms = [
            room.free + room.total(one for one in others if one in loads) + its_own
            for room in self._rooms_now(part, loads, shut, (), ())
            if load.given.engine in room.engines
        ]
        host = math.inf
        if not self._counts_too_little():
            host = self._room_on_host().free + self._give_back(others)
            if load.phase not in NOT_IN_MEMORY:
                host += self._gives_back(load)
        most = min([host, *rooms, self._most_beside_others(load)])
        return int(max(0, most))

    def _most_beside_others(self, load: Load) -> float:
        """A resident load makes way for nobody, so it leaves the other resident ones and the
        largest of the rest their room. Any other load can be unloaded for them."""
        if not load.resident:
            return math.inf
        limits = [
            (limit.capacity, limit.engines)
            for limit in self._limits
            if load.given.engine in limit.engines
        ]
        if self._keep_free is not None and not self._counts_too_little():
            there = [one for one in self._loads.values() if one.phase not in NOT_IN_MEMORY]
            on_host = self._room_on_host().free + self._give_back(there)
            limits.append((on_host, frozenset(self._engines)))
        most = math.inf
        for capacity, engines in limits:
            others = [
                group
                for group in self._groups.values()
                if group is not load.group
                and group.spec.engine in engines
                and group.names
                and group.never_fits is None
            ]
            residents = sum(
                group.load.size if group.load is not None and group.in_memory else group.size
                for group in others
                if group.share.resident
            )
            largest = max((one.size for one in others if not one.share.resident), default=0)
            most = min(most, capacity - residents - largest)
        return most

    def _has_to_be_longer(self, group: Group, request: Request, load: Load) -> bool:
        """Whether the load is to be loaded again for this request, with a longer context, or that
        is known only after a look at the free memory.

        When no context that is long enough can be had, the engine says whether the request fits:
        the estimate may be too high. Only for a much longer one the model is loaded again all the
        same. So each time it gets longer, and that comes to an end."""
        if load.context is None or request is load.sized_for:
            return False
        if load.context_cut_to is not None:
            return False  # that is all that the model can have
        sizing = self._sizing(load)
        if sizing is not None:
            wants = self._wants(load, sizing, request)
        elif load.context < (load.given.profile.context_length or 0):
            # Somebody has said since what it takes, and then it gets all of its length.
            tokens = self._tokens.tokens(load.given.alias, request.size, None)
            wants = min(tokens + ANSWER_TOKENS, load.given.profile.context_length or 0)
        else:
            return False
        if wants <= load.context:
            return False
        if self._keep_free is not None:
            asks = self._host is None or self._now >= self._measured_at + MEASURE_EVERY_S
            if asks or self._counts_too_little():
                self._growing[group] = _Growth(request, load, 0, asks=asks)
                return True
        if sizing is None:
            if group.size > self._most_for(load):
                return False
            load.longer_for = request  # what it takes is reserved already
            return True
        longest = sizing.fits(self._most_for(load))
        if longest < wants and longest < load.context * WORTH_LOADING_AGAIN:
            return False
        needs = sizing.size(min(wants, longest))
        load.longer_for, load.longer_by = request, max(0, needs - load.size)
        return True

    def _keeps_others_out(self, load: Load) -> bool:
        """Whether a resident load has more context than it may have, since an edit, a new model of
        the catalog's or another program that takes memory, and another load waits that could be
        started if it had less."""
        if not load.resident or load.phase is not Phase.LOADED or self._sizing(load) is None:
            return False
        gain = load.base - max(load.group.size, self._most_beside_others(load))
        return gain > 0 and any(
            (most := self._most_for(one)) < one.size <= most + gain
            for one in self._loads.values()
            if self._waits_for_room(one)
        )

    def _has_extra_context(self, load: Load) -> bool:
        return self._sizing(load) is not None and load.base > load.group.size

    def _load_again(self, load: Load, now: float, why: str) -> None:
        heir = self._heir(load.group)
        if heir is not None and load.resident:
            heir.wanted_since = now  # also when the request that needs it leaves
        self._unload(load, now, why)

    # What loads use, and the requests that need more.

    def _use_of(self, load: Load) -> Use:
        key = load.given.engine if load.given.engine in self._status else load.id
        return self._use.setdefault(key, Use())

    def _look_at_use(self, load: Load, now: float) -> None:
        """What it uses changes now, so it is measured soon."""
        if _is_counted(load) and self._unseen_since is None:
            self._unseen_since = now

    def _use_was_measured(self, host: HostMemory) -> None:
        for load in self._loads.values():
            if not _is_counted(load):
                continue
            engine = load.given.engine
            if engine in self._status:
                has = host.engines.get(engine)
                # An engine says what it had a moment ago.
                known_at = self._asked_at - COUNTED_AFTER_S
                if known_at < self._use_from.get(engine, -math.inf):
                    has = None
                    if self._unseen_since is None:
                        self._unseen_since = self._asked_at
            else:
                has, known_at = host.loads.get(load.id), self._asked_at
            if has is None:
                continue
            use = self._use_of(load)
            if engine in self._status and any(
                one.given.engine == engine and one.phase is Phase.LOADING
                for one in self._loads.values()
            ):
                has = max(has, use.has or 0)  # the one that is loading is not all there yet
            use.measured(has)
            for request in load.in_flight:
                if request.last_output is not None and request.first_output <= known_at:
                    use.has_come(request)  # with its first output the whole prompt was read

    def _count(self) -> None:
        """Set what is reserved for each load that is in memory now."""
        engines: dict[str, list[Load]] = {}
        for load in self._loads.values():
            if load.phase is Phase.UNLOADING:
                continue  # as it was, until it is gone
            if load.given.engine in self._status and load.phase is Phase.LOADED:
                engines.setdefault(load.given.engine, []).append(load)
            elif load.phase is Phase.LOADED and _is_counted(load):
                use = self._use_of(load)
                load.size = use.size(_least(load, known=use.seen))
            else:
                load.size = load.base
        for engine, loads in engines.items():
            use = self._use.setdefault(engine, Use())
            for load in loads:
                load.size = _least(load, known=use.seen)
            counted = [load for load in loads if _is_counted(load)]
            if not counted:
                continue
            # Nobody can say which of its models takes the rest. It is one that was used last. An
            # engine keeps to its part of the budget by itself, so no more than that counts.
            there = _total(one for one in self._loads.values() if self._is_in(engine, one))
            limit = self._pool_or_maximum(engine)
            last = max(counted, key=lambda load: (bool(load.in_flight), load.last_used))
            last.size += max(0, min(use.size(there), limit) - there)

    def _reserves(self, engine: str, more: int = 0, *, going: bool = True) -> int:
        """What a multi-model engine would have reserved if its part of the budget had no end.
        Without `going` what is being unloaded there is left out."""
        there = [
            load
            for load in self._loads.values()
            if self._is_in(engine, load) and (going or load.phase is not Phase.UNLOADING)
        ]
        use = self._use.get(engine, Use())
        least = sum(
            _least(load, known=use.seen) if load.phase is Phase.LOADED else load.size
            for load in there
        )
        return use.size(least, more, sum(_files_of(load) for load in there))

    def _is_in(self, engine: str, load: Load) -> bool:
        return load.given.engine == engine and load.phase not in NOT_IN_MEMORY

    def _pool_or_maximum(self, engine: str) -> int:
        return self._rooms[engine] if engine in self._rooms else self._maxima[engine]

    def _look_at_use_at(self) -> float | None:
        """When what the loads use is measured next. None when nothing is to be seen."""
        counted = [one for one in self._loads.values() if _is_counted(one)]
        counted = [one for one in counted if one.phase is Phase.LOADED and not self._away(one)]
        if not counted:
            return None
        if self._unseen_since is not None:
            return max(self._unseen_since, self._measured_at) + LOOK_AT_USE_EVERY_S
        if any(load.in_flight for load in counted):
            return self._measured_at + LOOK_AT_USE_EVERY_S
        if any(load.size != load.base for load in counted):
            return self._measured_at + LOOK_AT_IDLE_USE_EVERY_S
        return None

    def _context_of(self, request: Request, load: Load) -> int:
        """What the context of this request takes, by its size. 0 when that is not known, or the
        engine has the memory for it already."""
        per_token = load.given.context_bytes_per_token
        grows = self._engines[load.given.engine].context_grows
        if per_token is None or not grows or load.given.profile.task != "chat":
            return 0
        longest = load.context_cut_to or load.given.longest_context
        return per_token * self._tokens.tokens(load.given.alias, request.size, longest)

    def _room_for_request(self, group: Group, request: Request, load: Load) -> int | None:
        """What to expect the context of this request to take, once the memory that its load may
        take for it is there. None while it is not, which is then noted in `_growing`.

        The estimate alone never keeps a request out for good. When it is above all there can be,
        that much is reserved, and the engine's own guard decides about the rest."""
        engine, part = load.given.engine, self._room(load.given)
        context = self._context_of(request, load)
        if engine in self._status:
            together = [one for one in self._loads.values() if self._is_in(engine, one)]
            more = self._reserves(engine, context) - _total(together)
            if _has_peak(load) and not load.in_flight:
                more = max(more, load.base - load.size)
        else:
            together = [load]
            more = self._use_of(load).size(load.base, context, _files_of(load)) - load.size
        more = max(0, more)
        alone = not any(one.in_flight for one in together)

        loads, shut, turn = self._in_memory(part), self._shut(part), self._turn(request)
        if any(
            one.above_all
            and one.load.given.engine == engine
            and other is not group
            and self._turn(one.request) < turn
            for other, one in self._growing.items()
        ):
            self._growing[group] = _Growth(request, load, more)
            return None

        rooms = [
            room for room in self._rooms_now(part, loads, shut, (), ()) if engine in room.engines
        ]
        if more == 0:
            too_much = any(room.free < 0 for room in rooms) and any(
                one.size > one.base for one in loads
            )
            if too_much and any(one.in_flight for one in loads):
                self._growing[group] = _Growth(request, load, 0)
                return None
            return context

        wanted = more
        others = [
            one
            for one in self._loads.values()
            if one is not load
            and one.phase not in NOT_IN_MEMORY
            and not (one.resident or self._away(one))
        ]
        there = [room.free + room.total(one for one in others) for room in rooms]
        above_all = engine in self._status and any(more > most for most in there)
        if alone:
            more = max(0, min([more, *there]))
        if self._keep_free is not None and more > 0:
            if self._host is None or self._now >= self._measured_at + MEASURE_EVERY_S:
                self._growing[group] = _Growth(request, load, more, asks=True)
                return None
            if alone:
                there_on_host = self._room_on_host().free + self._give_back(others)
                more = int(max(0, min(more, there_on_host)))
        # With nothing left of the host's memory, which others may have, one that is alone goes on.
        on_host = max(0, self._spare(turn, load, ()))
        if more <= min([on_host, *(self._spare(turn, load, [room], host=False) for room in rooms)]):
            return max(0, context - (wanted - more))
        self._growing[group] = _Growth(request, load, more, above_all=above_all)
        return None

    def _make_room_for_requests(self, now: float) -> None:
        """Evict idle loads for the requests that `_room_for_request` holds back, the first that
        came first, and only when that is enough. When it is not, busy loads are drained too."""
        before = {
            load: load.room_for
            for load in self._loads.values()
            if load.room_for is not None and load.room_for.phase is not Phase.WAITING
        }
        for load in before:
            load.room_for = None
        self._growing = {
            group: one
            for group, one in self._growing.items()
            if one.request in group.queue and group.load is one.load
        }
        for one in sorted(self._growing.values(), key=lambda one: self._turn(one.request)):
            self._make_room_for_request(one, before, now)
        for load in self._loads.values():
            other = load.room_for
            if other is not None and other.phase is Phase.LOADED and before.get(load) is not other:
                self._actions.append(Drain(load))

    def _make_room_for_request(
        self, one: _Growth, before: Mapping[Load, Load | None], now: float
    ) -> None:
        """`before` has the loads that were drained for a request until now, and for which."""
        load, turn = one.load, self._turn(one.request)
        earlier = self._claims_before(turn)
        if one.asks:
            self._measure()
            return
        part = self._room(load.given)
        loads, shut = self._in_memory(part), self._shut(part)
        drained = [other for other in loads if other.room_for and other is not load]
        going = [*drained, *(other for other in loads if _is_going(other) and not other.room_for)]
        rooms = [
            room
            for room in self._rooms_now(part, loads, shut, going, earlier)
            if load.given.engine in room.engines
        ]
        on_host = self._room_on_host(besides=load).available - sum(one.size for one in earlier)

        def enough(some: Sequence[Load]) -> bool:
            return all(one.size <= room.available + room.total(some) for room in rooms) and (
                one.size <= on_host + self._give_back(some)
            )

        served = {load, *(other.load for other in earlier)}
        host_is_short = one.size > on_host
        others = [
            other
            for other in sorted(self._loads.values(), key=lambda other: other.goes_after)
            if other not in served
            and other.phase is Phase.LOADED
            and not (other.resident or other.by_hand or other.room_for or self._away(other))
            and (host_is_short or other in loads)
        ]
        if enough(()):
            if any(one.size > room.available - room.total(drained) for room in rooms):
                for other in drained:
                    other.room_turn = min(other.room_turn, turn)
            return
        if host_is_short and self._measured_at < self._counted_from:
            return  # the system may not count what has just been unloaded yet
        busy = [
            other
            for other in others
            if other.in_flight or other.waits_for_profile or self._has_before(other, turn)
        ]
        idle = [other for other in others if other not in busy]
        for other in _least_recent(idle, enough):
            event = f"its room is needed for a request to {_called(load)}"
            why = f"its room is needed for a request to {load.given.alias}"
            self._unload(other, now, why, event=event)
        if any(other.phase is Phase.UNLOADING for other in idle) or not one.size:
            return
        drains = _to_drain(busy, lambda some: enough([*idle, *some]))
        if drains:  # one that is done stays drained, as in `_make_room`
            idle.sort(key=lambda other: before.get(other) is not load)
            later = _least_recent(idle, lambda some: enough([*drains, *some]))
            drains += [other for other in later if before.get(other) is load]
        for other in drains:
            other.room_for, other.room_turn = load, turn

    # The host's memory. It keeps loads waiting, and in the end has idle ones unloaded for them.

    def _measure_every(self) -> float | None:
        """None when nothing needs it."""
        if self._keep_free is None:
            return None
        if self._growing or any(
            load.phase is Phase.WAITING
            and load.group.is_asked_for
            and _trouble(self._status_of(load)) is None
            for load in self._loads.values()
        ):
            return MEASURE_EVERY_S
        return LOOK_FOR_ROOM_EVERY_S if self._looks_for_room else None

    def _has_to_measure(self, now: float) -> bool:
        if self._measuring:
            return False
        look_at = self._look_at_use_at()
        if look_at is not None and now >= look_at:
            return True
        look_at = self._look_at_free_at()
        if look_at is not None and now >= look_at:
            return True
        if (every := self._measure_every()) is None:
            return False
        return self._host is None or now >= self._measured_at + every

    def _measure(self) -> None:
        if not self._measuring:
            self._measuring, self._asked_at, self._unseen_since = True, self._now, None
            self._actions.append(Measure())

    def _room_on_host(
        self, drained: Iterable[Load] | None = None, *, besides: Load | None = None
    ) -> _HostRoom:
        """What is free belongs in part to the loads in memory: they may still grow to the size
        that is reserved for them, and one that is loading has hardly taken any yet. `drained`
        are the loads that are drained for room, when that is not as they are marked. What the
        one in `besides` gives back is no use to it."""
        host = self._host
        if self._keep_free is None or host is None or host.available is None:
            return _HostRoom()
        in_memory = [load for load in self._loads.values() if load.phase not in NOT_IN_MEMORY]
        promised = 0
        measured: dict[str, list[Load]] = {}
        for load in in_memory:
            if load.id not in self._measured_loads:
                promised += load.size  # started since
            elif load.given.engine in self._status:
                measured.setdefault(load.given.engine, []).append(load)
            elif load.phase is not Phase.UNLOADING:
                promised += _still_to_take([load], host.loads.get(load.id))
        for engine, loads in measured.items():
            promised += _still_to_take(loads, host.engines.get(engine))
        free = host.available - self._keep_free - promised
        if drained is None:
            drained = [load for load in in_memory if load.room_for and load is not besides]
        going = {*drained, *(load for load in in_memory if _is_going(load))}
        return _HostRoom(free, free + self._give_back(going))

    def _gives_back(self, load: Load) -> int:
        """How much more there is for others once this load is gone: what it has, and what it could
        still have taken."""
        has = None if self._host is None else self._host.loads.get(load.id)
        if has is None:
            return load.size
        return has if load.phase is Phase.UNLOADING else max(has, load.size)

    def _idle_for_host(
        self, load: Load, gone: Collection[Load], drained: Collection[Load]
    ) -> list[Load] | None:
        """The idle loads, of any engine, to unload beside those in `gone` so that the host has
        enough free memory for this load. `drained` makes way for earlier ones. None when the host
        has too little, and unloading idle ones is not enough or not due yet: it may pass by itself,
        or other programs may have the memory for long, so the load then keeps no turn.

        Just after a model is gone the system may count too little as free. A load that fits by that
        starts, but for one that would get a longer context, and for one that does not nothing is
        unloaded and its turn is kept.

        An idle load that took more context than it needed goes at once: Berth gave it that only
        because nobody else wanted the memory."""
        turn, part = self._turn(load), self._room(load.given)
        leaving = [
            one
            for one in self._loads.values()
            if one in drained
            or (one.room_for and self._room(one.given) != part)
            or (one.room_for and one.room_for.phase is Phase.LOADED)
        ]
        room = self._room_on_host([one for one in leaving if one not in gone])
        claimed = sum(one.size for one in self._claims_before(turn))
        without_claims = room.available + self._give_back(gone)
        left = without_claims - claimed
        if load.size <= left:
            sizing = self._sizing(load)
            if sizing is None or not self._counts_too_little():
                return []
            if sizing.spare(left - BESIDE_A_PROCESS) == sizing.most:
                return []
            load.short_of_memory = "the free memory is looked at again, for a longer context"
            return None
        if self._measured_at < self._counted_from:
            load.short_of_memory = self._short_of_memory(load, left)
            return None
        due_at = self._evicts_for_free_at(load)
        idle = [
            one
            for one in sorted(self._loads.values(), key=lambda one: one.goes_after)
            if ((due_at is not None and self._now >= due_at) or self._has_extra_context(one))
            and one.phase is Phase.LOADED
            and not (one.resident or one.in_flight or one.by_hand or self._away(one))
            and not (one.waits_for_profile or self._has_before(one, turn))
            and one not in gone
            and one not in leaving
        ]
        if chosen := _least_recent(idle, lambda some: load.size <= left + self._give_back(some)):
            return chosen
        if load.size <= without_claims + self._give_back(idle):
            return None  # it only has to wait for what came before
        load.keeps_turn = False
        load.short_of_memory = self._short_of_memory(load, left)
        if not load.told_short:
            load.told_short = True
            self._actions.append(Short(load, load.short_of_memory))
            text = f"{_called(load)} waits: {load.short_of_memory}"
            self._happened(load, text, same="short of memory")
        return None

    def _evicts_for_free_at(self, load: Load) -> float | None:
        """When idle loads go for the free memory that this one waits for. None is never."""
        if self._keep_free is None or self._evict_for_free_after_s is None:
            return None
        return max(load.entered, load.group.came[0]) + self._evict_for_free_after_s

    def _short_of_memory(self, load: Load, left: float) -> str:
        return (
            f"the host has too little free memory: the model needs {show_gb(load.size)}, and "
            f"{show_gb(max(0, int(left)))} is free for it"
        )

    def _refuse_waiting(self, engine: str) -> None:
        """A load that is wanted without a request, such as a resident one, goes on waiting."""
        reason = self._status[engine].blocked
        for load in self._loads.values():
            if load.phase is Phase.WAITING and load.given.engine == engine:
                self._refuse_queue(load.group, CannotLoadNow(reason))

    def _excludes(self, one: Load, other: Load) -> bool:
        """Whether both cannot be in memory together, whatever room there is."""
        a, b = one.given, other.given
        if a.engine != b.engine or a.engine not in self._status:
            return False
        return one.needs_empty or other.needs_empty or a.is_same_model(b)

    def _status_of(self, load: Load) -> EngineStatus:
        return self._status.get(load.given.engine, EngineStatus())

    def _away(self, load: Load) -> bool:
        return self._status_of(load).away is not None

    def _waits_for(self, load: Load) -> str | None:
        """Why it is not started yet, or requests for it wait for memory, and for which models.
        Clients are told `_waiting_for`, without names: the model list may hide them."""
        group = load.group
        if group.load is not load:
            return None
        grows = self._growing.get(group)
        if load.phase is Phase.LOADED:
            if not group.queue or load.by_hand or self._away(load):
                return None
            if load.longer_for is not None:
                return _LONGER
            if load.shorter:
                return _SHORTER
            if load.room_for is not None and not self._has_before(load, load.room_turn):
                return f"{_called(load.room_for)} was asked for before, and this model makes room"
            if grows is None:
                return None
        elif load.phase is not Phase.WAITING:
            return None
        why = self._waiting_for(group)
        if load.phase is Phase.WAITING and not (self._waits_for_room(load) and load.keeps_turn):
            return why
        turn = self._turn(load if grows is None else grows.request)
        busy = [one for one in self._loads.values() if one.room_for is load and one.in_flight]
        if busy:
            names = " and ".join(_called(one) for one in busy)
            return f"{why}, and {names} {'has' if len(busy) == 1 else 'have'} to finish first"
        others = [one.load for one in self._claims_before(turn) if one.load is not load]
        return f"{why}, and {_called(others[0])} was asked for before" if others else why

    def _waiting_for(self, group: Group) -> str:
        load = group.load
        if load is None:
            return "the model is waiting for room in memory"
        if load.phase is Phase.PREPARING:
            return _being_prepared(load.preparation)
        status = self._status_of(load)
        if status.away is not None:
            return status.away
        if load.by_hand:
            return "the model is about to be unloaded or loaded again"
        if load.room_for and not self._has_before(load, load.room_turn):
            return "the model makes room for another one that was asked for before this request"
        match load.phase:
            case Phase.LOADED:
                if load.longer_for is not None:
                    return _LONGER
                if load.shorter:
                    return _SHORTER
                if group in self._growing:
                    return (
                        "the model is loaded, and there is too little memory for the context of "
                        "this request, or of one before it"
                    )
                if load.asked_for and len(load.in_flight) < group.parallel:
                    return (
                        "the engine has not taken the settings for this request, or for one before "
                        "it, yet"
                    )
                return "the model is loaded, and the requests before this one took too long"
            case Phase.LOADING:
                return "the model is still loading"
        if status.blocked is not None:
            return status.blocked
        if load.short_of_memory is not None:
            return load.short_of_memory
        if load.no_room is not None:
            return load.no_room
        if load.needs_empty:
            return "the engine can look for this new model only once its others are unloaded"
        if any(
            self._excludes(other, load)
            for other in self._loads.values()
            if other.phase not in NOT_IN_MEMORY
        ):
            return "the model is in use with other load settings"
        return "the model is waiting for room in memory"

    def _why_it_makes_way(self, load: Load, other: Load) -> str:
        """Why `load` is unloaded for `other`, for the event."""
        name = _called(other)
        if other.needs_empty and self._excludes(load, other):
            return f"its engine has to be empty before it can look for {name}"
        if self._excludes(load, other):
            how = (
                "with other load settings"
                if load.given.alias == other.given.alias
                else "under another alias"
            )
            return f"its engine holds a model once, and {name} needs it {how}"
        return f"its room is needed for {name}"

    def _tell_of_no_room(self, load: Load, why: str = "") -> None:
        """Once for each load, though its reason to wait can change many times a minute."""
        if not load.told_no_room:
            load.told_no_room = True
            because = f": {why}" if why else ""
            self._happened(load, f"{_called(load)} waits for room in memory{because}")

    def _happened(self, load: Load, text: str, *, same: str | None = None) -> None:
        given = load.given
        self._events.happened(text, given.engine, load.group.names, given.alias, same=same)

    def _unload(
        self, load: Load, now: float, why: str, *, event: str | None = None, back: bool = True
    ) -> None:
        """`why` is for the log, and for the event too when that has no words of its own. Without
        `back` the model does not come back by itself, whatever its profile says."""
        load.enter(Phase.UNLOADING, now)
        if load.given.engine in self._status:
            self._use_of(load).forget()
            self._use_from[load.given.engine] = math.inf
        load.unloaded_for = why
        load.group.load = None
        comes_back = load.in_reservation and load.by_hand == "unload" and load.resident
        heir = self._heir(load.group)
        text = f"{_called(load)} is unloaded: {event or why}"
        back &= load.by_hand is None or (load.by_hand == "unload" and load.in_reservation)
        if back and heir is not None and heir.share.keep_loaded == "when_possible":
            heir.wants_back = not heir.in_memory
            text += ". It is loaded again once there is room"
        self._happened(load, text)
        if heir is not None and (load.by_hand == "reload" or comes_back):
            heir.wanted_since = now
        self._actions.append(Stop(load))

    def _free(self, request: Request, now: float) -> None:
        load = request.load
        assert load is not None
        load.in_flight.remove(request)
        load.last_used = now
        if load.id in self._loads or load.given.engine in self._status:
            self._use_of(load).has_come(request)
        self._look_at_use(load, now)

    def _fail(self, load: Load, reason: str) -> None:
        load.group.failed_for(reason)
        self._actions.append(Failed(load, reason))
        self._refuse_queue(load.group, LoadFailed(reason))

    def _refuse_queue(self, group: Group, error: RequestRefused) -> None:
        self._actions += [Refuse(request, error) for request in group.queue]
        group.queue.clear()

    def _room(self, resolved: Resolved) -> str | None:
        return resolved.engine if resolved.engine in self._rooms else None

    def _in_memory(self, room: str | None) -> list[Load]:
        return [
            load
            for load in self._loads.values()
            if load.phase not in NOT_IN_MEMORY and self._room(load.given) == room
        ]


def _called(load: Load) -> str:
    return called(load.group.names, load.given.alias)


def _too_little(size: int, free: int, what: str) -> str:
    return f"it needs {show_gb(size)}, and {show_gb(max(0, free))} {what} is free for it"


def _is_going(load: Load) -> bool:
    """It leaves the memory, or does once its requests are over, because the user said so."""
    return load.phase is Phase.UNLOADING or (load.by_hand is not None and not load.resident)


def _leave(rooms: Iterable[_Room], load: Load, size: int) -> None:
    """Leave so much to it: what comes later does not get that."""
    for room in rooms:
        if load.given.engine in room.engines:
            room.available -= size


def _is_counted(load: Load) -> bool:
    """Whether what it uses counts. Images and video have a fixed size."""
    return load.given.profile.task not in ("images", "video")


def _has_peak(load: Load) -> bool:
    """Its `base` is what it takes while there is a request, and much less stays after it."""
    return load.given.profile.task in ("speech", "transcription")


def _least(load: Load, *, known: bool) -> int:
    """What is reserved for a loaded model whatever was measured. `known`: something was."""
    if _has_peak(load) and not load.in_flight and known:
        return min(load.base, _files_of(load))
    return load.base


def _context_at_load(load: Load) -> int:
    """How much of its `base` is for the context."""
    share = load.group.share
    return max(0, load.base - share.least) if not share.stated else 0


def _files_of(load: Load) -> int:
    return min(load.base, load.given.size.files)


def _total(loads: Iterable[Load]) -> int:
    return sum(load.size for load in loads)


def _still_to_take(loads: Sequence[Load], have: int | None) -> int:
    """How much of the memory reserved for these loads they do not have yet. When nobody says what
    they have, only those that are loading are taken not to have theirs."""
    if have is None:
        return _total(load for load in loads if load.phase is Phase.LOADING)
    return max(0, _total(loads) - have)


def _least_recent(loads: Sequence[Load], enough: Callable[[Sequence[Load]], bool]) -> list[Load]:
    """The least recently used loads that are enough to unload together, or none if all are not.

    `loads` is in order of last use. One that turns out not to be needed is left out.
    """
    chosen: list[Load] = []
    for load in loads:
        if enough(chosen):
            break
        chosen.append(load)
    if not enough(chosen):
        return []
    for load in list(reversed(chosen)):
        fewer = [one for one in chosen if one is not load]
        if enough(fewer):
            chosen = fewer
    return chosen


def _to_drain(busy: Sequence[Load], enough: Callable[[Sequence[Load]], bool]) -> list[Load]:
    """Which busy loads to drain. Ones already draining stay so, and one more is better than two."""
    already = [load for load in busy if load.room_for]
    if enough(already):
        return _least_recent(already, enough)
    others = [load for load in busy if not load.room_for]
    alone = [load for load in others if enough([*already, load])]
    return already + (alone[:1] or _least_recent(others, lambda some: enough([*already, *some])))


def _files(resolved: Resolved) -> tuple[Hashable, ...]:
    """What tells two versions of a load's files apart. The catalog's revisions say it alone: an
    update replaces files in place, and the path of a file may not be known."""
    if resolved.revisions:
        return tuple(sorted(resolved.revisions.items()))
    needed = tuple(sorted(resolved.needed_files.items()))
    return (resolved.real_model, needed, resolved.draft, resolved.real_draft)


def _have_other_revisions(one: Resolved, other: Resolved) -> bool:
    """Whether both use an artifact, as whatever, and not the same revision of it."""
    return any(
        alias == other_alias and one.revisions.get(role) != other.revisions.get(other_role)
        for role, alias in one.aliases.items()
        for other_role, other_alias in other.aliases.items()
    )


def _being_prepared(preparation: Preparation) -> str:
    if preparation.problem is not None:
        return preparation.problem
    if preparation.waits_for_unload:
        return "the catalog can replace the model's files only once its older revision is unloaded"
    if preparation.total_bytes is None or preparation.done_bytes is None:
        return "the catalog has not said yet where the model's files are"
    done, total = show_gb(preparation.done_bytes), show_gb(preparation.total_bytes)
    return f"the catalog is making the model's files ready, {done} of {total} so far"


def _trouble(status: EngineStatus) -> str | None:
    return status.away or status.blocked


def _cannot_share(status: EngineStatus) -> tuple[bool, frozenset[Hashable]]:
    """What decides which names need loads of their own."""
    return status.no_profiles, frozenset(k for k, name in status.profiles.items() if name is None)


def _own_settings(request: Request, load: Load) -> GivenOptions:
    """Those of the request's options that the model was not loaded with."""
    there = {name for name, _ in load.given.profile.options}
    return tuple(one for one in request.given.profile.options if one[0] not in there)


def _request_state(request: Request, now: float) -> RequestState:
    last = request.last_output
    return RequestState(
        id=request.id,
        name=request.name,
        endpoint=request.endpoint,
        # As in `Load.seconds`: a place may have been given a little ahead of the clock.
        age_s=max(0.0, now - request.placed),
        last_output_s=None if last is None else max(0.0, now - last),
        client_left=request.client_left,
        stopped=request.stopped,
        measurement=request.measurement is not None,
    )


def _load_state(
    load: Load, now: float, waits_for: str | None, idle_until: float | None, *, away: bool
) -> LoadState:
    group = load.group
    current = group.load is load
    seconds = load.seconds(now)
    asked = load.given.profile.context_length
    return LoadState(
        id=load.id,
        names=list(group.names),
        alias=load.given.alias,
        engine=load.given.engine,
        task=load.given.profile.task,
        draft=load.given.draft.alias if load.given.draft is not None else None,
        dependencies=dict(load.given.dependencies),
        files=load.given.aliases,
        revisions=dict(load.given.revisions),
        phase=load.phase,
        reported=UNKNOWN if away and load.phase is Phase.LOADED else load.phase,
        preparation=load.preparation if load.phase is Phase.PREPARING else None,
        waits_for=waits_for,
        times=Times(
            seconds.get(Phase.PREPARING), seconds.get(Phase.WAITING), seconds.get(Phase.LOADING)
        ),
        by_command=load.phase in NOT_IN_MEMORY and bool(group.commands),
        size=load.size,
        context_size=0
        if _has_peak(load)
        else max(0, load.size - load.base) + _context_at_load(load),
        size_stated=group.share.stated,
        context_length=asked if asked is not None else load.context_cut_to,
        context_cut_to=load.context_cut_to if asked is not None else None,
        context_now=None if load.phase in NOT_IN_MEMORY else load.context_cut_to or load.context,
        in_flight=len(load.in_flight),
        running_requests=[_request_state(request, now) for request in load.in_flight],
        queued=len(group.queue) if current else 0,
        last_request_at=group.last_request_at,
        unloads_in_s=None if idle_until is None else max(0.0, idle_until - now),
        keep_loaded=load.keep_loaded,
        draining="room" if load.room_for and load.by_hand is None else load.by_hand,
        outdated=current and bool(group.names) and _files(load.given) != _files(group.spec),
    )
