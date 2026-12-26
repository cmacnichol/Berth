"""A reservation of the host: one program, such as one that times the models, has the host to itself
for a while. What it changes for requests and loads is in `berth.loads`, and why in docs/design.md,
"Reserving the host". Pure: the caller gives the time.
"""

import math
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

LONGEST_S = 600
"""A reservation ends by itself, and its holder renews it. So one that died leaves nothing behind
for longer than this."""


@dataclass(frozen=True)
class Reservation:
    id: str = field(repr=False)
    """A secret: whoever knows it is the holder. Never to be logged, nor shown in state."""
    holder: str
    """Who has it, for people to read. It proves nothing."""
    until: float
    """On the clock of the rules."""
    until_at: datetime
    """The same moment as a time of day, which is only reported."""

    @classmethod
    def begin(
        cls, reservation_id: str, holder: str, seconds: float, now: float, at: datetime
    ) -> "Reservation":
        return cls(reservation_id, holder, now + seconds, at + timedelta(seconds=seconds))

    def renewed(self, seconds: float, now: float, at: datetime) -> "Reservation":
        """It lasts this long from now on, also when that is shorter than before."""
        return replace(self, until=now + seconds, until_at=at + timedelta(seconds=seconds))

    def seconds_left(self, now: float) -> int:
        """Rounded up."""
        # `until` is a sum of floats, so a tiny rest can be left that is no time at all.
        return max(0, math.ceil(round(self.until - now, 6)))

    def is_named_by(self, given: str | None) -> bool:
        """Whether this is its id. As with a key, how long the answer takes tells nothing."""
        # A header can hold bytes that are no text.
        said = (given or "").encode(errors="surrogateescape")
        return secrets.compare_digest(self.id.encode(), said)


def new_id() -> str:
    return secrets.token_urlsafe(24)
