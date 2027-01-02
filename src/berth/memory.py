"""How much memory loads are counted at, and what the resident ones leave. Pure."""

import math
from collections.abc import Collection, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import compress, product

from berth.profile import KeepLoaded, strongest
from berth.units import GB, MIB, gb_to_bytes, show_gb


@dataclass(frozen=True)
class Size:
    size: int
    stated: bool
    """From `memory_gb`, rather than estimated from the files."""
    context: int = 0
    """How much of `size` is for the context that the engine takes when it loads the model. Only
    estimated, and often too high, so nothing is refused because of it."""
    files: int = 0
    """Without `on_demand`."""
    on_demand: int = 0
    """Of the files, what the engine reads only when it needs it. It is not in `size`."""

    @property
    def least(self) -> int:
        """Without that context."""
        return self.size - self.context


def load_size(
    file_bytes: int,
    overhead_factor: float,
    overhead_gb: float,
    memory_gb: float | None,
    cache_bytes: int = 0,
    context_bytes: int = 0,
    *,
    on_demand_bytes: int = 0,
    in_part: bool = False,
) -> Size:
    """`file_bytes` are those of all files of the load, so `overhead_gb` counts once, as do
    `cache_bytes`, what the engine's command lets a cache of its own take. `memory_gb` is the whole
    load, that cache included.

    `context_bytes` are what the engine takes for the context at the load. What `overhead_factor`
    adds is there for that too, so only what goes beyond it is added.

    `on_demand_bytes` are those of the files that the engine does not hold in memory but reads when
    it needs them. They count for nothing, and not for the lowest `memory_gb` either.

    `in_part` is for an engine that can read parts of a model from the disk while it runs: its
    `memory_gb` may be below the size of the files, and has to be above `overhead_gb`, the part
    that the engine is not given for the model.

    Raises ValueError when `memory_gb` is below what it has to be."""
    file_bytes -= on_demand_bytes
    if memory_gb is None:
        estimate = math.ceil(file_bytes * overhead_factor) + gb_to_bytes(overhead_gb)
        in_factor = math.ceil(file_bytes * overhead_factor) - file_bytes
        context = max(0, context_bytes - in_factor)
        size = estimate + cache_bytes + context
        return Size(size, False, context, file_bytes, on_demand_bytes)
    stated = gb_to_bytes(memory_gb)
    if in_part:
        if stated <= gb_to_bytes(overhead_gb):
            raise ValueError(
                f"memory_gb {memory_gb:g} is not above overhead_gb {overhead_gb:g}, which the "
                "engine takes beside the model"
            )
    elif stated < file_bytes:
        without = (
            f" without the {show_gb(on_demand_bytes)} that the engine reads when it needs them"
            if on_demand_bytes
            else ""
        )
        files = f"{show_gb(file_bytes)}{without}"
        raise ValueError(f"memory_gb {memory_gb:g} is below the size of the files, {files}")
    return Size(stated, stated=True, files=file_bytes, on_demand=on_demand_bytes)


CONTEXT_STEP = 1024
"""A context length that the memory bounds is a multiple of this, so that it is not another one, and
the model loaded again, with each small change of a file or the budget."""


@dataclass(frozen=True)
class ContextSizing:
    """What a load takes with each context length, on an engine that has the memory for all of it
    from the start. Its length is chosen when it is started, by the memory that is free then."""

    least: int
    """Without any context."""
    in_least: int
    """How much of that is there for the context too."""
    each: int
    """For one more token in each of its requests in parallel."""
    first: int
    """The length to make room for when no request says what it needs."""
    most: int
    """The length of the name."""

    def size(self, length: int) -> int:
        return self.least + max(0, length * self.each - self.in_least)

    def fits(self, room: int) -> int:
        """The longest for which there is this much."""
        return self._length(room - self.least + self.in_least) if room >= self.least else 0

    def spare(self, free: int) -> int:
        """The longest to take of what nobody needs. Less than `fits`: what the engine takes beside
        the files and the context stays free, or the budget would be used up to the last byte."""
        return self._length(free - self.least)

    def _length(self, size: int) -> int:
        length = max(0, size) // self.each
        return self.most if length >= self.most else length // CONTEXT_STEP * CONTEXT_STEP


@dataclass(frozen=True)
class HostMemory:
    """What the system and the engines said about memory at one moment. None, and a load or engine
    that is not in here, is not known."""

    total: int | None = None
    available: int | None = None
    """What the system can still give to programs, whoever uses the rest."""
    loads: Mapping[str, int] = field(default_factory=dict)
    """What the engine instance of a one-model engine has, by load ID."""
    engines: Mapping[str, int] = field(default_factory=dict)
    """What the whole process of a multi-model engine has, by engine."""


