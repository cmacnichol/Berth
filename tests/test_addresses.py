"""Where clients and browsers find Berth: a change of it, which is on trial until somebody has come
that way, and a Berth that starts with no more than the admin key and its data folder."""

import asyncio
import json
import socket
import sys
from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

import aiohttp
import pytest
from aiohttp import web
from conftest import FAKE_PROGRAM, Files, reasons
from fake_engine import FakeEngine
from fake_provider import CLIENT, SECRET, FakeProvider
from serving import run_async
from test_front_door import door, echo
from test_launcher import free_ports
from test_management import Manager
from test_serve import CHAT, OPERATOR, USER, Berth
from test_serve import berth as processes  # noqa: F401  a fixture
from test_settings import keep, kept, of_the_host

from berth import client_side, settings
from berth.addresses import take
from berth.cli import main
from berth.entries import Entries
from berth.host_config import Address
from berth.keys import KeyRing
from berth.openid_connect import CALLBACK_PATH
from berth.resolve import check
from berth.sessions import Sessions

berth = processes


async def ask(
    berth: Berth, method: str, path: str, body: Any = None, port: int = 0, **headers: str
) -> tuple[int, Any]:
    return await berth.call(
        method, f"/api/v1/{path}", body, headers or OPERATOR, port or berth.port
    )


async def change(berth: Berth, port: int = 0, **new: Any) -> tuple[int, Any]:
    now = (await ask(berth, "GET", "settings", port=port))[1]
    path = f"settings?version={now['version']}"
    return await ask(berth, "PUT", path, now["settings"] | new, port)


async def sign_in(berth: Berth, port: int, origin: str = "", **more: str) -> int:
    origin = origin or f"http://127.0.0.1:{port}"
    return (await ask(berth, "POST", "session", port=port, **OPERATOR, Origin=origin, **more))[0]


async def answers(port: int) -> bool:
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.close()
    return True


async def until_over(berth: Berth, port: int = 0, *, may_be_closed: bool = False) -> Any:
    """`may_be_closed` is for going back to another address on the same port. The system does not
    give both at once, so for a moment nothing listens there."""
    async with asyncio.timeout(10):
        while True:
            try:
                now = (await ask(berth, "GET", "settings", port=port))[1]
                if not now["on_trial"]:
                    return now
            except aiohttp.ClientConnectionError:
                if not may_be_closed:
                    raise
            await asyncio.sleep(0.02)


@run_async
async def test_a_new_address_is_kept_once_somebody_signs_in_there(berth: Berth) -> None:
    old, new = berth.port, free_ports(1)
    async with berth.running():
        status, answer = await change(berth, listen=f"127.0.0.1:{new}", hold_s=50)
        assert status == 200
        assert answer["settings"]["listen"] == f"127.0.0.1:{new}"
        assert answer["on_trial"]["settings"] == ["listen"]
        assert answer["on_trial"]["before"]["listen"] == f"127.0.0.1:{old}"
        # Both answer, and a crash now would leave the old one. The rest of the edit is saved.
        assert (await berth.call("GET", "/v1/models", port=new))[0] == 200
        assert (await berth.call("GET", "/v1/models"))[0] == 200
        assert (kept(berth.files)["listen"], kept(berth.files)["hold_s"]) == (
            f"127.0.0.1:{old}",
            50,
        )

        assert await sign_in(berth, old) == 200  # which shows nothing
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"]
        assert await sign_in(berth, new) == 200
        after = (await ask(berth, "GET", "settings", port=new))[1]
        assert (after["on_trial"], after["version"]) == (None, answer["version"])
        assert not await answers(old)
    assert kept(berth.files)["listen"] == f"127.0.0.1:{new}"
    assert berth.files.check().config.listen == Address("127.0.0.1", new)


@run_async
async def test_a_new_address_that_nobody_uses_is_left(
    berth: Berth, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_side, "TRIAL_S", 0.6)
    new = free_ports(1)
    async with berth.running():
        assert (await change(berth, listen=f"127.0.0.1:{new}", hold_s=50))[0] == 200
        assert await answers(new)
        after = await until_over(berth)
        assert after["settings"]["listen"] == f"127.0.0.1:{berth.port}"
        assert after["settings"]["hold_s"] == 50  # the rest of the edit stays
        assert not await answers(new)
        assert (await change(berth, hold_s=60))[1]["on_trial"] is None


