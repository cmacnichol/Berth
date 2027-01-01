"""When Berth was asked to stop, and until when it has to be gone. Whatever takes time then reads
it from here as it waits, so what was already under way is held to the same time."""

import asyncio
import math
import sys

MACOS_WHOLE_S = 50
"""launchd ends Berth after 60 s, whatever its settings say (docs/design.md, "Engine instances"),
and an engine that Berth has not stopped by then runs on."""
WHOLE_S = MACOS_WHOLE_S if sys.platform == "darwin" else math.inf
"""How long the whole stop of Berth may take, from when it was asked. Elsewhere the service manager
can be told to allow what the single times add up to."""
KILL_S = 1
"""The last part of that, for engines that are killed: to be gone and off the file."""


class Stop:
    """`asked` is set to stop Berth, and `hurry` as well not to wait for running answers."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.hurry = asyncio.Event()
        self.kill_at = math.inf
        """When an engine that still runs has to be killed, by the loop's clock."""

    def ask(self) -> None:
        """Call it in the loop. A second call does not give more time, nor less."""
        if self.asked.is_set():
            self.hurry.set()
            return
        self.asked.set()
        self.kill_at = asyncio.get_running_loop().time() + WHOLE_S - KILL_S
