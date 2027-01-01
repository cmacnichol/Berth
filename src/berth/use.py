"""How much memory loads use, from what was measured and what the requests in flight are expected to
take. `berth.loads` reserves that much for them. Pure: no I/O, and the caller gives the time.

The rules and their reasons are in docs/design.md, "Counting what a load uses".
"""

import math
from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass, field

FIRST_TOKENS_PER_BYTE = 0.25
"""Of a request, for a model that has answered none yet. Plain English text is near that."""
_MOST_TOKENS_PER_BYTE = 1.0
_LEAST_BYTES = 1000
"""Of a shorter request, what the model's template adds says more than the request does."""
_REMEMBERED = 10


@dataclass
class Use:
    """What one process of an engine uses: the instance that serves one load, or a multi-model
    engine with all its loads."""

    has: int | None = None
    """As last measured. None is not known."""
    seen: bool = False
    """Whether it was ever measured, also when that number counts no more."""
    _before: int = 0
    """What it had without what is still expected."""
    _expected: dict[Hashable, int] = field(default_factory=dict)
    """For each request whose prompt the engine may still be reading: what its context takes."""

    def expect(self, request: Hashable, size: int, files: int) -> None:
        """This request goes to the engine now. Until something was measured, the process is taken
        to have its `files` and no more."""
        if size <= 0:
            return
        if not self._expected:
            self._before = files if self.has is None else self.has
        self._expected[request] = size

    def has_come(self, request: Hashable) -> None:
        """What was expected for it is in `has`, or the request is over."""
        size = self._expected.pop(request, 0)
        # What others have taken meanwhile is in `has` too, so this can be too high until the last
        # of them is done. It is never above what was measured.
        self._before = min(self._before + size, self._before if self.has is None else self.has)

    def measured(self, has: int) -> None:
        self.has, self.seen = has, True
        self._before = min(self._before, has)

    def comes(self, size: int) -> None:
        """Another model is loaded into the process, on top of what it has."""
        if self.has is not None:
            self.has += size
        self._before += size

    def forget(self) -> None:
        """Something has left the process, and the old number has it in it."""
        self.has = None

    def size(self, least: int, more: int = 0, files: int = 0) -> int:
        """What to reserve, and never less than `least`. With `more`: once one more request is
        there, which is expected to take that."""
        before, expected = self._before, sum(self._expected.values())
        if not self._expected:
            before = files if self.has is None else self.has
        so_far = max(least, self.has or 0)
        return max(so_far, before + expected + more) if expected or more else so_far


class TokensPerByte:
    """How many tokens the requests to each model had for each of their bytes."""

    def __init__(self) -> None:
        self._seen: dict[str, deque[float]] = {}

    def saw(self, alias: str, size: int, tokens: int) -> None:
        if size >= _LEAST_BYTES and tokens > 0:
            seen = self._seen.setdefault(alias, deque(maxlen=_REMEMBERED))
            seen.append(min(tokens / size, _MOST_TOKENS_PER_BYTE))

    def tokens(self, alias: str, size: int, longest: int | None) -> int:
        """At the most, as far as can be told from the last ones. An image has many bytes for few
        tokens, so that one request says little, and the highest counts."""
        ratio = max(self._seen.get(alias, ()), default=FIRST_TOKENS_PER_BYTE)
        tokens = math.ceil(size * ratio)
        return tokens if longest is None else min(tokens, longest)
