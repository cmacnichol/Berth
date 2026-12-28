"""`berth serve`: listen, answer until asked to stop, then stop in order. With the catalog source
Berth also listens where the catalog calls it.

Stopping: no new connections, and the catalog gets no answer any more. Requests that wait are
refused, running answers get `FINISH_S` to end and are then cut off, the last usage totals are
written, the engine instances Berth started are stopped and its models in other engines unloaded.
Being asked a second time skips the wait for answers.
"""

import asyncio
import contextlib
import logging
import signal
import socket
import sys
from collections.abc import Callable, Iterator
from types import FrameType

import aiohttp
from aiohttp import web

from berth import __version__
from berth.catalog import Catalog
from berth.doubts import FILE_NAME as DOUBTS
from berth.doubts import Doubts
from berth.engines import Engines
from berth.entries import Entries
from berth.forward import new_engine_session, new_runner
from berth.front_door import FrontDoor
from berth.hooks import Hooks
from berth.host_config import Address, HostConfig
from berth.keys import KeyRing
from berth.load_runner import LoadRunner
from berth.open_files import raise_limit
from berth.problems import ConfigError, Problem, place
from berth.resolve import Checked
from berth.usage import Usage
from berth.usage_file import FILE_NAME as USAGE

log = logging.getLogger(__name__)

FINISH_S = 30
"""How long running answers may take to end when Berth stops. Engine instances then get up to 10 s
more, or 30 s for one with a persistent prompt cache, so the service manager has to allow over 40 s,
or 60 s."""
CUT_OFF_S = 1
"""For the answers that are left then: to be sent out, and once more after they are cancelled."""


class Stop:
    """Set `asked` to stop Berth, and `hurry` as well not to wait for running answers."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.hurry = asyncio.Event()

    def ask(self) -> None:
        (self.hurry if self.asked.is_set() else self.asked).set()


def serve(checked: Checked, file: str) -> None:
    """Runs until a signal. Raises ConfigError when Berth cannot start. `file` is the host config's
    name, for messages."""

    async def until_a_signal() -> None:
        stop = Stop()
        with _signals(stop.ask):
            await run(checked, file, stop)

    raise_limit()
    asyncio.run(until_a_signal())


async def run(
    checked: Checked, file: str, stop: Stop, listening: Callable[[], None] = lambda: None
) -> None:
    config = checked.config
    log.info("Berth %s starts, with log level %s", __version__, config.log_level)
    for problem in checked.not_used:
        log.warning("%s", problem)
    keys = KeyRing(config.keys, file)
    doubts = Doubts.read(config.data_dir / DOUBTS) if checked.from_catalog else None
    # The addresses are taken first: when one is in use, no resident model is loaded in vain.
    with _take(config.listen, file, "listen") as address, _taken_for_hooks(config, file) as hooks:
        async with (
            contextlib.AsyncExitStack() as to_the_end,
            new_engine_session() as session,
            Engines(config, session, file) as engines,
            catalog_of(config, session, keys, file) as catalog,
            LoadRunner(config, checked.names, checked.rejected, engines, catalog, doubts) as loads,
            contextlib.AsyncExitStack() as hooks_open,
        ):
            # Only now does no other Berth use the data folder. The last write goes on while the
            # engines are stopped.
            usage = await to_the_end.enter_async_context(
                Usage(config.data_dir / USAGE, config.usage_keep_days)
            )
            entries = Entries(checked, loads.set_names, loads.names_with_a_load)
            entries.keep_settings()
            if catalog is not None:
                catalog.watch(entries.use_inventory)
                if hooks is not None:
                    await hooks_open.enter_async_context(
                        Hooks(entries, loads, catalog).listening(hooks)
                    )
            door = FrontDoor(entries, loads, keys, session, catalog, usage)
            runner = new_runner(door.app(), shutdown_timeout=CUT_OFF_S)
            await runner.setup()
            try:
                site = web.SockSite(runner, address)
                await site.start()
                log.info("listening on %s port %d", config.listen.host, config.listen.port)
                listening()
                await stop.asked.wait()

                log.info("stopping")
                await hooks_open.aclose()
                await site.stop()
                loads.refuse_waiting()
                await door.finish(FINISH_S, stop.hurry)
                await door.cut_off(CUT_OFF_S)
            finally:
                await runner.cleanup()
                usage.write_last()
    log.info("stopped")


def catalog_of(
    config: HostConfig, session: aiohttp.ClientSession, keys: KeyRing, file: str
) -> contextlib.AbstractAsyncContextManager[Catalog | None]:
    """The catalog with the catalog source. With the local one Berth never talks to one."""
    if config.models.source != "catalog" or config.catalog is None:
        return contextlib.nullcontext()
    return Catalog(config.catalog, session, keys, file)


def _taken_for_hooks(
    config: HostConfig, file: str
) -> contextlib.AbstractContextManager[socket.socket | None]:
    """The address for the catalog's calls. With the local source nothing listens there."""
    if config.models.source != "catalog" or config.hooks_listen is None:
        return contextlib.nullcontext()
    return _take(config.hooks_listen, file, "hooks_listen")


def _take(listen: Address, file: str, setting: str) -> socket.socket:
    family = socket.AF_INET6 if ":" in listen.host else socket.AF_INET
    taken = socket.socket(family, socket.SOCK_STREAM)
    try:
        # On Windows the other option would let two programs use the port.
        windows = sys.platform == "win32"
        option = socket.SO_EXCLUSIVEADDRUSE if windows else socket.SO_REUSEADDR
        taken.setsockopt(socket.SOL_SOCKET, option, 1)
        if family == socket.AF_INET6:
            taken.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        taken.bind((listen.host, listen.port))
    except OSError as error:
        taken.close()
        reason = f"Berth cannot listen there: {error.strerror}"
        raise ConfigError([Problem(place(file, setting), reason)]) from None
    return taken


@contextlib.contextmanager
def _signals(ask: Callable[[], None]) -> Iterator[None]:
    """Ctrl-C and what a service manager sends; on Windows also Ctrl-Break."""
    loop = asyncio.get_running_loop()

    def asked(number: int, frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(ask)

    numbers = [signal.SIGINT, signal.SIGTERM]
    if sys.platform == "win32":
        numbers.append(signal.SIGBREAK)
    before = {number: signal.signal(number, asked) for number in numbers}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
