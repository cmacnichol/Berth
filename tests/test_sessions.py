"""Signing a browser in with the admin key, and what a session is good for."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie

import pytest
from conftest import Files
from fake_engine import FakeEngine, read_head
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Door, door, echo

from berth import keys as keys_module
from berth import sessions as sessions_module

SESSION = "/api/v1/session"
ENTRIES = "/api/v1/entries"
EDIT = "/api/v1/workloads/new?version=x"
"""A session that is accepted gets as far as being told that the version is stale."""


class Browser:
    def __init__(self, berth: Door, origin: str | None = None, **headers: str) -> None:
        self.berth = berth
        self.headers = {name.replace("_", "-"): value for name, value in headers.items()}
        self.origin = origin or f"http://127.0.0.1:{berth.port}"
        self.cookie = ""

    async def call(self, method: str, path: str, **headers: str) -> tuple[int, str | None]:
        sent = self.headers | {"Origin": self.origin, "Cookie": self.cookie} | headers
        body = b'{"alias":"coder"}'
        answer = await self.berth.call(method, path, body, {k: v for k, v in sent.items() if v})
        if "Set-Cookie" in answer.headers:
            self.set_cookie = answer.headers["Set-Cookie"]
            self.cookie = self.set_cookie.partition(";")[0]
        return answer.status, answer.data["error"]["code"] if "error" in answer.data else None

    async def sign_in(self, **headers: str) -> int:
        return (await self.call("POST", SESSION, **(OPERATOR | headers)))[0]


@asynccontextmanager
async def opened(files: Files) -> AsyncIterator[Door]:
    async with door(files, FakeEngine(echo)) as berth:
        yield berth


@run_async
async def test_a_session_opens_the_management_api_until_signing_out(files: Files) -> None:
    async with opened(files) as berth:
        browser = Browser(berth)
        assert await browser.call("GET", ENTRIES) == (401, "invalid_api_key")
        assert await browser.sign_in() == 200
        [cookie] = SimpleCookie(browser.set_cookie).values()
        assert cookie["httponly"] and cookie["samesite"] == "Strict" and not cookie["secure"]
        assert cookie["path"] == "/api/v1"
        assert "admin-key" not in browser.set_cookie

        assert await browser.call("GET", ENTRIES) == (200, None)
        assert await browser.call("PUT", EDIT) == (409, "stale_version")
        assert await browser.call("POST", "/api/v1/loads") == (400, "invalid_body")  # no `model`
        # A proxy that has its own sign-in sends that along.
        assert (await browser.call("GET", ENTRIES, Authorization="Basic eDp5"))[0] == 200
        # It opens nothing of the clients', and does not repair a wrong key.
        assert await browser.call("POST", CHAT) == (401, "invalid_api_key")
        assert (await browser.call("GET", ENTRIES, **USER))[0] == 401
        assert (await browser.call("POST", SESSION))[0] == 401

        kept = browser.cookie
        assert await browser.call("DELETE", SESSION) == (200, None)
        browser.cookie = kept
        assert (await browser.call("GET", ENTRIES))[0] == 401


@run_async
async def test_only_the_admin_key_signs_in(files: Files) -> None:
    async with opened(files) as berth:
        browser = Browser(berth)
        for headers in (USER, {"Authorization": "Bearer guess"}, {"Authorization": ""}):
            assert await browser.sign_in(**headers) == 401
        assert not browser.cookie
        for cookie in ("berth_session=", "berth_session=guess", "other=1"):
            assert (await browser.call("GET", ENTRIES, Cookie=cookie))[0] == 401


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "http://evil.example.lan",
        "http://127.0.0.1",
        "http://127.0.0.1:1",
        "https://127.0.0.1:{port}",
        "http://127.0.0.1:{port}.example.lan",
        "http://127.0.0.1:port",
    ],
)
@run_async
async def test_a_request_from_another_page_changes_nothing(files: Files, origin: str) -> None:
    async with opened(files) as berth:
        browser = Browser(berth)
        assert await browser.sign_in() == 200
        origin = origin.replace("{port}", str(berth.port))
        load, stop = "/api/v1/loads/x/unload", "/api/v1/requests/x/stop"
        for method, path in (
            *(("PUT", EDIT), ("DELETE", EDIT), ("POST", load), ("POST", "/api/v1/loads")),
            *(("POST", "/api/v1/import?version=x"), ("DELETE", SESSION), ("POST", stop)),
            ("POST", "/api/v1/measurements"),
            *(("POST", "/api/v1/reservation"), ("DELETE", "/api/v1/reservation")),
        ):
            assert await browser.call(method, path, Origin=origin) == (403, "cross_site")
        assert await browser.sign_in(Origin=origin) == 403
        assert (await browser.call("GET", ENTRIES))[0] == 200  # still signed in
        # A program with the key is no browser, and says nothing about pages.
        assert (await berth.call("PUT", EDIT, b'{"alias":"coder"}', OPERATOR)).status == 409


@run_async
async def test_forwarded_headers_from_an_untrusted_address_are_ignored(files: Files) -> None:
    files.host["trusted_proxies"] = ["192.0.2.30"]
    async with opened(files) as berth:
        claims = {"X_Forwarded_Proto": "https", "X_Forwarded_Host": "berth.example.lan"}
        claiming = Browser(berth, "https://berth.example.lan", **claims)
        assert await claiming.sign_in() == 403
        browser = Browser(berth, **claims)
        assert await browser.sign_in() == 200
        assert "Secure" not in browser.set_cookie
        assert await browser.call("PUT", EDIT) == (409, "stale_version")
        assert await browser.call("PUT", EDIT, Origin="https://berth.example.lan") == (
            403,
            "cross_site",
        )


@run_async
async def test_a_trusted_proxy_says_where_the_browser_is(files: Files) -> None:
    files.host["trusted_proxies"] = ["127.0.0.0/8"]
    async with opened(files) as berth:
        browser = Browser(
            berth,
            "https://berth.example.lan",
            X_Forwarded_Proto="https",
            # The client sent the first one; the proxy added its own.
            X_Forwarded_Host="evil.example.lan, berth.example.lan",
        )
        assert await browser.sign_in() == 200
        assert "Secure" in browser.set_cookie
        assert await browser.call("PUT", EDIT) == (409, "stale_version")
        assert (await browser.call("PUT", EDIT, Origin="https://evil.example.lan"))[0] == 403
        assert (await browser.call("PUT", EDIT, Origin="http://berth.example.lan"))[0] == 403


@run_async
async def test_with_a_public_url_only_that_page_counts(files: Files) -> None:
    files.host["public_url"] = "https://Berth.example.lan:443"
    async with opened(files) as berth:
        browser = Browser(berth, "https://berth.example.lan")
        assert await browser.sign_in() == 200
        assert "Secure" in browser.set_cookie
        assert await browser.call("PUT", EDIT) == (409, "stale_version")
        assert await Browser(berth).sign_in() == 403


@run_async
async def test_a_session_ends_with_its_key_and_with_time(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keys_module, "RECHECK_S", 0)
    async with opened(files) as berth:
        browser = Browser(berth)
        await browser.sign_in()
        (files.root / "admin.key").write_text("second-key\n")
        assert (await browser.call("GET", ENTRIES))[0] == 401

        monkeypatch.setattr(sessions_module, "LASTS_S", 0.1)
        assert await browser.sign_in(Authorization="Bearer second-key") == 200
        assert (await browser.call("GET", ENTRIES))[0] == 200
        await asyncio.sleep(0.15)
        assert (await browser.call("GET", ENTRIES))[0] == 401


@run_async
async def test_without_the_ui_there_are_no_sessions(files: Files) -> None:
    files.host["ui"] = False
    async with opened(files) as berth:
        assert await Browser(berth).sign_in() == 404
        assert (await berth.call("GET", ENTRIES, headers=OPERATOR)).status == 200


@run_async
async def test_answers_are_not_kept_and_no_other_page_may_read_them(files: Files) -> None:
    async with opened(files) as berth:
        answer = await berth.call("GET", ENTRIES, headers=OPERATOR)
        assert answer.headers["Cache-Control"] == "no-store"
        reader, writer = await asyncio.open_connection("127.0.0.1", berth.port)
        writer.write(
            f"OPTIONS {ENTRIES} HTTP/1.1\r\nHost: a\r\nOrigin: http://evil.example.lan\r\n"
            "Access-Control-Request-Method: PUT\r\n\r\n".encode()
        )
        line, headers = await read_head(reader)
        writer.close()
        assert "200" not in line and not any(name.startswith("access-control") for name in headers)
