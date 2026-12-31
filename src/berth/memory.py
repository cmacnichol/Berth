"""How much memory loads are counted at, and what the resident ones leave. Pure."""

import math
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass, field

from berth.units import GB, MIB, gb_to_bytes, show_gb


@dataclass(frozen=True)
class Size:
    size: int
    stated: bool
    """From `memory_gb`, rather than estimated from the files."""


def load_size(
    file_bytes: int,
    overhead_factor: float,
    overhead_gb: float,
    memory_gb: float | None,
    cache_bytes: int = 0,
    *,
    in_part: bool = False,
) -> Size:
    """`file_bytes` are those of all files of the load, so `overhead_gb` counts once, as do
    `cache_bytes`, what the engine's command lets a cache of its own take. `memory_gb` is the whole
    load, that cache included.

    `in_part` is for an engine that can read parts of a model from the disk while it runs: its
    `memory_gb` may be below the size of the files, and has to be above `overhead_gb`, the part
    that the engine is not given for the model.

    Raises ValueError when `memory_gb` is below what it has to be."""
    if memory_gb is None:
        estimate = math.ceil(file_bytes * overhead_factor) + gb_to_bytes(overhead_gb)
        return Size(estimate + cache_bytes, stated=False)
    stated = gb_to_bytes(memory_gb)
    if in_part:
        if stated <= gb_to_bytes(overhead_gb):
            raise ValueError(
                f"memory_gb {memory_gb:g} is not above overhead_gb {overhead_gb:g}, which the "
                "engine takes beside the model"
            )
    elif stated < file_bytes:
        raise ValueError(
            f"memory_gb {memory_gb:g} is below the size of the files, {show_gb(file_bytes)}"
        )
    return Size(stated, stated=True)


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
    resident: bool = False
    _sizes: list[Size] = field(default_factory=list)

    def add(self, name: str, size: Size, resident: bool) -> None:
        self.names.append(name)
        self._sizes.append(size)
        self.resident = self.resident or resident

    def part(self, names: list[str], resident: bool, *more: Size) -> "SharedLoad":
        """For some of its names, when they need a load of their own. It is as big as this one,
        because it has the same files, unless `more` says that it is bigger."""
        return SharedLoad(names, resident, [*self._sizes, *more])

    @property
    def stated(self) -> bool:
        return any(size.stated for size in self._sizes)

    @property
    def size(self) -> int:
        """The highest `memory_gb` among the names, else the estimate, which they all share."""
        stated = [size.size for size in self._sizes if size.stated]
        return max(stated or [size.size for size in self._sizes])


def residents_that_do_not_fit(loads: Iterable[SharedLoad], room: int) -> str | None:
    """The reason, when the resident loads of one budget or pool do not fit in it together."""
    residents = [load for load in loads if load.resident]
    total = sum(load.size for load in residents)
    if total <= room:
        return None
    parts = ", ".join(f"{'/'.join(load.names)} {show_gb(load.size)}" for load in residents)
    return (
        f"the resident models need {show_gb(total)} together and there is {show_gb(room)}: {parts}"
    )


def loads_that_never_fit[K: Hashable](
    loads: Mapping[K, SharedLoad], room: int, note: str = ""
) -> dict[K, str]:
    """The loads that would not fit even with every load that is not resident unloaded. `note` is
    put after the size of the room, to say which it is."""
    left = room - sum(load.size for load in loads.values() if load.resident)
    reasons = {}
    for key, load in loads.items():
        if not load.resident and load.size > left:
            shared = f"its load, shared by {', '.join(load.names)}, " if len(load.names) > 1 else ""
            reasons[key] = (
                f"{shared}needs {show_gb(load.size)} and the resident models leave "
                f"{show_gb(left)} of {show_gb(room)}{note}"
            )
    return reasons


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