@dataclass
class SharedLoad:
    """One load as the names that share it describe it."""

    names: list[str] = field(default_factory=list)
    keep_loaded: KeepLoaded = "no"
    """The strongest value of its names."""
    _sizes: list[Size] = field(default_factory=list)

    @property
    def resident(self) -> bool:
        return self.keep_loaded == "always"

    def add(self, name: str, size: Size, keep_loaded: KeepLoaded) -> None:
        self.names.append(name)
        self._sizes.append(size)
        self.keep_loaded = strongest((self.keep_loaded, keep_loaded))

    def part(self, names: list[str], keep_loaded: KeepLoaded, *more: Size) -> "SharedLoad":
        """For some of its names, when they need a load of their own. It is as big as this one,
        because it has the same files, unless `more` says that it is bigger."""
        return SharedLoad(names, keep_loaded, [*self._sizes, *more])

    @property
    def stated(self) -> bool:
        return any(size.stated for size in self._sizes)

    @property
    def size(self) -> int:
        """The highest `memory_gb` among the names, else the estimate, which they all share."""
        return self._largest.size

    @property
    def least(self) -> int:
        """The same without the context that is only estimated. What fits is decided by this."""
        return self._largest.least

    @property
    def _largest(self) -> Size:
        stated = [size for size in self._sizes if size.stated]
        return max(stated or self._sizes, key=lambda size: size.size)


def residents_that_do_not_fit(loads: Iterable[SharedLoad], room: int) -> str | None:
    """The reason, when the resident loads of one budget or pool do not fit in it together."""
    residents = [load for load in loads if load.resident]
    total = sum(load.least for load in residents)
    if total <= room:
        return None
    parts = ", ".join(f"{'/'.join(load.names)} {show_gb(load.least)}" for load in residents)
    return (
        f"the resident models need {show_gb(total)} together and there is {show_gb(room)}: {parts}"
    )


def loads_that_never_fit[K: Hashable](
    loads: Mapping[K, SharedLoad], room: int, note: str = ""
) -> dict[K, str]:
    """The loads that would not fit even with every load that is not resident unloaded. `note` is
    put after the size of the room, to say which it is."""
    left = room - sum(load.least for load in loads.values() if load.resident)
    reasons = {}
    for key, load in loads.items():
        if not load.resident and load.least > left:
            shared = f"its load, shared by {', '.join(load.names)}, " if len(load.names) > 1 else ""
            reasons[key] = (
                f"{shared}needs {show_gb(load.least)} and the resident models leave "
                f"{show_gb(left)} of {show_gb(room)}{note}"
            )
    return reasons


def sizes_to_reserve[K: Hashable](loads: Mapping[K, SharedLoad], room: int) -> dict[K, int]:
    """What each load is given when it is loaded: its size, and where the estimate of its context is
    more than there can ever be, all that the resident ones leave. When the resident loads do not
    fit together with theirs, it is not counted for them."""
    residents = [load for load in loads.values() if load.resident]
    with_context = sum(load.size for load in residents) <= room
    left = room - sum(load.size if with_context else load.least for load in residents)
    return {
        key: (load.size if with_context else load.least)
        if load.resident
        else max(load.least, min(load.size, left))
        for key, load in loads.items()
    }


@dataclass(frozen=True)
class MacPages:
    """What macOS says about the pages of its memory at one moment, in bytes."""

    free: int
    """With the speculative ones."""
    speculative: int
    """Read from a file ahead of need. They count as free and as file-backed."""
    active: int
    inactive: int
    wired: int
    file_backed: int
    """Of the active, inactive and speculative ones. Wired ones are not in it."""
    compressed: int
    """The size that what is compressed or swapped out had before."""


@dataclass(frozen=True)
class EngineProcess:
    """One process of an engine on macOS, in bytes."""

    resident: int
    footprint: int

    @property
    def memory(self) -> int:
        """Each leaves out what the other has: the pages of a mapped model file, or GPU buffers."""
        return max(self.resident, self.footprint)

    @property
    def mapped_at_most(self) -> int:
        """File pages it has mapped, if nothing of it is compressed. What is in the resident size
        and not in the footprint. When the footprint is larger, it has something that is not
        resident, and the difference says nothing."""
        more = self.resident - self.footprint
        return more if more >= 0 else self.resident

    @property
    def mapped_at_least(self) -> int:
        return max(0, self.resident - self.footprint)


_MOST_COMPARED = 10
"""So many processes that `_wired_files` looks at each combination of them in no time."""


def _wired_files(engines: Collection[EngineProcess], wired: int, unsure: int) -> int:
    """How much of what the engines have mapped is wired, at the least.

    macOS says only how much is wired on the whole host. As seen there, all of a model is wired
    while the GPU works with it and for some minutes after, and none of it later. So it is looked
    for which processes together come closest to `wired` without being above it. Where others are
    no more than `unsure` further away, those with the fewest mapped pages are taken."""
    largest = sorted(engines, key=lambda one: one.memory, reverse=True)[:_MOST_COMPARED]
    possible = []
    for chosen in product((True, False), repeat=len(largest)):
        some = list(compress(largest, chosen))
        left = wired - sum(one.memory for one in some)
        if left >= 0:
            possible.append((left, sum(one.mapped_at_least for one in some)))
    closest = min(left for left, _ in possible)
    return min(mapped for left, mapped in possible if left <= closest + unsure)