@pytest.mark.parametrize("kept_there", [True, False])
@run_async
async def test_a_wider_address_on_the_same_port_ends_no_answer(
    berth: Berth, monkeypatch: pytest.MonkeyPatch, kept_there: bool
) -> None:
    if not kept_there:
        monkeypatch.setattr(client_side, "TRIAL_S", 0.6)
    async with berth.running(), berth.stream() as answer:
        assert (await change(berth, listen=f"0.0.0.0:{berth.port}"))[0] == 200
        assert (await berth.call("GET", "/v1/models"))[0] == 200
        if kept_there:
            assert await sign_in(berth, berth.port) == 200
        after = await until_over(berth, may_be_closed=not kept_there)
        host = "0.0.0.0" if kept_there else "127.0.0.1"
        assert after["settings"]["listen"] == f"{host}:{berth.port}"
        assert (await berth.call("GET", "/v1/models"))[0] == 200
        assert b"[DONE]" in await answer.content.read()


@run_async
async def test_the_old_address_answers_again_when_the_next_trial_leaves_it_free(
    berth: Berth,
) -> None:
    async with berth.running():
        assert (await change(berth, listen=f"0.0.0.0:{berth.port}"))[0] == 200
        assert (await change(berth, listen=f"127.0.0.1:{free_ports(1)}"))[0] == 200
        assert (await berth.call("GET", "/v1/models"))[0] == 200


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has no 127.0.0.2")
@run_async
async def test_a_wider_address_that_is_not_saved_leaves_every_listener(files: Files) -> None:
    config = files.check().config
    kept_at = Address("127.0.0.1", free_ports(1))
    app = web.AppRunner(web.Application())
    await app.setup()
    first = config.model_copy(update={"listen": kept_at})
    sessions = Sessions(
        settings.Addresses.of(first), KeyRing(config.keys, "berth.yml", files.check().keys)
    )
    side = client_side.ClientSide(app, take(kept_at), first, sessions)

    async def never(_: int) -> None: ...

    await side.start(never)
    try:
        other = Address("127.0.0.2", kept_at.port)
        on_trial = replace(side.kept, listen=other)
        await side.prepare(on_trial)
        await side.change(on_trial)
        await side.prepare(replace(side.kept, listen=Address("0.0.0.0", kept_at.port)))
        await side.drop()
        for address in (kept_at, other):
            _, writer = await asyncio.open_connection(address.host, address.port)
            writer.close()
    finally:
        await side.stop()
        await app.cleanup()


@run_async
async def test_an_address_in_use_is_refused_and_the_old_one_goes_on(berth: Berth) -> None:
    with socket.create_server(("127.0.0.1", 0)) as other:
        async with berth.running():
            before = (await ask(berth, "GET", "settings"))[1]
            port = other.getsockname()[1]
            status, answer = await change(berth, listen=f"127.0.0.1:{port}", hold_s=50)
            assert (status, answer["error"]["code"]) == (422, "cannot_be_served")
            assert "listen: Berth cannot listen there" in answer["reasons"][0]
            status, answer = await change(berth, listen=f"203.0.113.7:{berth.port}")
            assert status == 422
            assert (await ask(berth, "GET", "settings"))[1] == before


