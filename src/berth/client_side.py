"""Listens for clients and browsers, and follows a change of the addresses: `listen`, `public_url`,
`trusted_proxies` and `ui`.

Such a change can close the page that it was made on. So it is on trial first: the addresses from
before go on answering beside the new ones and stay in settings.json, until somebody has shown that
Berth can be reached with the new ones. When nobody does within `TRIAL_S`, or Berth stops or crashes
meanwhile, those from before are what counts again.
"""

import asyncio
import contextlib
import ipaddress
import logging
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from aiohttp import web

from berth.addresses import take
from berth.host_config import Address, HostConfig
from berth.sessions import Sessions
from berth.settings import Addresses

log = logging.getLogger(__name__)

TRIAL_S = 300.0
AGAIN_S = 5.0
"""How long until Berth tries again to go back to an address that something else has taken."""


class ClientSide:
    def __init__(
        self,
        runner: web.AppRunner,
        taken: socket.socket,
        config: HostConfig,
        sessions: Sessions,
    ) -> None:
        """`taken` is the socket at the config's `listen`."""
        self.kept = Addresses.of(config)
        """Those in settings.json."""
        self.until: datetime | None = None
        """When Berth goes back to them. None while no others are on trial."""
        self.trial = 0
        """Counts them, so that the end of one never ends the next."""
        self._new = self.kept
        self._runner = runner
        self._sessions = sessions
        self._first = taken
        self._sites: dict[Address, web.SockSite] = {}
        self._taken: tuple[Address, socket.socket] | None = None
        """For an edit that is not saved yet."""
        self._closed: list[Address] = []
        """What had to be closed for it."""
        self._timer: asyncio.Task[None] | None = None
        self._go_back: Callable[[int], Awaitable[None]] | None = None

    async def start(self, go_back: Callable[[int], Awaitable[None]]) -> None:
        """`go_back` is called with the `trial` that is over, and calls `gone_back`."""
        self._go_back = go_back
        await self._open(self.kept.listen, self._first)

    async def stop(self) -> None:
        """Take no new connection."""
        await self._end_timer()
        for address in list(self._sites):
            await self._close(address)

    # An edit: `prepare`, then `change` or `drop`.

    async def prepare(self, new: Addresses) -> None:
        """Before an edit is saved. Raises OSError when Berth cannot listen there."""
        address = new.listen
        if address in self._sites:
            return
        # The system gives no wider or narrower address on a port that is in use, not to the same
        # program either. Connections that are open stay open.
        for other in list(self._sites):
            if _overlap(address, other):
                await self._close(other)
                self._closed.append(other)
        try:
            self._taken = address, take(address)
        except OSError:
            await self.drop()
            raise

    async def drop(self) -> None:
        if self._taken is not None:
            self._taken[1].close()
            self._taken = None
        closed, self._closed = self._closed, []
        for address in closed:
            await self._open(address, take(address))

    async def change(self, new: Addresses) -> None:
        if self._taken is not None:
            (address, taken), self._taken, self._closed = self._taken, None, []
            await self._open(address, taken)
        if new == self._new:
            return
        self._new = new
        if new == self.kept:
            return await self._settle()
        self._sessions.use(new, self.kept)
        for address in list(self._sites):
            if address not in (new.listen, self.kept.listen):
                await self._close(address)
        kept = self.kept.listen
        if kept not in self._sites and not _overlap(kept, new.listen):
            # The trial before this one had to close it.
            try:
                await self._open(kept, take(kept))
            except OSError as error:
                log.error("Berth cannot listen at %s: %s", kept, error.strerror)
        await self._end_timer()
        self.until = datetime.now(UTC) + timedelta(seconds=TRIAL_S)
        self.trial += 1
        self._timer = asyncio.create_task(self._wait(self.trial))
        log.warning(
            "the new %s on trial: Berth goes back after %d s unless somebody signs in with them",
            f"{' and '.join(self.on_trial)} {'is' if len(self.on_trial) == 1 else 'are'}",
            TRIAL_S,
        )

    # The trial.

    @property
    def on_trial(self) -> list[str]:
        """The settings that are."""
        return self._new.different_from(self.kept)

    def reached_by(self, request: web.Request, *, browser: bool, origin: str | None = None) -> bool:
        """Whether this request shows that the new addresses can be used. One of a `browser` has to
        come from a page that they allow too."""
        transport = request.transport
        if self.until is None or transport is None:
            return False
        host, port = transport.get_extra_info("sockname")[:2]
        listen = self._new.listen
        here = ipaddress.ip_address(host.partition("%")[0])
        wanted = ipaddress.ip_address(listen.host)
        if port != listen.port or (here != wanted and not wanted.is_unspecified):
            return False
        return not browser or self._sessions.is_own_page_of(self._new, request, origin)

    async def keep(self) -> None:
        """They are in settings.json now."""
        log.info("the new %s: kept", " and ".join(self.on_trial))
        self.kept = self._new
        await self._settle()

    async def gone_back(self) -> None:
        """Berth goes by the ones from before again."""
        log.warning("nobody signed in with the new addresses: Berth goes back to those before")
        self._new = self.kept
        await self._settle()

    async def _wait(self, trial: int) -> None:
        await asyncio.sleep(TRIAL_S)
        assert self._go_back is not None
        await self._go_back(trial)

    async def _settle(self) -> None:
        """Only `kept` is left."""
        await self._end_timer()
        self.until = None
        self._sessions.use(self.kept)
        address = self.kept.listen
        others = [one for one in self._sites if one != address]
        if address not in self._sites:
            for other in others:
                if _overlap(address, other):
                    await self._close(other)
            while True:
                try:
                    await self._open(address, take(address))
                    break
                except OSError as error:
                    log.error("Berth cannot listen at %s: %s", address, error.strerror)
                    await asyncio.sleep(AGAIN_S)
        for other in others:
            if other in self._sites:
                await self._close(other)

    async def _end_timer(self) -> None:
        timer = self._timer
        if timer is asyncio.current_task():
            return  # going back is the last thing that it does
        self._timer = None
        if timer is not None:
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer

    async def _open(self, address: Address, taken: socket.socket) -> None:
        site = web.SockSite(self._runner, taken)
        await site.start()
        self._sites[address] = site
        log.info("listening on %s port %d", address.host, address.port)

    async def _close(self, address: Address) -> None:
        await self._sites.pop(address).stop()


def _overlap(one: Address, other: Address) -> bool:
    first, second = ipaddress.ip_address(one.host), ipaddress.ip_address(other.host)
    return (
        one.port == other.port
        and first.version == second.version
        and (first == second or first.is_unspecified or second.is_unspecified)
    )


def shown(side: ClientSide | None) -> dict[str, Any] | None:
    """What the management API says of a trial."""
    if side is None or side.until is None:
        return None
    return {
        "settings": side.on_trial,
        "until": side.until.isoformat(timespec="seconds"),
        "before": side.kept.written(),
    }
