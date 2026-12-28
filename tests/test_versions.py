"""The versions of Berth and its engines, which are only shown. The engines are fakes."""

import asyncio
import json
import time
from typing import Any

import pytest
from conftest import Files
from fake_engine import FakeEngine
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import OPERATOR, Door, door, echo
from test_launcher import Host, host  # noqa: F401
from test_mlx_serve import add_engine
from test_omlx import berth_with, both, omlx, quick, until_engine  # noqa: F401
from test_web_ui import part

from berth import __version__, llama_server, mlx_serve, omlx_options
from berth import omlx as omlx_module
from berth.launcher import OneModelLauncher
from berth.versions import version_in

LISTS = {
    "llama-server": {"version": None, "commit": "1d113fe07", "date": "2026-12-23"},
    "mlx-serve": {"version": None, "commit": "9b6e8e1", "date": "2026-12-27"},
    "omlx": {"version": "0.8.9", "commit": "dca25f1", "date": "2026-12-23"},
}


# --- What counts as a version ---


@pytest.mark.parametrize("said", ["0.8.9", "b13368-0123456789", "26.12.6 (dev)", "v" * 64])
def test_a_short_text_is_a_version(said: str) -> None:
    assert version_in({"version": said, "path": "/private"}, "version") == said
    assert version_in({"version": f" {said}\n"}, "version") == said


@pytest.mark.parametrize(
    "answer",
    [
        *({"version": one} for one in (None, "", "  ", 9, 0.8, True, ["0.8.9"], {"a": "b"})),
        *({"version": one} for one in ("v" * 65, "0.8\n.9", "0.8\x1b[31m", "0.8\u202e9", "\ud800")),
        *({}, {"other": "0.8.9"}, [], ["version"], "version", None, 7),
    ],
)
def test_anything_else_is_none(answer: Any) -> None:
    assert version_in(answer, "version") is None


# --- A one-model engine ---


async def until_versions(launcher: OneModelLauncher, expected: dict[str, str]) -> None:
    async with asyncio.timeout(5):
        while launcher.versions() != expected:
            await asyncio.sleep(0.01)


async def asked(launcher: OneModelLauncher) -> None:
    async with asyncio.timeout(5):
        while launcher._asking:
            await asyncio.sleep(0.01)


