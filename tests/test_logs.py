"""What the log says when something fails, and what it never says at any level."""

import asyncio
import json
import logging
import re

import aiohttp
import pytest
from conftest import Files
from fake_engine import STREAM_HEAD, FakeEngine, chunk
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, STATE, door, echo
from test_launcher import Host, host  # noqa: F401
from test_omlx import both, omlx, quick  # noqa: F401

from berth import keys as keys_module
from berth import logs
from berth.instance import EngineError
from berth.load_runner import LoadRunner
from berth.loads import LoadFailed

pytestmark = pytest.mark.usefixtures("everything")


@pytest.fixture
def everything(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)


def lines(caplog: pytest.LogCaptureFixture, level: int = logging.WARNING) -> list[str]:
    """Berth's own, from this level up, since the last time."""
    found = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("berth") and record.levelno >= level
    ]
    caplog.clear()
    return found


def answering(status: int, body: bytes):
    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        head = f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
        writer.write(f"{head}Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()

    return script


@pytest.mark.parametrize("status", [400, 401, 500])
@run_async
async def test_an_engine_that_answers_with_an_error(
    files: Files, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    async with door(files, FakeEngine(answering(status, b'{"error":"PRIVATE"}'))) as berth:
        assert (await berth.chat()).status == status
    assert "PRIVATE" not in caplog.text
    [said] = lines(caplog)
    assert f"POST {CHAT} for coding from client unnamed, {status} after" in said
    assert "the engine answered so" in said
    assert "key" not in said  # the client's was right


@run_async
async def test_a_request_can_be_followed(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 200
        [load] = await berth.until_loads_are("loaded")
        said = [one for one in lines(caplog, logging.DEBUG) if one.startswith("request")]
        waits, placed, answered = said
        assert len({one.split()[1] for one in said}) == 1  # the same id
        assert "waits for a place" in waits
        assert f"load {load['id'][:8]} of coder on llama" in placed
        assert "answered: POST /v1/chat/completions for coding from client unnamed, 200" in answered
        await berth.state()
        assert lines(caplog, logging.DEBUG) == []  # the UI asks every few seconds


@run_async
async def test_the_client_of_each_request(
    files: Files, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(keys_module, "RECHECK_S", 0)
    # The client is never what the request says it is.
    claims = {"User-Agent": "PRIVATE", "X-Client": "PRIVATE", "X-Forwarded-For": "PRIVATE"}
    body = b'{"model":"coding","user":"PRIVATE"}'
    async with door(files, FakeEngine(echo)) as berth:
        (files.root / "inference.keys").write_text(
            "SECRET-a client=story-app\nSECRET-b client=gateway\nSECRET-c\n"
        )
        for key, name in (("a", "story-app"), ("b", "gateway"), ("c", "unnamed")):
            headers = claims | {"Authorization": f"Bearer SECRET-{key}"}
            for path, status in ((CHAT, 200), ("/v1/rerank", 400)):
                assert (await berth.call("POST", path, body, headers)).status == status
            said = lines(caplog, logging.DEBUG)
            asked = f"POST {CHAT} for coding from client {name}"
            assert any(f"answered: {asked}, 200 after" in one for one in said)
            assert any(f"waits for a place: {asked}" in one for one in said)
            [failed] = [one for one in said if " failed: " in one]
            assert f"POST /v1/rerank for coding from client {name}, 400 wrong_task" in failed
            for private in ("SECRET", "PRIVATE"):
                assert private not in "".join(said)


@run_async
async def test_the_operator_is_no_client(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for path in ("/api/v1/loads/x/unload", "/nothing"):
            assert (await berth.call("POST", path, headers=OPERATOR)).status == 404
    said = [one for one in lines(caplog, logging.INFO) if " failed: " in one]
    assert len(said) == 2
    assert "client" not in "".join(said)


@run_async
async def test_the_client_of_a_request_that_the_engine_drops(
    files: Files, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The one warning about an answer that breaks off comes from where it was passed on."""
    monkeypatch.setattr(keys_module, "RECHECK_S", 0)

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if len(engine.received) == 2:
            writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
            await writer.drain()
            await asyncio.sleep(0.1)
        writer.transport.abort()

    async with door(files, FakeEngine(script)) as berth:
        (files.root / "inference.keys").write_text("inference-key client=story-app\n")
        assert (await berth.chat()).status == 502
        no_answer, failed = lines(caplog)
        assert "for coder from client story-app: engine did not answer" in no_answer
        assert f"POST {CHAT} for coding from client story-app, 502 after" in failed

        with pytest.raises(aiohttp.ClientError):
            await berth.chat()
        async with asyncio.timeout(5):
            while "ended before its whole answer was sent" not in caplog.text:
                await asyncio.sleep(0.01)
        ended = caplog.messages[-1]
        [cut_off] = lines(caplog)
    assert "for coder from client story-app: engine stopped in the middle" in cut_off
    assert f"POST {CHAT} for coding from client story-app, after" in ended


@run_async
async def test_a_load_from_start_to_end(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        [load] = await berth.until_loads_are("loaded")
        await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        await berth.until_loads_are()
        said = lines(caplog, logging.INFO)
    named = f"load {load['id'][:8]}, coder on llama"
    for expected in ("is loading", "is ready after", "is being unloaded: unload by hand"):
        assert [one for one in said if one.startswith(f"{named} {expected}")], expected
    assert any(one.startswith(f"{named} is unloaded after") for one in said)


@run_async
async def test_requests_that_are_refused(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat("PRIVATE\nname")
        await berth.call("POST", CHAT, b"PRIVATE")
        await berth.call("POST", "/v1/PRIVATE", b"{}")
        await berth.call("POST", CHAT, b"{}", {"Authorization": "Bearer PRIVATE"})
        await berth.call("GET", STATE, headers={"Authorization": "Bearer PRIVATE"})
        assert "PRIVATE" not in caplog.text
        unknown, no_json, endpoint, key, admin = lines(caplog)
        assert "404 model_not_found" in unknown
        assert "not a JSON object" in no_json
        assert "an unknown endpoint from client unnamed, 404" in endpoint
        for said in (key, admin):
            assert "401 invalid_api_key" in said
            assert "its key does not open this; it came from 127.0.0.1" in said
            assert "client" not in said

        await berth.call("GET", STATE, headers={})  # as the UI does before signing in
        assert lines(caplog, logging.INFO) == []


@run_async
async def test_a_hold_that_expires(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    files.host["hold_s"] = 0.1
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.start_s = 0.5
        assert (await berth.chat()).status == 503
        [said] = lines(caplog)
    assert "503 model_not_ready" in said
    assert "the model is still loading" in said


@run_async
async def test_a_load_that_fails(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.start_error = EngineError("it said no")
        assert (await berth.chat()).status == 502
        load, request = lines(caplog)
        assert re.fullmatch(r"load \w{8}, coder on llama could not be loaded: it said no", load)
        assert "502 load_failed" in request
        assert request.endswith("it said no")

        # One that Berth did not expect: its message may hold anything.
        berth.launcher.start_error = OSError(2, "PRIVATE", str(files.root / "x.gguf"))
        assert (await berth.chat()).status == 502
        assert "PRIVATE" not in caplog.text
        assert files.root.name not in caplog.text
        assert "FileNotFoundError" in caplog.text
        assert "load_runner.py" in caplog.text


@run_async
async def test_an_engine_that_dies(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        berth.launcher.instances[0].die("the engine ended with exit code 7")
        await berth.until_loads_are()
    [said] = lines(caplog)
    assert said.endswith("its engine stopped: the engine ended with exit code 7")


@run_async
async def test_an_omlx_that_cannot_load_a_model(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 502
        debug = [one for one in caplog.records if one.levelno == logging.DEBUG]
        assert any("answered 409 to loading small-mlx" in one.getMessage() for one in debug)
        load, request = lines(caplog)
    assert "small on omlx could not be loaded: the engine could not load it" in load
    assert "for small from client unnamed, 502 load_failed" in request


@run_async
async def test_an_edit_that_cannot_be_written(
    files: Files, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*_: object) -> None:
        raise PermissionError(13, "Permission denied", str(files.root))

    monkeypatch.setattr("berth.entries.write_workloads_file", fail)
    async with door(files, FakeEngine(echo)) as berth:
        path = f"/api/v1/workloads/new?version={(await berth.state())['version']}"
        body = json.dumps({"alias": "coder"}).encode()
        assert (await berth.call("PUT", path, body, OPERATOR)).status == 500
    assert files.root.name not in caplog.text
    file, request = lines(caplog)
    assert file == "not saved workloads.new: workloads.json cannot be written: Permission denied"
    assert "500 not_saved" in request


@run_async
async def test_a_client_that_leaves(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.start_s = 0.5
        asking = asyncio.create_task(berth.chat())
        await berth.until_loads_are("loading")
        asking.cancel()
        async with asyncio.timeout(5):
            while "ended before its whole answer was sent" not in caplog.text:
                await asyncio.sleep(0.01)
    assert lines(caplog) == []  # nothing is wrong


@run_async
async def test_a_start_that_takes_too_long(
    host: Host,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    host.behaves("never-ready")
    host.engine["start_timeout_s"] = 1
    async with host.launcher() as launcher:
        checked = host.files.check()
        async with LoadRunner(checked.config, checked.names, {}, launcher) as runner:
            with pytest.raises(LoadFailed):
                async with runner.place("coder"):
                    pass
    assert any(one.endswith("the engine was not ready within 1 s") for one in lines(caplog))


@pytest.mark.usefixtures("restored_logging")
@pytest.mark.parametrize("level", ["info", "debug"])
def test_the_level_is_for_berths_own_lines(level: logs.LogLevel) -> None:
    root = logging.getLogger()
    root.handlers[:] = []  # as in a process of its own, without pytest's
    root.setLevel(logging.WARNING)
    logs.set_up(level)
    assert logging.getLogger("berth.loads").isEnabledFor(logging.DEBUG) == (level == "debug")
    for other in ("berth.http", "aiohttp.client", "asyncio"):
        assert not logging.getLogger(other).isEnabledFor(logging.DEBUG)
