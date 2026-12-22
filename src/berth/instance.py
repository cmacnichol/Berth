"""What Berth needs from an engine instance, whatever runs behind it.

The scheduler works against these two interfaces only, so it can be tested with a fake.
`berth.launcher` has the real one for `llama-server`.
"""

from typing import Protocol

from berth.resolve import Resolved


class EngineError(Exception):
    """An engine instance did not start, or does not answer.

    The message is the reason. It holds no path, command, address or engine output, so it may be
    shown to a client.
    """


class EngineInstance(Protocol):
    """One running process of a one-model engine, for one load. It is started once."""

    async def start(self) -> None:
        """Start the process and return when it can answer.

        Raises EngineError when it cannot, or takes longer than the engine's start timeout. The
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


class Launcher(Protocol):
    def new_instance(self, load: Resolved) -> EngineInstance:
        """An instance for this load, not started yet. Any of the names that share it will do."""
        ...