@run_async
async def test_a_file_that_cannot_be_written_leaves_the_address(
    berth: Berth, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    new = free_ports(1)
    async with berth.running():
        with monkeypatch.context() as patched:
            patched.setattr(settings, "replace_file", full)
            assert (await change(berth, listen=f"0.0.0.0:{berth.port}"))[0] == 500
            assert (await change(berth, listen=f"127.0.0.1:{new}"))[0] == 500
        assert not await answers(new)
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"] is None

        assert (await change(berth, listen=f"127.0.0.1:{new}"))[0] == 200
        with monkeypatch.context() as patched:
            patched.setattr(settings, "replace_file", full)
            status, _ = await ask(berth, "POST", "settings/addresses/keep", port=new)
            assert status == 500
            assert await sign_in(berth, new) == 200
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"]


@run_async
async def test_the_old_address_is_not_given_away_during_the_trial(berth: Berth) -> None:
    async with berth.running():
        now = (await ask(berth, "GET", "settings"))[1]["settings"]
        engines = now["engines"]
        engines["llama"]["ports"] = f"{berth.port}-{berth.port}"
        new = f"127.0.0.1:{free_ports(1)}"
        status, answer = await change(berth, listen=new, engines=engines)
        assert status == 422
        assert "at its address from before the change" in answer["reasons"][0]


@run_async
async def test_putting_the_old_one_back_ends_the_trial(berth: Berth) -> None:
    first, second = free_ports(1), free_ports(1)
    async with berth.running():
        old = f"127.0.0.1:{berth.port}"
        assert (await change(berth, listen=f"127.0.0.1:{first}"))[0] == 200
        assert (await change(berth, listen=f"127.0.0.1:{second}"))[1]["on_trial"]
        assert (await answers(first), await answers(second)) == (False, True)
        assert (await change(berth, listen=old))[1]["on_trial"] is None
        assert not await answers(second)
        status, answer = await ask(berth, "POST", "settings/addresses/keep")
        assert (status, answer["error"]["code"]) == (409, "nothing_on_trial")
    assert kept(berth.files)["listen"] == old


@run_async
async def test_a_public_url_is_kept_once_somebody_signs_in_from_there(berth: Berth) -> None:
    own = f"http://127.0.0.1:{berth.port}"
    async with berth.running():
        assert (await change(berth, public_url="https://berth.example.lan"))[0] == 200
        assert await sign_in(berth, berth.port) == 200  # the old page still can
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"]["settings"] == ["public_url"]
        assert await sign_in(berth, berth.port, "https://other.example.lan") == 403
        assert await sign_in(berth, berth.port, "https://berth.example.lan") == 200
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"] is None
        assert await sign_in(berth, berth.port, own) == 403


@run_async
async def test_a_sign_in_at_the_provider_keeps_a_new_address(berth: Berth) -> None:
    async def back(port: int) -> str:
        at = f"http://127.0.0.1:{port}"
        url = f"{at}{CALLBACK_PATH}"
        async with berth.session.post(url, headers={"Origin": at}) as answer:
            given = provider.sign_in((await answer.json())["url"])
            cookie = answer.headers["Set-Cookie"].partition(";")[0]
        query = f"{url}?{urlencode(given)}"
        async with berth.session.get(
            query, headers={"Cookie": cookie}, allow_redirects=False
        ) as answer:
            return answer.headers["Location"]

    new = free_ports(1)
    async with FakeProvider().running() as provider, berth.running():
        version = (await ask(berth, "GET", "keys"))[1]["version"]
        path = f"keys/openid-connect?version={version}"
        assert (await ask(berth, "PUT", path, {"key": SECRET}))[0] == 200
        signs_in = {"issuer": provider.issuer, "client_id": CLIENT, "allowed_group": "operators"}
        listen = f"127.0.0.1:{new}"
        assert (await change(berth, listen=listen, openid_connect=signs_in))[0] == 200
        assert await back(berth.port) == "/#/state"
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"]
        assert await back(new) == "/#/state"
        assert (await ask(berth, "GET", "settings", port=new))[1]["on_trial"] is None


@run_async
async def test_a_trusted_proxy_is_kept_once_somebody_comes_through_it(berth: Berth) -> None:
    through = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "berth.example.lan"}
    page = "https://berth.example.lan"
    async with berth.running():
        assert await sign_in(berth, berth.port, page, **through) == 403
        assert (await change(berth, trusted_proxies=["127.0.0.1"]))[0] == 200
        assert await sign_in(berth, berth.port, page, **through) == 200
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"] is None
    assert kept(berth.files)["trusted_proxies"] == ["127.0.0.1/32"]