def free_on_macos(total: int, pages: MacPages, engines: Collection[EngineProcess]) -> int | None:
    """What macOS can still give to programs: free and inactive memory, and the file pages that it
    calls active, without what engines have mapped. None when the numbers make no sense.

    `engines` has every process of every engine, read after `pages`. Where the numbers leave a
    choice, the lower one is taken: docs/design.md, "File pages on macOS"."""
    numbers = (
        *(pages.free, pages.speculative, pages.active, pages.inactive, pages.wired),
        *(pages.file_backed, pages.compressed),
        *(number for one in engines for number in (one.resident, one.footprint)),
    )
    if (
        min(numbers) < 0
        or pages.free + pages.active + pages.inactive + pages.wired > total
        or pages.speculative > pages.free
        or pages.file_backed > pages.active + pages.inactive + pages.speculative
        or not pages.free + pages.active + pages.inactive
    ):
        return None
    # A footprint has what is compressed, which is not resident and so hides as many mapped pages.
    # Whose it is, macOS does not say.
    at_most = min(
        sum(one.resident for one in engines),
        sum(one.mapped_at_most for one in engines) + pages.compressed,
    )
    # All inactive pages may be file pages, and both they and the speculative ones are counted.
    active_files = max(0, pages.file_backed - pages.inactive - pages.speculative)
    with_files = pages.free + pages.inactive + max(0, active_files - at_most)

    # While the GPU uses a mapped file, its pages are wired and not in the other numbers. Some
    # minutes later they are inactive, and have to come off, although the system says they are free.
    mapped = sum(one.mapped_at_least for one in engines)
    not_wired = mapped - _wired_files(engines, pages.wired, total // 32)
    without_engines = pages.free + pages.inactive + active_files - not_wired

    left_by_engines = total - sum(one.memory for one in engines)
    return max(0, min(with_files, without_engines, left_by_engines))


_SETTING = "iogpu.wired_limit_mb"


def gpu_limit_warning(budget: int, limit: int | None, total: int | None) -> str | None:
    """The warning about what macOS lets the GPU use, or None: that models may not get all of the
    budget, that the limit is too high, or both. `limit` is that limit, and 0 when none is set;
    `total` is the memory of the host.

    No decision goes by this: docs/design.md, "The GPU limit of macOS"."""
    if limit is None:
        return None
    highest = None if total is None else total * 95 // 100 // MIB  # in MiB, as the setting is
    # The highest value when the limit that is set is above it, else None. Computed here, before
    # `limit` of 0 is replaced by the estimate.
    over = highest if highest is not None and limit > highest * MIB else None
    if limit:
        there = f"macOS lets the GPU use {_rounded_down(limit)} ({_SETTING} is {limit // MIB})."
        change = "raise"
    elif total is not None:
        limit = total * 3 // 4
        there = (
            f"no limit for the GPU is set on this Mac ({_SETTING} is 0). Then the default of macOS "
            "applies, about three quarters of the memory. Berth estimates that at "
            f"{_rounded_down(limit)} here."
        )
        change = "set"
    else:
        return None
    if budget <= limit:
        if over is None:
            return None
        return (
            f"{_SETTING} is {limit // MIB}, which is above 95 % of the memory of this Mac. "
            "The system may then kill an engine while a large model loads. "
            f"Lower {_SETTING} to at most {over}."
        )
    text = (
        f"The memory budget is {budget / GB:g} GB, and {there} Models may not get all of the "
        "budget. "
    )
    if over is not None:
        return (
            text
            + "The limit is also above 95 % of the memory of this Mac, and the system may then "
            "kill an engine while a large model loads. "
            f"Lower {_SETTING} to at most {over}, and memory.budget_gb to at most "
            f"{_rounded_down(over * MIB)}."
        )
    if highest is None:
        return text + f"Lower memory.budget_gb, or {change} {_SETTING}."
    if budget <= highest * MIB:
        return text + f"Lower memory.budget_gb, or {change} {_SETTING} to at most {highest}."
    return text + "Lower memory.budget_gb."


def not_given_back(missing: int) -> str | None:
    """The warning that the memory of an engine that was killed did not come back, or None."""
    if not missing:
        return None
    return (
        f"An engine did not stop and was killed, and about {show_gb(missing)} of its memory did "
        "not come back. Other programs may have taken it since. If the host stays short of free "
        "memory, it may have to be restarted."
    )


def _rounded_down(size: int) -> str:
    """So that a budget of the number shown is not above it."""
    return f"{size // (GB // 10) / 10:g} GB"
