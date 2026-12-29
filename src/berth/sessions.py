"""Browser sessions for the web UI, and the cross-site check.

A session begins with the admin key or with the sign-in provider (`berth.openid_connect`). It lasts
until the user signs out, what it began with does not count any more, Berth restarts or `LASTS_S` is
over. Only digests of the session's token and of the key are kept.
"""

import hashlib
import ipaddress
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiohttp import web

from berth.keys import KeyRing
from berth.settings import Addresses

COOKIE = "berth_session"
COOKIE_PATH = "/api/v1"
LASTS_S = 12 * 60 * 60

Origin = tuple[str, str, int]
"""Scheme, host and port."""


@dataclass(frozen=True)
class _Session:
    ends: float
    still_counts: Callable[[], bool]
    name: str | None
    """Who signed in with the provider. None with the admin key, which names nobody."""


class Sessions:
    def __init__(
        self, addresses: Addresses, keys: KeyRing, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._addresses = (addresses,)
        self._keys = keys
        self._clock = clock
        self._open: dict[bytes, _Session] = {}
        """By digest of the token."""

    def use(self, *addresses: Addresses) -> None:
        """Go by these: each says for itself which pages are Berth's own. They are more than one
        while new ones are on trial."""
        self._addresses = addresses

    @property
    def ui(self) -> bool:
        """Whether there is a web UI. Without one there are no sessions."""
        return any(one.ui for one in self._addresses)

    def sign_in(self, request: web.Request, response: web.Response) -> bool:
        """False when the request does not hold an admin key itself; a session is not enough."""
        key = self._keys.admin_key(request.headers.get("Authorization"))
        if key is None:
            return False
        is_https = request.headers.get("Origin", "").lower().startswith("https:")
        self.begin(response, lambda: self._keys.is_admin(key), None, is_https=is_https)
        return True

    def begin(
        self,
        response: web.Response,
        still_counts: Callable[[], bool],
        name: str | None,
        *,
        is_https: bool,
    ) -> None:
        now = self._clock()
        self._open = {token: one for token, one in self._open.items() if one.ends > now}
        token = secrets.token_urlsafe(32)
        self._open[_digest(token)] = _Session(now + LASTS_S, still_counts, name)
        response.set_cookie(
            COOKIE,
            token,
            max_age=LASTS_S,
            path=COOKIE_PATH,
            httponly=True,
            samesite="Strict",
            secure=is_https,
        )

    def sign_out(self, request: web.Request, response: web.Response) -> None:
        self._open.pop(_digest(request.cookies.get(COOKIE, "")), None)
        response.del_cookie(COOKIE, path=COOKIE_PATH)

    def allows(self, request: web.Request) -> bool:
        return self._of(request) is not None

    def name(self, request: web.Request) -> str | None:
        """Of who has signed in, if the provider said it."""
        session = self._of(request)
        return session.name if session is not None else None

    def _of(self, request: web.Request) -> _Session | None:
        session = self._open.get(_digest(request.cookies.get(COOKIE, "")))
        if session is None or not self.ui or self._clock() >= session.ends:
            return None
        return session if session.still_counts() else None

    def from_own_page(self, request: web.Request) -> bool:
        """The cross-site check, for a request that changes something.

        Browsers always say in `Origin` which page sends such a request. `SameSite` is not enough:
        another service under the same domain counts as the same site.
        """
        return any(self.is_own_page_of(one, request) for one in self._addresses)

    @staticmethod
    def is_own_page_of(
        addresses: Addresses, request: web.Request, origin: str | None = None
    ) -> bool:
        """Whether the page that sends this is Berth's own, with these addresses. `origin` is where
        the page is when the browser does not say it, as on the way back from the provider."""
        sent = _origin(origin if origin is not None else request.headers.get("Origin", ""))
        return addresses.ui and sent is not None and sent == _own_origin(addresses, request)


def _own_origin(addresses: Addresses, request: web.Request) -> Origin | None:
    """Where the browser has the UI open: `public_url`, else what the request says."""
    if addresses.public_url is not None:
        return _origin(addresses.public_url)
    scheme, host = "http", request.host
    if _is_trusted(addresses, request.remote):
        if _last(request, "X-Forwarded-Proto").lower() == "https":
            scheme = "https"
        host = _last(request, "X-Forwarded-Host") or host
    return _origin(f"{scheme}://{host}")


def _is_trusted(addresses: Addresses, peer: str | None) -> bool:
    try:
        address = ipaddress.ip_address(peer or "")
    except ValueError:
        return False
    return any(address in network for network in addresses.trusted_proxies)


def _last(request: web.Request, name: str) -> str:
    """The value the nearest proxy gave. Earlier ones may come from the client."""
    return ",".join(request.headers.getall(name, [])).rpartition(",")[2].strip()


def _origin(text: str) -> Origin | None:
    try:
        url = urlsplit(text)
        port = url.port
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not url.hostname or url.path or url.query:
        return None
    return url.scheme, url.hostname, port or (443 if url.scheme == "https" else 80)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()