@run_async
async def test_a_page_that_is_signed_in_keeps_them_only_from_the_new_address(berth: Berth) -> None:
    new = free_ports(1)
    keep_them = "settings/addresses/keep"
    async with berth.running():
        page = f"http://127.0.0.1:{berth.port}"
        url = f"{page}/api/v1/session"
        async with berth.session.post(url, headers=OPERATOR | {"Origin": page}) as signed:
            cookie = signed.headers["Set-Cookie"].partition(";")[0]
        assert (await change(berth, listen=f"127.0.0.1:{new}"))[0] == 200
        # The browser has the same cookie for every port.
        status, answer = await ask(berth, "POST", keep_them, Cookie=cookie, Origin=page)
        assert (status, answer["error"]["code"]) == (409, "not_reached_by_them")
        assert (await ask(berth, "POST", keep_them))[0] == 409  # nor does the key there
        there = f"http://127.0.0.1:{new}"
        status, answer = await ask(berth, "POST", keep_them, port=new, Cookie=cookie, Origin=there)
        assert (status, answer["on_trial"]) == (200, None)


@run_async
async def test_the_ui_goes_off_once_the_key_has_confirmed_it(berth: Berth) -> None:
    async def page() -> int:
        async with berth.session.get(f"http://127.0.0.1:{berth.port}/") as answer:
            return answer.status

    async with berth.running():
        assert (await change(berth, ui=False))[1]["on_trial"]["settings"] == ["ui"]
        assert await page() == 200
        assert await sign_in(berth, berth.port) == 200
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"]
        assert (await ask(berth, "POST", "settings/addresses/keep"))[0] == 200
        assert await page() == 401  # as any page that there is not
        assert await sign_in(berth, berth.port) == 404
        # Turning it on again is on trial too.
        assert (await change(berth, ui=True))[0] == 200
        assert await sign_in(berth, berth.port) == 200
        assert (await ask(berth, "GET", "settings"))[1]["on_trial"] is None


@run_async
async def test_an_import_without_addresses_leaves_them(files: Files) -> None:
    files.host |= {"public_url": "https://berth.example.lan", "usage_keep_days": 9}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        now = (await manager.call("GET", "settings")).data
        left = {"listen", "public_url", "trusted_proxies", "ui", "usage_keep_days"}
        body = {name: one for name, one in now["settings"].items() if name not in left}
        answer = await manager.call("PUT", f"settings?version={now['version']}", body)
        assert answer.data["settings"] == now["settings"]
        body["usage_keep_days"] = 5
        answer = await manager.call("PUT", f"settings?version={now['version']}", body)
        assert answer.data["after_restart"] == ["usage_keep_days"]


# --- At a start ---


def test_the_addresses_are_the_kept_ones(files: Files) -> None:
    keep(files, **of_the_host(files) | {"listen": "127.0.0.1:9000", "ui": False})
    checked = files.check()
    assert checked.config.listen.port == 9000
    assert not checked.config.ui
    assert "berth.yml: listen: is not used any more" in str(checked.not_used[0])


def test_an_address_that_cannot_be_used_opens_berth_to_nobody_else(files: Files) -> None:
    files.host["listen"] = "0.0.0.0:80"
    keep(files, **of_the_host(files) | {"listen": "everywhere", "usage_keep_days": -1})
    checked = files.check()
    assert checked.config.listen == Address("127.0.0.1", 8080)
    assert checked.config.usage_keep_days == 0  # deletes no totals
    assert "settings.json: listen: must be an IP address and a port" in reasons(checked)


