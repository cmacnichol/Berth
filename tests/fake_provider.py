"""A sign-in provider with OpenID Connect, as far as Berth uses one."""

import base64
import hashlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from aiohttp import web

CLIENT, SECRET = "berth", "client-secret-of-berth"


def token(claims: dict[str, Any]) -> str:
    def part(data: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2lnbmF0dXJl"


class FakeProvider:
    def __init__(self, port: int = 0) -> None:
        self.port = port
        self.issuer = f"http://127.0.0.1:{port}/realm"
        self.groups: Any = ["operators"]
        self.in_userinfo = False
        self.claims: dict[str, Any] = {}
        """In place of the right ones."""
        self.discovery: dict[str, Any] = {}
        self.basic = False
        self.status = 200
        self.asked: list[str] = []
        self._codes: dict[str, dict[str, str]] = {}

    @asynccontextmanager
    async def running(self) -> AsyncIterator["FakeProvider"]:
        app = web.Application()
        app.router.add_get("/realm/.well-known/openid-configuration", self._discovery)
        app.router.add_get("/authorize", self._authorize)
        app.router.add_post("/token", self._token)
        app.router.add_get("/userinfo", self._userinfo)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        self.port = runner.addresses[0][1]
        self.issuer = f"http://127.0.0.1:{self.port}/realm"
        try:
            yield self
        finally:
            await runner.cleanup()

    def sign_in(self, url: str) -> dict[str, str]:
        """What the browser is sent back with once somebody has signed in at `url`."""
        parts = urlsplit(url)
        assert parts.path == "/authorize"
        asked = {name: one for name, [one] in parse_qs(parts.query).items()}
        assert (asked["response_type"], asked["client_id"]) == ("code", CLIENT)
        assert asked["code_challenge_method"] == "S256"
        code = f"code-{len(self._codes)}"
        self._codes[code] = asked
        return {"code": code, "state": asked["state"], "session_state": "x"}

    async def _authorize(self, request: web.Request) -> web.Response:
        """For a real browser: it is signed in at once, and nobody is asked."""
        given = self.sign_in(str(request.url))
        raise web.HTTPFound(f"{request.query['redirect_uri']}?{urlencode(given)}")

    async def _discovery(self, request: web.Request) -> web.Response:
        self.asked.append("discovery")
        base = f"http://127.0.0.1:{self.port}"
        methods = ["client_secret_basic"] if self.basic else ["client_secret_post"]
        found = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "userinfo_endpoint": f"{base}/userinfo",
            "token_endpoint_auth_methods_supported": methods,
        }
        return web.json_response(found | self.discovery, status=self.status)

    async def _token(self, request: web.Request) -> web.Response:
        self.asked.append("token")
        form = await request.post()
        if self.basic:
            sent = base64.b64decode(request.headers["Authorization"].split()[1]).decode()
            client, secret = (unquote_plus(one) for one in sent.split(":"))
        else:
            client, secret = form["client_id"], form["client_secret"]
        asked = self._codes.pop(str(form["code"]), None)
        proof = hashlib.sha256(str(form["code_verifier"]).encode()).digest()
        if (
            asked is None
            or (client, secret) != (CLIENT, SECRET)
            or form["redirect_uri"] != asked["redirect_uri"]
            or base64.urlsafe_b64encode(proof).rstrip(b"=").decode() != asked["code_challenge"]
        ):
            return web.json_response({"error": "invalid_grant"}, status=400)
        claims = {
            "iss": self.issuer,
            "aud": CLIENT,
            "exp": time.time() + 60,
            "sub": "4711",
            "nonce": asked["nonce"],
            "preferred_username": "robin",
        }
        if not self.in_userinfo:
            claims["groups"] = self.groups
        claims |= self.claims
        return web.json_response({"id_token": token(claims), "access_token": "access-token"})

    async def _userinfo(self, request: web.Request) -> web.Response:
        self.asked.append("userinfo")
        assert request.headers["Authorization"] == "Bearer access-token"
        return web.json_response({"sub": "4711", "groups": self.groups})
