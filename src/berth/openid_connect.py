"""Signing people in with an OpenID Connect provider: what Berth says to it, and what it makes of
the answer. See docs/design.md, "Signing in with OpenID Connect".

Berth is the provider's client itself, with the authorization code flow and PKCE. What a sign-in
under way needs is in a cookie of the browser that began it, signed with a key made at the start, so
nobody can fill Berth's memory with sign-ins that never end.

No message or log line holds a code, a token or the client's secret.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote_plus, urlencode

import aiohttp

from berth.host_config import OpenIdConnect, provider_url

log = logging.getLogger(__name__)

CALLBACK_PATH = "/api/v1/session/openid-connect"
FLOW_S = 600
"""How long somebody may take at the provider."""
_ANSWER_S = 10
_DISCOVERY_S = 3600
_LEEWAY_S = 60
"""How far the clocks of the two hosts may be apart."""
_MAX_ANSWER = 1_000_000
_PAGE = re.compile(r"/[\x21-\x7e]{0,500}")
_FIRST_PAGE = "/state"
_CODE = re.compile(r"[a-z_]{1,40}")


class SignInFailed(Exception):
    """`reason` is a word that the web UI has a text for (`ui/app.js`)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Flow:
    """One sign-in under way."""

    origin: str
    """The address that the UI is opened at, such as `https://berth.example.lan`."""
    page: str
    """What to go back to: the part of the address after `#`."""
    state: str
    nonce: str
    verifier: str
    ends: float