@run_async
async def test_a_new_berth_is_set_up_in_the_browser(berth: Berth, files: Files) -> None:
    """With the admin key and the data folder alone, but for the program of an engine and, for this
    test, a port that is free."""
    engine = files.host["engines"]["llama"]
    program = {"type": "llama-server", "program": engine["program"]}
    files.host = {
        "data_dir": files.host["data_dir"],
        "keys": {"admin_file": files.host["keys"]["admin_file"]},
        "programs": {"llama": program},
    }
    path = files.write()
    files.store_path.unlink()
    checked = check(path)
    assert checked.config.listen == Address("127.0.0.1", 8080)
    assert "memory.budget_gb: is not set yet" in reasons(checked)
    assert "models.folders: is required" in reasons(checked)

    files.host["listen"] = f"127.0.0.1:{berth.port}"
    files.store = {"version": 1}
    async with berth.running(with_problems=True):
        now = (await ask(berth, "GET", "settings"))[1]
        assert now["settings"]["memory"] is None
        assert now["settings"]["engines"] == {}
        assert now["programs"][0]["name"] == "llama"
        new = {
            "memory": {"budget_gb": 0.01},
            "models": {
                "source": "local",
                "folders": [str(files.models)],
                "default_engine": {"gguf": "llama"},
            },
            "engines": {"llama": engine | {"program": "llama"}},
        }
        status, answer = await change(berth, **new)
        assert (status, answer["problems"]) == (200, [])
        key = {"key": "inference-key"}
        keys = (await ask(berth, "GET", "keys"))[1]
        await ask(berth, "POST", f"keys/inference?version={keys['version']}", key)
        entries = (await ask(berth, "GET", "entries"))[1]
        model = {"format": "gguf", "files": {"model": files.path("coder.gguf")}}
        path = f"models/coding?version={entries['version']}"
        assert (await ask(berth, "PUT", path, model))[0] == 200
        assert (await berth.call("POST", CHAT, {"model": "coding"}, USER))[0] == 200
    assert not check(files.config_path).problems


def test_a_new_berth_writes_its_models_file(files: Files) -> None:

    del files.host["memory"], files.host["models"], files.host["engines"]
    files.write()
    files.store_path.unlink()
    Entries(check(files.config_path), lambda *_: None).take_over()
    assert json.loads(files.store_path.read_text())["version"] == 1
    assert not (files.root / "data" / settings.FILE_NAME).exists()  # nothing is set yet


# --- The command on the host ---


def test_the_command_shows_the_settings(files: Files, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(files.write())
    assert main(["settings", "--config", path]) == 0
    shown = capsys.readouterr().out
    assert json.loads(shown)["listen"] == "127.0.0.1:8080"
    assert FAKE_PROGRAM not in shown and "very-secret-key" not in shown


def test_the_command_puts_the_settings_from_before_back(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    path = str(files.write())
    assert main(["settings", "--config", path, "--restore"]) == 1
    assert "there is none" in capsys.readouterr().err
    file = files.root / "data" / settings.FILE_NAME
    keep(files, **of_the_host(files) | {"hold_s": 50})
    now = settings.of(files.check().config)
    settings.write(file, now.model_copy(update={"hold_s": 60}))
    assert main(["settings", "--config", path, "--restore"]) == 0
    assert kept(files)["hold_s"] == 50
    assert main(["settings", "--config", path, "--restore"]) == 0
    assert kept(files)["hold_s"] == 60
    file.write_text("broken")
    assert main(["settings", "--config", path]) == 1
    assert main(["settings", "--config", path, "--reset-addresses"]) == 1
    assert "Try --restore" in capsys.readouterr().err
    assert main(["settings", "--config", path, "--restore"]) == 0
    assert kept(files)["hold_s"] == 50


def test_the_command_resets_the_addresses_alone(files: Files) -> None:
    path = str(files.write())
    keep(
        files,
        **of_the_host(files)
        | {"listen": "192.0.2.20:80", "ui": False, "public_url": "https://x", "hold_s": -1},
    )
    assert main(["settings", "--config", path, "--reset-addresses"]) == 0
    now = kept(files)
    assert (now["listen"], now["public_url"], now["ui"]) == ("127.0.0.1:8080", None, True)
    assert now["hold_s"] == -1  # not its business


@run_async
async def test_the_command_repairs_nothing_while_berth_runs(
    berth: Berth, capsys: pytest.CaptureFixture[str]
) -> None:
    async with berth.running():
        before = kept(berth.files)
        path = str(berth.files.config_path)
        assert await asyncio.to_thread(main, ["settings", "--config", path, "--restore"]) == 1
        assert kept(berth.files) == before
    assert "another Berth is running" in capsys.readouterr().err
