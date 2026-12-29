"""Signing in to the web UI with OpenID Connect."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from conftest import Files
from fake_engine import FakeEngine
from fake_provider import CLIENT, SECRET, FakeProvider
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Door, door, echo

from berth import openid_connect
from berth import sessions as sessions_module
from berth.key_store import FILE_NAME
from berth.openid_connect import CALLBACK_PATH
from berth.problems import ConfigError

SESSION = "/api/v1/session"
ENTRIES = "/api/v1/entries"


class Browser:
    """Keeps cookies as a browser does, and sends none that is Strict on the way back from the
    provider."""

    def __init__(self, berth: Door, origin: str = "") -> None:
        self.berth = berth
        self.origin = origin or f"http://127.0.0.1:{berth.port}"
        self.cookies: dict[str, Any] = {}

    async def call(self, method: str, path: str, *, back: bool = False, **headers: str) -> Any:
        sent = [
            f"{name}={one.value}"
            for name, one in self.cookies.items()
            if path.startswith(one["path"]) and not (back and one["samesite"] == "Strict")
        ]
        if not back:
            headers = {"Origin": self.origin, **headers}
        if sent:
            headers["Cookie"] = "; ".join(sent)
        url = f"http://127.0.0.1:{self.berth.port}{path}"
        async with self.berth.session.request(
            method, url, headers=headers, allow_redirects=False
        ) as answer:
            for line in answer.headers.getall("Set-Cookie", []):
                for name, one in SimpleCookie(line).items():
                    self.cookies.pop(name, None)
                    if one["max-age"] != "0":
                        self.cookies[name] = one
            if path.startswith("/api/"):
                assert answer.headers["Cache-Control"] == "no-store"
            if answer.status == 303:
                return answer.status, answer.headers["Location"]
            return answer.status, await answer.json()

    async def begin(self, page: str = "/models") -> str:
        query = urlencode({"page": page})
        status, answer = await self.call("POST", f"{SESSION}/openid-connect?{query}")
        assert status == 200
        return answer["url"]

    async def come_back(self, given: dict[str, str]) -> str:
        status, where = await self.call("GET", f"{CALLBACK_PATH}?{urlencode(given)}", back=True)
        assert status == 303
        return where

    async def sign_in(self, provider: FakeProvider, page: str = "/models") -> str:
        return await self.come_back(provider.sign_in(await self.begin(page)))

    async def is_in(self) -> bool:
        return (await self.call("GET", ENTRIES))[0] == 200


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@asynccontextmanager
async def opened(
    files: Files, provider: FakeProvider, secret: str | None = SECRET, **more: Any
) -> AsyncIterator[Door]:
    async with provider.running():
        files.host["openid_connect"] = {
            "issuer": provider.issuer,
            "client_id": CLIENT,
            "allowed_group": "operators",
            **more,
        }
        async with door(files, FakeEngine(echo)) as berth:
            if secret is not None:
                await set_secret(berth, secret)
            yield berth


async def set_secret(berth: Door, secret: str | None) -> Any:
    version = (await berth.call("GET", "/api/v1/keys", headers=OPERATOR)).data["version"]
    path = f"/api/v1/keys/openid-connect?version={version}"
    if secret is None:
        return await berth.call("DELETE", path, headers=OPERATOR)
    return await berth.call("PUT", path, json.dumps({"key": secret}).encode(), OPERATOR)


@pytest.mark.parametrize("basic", [True, False])
@pytest.mark.parametrize("in_userinfo", [True, False])
@run_async
async def test_a_member_of_the_group_can_do_what_the_admin_key_allows(
    files: Files, provider: FakeProvider, basic: bool, in_userinfo: bool
) -> None:
    provider.basic, provider.in_userinfo = basic, in_userinfo
    async with opened(files, provider) as berth:
        browser = Browser(berth)
        before = {"signed_in": False, "name": None, "openid_connect": True}
        assert await browser.call("GET", SESSION) == (200, before)
        url = await browser.begin("/models/edit/some%20model")
        asked = parse_qs(urlsplit(url).query)
        assert asked["redirect_uri"] == [f"{browser.origin}{CALLBACK_PATH}"]
        assert asked["scope"] == ["openid profile"]
        flow = browser.cookies["berth_signing_in"]
        assert flow["httponly"] and flow["samesite"] == "Lax" and flow["path"] == CALLBACK_PATH
        assert not await browser.is_in()

        assert await browser.come_back(provider.sign_in(url)) == "/#/models/edit/some%20model"
        assert [*browser.cookies] == ["berth_session"]
        cookie = browser.cookies["berth_session"]
        assert cookie["httponly"] and cookie["samesite"] == "Strict"
        assert await browser.is_in()
        after = {"signed_in": True, "name": "robin", "openid_connect": True}
        assert await browser.call("GET", SESSION) == (200, after)
        assert (await browser.call("PUT", "/api/v1/workloads/new?version=x"))[0] == 400
        # Not what is the clients'.
        assert (await browser.call("POST", CHAT))[0] == 401
        # And another page cannot use it.
        status, answer = await browser.call("POST", "/api/v1/loads", Origin="https://x.example")
        assert (status, answer["error"]["code"]) == (403, "cross_site")

        assert (await browser.call("DELETE", SESSION))[0] == 200
        assert not await browser.is_in()


@pytest.mark.parametrize("groups", [[], ["guests"], ["Operators"], "guests", None, [None], 7])
@run_async
async def test_nobody_else_can_sign_in(
    files: Files, provider: FakeProvider, groups: Any, caplog: pytest.LogCaptureFixture
) -> None:
    provider.groups = groups
    async with opened(files, provider) as berth:
        browser = Browser(berth)
        assert await browser.sign_in(provider) == "/#/sign-in/not_in_the_group"
        assert not browser.cookies
        assert not await browser.is_in()
    assert "'robin' did not sign in: not in the group" in caplog.text


@run_async
async def test_one_group_may_be_given_without_a_list(files: Files, provider: FakeProvider) -> None:
    provider.groups = "operators"
    async with opened(files, provider) as berth:
        assert await Browser(berth).sign_in(provider) == "/#/models"


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://other.example"},
        {"aud": "another"},
        {"aud": []},
        {"aud": [CLIENT, "another"], "azp": "another"},
        {"exp": 1},
        {"exp": "soon"},
        {"nonce": "of another sign-in"},
        {"nonce": None},
        {"sub": ""},
        {"sub": 7},
    ],
)
@run_async
async def test_a_token_that_is_not_for_this_sign_in_is_refused(
    files: Files, provider: FakeProvider, claims: dict[str, Any]
) -> None:
    provider.claims = claims
    async with opened(files, provider) as berth:
        browser = Browser(berth)
        assert await browser.sign_in(provider) == "/#/sign-in/provider_unusable"
        assert not await browser.is_in()


@run_async
async def test_only_the_browser_that_began_can_finish_and_only_once(
    files: Files, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    nothing = "/#/sign-in/not_begun_here"
    async with opened(files, provider) as berth:
        one, other = Browser(berth), Browser(berth)
        given = provider.sign_in(await one.begin())
        assert await other.come_back(given) == nothing
        await other.begin()
        assert await other.come_back(given) == nothing
        assert provider.asked.count("token") == 0

        sealed = one.cookies["berth_signing_in"]
        body, _, seal = sealed.value.partition(".")
        for bad in ("", ".", body, f"{body}.", f"{body[:-1]}A.{seal}", f"{body}.é"):
            sealed.set("berth_signing_in", bad, bad)
            assert await one.come_back(given) == nothing
            one.cookies["berth_signing_in"] = sealed

        browser = Browser(berth)
        given = provider.sign_in(await browser.begin())
        kept = dict(browser.cookies)
        assert await browser.come_back(given) == "/#/models"
        browser.cookies = kept
        assert await browser.come_back(given) == "/#/sign-in/provider_refuses"

        monkeypatch.setattr(openid_connect, "FLOW_S", -1)
        assert await Browser(berth).sign_in(provider) == nothing


@run_async
async def test_what_the_provider_says_instead_of_a_code(
    files: Files, provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    async with opened(files, provider) as berth:
        for said in ("access_denied", "\nfaked line"):
            browser = Browser(berth)
            state = provider.sign_in(await browser.begin())["state"]
            answer = {"error": said, "state": state}
            assert await browser.come_back(answer) == "/#/sign-in/not_signed_in"
    assert "the provider answered access_denied" in caplog.text
    assert "faked" not in caplog.text


@pytest.mark.parametrize("page", ["", "models", "//x\r\nSet-Cookie: a=b", "/" + "x" * 600, "/é"])
@run_async
async def test_a_page_that_is_none_of_the_uis_is_not_gone_to(
    files: Files, provider: FakeProvider, page: str
) -> None:
    async with opened(files, provider) as berth:
        assert await Browser(berth).sign_in(provider, page) == "/#/state"


@run_async
async def test_another_page_cannot_begin(files: Files, provider: FakeProvider) -> None:
    async with opened(files, provider) as berth:
        browser = Browser(berth, "https://x.example")
        status, answer = await browser.call("POST", f"{SESSION}/openid-connect")
        assert (status, answer["error"]["code"]) == (403, "cross_site")
        assert not provider.asked


@run_async
async def test_behind_a_proxy_with_https(files: Files, provider: FakeProvider) -> None:
    files.host["public_url"] = "https://berth.example.lan"
    async with opened(files, provider) as berth:
        browser = Browser(berth, "https://berth.example.lan")
        url = await browser.begin()
        assert browser.cookies["berth_signing_in"]["secure"]
        [redirect] = parse_qs(urlsplit(url).query)["redirect_uri"]
        assert redirect == f"https://berth.example.lan{CALLBACK_PATH}"
        assert await browser.come_back(provider.sign_in(url)) == "/#/models"
        assert browser.cookies["berth_session"]["secure"]


@pytest.mark.parametrize(
    ("discovery", "status", "reason"),
    [
        ({"issuer": "https://other.example"}, 200, "provider_unusable"),
        ({"token_endpoint": "http://192.0.2.30/token"}, 200, "provider_unusable"),
        ({"authorization_endpoint": "javascript:alert(1)"}, 200, "provider_unusable"),
        ({"authorization_endpoint": None}, 200, "provider_unusable"),
        ({"userinfo_endpoint": "ftp://x"}, 200, "provider_unusable"),
        ({}, 500, "provider_refuses"),
        ({"padding": "x" * 1_000_001}, 200, "provider_unusable"),
    ],
)
@run_async
async def test_a_provider_that_cannot_be_used(
    files: Files, provider: FakeProvider, discovery: dict[str, Any], status: int, reason: str
) -> None:
    provider.discovery, provider.status = discovery, status
    async with opened(files, provider) as berth:
        status, answer = await Browser(berth).call("POST", f"{SESSION}/openid-connect")
        assert (status, answer["error"]["code"]) == (502, reason)


@run_async
async def test_while_the_provider_is_down_the_admin_key_works(
    files: Files, provider: FakeProvider
) -> None:
    async with opened(files, provider) as berth:
        files.host["openid_connect"]["issuer"] = provider.issuer
        await provider_goes(provider, berth)
        browser = Browser(berth)
        status, answer = await browser.call("POST", f"{SESSION}/openid-connect")
        assert (status, answer["error"]["code"]) == (502, "provider_away")
        assert (await browser.call("POST", SESSION, **OPERATOR))[0] == 200
        assert await browser.is_in()
        assert (await browser.call("GET", SESSION))[1]["name"] is None
        answer = await berth.call("POST", CHAT, b'{"model": "coding"}', USER)
        assert answer.status == 200


async def provider_goes(provider: FakeProvider, berth: Door) -> None:
    """Point Berth at a port where nothing answers."""
    settings = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR)).data
    new = settings["settings"]
    new["openid_connect"]["issuer"] = "http://127.0.0.1:1/realm"
    path = f"/api/v1/settings?version={settings['version']}"
    answer = await berth.call("PUT", path, json.dumps(new).encode(), OPERATOR)
    assert answer.status == 200, answer.data


@run_async
async def test_a_session_ends_after_its_time_or_when_the_sign_in_changes(
    files: Files, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with opened(files, provider) as berth:
        browser = Browser(berth)
        await browser.sign_in(provider)
        assert await browser.is_in()
        # Another secret, none, and other settings.
        assert (await set_secret(berth, "another-secret-of-berth")).status == 200
        assert not await browser.is_in()
        await set_secret(berth, SECRET)
        browser = Browser(berth)
        await browser.sign_in(provider)
        await provider_goes(provider, berth)
        assert not await browser.is_in()

        monkeypatch.setattr(sessions_module, "LASTS_S", -1)
        await browser.call("POST", SESSION, **OPERATOR)
        assert not await browser.is_in()


@run_async
async def test_without_a_secret_or_settings_there_is_only_the_admin_key(
    files: Files, provider: FakeProvider
) -> None:
    async with opened(files, provider, secret=None) as berth:
        browser = Browser(berth)
        assert (await browser.call("GET", SESSION))[1]["openid_connect"] is False
        status, answer = await browser.call("POST", f"{SESSION}/openid-connect")
        assert (status, answer["error"]["code"]) == (502, "not_set_up")
        keys = (await berth.call("GET", "/api/v1/keys", headers=OPERATOR)).data
        assert "no client secret for OpenID Connect" in keys["problems"][0]
        await set_secret(berth, SECRET)
        keys = await berth.call("GET", "/api/v1/keys", headers=OPERATOR)
        assert keys.data["problems"] == [] and keys.data["openid_connect"]["set_at"]
        assert SECRET not in json.dumps(keys.data)
        assert (await set_secret(berth, None)).status == 200
        assert (await set_secret(berth, None)).status == 404
    del files.host["openid_connect"]
    async with door(files, FakeEngine(echo)) as berth:
        assert (await Browser(berth).call("GET", SESSION))[1]["openid_connect"] is False
        assert (await berth.call("GET", "/api/v1/keys", headers=OPERATOR)).data["problems"] == []


@run_async
async def test_without_the_ui_nothing_of_it_is_there(files: Files, provider: FakeProvider) -> None:
    files.host["ui"] = False
    async with opened(files, provider) as berth:
        for method, path in (
            ("GET", SESSION),
            ("POST", CALLBACK_PATH),
            ("GET", f"{CALLBACK_PATH}?code=x&state=x"),
        ):
            assert (await berth.call(method, path, headers={"X-None": "1"})).status == 401
            assert (await berth.call(method, path, headers=OPERATOR)).status == 404


@run_async
async def test_the_log_says_who_and_holds_no_secret(
    files: Files, provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with opened(files, provider) as berth:
        browser = Browser(berth)
        given = provider.sign_in(await browser.begin())
        cookies = [one.value for one in browser.cookies.values()]
        await browser.come_back(given)
        cookies += [one.value for one in browser.cookies.values()]
    ours = "".join(one.getMessage() for one in caplog.records if one.name.startswith("berth"))
    assert "'robin' signed in with OpenID Connect" in ours
    for secret in (SECRET, given["code"], given["state"], "access-token", *cookies):
        assert secret not in ours
    kept = json.loads((files.root / "data" / FILE_NAME).read_text())
    assert kept["openid_connect"]["key"] == SECRET


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"issuer": "http://login.example.lan"}, "issuer: must be an https URL"),
        ({"issuer": "https://a@login.example.lan"}, "issuer: must be an https URL"),
        ({"issuer": "https://login.example.lan/?a=b"}, "issuer: must be an https URL"),
        ({"issuer": "https://"}, "issuer: must be an https URL"),
        ({"allowed_group": ""}, "openid_connect.allowed_group"),
        ({"client_id": ""}, "openid_connect.client_id"),
        ({"scopes": ["profile"]}, "scopes: must have openid"),
        ({"scopes": ["openid", "a b"]}, "openid_connect.scopes"),
        ({"secret": "x"}, "openid_connect"),
    ],
)
def test_settings_that_are_refused(files: Files, change: dict[str, Any], reason: str) -> None:
    base = {"issuer": "https://login.example.lan", "client_id": "x", "allowed_group": "y"}
    files.host["openid_connect"] = base | change
    with pytest.raises(ConfigError) as stop:
        files.check()
    assert reason in str(stop.value)