@run_async
async def test_it_is_known_after_the_first_load_and_stays(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with host.launcher() as launcher:
        assert launcher.versions() == {}
        first = host.new(launcher)
        await first.start()
        await until_versions(launcher, {"llama": "b13368-0123456789"})
        await first.stop()
        assert launcher.versions() == {"llama": "b13368-0123456789"}

        monkeypatch.setenv("FAKE_BUILD", "b14000-abcdef")  # the engine has been updated
        second = host.new(launcher)
        await second.start()
        await until_versions(launcher, {"llama": "b14000-abcdef"})
        await second.stop()


@run_async
async def test_without_a_version_the_engine_works_and_the_last_one_stays(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    good = {"llama": "b13368-0123456789"}
    async with host.launcher() as launcher:
        for build, known in (
            ("error", {}),
            (good["llama"], good),
            ("error", good),
            ("b1\nPRIVATE", good),
        ):
            monkeypatch.setenv("FAKE_BUILD", build)
            instance = host.new(launcher)
            await instance.start()
            await asked(launcher)
            assert launcher.versions() == known
            await instance.stop()
    assert not caplog.records


@run_async
async def test_a_load_and_a_stop_do_not_wait_for_the_answer(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_BUILD", "late")
    before = time.monotonic()
    async with host.launcher() as launcher:
        await host.new(launcher).start()
        assert launcher.versions() == {}
        assert launcher._asking
    assert not launcher._asking
    assert time.monotonic() - before < 10


@pytest.mark.parametrize(("how", "version"), [("well", "26.12.6"), ("older", None)])
@run_async
async def test_mlx_serve(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    how: str,
    version: str | None,
) -> None:
    add_engine(files, how)
    async with both(files, omlx) as berth:
        assert await version_of(berth, "quick") is None
        assert (await berth.chat("chat")).status == 200
        if version is None:
            await asyncio.sleep(0.2)
        assert await until_version(berth, "quick", version) == LISTS["mlx-serve"]


# --- oMLX ---


async def version_of(berth: Door, engine: str) -> str | None:
    [one] = [one for one in (await berth.state())["engine_versions"] if one["name"] == engine]
    return one["version"]


async def until_version(berth: Door, engine: str, version: str | None) -> dict[str, Any]:
    async with asyncio.timeout(15):
        while True:
            for one in (await berth.state())["engine_versions"]:
                if one["name"] == engine and one["version"] == version:
                    return one["blocked_options_from"]
            await asyncio.sleep(0.02)


@run_async
async def test_an_update_of_omlx_is_seen(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
) -> None:
    async with omlx.running():
        port = omlx.port
    async with berth_with(files, omlx) as berth:
        await until_engine(berth, answers=False)
        assert await version_of(berth, "omlx") is None
        async with omlx.running():
            assert await until_version(berth, "omlx", "0.8.9") == LISTS["omlx"]
        await until_engine(berth, answers=False)
        assert await version_of(berth, "omlx") == "0.8.9"  # until another one is seen
        omlx.version = "0.9.0"
        async with omlx.running():
            assert omlx.port == port
            await until_version(berth, "omlx", "0.9.0")


@run_async
async def test_an_update_too_quick_to_be_seen_as_away(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    async with both(files, omlx) as berth:
        await until_version(berth, "omlx", "0.8.9")
        omlx.version = "0.9.0"
        await until_version(berth, "omlx", "0.9.0")


@pytest.mark.parametrize(
    "trouble",
    [
        {"version": "x" * 65},
        {"version": None},
        {"version_status": 500},
        {"version_status": 401},
        {"version_status": 404},
        {"version_s": 60},
    ],
)
@run_async
async def test_an_omlx_that_does_not_say_it_is_used_as_before(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: dict[str, Any],
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    for name, value in trouble.items():
        setattr(omlx, name, value)
    async with both(files, omlx) as berth:
        before = await until_engine(berth, answers=True)
        started = time.monotonic()
        assert (await berth.chat("chat")).status == 200
        assert time.monotonic() - started < 5
        await asyncio.sleep(0.3)
        assert await until_engine(berth, answers=True) == before
        assert await version_of(berth, "omlx") is None
    assert "WARNING" not in [record.levelname for record in caplog.records]


# --- The management API and the UI ---


@run_async
async def test_state_has_every_engine(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        names = {"llama": "llama-server", "omlx": "omlx"}
        for version in (None, "b13368-0123456789"):
            if version is not None:
                berth.launcher.known_versions["llama"] = version
            shown = (await berth.state())["engine_versions"]
            assert shown == [
                {
                    "name": name,
                    "version": version if name == "llama" else None,
                    "blocked_options_from": LISTS[kind],
                }
                for name, kind in names.items()
            ]
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data  # noqa: F811
        assert host["berth_version"] == __version__


@run_async
async def test_nothing_else_of_the_answer_is_kept(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    add_engine(files)
    async with both(files, omlx) as berth:
        assert (await berth.chat("chat")).status == 200
        await until_version(berth, "quick", "26.12.6")
        await until_version(berth, "omlx", "0.8.9")
        assert "/private" not in json.dumps(await berth.state())
    assert "/private" not in caplog.text


def test_the_lists_say_what_they_were_made_from() -> None:
    for module, kind in (
        (llama_server, "llama-server"),
        (mlx_serve, "mlx-serve"),
        (omlx_options, "omlx"),
    ):
        made = module.PROFILE.made_from if module is mlx_serve else module.BLOCKED_FROM
        assert {"version": made.version, "commit": made.commit, "date": made.date} == LISTS[kind]


def test_the_state_page_shows_them() -> None:
    page = part("state.js", "function statePage(", "\n}\n")
    assert "    versions(host.berth_version, state.engine_versions),\n" in page
    shown = part("state.js", "function versions(", "\n}\n")
    assert '"Not known"' in shown
    # Berth may have been updated since the page was opened, and has then ended every session.
    assert 'store.host = await call("GET", "host").catch(' in part(
        "app.js", "const submit = async", "\n  };\n"
    )
