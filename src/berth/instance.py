"""What Berth needs from the engine behind a load, whatever runs there.

The scheduler works against these interfaces only, so it can be tested with a fake.
`berth.launcher` has the real ones for one-model engines, `berth.omlx` those for oMLX, and
`berth.engines` picks between them.
"""

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from berth.host_config import HostConfig
from berth.profile import GivenOptions, PromptCache, exactly
from berth.resolve import Resolved


def profile_key(alias: str, settings: GivenOptions) -> Hashable:
    """For `EngineStatus.profiles`: the model with this alias, and these request settings."""
    return alias, exactly(settings)


class EngineError(Exception):
    """An engine instance did not start, or does not answer.

    The message is the reason. It holds no path, command, address or engine output, so it may be
    shown to a client.
    """


class NeedsEmptyEngine(EngineError):
    """The start can work only once the engine has no other model in memory. Nothing was started."""


MemoryPressure = Literal["soft", "hard"]
"""How short of memory a multi-model engine says it is. From `soft` on it begins no new request and
unloads idle models, and at `hard` it can also abort requests."""


@dataclass(frozen=True)
class EngineStatus:
    """What Berth sees of a multi-model engine, whose process is not Berth's.

    The texts hold no address, path or key, so they may be shown to a client.
    """

    away: str | None = None
    """Why it cannot be used at all now. What it had loaded may still be there."""
    blocked: str | None = None
    """Why nothing new is loaded in it now. What is loaded goes on answering."""
    refuses: bool = False
    """`blocked` can last until a person does something, so requests for what is not loaded are
    refused at once instead of held."""
    problems: tuple[str, ...] = ()
    """Its own settings that can act beside Berth, for the operator."""
    memory_pressure: MemoryPressure | None = None
    """None when it is not short of memory, does not say, or does not answer. It is shown and told
    in events, and nothing is decided by it."""
    may_have_others: bool = False
    """It has a model in memory that Berth did not load, or nobody can say that it has none. What
    it takes is then not known, so in a shared budget its whole maximum counts."""
    no_profiles: bool = False
    """No request may be given settings of its own there now, so names that differ in them cannot
    share a load. `problems` says why."""
    profiles: Mapping[Hashable, str | None] = field(default_factory=dict)
    """By `profile_key`, for the models that Berth has loaded there: the name under which a request
    is given these settings. None when there can be no such name, and `problems` says why. One that
    is missing is not known: `Launcher.keep_profile` finds out."""


@dataclass(frozen=True)
class Measured:
    """What a load takes in memory. It is shown, it says how much of the memory reserved for the
    load is still to come (`HostMemory`), and what goes beyond that is reserved too."""

    size: int
    when: Literal["now", "load"]
    """`load`: from when the model was loaded, so without what it has taken since."""


@dataclass(frozen=True)
class PromptCacheState:
    """The prompt cache on disk of one engine instance, for state. None is not known."""

    setting: PromptCache
    """What the load was started with."""
    used_bytes: int | None = None
    limit_bytes: int | None = None
    """What it may take now: its cap, or less where the volume is full."""
    persistent: bool | None = None
    """Whether the engine says that it keeps it after it stops."""
    off_reason: str | None = None
    """Why the engine keeps none although it was asked to."""


@dataclass(frozen=True)
class EngineMemory:
    """What a multi-model engine says about its memory, used as `Measured` is. None is not known.
    It is not in `EngineStatus` because it always moves, and each change of that has the loads
    decided anew."""

    used: int | None = None
    """Its whole process now, with its caches."""
    others: Mapping[str, int | None] = field(default_factory=dict)
    """The models in its memory that Berth did not load, by the engine's name, with their sizes."""


@dataclass(frozen=True)
class OtherModel:
    """A model in a multi-model engine, in its memory or being loaded, that is no load of Berth's.
    Its files are in use, and only the catalog is told of them."""

    name: str
    """The engine's name for it."""
    path: str | None
    """Its folder, as the engine gives it. None when Berth does not know it. Never to be logged."""