class Provider:
    def __init__(
        self,
        settings: Callable[[], OpenIdConnect | None],
        secret: Callable[[], str | None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._secret = secret
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._discovered: tuple[OpenIdConnect, float, dict[str, Any]] | None = None

    @property
    def is_ready(self) -> bool:
        """Whether there is all that a sign-in needs."""
        return self._settings() is not None and self._secret() is not None

    async def begin(self, origin: str, page: object) -> tuple[str, str]:
        """Where the browser has to go, and the cookie for it. Raises SignInFailed."""
        settings, _ = self._in_use()
        endpoint = (await self._discovery(settings))["authorization_endpoint"]
        flow = Flow(
            origin=origin,
            page=page if isinstance(page, str) and _PAGE.fullmatch(page) else _FIRST_PAGE,
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            verifier=secrets.token_urlsafe(48),
            ends=self._clock() + FLOW_S,
        )
        asked = {
            "response_type": "code",
            "client_id": settings.client_id,
            "redirect_uri": origin + CALLBACK_PATH,
            "scope": " ".join(settings.scopes),
            "state": flow.state,
            "nonce": flow.nonce,
            "code_challenge": _base64(hashlib.sha256(flow.verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode(asked)}", self._sealed(flow)

    def flow(self, cookie: str) -> Flow | None:
        """The sign-in that this browser began, unless it took too long."""
        body, _, seal = cookie.partition(".")
        if not hmac.compare_digest(self._seal(body).encode(), seal.encode("utf-8", "replace")):
            return None
        flow = Flow(**json.loads(_from_base64(body)))
        return flow if self._clock() < flow.ends else None

    async def finish(self, flow: Flow, answer: Mapping[str, str]) -> str:
        """The name of who has signed in, if they may. `answer` is what the provider sent the
        browser back with. Raises SignInFailed."""
        if not hmac.compare_digest(answer.get("state", "").encode(), flow.state.encode()):
            raise SignInFailed("not_begun_here")
        code = answer.get("code")
        if not code:
            why = answer.get("error", "")
            said = why if _CODE.fullmatch(why) else "something else than a code"
            log.warning("nobody signed in: the provider answered %s", said)
            raise SignInFailed("not_signed_in")
        settings, secret = self._in_use()
        provider = await self._discovery(settings)
        tokens = await self._tokens(settings, secret, provider, flow, code)
        claims = self._claims(settings, provider, tokens.get("id_token"), flow.nonce)
        names = (claims.get(one) for one in ("preferred_username", "email", "name", "sub"))
        name = str(next(one for one in names if one))[:100]
        if settings.allowed_group not in await self._groups(settings, provider, tokens, claims):
            log.warning("%r did not sign in: not in the group that may", name)
            raise SignInFailed("not_in_the_group")
        if (settings, secret) != (self._settings(), self._secret()):
            raise SignInFailed("not_begun_here")  # they have changed meanwhile
        log.info("%r signed in with OpenID Connect", name)
        return name

    def _in_use(self) -> tuple[OpenIdConnect, str]:
        settings, secret = self._settings(), self._secret()
        if settings is None or secret is None:
            raise SignInFailed("not_set_up")
        return settings, secret

    # The cookie.

    def _sealed(self, flow: Flow) -> str:
        body = _base64(json.dumps(asdict(flow)).encode())
        return f"{body}.{self._seal(body)}"

    def _seal(self, body: str) -> str:
        return hmac.new(self._key, body.encode("utf-8", "replace"), hashlib.sha256).hexdigest()

    # The provider.

    async def _discovery(self, settings: OpenIdConnect) -> dict[str, Any]:
        now = self._clock()
        if self._discovered is not None:
            read_for, at, found = self._discovered
            if read_for == settings and 0 <= now - at < _DISCOVERY_S:
                return found
        issuer = settings.issuer.rstrip("/")
        found = await self._ask("GET", f"{issuer}/.well-known/openid-configuration", "discovery")
        if str(found.get("issuer")).rstrip("/") != issuer:
            log.warning("OpenID Connect: the provider calls itself another issuer than the setting")
            raise SignInFailed("provider_unusable")
        for name in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            if name == "userinfo_endpoint" and name not in found:
                continue
            try:
                provider_url(found.get(name))
            except ValueError:
                log.warning("OpenID Connect: the provider's %s is no https address", name)
                raise SignInFailed("provider_unusable") from None
        self._discovered = settings, now, found
        return found

    async def _tokens(
        self,
        settings: OpenIdConnect,
        secret: str,
        provider: Mapping[str, Any],
        flow: Flow,
        code: str,
    ) -> dict[str, Any]:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": flow.origin + CALLBACK_PATH,
            "code_verifier": flow.verifier,
            "client_id": settings.client_id,
        }
        headers = {}
        if "client_secret_post" in (provider.get("token_endpoint_auth_methods_supported") or ()):
            form["client_secret"] = secret
        else:  # which every provider takes that does not say what it takes
            both = f"{quote_plus(settings.client_id)}:{quote_plus(secret)}"
            headers["Authorization"] = f"Basic {base64.b64encode(both.encode()).decode()}"
        return await self._ask("POST", provider["token_endpoint"], "token", form, headers)

    def _claims(
        self, settings: OpenIdConnect, provider: Mapping[str, Any], token: object, nonce: str
    ) -> dict[str, Any]:
        """What the ID token says. Its signature is not looked at: it came from the provider itself,
        over TLS, which OpenID Connect Core 1.0 allows for in 3.1.3.7, 6."""
        try:
            claims = json.loads(_from_base64(str(token).split(".")[1]))
            audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
            wrong = {
                "is of another issuer": claims["iss"] != provider["issuer"],
                "is for another client": settings.client_id not in audience
                or claims.get("azp", settings.client_id) != settings.client_id,
                "is over": claims["exp"] <= self._clock() - _LEEWAY_S,
                "is of another sign-in": not hmac.compare_digest(
                    str(claims["nonce"]).encode(), nonce.encode()
                ),
                "names nobody": not isinstance(claims["sub"], str) or not claims["sub"],
            }
        except (IndexError, KeyError, TypeError, ValueError):
            wrong = {"cannot be read, or lacks something": True}
        for why, is_so in wrong.items():
            if is_so:
                log.warning("OpenID Connect: the provider's ID token %s", why)
                raise SignInFailed("provider_unusable")
        return claims

    async def _groups(
        self,
        settings: OpenIdConnect,
        provider: Mapping[str, Any],
        tokens: Mapping[str, Any],
        claims: Mapping[str, Any],
    ) -> list[Any]:
        """Providers differ in where they say them: in the ID token or at the userinfo endpoint."""
        endpoint, access = provider.get("userinfo_endpoint"), tokens.get("access_token")
        if settings.groups_claim not in claims and endpoint and isinstance(access, str):
            headers = {"Authorization": f"Bearer {access}"}
            more = await self._ask("GET", endpoint, "userinfo", headers=headers)
            if more.get("sub") == claims["sub"]:  # else it is about somebody else
                claims = more
        groups = claims.get(settings.groups_claim)
        if groups is None:
            log.warning("OpenID Connect: the provider says nothing about groups")
        return groups if isinstance(groups, list) else [groups]

    async def _ask(
        self,
        method: str,
        url: str,
        what: str,
        form: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """`what` is for the log: an address may be the user's own business."""
        limit = aiohttp.ClientTimeout(total=_ANSWER_S)
        try:
            async with (
                aiohttp.ClientSession(timeout=limit, cookie_jar=aiohttp.DummyCookieJar()) as asking,
                asking.request(
                    method,
                    url,
                    data=form,
                    headers={"Accept": "application/json", **(headers or {})},
                    allow_redirects=False,
                ) as answer,
            ):
                if answer.status != 200:
                    log.warning("OpenID Connect: %s answered %d", what, answer.status)
                    raise SignInFailed("provider_refuses")
                body = b""
                async for part in answer.content.iter_any():
                    body += part
                    if len(body) > _MAX_ANSWER:
                        raise ValueError("too long")
            said = json.loads(body)
            if not isinstance(said, dict):
                raise ValueError("no object")
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            # The kind of error only: its text may hold the address with what was sent.
            log.warning("OpenID Connect: %s did not answer (%s)", what, type(error).__name__)
            raise SignInFailed("provider_away") from None
        except ValueError:
            log.warning("OpenID Connect: the answer of %s is not usable JSON", what)
            raise SignInFailed("provider_unusable") from None
        return said


def _base64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _from_base64(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error:
        raise ValueError("not base64") from None
