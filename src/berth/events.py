"""The last events: what the scheduler did with the loads, and what came of each multi-model engine,
as the State page lists it. Pure, like `berth.loads`, which fills the list: the caller gives the
time, and nothing is written anywhere.

It is no log. How the two differ, and what may be in an event, is in docs/design.md, "The last
events".
"""

from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from datetime import datetime

MOST = 50
"""Of different events. State has them all, and is asked for every few seconds."""


@dataclass(frozen=True)
class Event:
    at: datetime
    """When it happened, for the last time."""
    times: int
    """How often it has happened since `since`."""
    since: datetime
    names: tuple[str, ...]
    """That the load had then. Empty for an engine, and for a load that no name used any more."""
    alias: str | None
    """None for an engine."""
    engine: str
    text: str
    """A sentence without its full stop. It holds no path, address, key or command, no text of a
    request or an answer. The catalog's reason for a refusal has been through `berth.plain_text`
    before it comes here."""


@dataclass(frozen=True)
class _New:
    names: tuple[str, ...]
    alias: str | None
    engine: str
    text: str
    same: str


class Events:
    """The same event again moves its line to the front and counts up there, whatever has happened
    in between. So a load that fails at each request, or an engine that comes and goes, takes a few
    lines and not the whole list."""

    def __init__(self) -> None:
        self._last: dict[Hashable, Event] = {}
        """By what makes them the same, the oldest first."""
        self._new: list[_New] = []

    def happened(
        self,
        text: str,
        engine: str,
        names: Sequence[str] = (),
        alias: str | None = None,
        *,
        same: str | None = None,
    ) -> None:
        """`at` gives it its time. It is the same event as an earlier one when all of this is the
        same. `same` stands for a text in which something changes that does not matter, such as a
        size, and the line then has the last text."""
        self._new.append(_New(tuple(names), alias, engine, text, same or text))

    def at(self, time: datetime) -> None:
        """What has happened since the last call happened at this time of day."""
        for new in self._new:
            key = (new.names, new.alias, new.engine, new.same)
            before = self._last.pop(key, None)
            times, since = (before.times + 1, before.since) if before else (1, time)
            self._last[key] = Event(time, times, since, new.names, new.alias, new.engine, new.text)
            if len(self._last) > MOST:
                del self._last[next(iter(self._last))]
        self._new.clear()

    def newest_first(self) -> list[Event]:
        return list(reversed(self._last.values()))


def called(names: Sequence[str], alias: str) -> str:
    """A load in a sentence: by its workloads, which are what users know, else by its alias."""
    first, *others = [name for name in names if name != alias] or [alias]
    if len(others) > 2:
        others = [*others[:2], f"{len(others) - 2} more"]
    if len(others) > 1:
        others = [f"{', '.join(others[:-1])} and {others[-1]}"]
    return f"{first} (also {others[0]})" if others else first