class EngineInstance(Protocol):
    """What serves one load. It is started once.

    For a one-model engine that is an engine instance of its own, and the words below are about
    its process. In a multi-model engine it is only the model inside the instance that the service
    manager keeps running: starting loads it, and stopping unloads it.
    """

    async def start(self) -> None:
        """Start the process and return when it can answer.

        Raises EngineError when it cannot, or takes longer than the engine's start timeout, and
        NeedsEmptyEngine when another try can work once nothing else is in the engine's memory. The
        process is gone by then, and when this is cancelled. For another try, ask for a new one.
        """
        ...

    async def stop(self) -> None:
        """Stop the process and return when it is gone. Answers in progress are cut off.

        Does nothing when it has already ended. May be called while `start` runs, which then
        raises EngineError.
        """
        ...

    @property
    def url(self) -> str:
        """The base URL, such as `http://127.0.0.1:9100`. Use it only once `start` has returned."""
        ...

    @property
    def model(self) -> str:
        """The name the engine knows, for a request's `model` field. Like `url`, after `start`."""
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """What a request to this engine needs besides the client's own headers: its key."""
        ...

    @property
    def context_cut_to(self) -> int | None:
        """Tokens one request really gets, when the engine gives less than the profile asks for.
        None when it does not, or does not say. After `start`."""
        ...

    async def wait_exited(self) -> str | None:
        """Wait until the process is gone.

        Gives the reason when it ended by itself, and None after `stop`. Nothing is left to clean
        up then. Any number of callers may wait, and one that comes late gets the same answer.
        """
        ...

    async def running_requests(self) -> int:
        """How many requests the engine is working on now, asked of the engine itself.

        Raises EngineError when it does not answer. That does not mean that it is idle.
        """
        ...

    async def measure(self) -> Measured | None:
        """What it takes in memory, or None when that is not known. May be called at any time."""
        ...

    async def prompt_cache(self) -> PromptCacheState | None:
        """Its prompt cache on disk, or None for an engine without the setting `prompt_cache`.
        May be called at any time."""
        ...


class Launcher(Protocol):
    def new_instance(self, load: Resolved) -> EngineInstance:
        """An instance for this load, not started yet. Any of the names that share it will do."""
        ...

    async def look_for(self, load: Resolved, new_files: bool) -> None:
        """Ask a multi-model engine whether it knows the model, before room is made for it.

        When the engine cannot say what it knows, its status is `blocked` before this returns.

        Raises NeedsEmptyEngine when it can find it only with nothing in memory, and EngineError
        when it has looked for these files and not found them. `new_files` says that they have
        been put there since, so that it is worth looking again.
        """
        ...

    async def keep_profile(self, load: Resolved, settings: GivenOptions) -> None:
        """Have a multi-model engine give these settings to single requests for this model, which it
        has loaded. It returns once `EngineStatus.profiles` says under which name, or that there
        can be none, or once the model is not loaded any more."""
        ...

    def watch(
        self, changed: "EngineChanged", waiting: "LoadsWait", in_use: "InUse"
    ) -> Mapping[str, EngineStatus]:
        """Watch the multi-model engines from now on, and give what is known of each now.

        `changed` is called with the engine's name and new status, and with the instances whose
        model has left its memory without Berth, both at once. `waiting` says whether a load waits
        for room in the engine with this name. What `in_use` does not give for an engine needs no
        profile there any more.
        """
        ...

    def change(self, config: HostConfig) -> Mapping[str, EngineStatus]:
        """Use the engines of this config from now on, and give what is known of each multi-model
        engine that Berth begins to watch with it. What is loaded goes on. After `watch`."""
        ...

    def memory(self) -> Mapping[str, EngineMemory]:
        """What each multi-model engine last said about its memory, by the engine's name."""
        ...

    def not_given_back(self) -> int:
        """The bytes of killed engines that did not come back to the host since Berth started."""
        ...

    def versions(self) -> Mapping[str, str | None]:
        """The version of each engine, by the engine's name. None when it was asked and did not
        say. One that has not answered yet is not in it. It is only shown, so it is not in
        `EngineStatus` either."""
        ...

    async def look_inside(self, limit_s: float) -> "OthersNow":
        """Ask every multi-model engine at the same time what it has in its memory now. Returns
        once all have answered, and after `limit_s` at the latest.

        Call the result in the same moment as the loads are read. A load may have failed since the
        engine answered, while the engine goes on loading its model.
        """
        ...


EngineChanged = Callable[[str, EngineStatus, Sequence[EngineInstance]], None]
LoadsWait = Callable[[str], bool]
InUse = Callable[[str], Iterable[Resolved]]
"""By engine: what each name on it stands for, and what the requests there that are not over were
given."""
Others = Mapping[str, Sequence[OtherModel] | None]
"""By multi-model engine. None when it did not say what it has."""
OthersNow = Callable[[], Others]
