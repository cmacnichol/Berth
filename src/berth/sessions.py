"""Browser sessions for the web UI: signing in with the admin key, and the cross-site check.

A session lasts until the user signs out, its key is taken back, Berth restarts or `LASTS_S` is
over. Only digests of the session's token and key are kept.
"""

import hashlib
import ipaddress
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from aiohttp import web

from berth.host_config import HostConfig
from berth.keys import KeyRing

COOKIE = "berth_session"
COOKIE_PATH = "/api/v1"
LASTS_S = 12 * 60 * 60

Origin = tuple[str, str, int]
"""Scheme, host and port."""


class Sessions:
    def __init__(
        self, config: HostConfig, keys: KeyRing, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._public = _origin(config.public_url) if config.public_url is not None else None
        self._proxies = config.trusted_proxies
        self._keys = keys
        self._clock = clock
        self._open: dict[bytes, tuple[bytes, float]] = {}
        """By digest of the token: the digest of the admin key, and when the session ends."""

    def sign_in(self, request: web.Request, response: web.Response) -> bool:
        """False when the request does not hold an admin key itself; a session is not enough."""
        key = self._keys.admin_key(request.headers.get("Authorization"))
        if key is None:
            return False
        now = self._clock()
        self._open = {token: one for token, one in self._open.items() if one[1] > now}
        token = secrets.token_urlsafe(32)
        self._open[_digest(token)] = key, now + LASTS_S
        own = self._own_origin(request)
        response.set_cookie(
            COOKIE,
            token,
            max_age=LASTS_S,
            path=COOKIE_PATH,
            httponly=True,
            samesite="Strict",
            secure=own is not None and own[0] == "https",
        )
        return True

    def sign_out(self, request: web.Request, response: web.Response) -> None:
        self._open.pop(_digest(request.cookies.get(COOKIE, "")), None)
        response.del_cookie(COOKIE, path=COOKIE_PATH)

    def allows(self, request: web.Request) -> bool:
        key, ends = self._open.get(_digest(request.cookies.get(COOKIE, "")), (b"", 0.0))
        return self._clock() < ends and self._keys.is_admin(key)

    def from_own_page(self, request: web.Request) -> bool:
        """The cross-site check, for a request that changes something.

        Browsers always say in `Origin` which page sends such a request. `SameSite` is not enough:
        another service under the same domain counts as the same site.
        """
        sent = _origin(request.headers.get("Origin", ""))
        return sent is not None and sent == self._own_origin(request)

    def _own_origin(self, request: web.Request) -> Origin | None:
        """Where the browser has the UI open: `public_url`, else what the request says."""
        if self._public is not None:
            return self._public
        scheme, host = "http", request.host
        if self._is_trusted(request.remote):
            if _last(request, "X-Forwarded-Proto").lower() == "https":
                scheme = "https"
            host = _last(request, "X-Forwarded-Host") or host
        return _origin(f"{scheme}://{host}")

    def _is_trusted(self, peer: str | None) -> bool:
        try:
            address = ipaddress.ip_address(peer or "")
        except ValueError:
            return False
        return any(address in network for network in self._proxies)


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
