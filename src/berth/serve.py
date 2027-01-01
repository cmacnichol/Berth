"""`berth serve`: listen, answer until asked to stop, then stop in order. With the catalog source
Berth also listens where the catalog calls it.

Stopping: no new connections, and the catalog gets no answer any more. Requests that wait are
refused, running answers get `FINISH_S` to end and are then cut off, the last usage totals are
written, the engine instances Berth started are stopped and its models in other engines unloaded.
Being asked a second time skips the wait for answers. On macOS all of it has one deadline:
`berth.stopping`.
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

from berth import __version__, settings
from berth.addresses import take
from berth.catalog import Catalog
from berth.client_side import ClientSide
from berth.doubts import FILE_NAME as DOUBTS
from berth.doubts import Doubts
from berth.engines import Engines
from berth.entries import Entries
from berth.forward import new_engine_session, new_runner
from berth.front_door import FrontDoor
from berth.hooks import CatalogSide, Hooks
from berth.host_config import Address, HostConfig
from berth.key_store import KeyStore
from berth.keys import KeyRing
from berth.load_runner import LoadRunner
from berth.open_files import raise_limit
from berth.problems import ConfigError, Problem, place
from berth.resolve import Checked
from berth.stopping import Stop as Stop
from berth.usage import Usage
from berth.usage_file import FILE_NAME as USAGE

log = logging.getLogger(__name__)

MACOS_FINISH_S = 15
"""Shorter than elsewhere, so that about 30 s of the whole time are left for the engines."""
OTHER_FINISH_S = 30
FINISH_S = MACOS_FINISH_S if sys.platform == "darwin" else OTHER_FINISH_S
"""How long running answers may take to end when Berth stops. Elsewhere than on macOS, engine
instances then get up to 10 s more, or 30 s for one with a persistent prompt cache, so the service
manager has to allow over 40 s, or 60 s."""
CUT_OFF_S = 1
"""For the answers that are left then: to be sent out, and once more after they are cancelled."""


def serve(checked: Checked, file: str) -> None:
    """Runs until a signal. Raises ConfigError when Berth cannot start. `file` is the host config's
    name, for messages."""

    async def until_a_signal() -> None:
        stop = Stop()
        with signals(stop.ask):
            await run(checked, file, stop)

    raise_limit()
    asyncio.run(until_a_signal())


async def run(
    checked: Checked, file: str, stop: Stop, listening: Callable[[], None] = lambda: None
) -> None:
    config = checked.config
    log.info("Berth %s starts, with log level %s", __version__, config.log_level)
    for problem in (*checked.not_used, *checked.custom_notes):
        log.warning("%s", problem)
    keys = checked.keys.take_over(config, file)
    doubts = Doubts.read(config.data_dir / DOUBTS) if checked.from_catalog else None
    # The address is taken first: when it is in use, no resident model is loaded in vain.
    listen_of = settings.FILE_NAME if checked.has_settings else file
    with _taken(config.listen, listen_of) as address:
        async with (
            contextlib.AsyncExitStack() as to_the_end,
            new_engine_session() as session,
            Engines(config, session, checked.keys, stop) as engines,
            catalog_of(config, session, keys, checked.keys) as catalog,
            LoadRunner(
                *(config, checked.names, checked.rejected, engines, catalog, doubts),
                host_memory=engines.host_memory,
            ) as loads,
            contextlib.AsyncExitStack() as hooks_open,
        ):
            # Only now does no other Berth use the data folder. The last write goes on while the
            # engines are stopped.
            usage = await to_the_end.enter_async_context(
                Usage(config.data_dir / USAGE, config.usage_keep_days)
            )
            entries = Entries(checked, loads.set_names, loads.names_with_a_load, loads)
            entries.take_over()
            engines.when_programs_change(entries.use_versions)
            if catalog is not None:
                catalog.watch(entries.use_inventory)
                entries.catalog = await hooks_open.enter_async_context(
                    CatalogSide(catalog, Hooks(entries, loads, catalog), config.hooks_listen)
                )
            door = FrontDoor(entries, loads, keys, session, catalog, usage)
            runner = new_runner(door.app(), shutdown_timeout=CUT_OFF_S)
            await runner.setup()
            try:
                clients = ClientSide(runner, address, config, door.sessions)
                await clients.start(entries.leave_new_addresses)
                entries.clients = clients
                listening()
                await stop.asked.wait()

                log.info("stopping")
                await hooks_open.aclose()
                await clients.stop()
                loads.refuse_waiting()
                await door.finish(FINISH_S, stop.hurry)
                await door.cut_off(CUT_OFF_S)
            finally:
                await runner.cleanup()
                usage.write_last()
    log.info("stopped")


def catalog_of(
    config: HostConfig, session: aiohttp.ClientSession, keys: KeyRing, store: KeyStore
) -> contextlib.AbstractAsyncContextManager[Catalog | None]:
    """The catalog with the catalog source. With the local one Berth never talks to one."""
    if config.models.source != "catalog":
        return contextlib.nullcontext()
    return Catalog(config.catalog, session, keys, lambda: store.catalog_token)


def _taken(listen: Address, file: str) -> socket.socket:
    try:
        return take(listen)
    except OSError as error:
        reason = f"Berth cannot listen there: {error.strerror}"
        if file == settings.FILE_NAME:
            reason += ". `berth settings --reset-addresses` makes it listen on this computer only"
        raise ConfigError([Problem(place(file, "listen"), reason)]) from None


@contextlib.contextmanager
def signals(ask: Callable[[], None]) -> Iterator[None]:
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
