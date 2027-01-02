"""`berth serve` as a whole: from its two files and a request to a stopped engine, with the fake
`llama-server`. How it stops is also tested inside this process, where a test can ask it twice."""

import asyncio
import json
import logging
import signal
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import pytest
from conftest import Files
from fake_catalog import TOKEN, FakeCatalog
from serving import run_async
from test_launcher import GB, Host, free_ports, will_not_stop, with_second_engine

from berth import launcher as launcher_module
from berth import serve as serve_module
from berth import stopping as stopping_module
from berth.cli import main
from berth.forward import new_engine_session
from berth.problems import ConfigError
from berth.processes import LEFT_OVER_STOP_S, Started, own_group
from berth.serve import Stop, run
from berth.usage_file import LABELS

CHAT = "/v1/chat/completions"
USER = {"Authorization": "Bearer inference-key"}
OPERATOR = {"Authorization": "Bearer admin-key"}


class Berth:
    def __init__(self, files: Files) -> None:
        self.files = files
        self.engine = Host(files)
        self.port = free_ports(1)
        self.stop = Stop()
        files.host["listen"] = f"127.0.0.1:{self.port}"
        (files.root / "inference.keys").write_text("inference-key\n")
        (files.root / "admin.key").write_text("admin-key\n")
        del files.store["workloads"]["chat"]
        del files.store["models"]["small"]
        self.hooks_port = free_ports(1)
        self.session: Any = None

    async def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] = USER,
        port: int | None = None,
    ) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{port or self.port}{path}"
        data = json.dumps(body).encode()
        async with self.session.request(method, url, data=data, headers=headers) as answer:
            return answer.status, json.loads(await answer.read())

    async def chat(self, **settings: Any) -> tuple[int, Any]:
        return await self.call("POST", CHAT, {"model": "coding", **settings})

    @asynccontextmanager
    async def stream(self) -> AsyncIterator[Any]:
        """An answer of which the first event has come."""
        url = f"http://127.0.0.1:{self.port}{CHAT}"
        body = b'{"model":"coding","stream":true,"p":"PRIVATE"}'
        async with self.session.post(url, data=body, headers=USER) as answer:
            assert answer.status == 200
            assert await answer.content.readuntil(b"\n\n") == b"data: 0\n\n"
            yield answer

    def use_catalog(self, catalog: FakeCatalog) -> None:
        self.files.use_catalog(catalog)
        self.files.host["hooks_listen"] = f"127.0.0.1:{self.hooks_port}"

    async def hook(
        self, method: str, path: str, body: Any = None, port: int | None = None
    ) -> tuple[int, Any]:
        """The catalog calls."""
        headers = {"Authorization": f"Bearer {TOKEN}"}
        return await self.call(method, path, body, headers, port or self.hooks_port)

    async def usage(self) -> list[dict[str, Any]]:
        path = f"/api/v1/usage?step=month&by={','.join(LABELS)}"
        status, answer = await self.call("GET", path, headers=OPERATOR)
        assert (status, answer["state"]) == (200, "ok")
        return answer["rows"]

    async def loads(self) -> list[dict[str, Any]]:
        return (await self.call("GET", "/api/v1/state", headers=OPERATOR))[1]["loads"]

    @asynccontextmanager
    async def running(self, with_problems: bool = False) -> AsyncIterator[asyncio.Task[None]]:
        """Inside this process."""
        listening = asyncio.Event()
        checked = self.files.check()
        assert with_problems or not checked.problems or checked.from_catalog
        task = asyncio.create_task(run(checked, "berth.yml", self.stop, listening.set))
        async with new_engine_session() as self.session:
            waiting = asyncio.create_task(listening.wait())
            await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
            try:
                yield task
            finally:
                self.stop.ask()
                self.stop.ask()
                await asyncio.wait({task})


@pytest.fixture
def berth(files: Files) -> Iterator[Berth]:
    berth = Berth(files)
    yield berth
    left = berth.engine.running()
    for process in left:
        process.kill()
    assert not left, "processes were left running"


@run_async
async def test_from_a_cold_start_to_a_clean_stop(berth: Berth) -> None:
    """The program itself, asked to stop by a signal while it streams an answer."""
    started = subprocess.Popen(
        [sys.executable, "-m", "berth.cli", "serve", "--config", berth.files.write()],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    try:
        async with new_engine_session() as berth.session:
            async with asyncio.timeout(20):
                while True:
                    with socket.socket() as probe:
                        if probe.connect_ex(("127.0.0.1", berth.port)) == 0:
                            break
                    assert started.poll() is None, started.stdout.read().decode()
                    await asyncio.sleep(0.1)
            assert berth.engine.engines() == []

            # Cold: the request waits for the load. Warm: the same process answers again.
            status, first = await berth.chat(temperature=0.5)
            assert status == 200
            assert first["path"] == CHAT
            assert first["request"] == {"model": "coder", "temperature": 0.5}
            assert "inference-key" not in str(first["headers"])
            async with berth.stream() as answer:
                assert [load["in_flight"] for load in await berth.loads()] == [1]
                assert (await answer.content.read()).endswith(b"data: 4\n\ndata: [DONE]\n\n")
            status, second = await berth.chat()
            assert second["pid"] == first["pid"]

            # Unload by hand, then the next request loads it again.
            [load] = await berth.loads()
            unload = f"/api/v1/loads/{load['id']}/unload"
            assert (await berth.call("POST", unload, headers=OPERATOR))[0] == 202
            async with asyncio.timeout(5):
                while await berth.loads():
                    await asyncio.sleep(0.05)
            assert berth.engine.engines() == []

            # A new key works without a restart.
            version = (await berth.call("GET", "/api/v1/keys", headers=OPERATOR))[1]["version"]
            path = f"/api/v1/keys/inference?version={version}"
            assert (await berth.call("POST", path, {"key": "second-key"}, OPERATOR))[0] == 200
            new = {"Authorization": "Bearer second-key"}
            assert (await berth.call("GET", "/v1/models", headers=new))[0] == 200

            async with berth.stream() as answer:
                started.send_signal(
                    signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
                )
                assert (await answer.content.read()).endswith(b"data: [DONE]\n\n")
        output = (await asyncio.to_thread(started.communicate, timeout=20))[0].decode()
        assert started.returncode == 0, output
    finally:
        if started.poll() is None:
            started.kill()
            started.communicate()
    assert berth.engine.engines() == []
    assert berth.engine.on_file() == []
    assert "listening on 127.0.0.1" in output
    assert output.rstrip().endswith("stopped")
    for private in ("PRIVATE", "-key", "--port", berth.files.root.name, "Traceback"):
        assert private not in output


@run_async
async def test_stopping_refuses_requests_that_wait_and_finishes_running_ones(berth: Berth) -> None:
    async with berth.running() as task, berth.stream() as answer:
        waiting = asyncio.create_task(berth.chat())  # one at a time, so it queues
        async with asyncio.timeout(5):
            while (await berth.loads())[0]["queued"] == 0:
                await asyncio.sleep(0.01)
        berth.stop.ask()
        status, refused = await waiting
        assert (status, refused["error"]["code"]) == (503, "shutting_down")
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", berth.port)) != 0
        assert not task.done()
        assert (await answer.content.read()).endswith(b"data: [DONE]\n\n")
        await task
        assert berth.engine.engines() == []
    assert await outcomes_after_a_restart(berth) == {"placed": 1, "answered": 1, "refused": 1}


@run_async
async def test_usage_totals_go_on_after_a_restart(berth: Berth) -> None:
    said = {"stream": True, "stream_options": {"include_usage": True}, "max_tokens": 5}
    body = {"model": "coding", "messages": [{"role": "user", "content": "one two three"}], **said}
    path = berth.files.root / "data" / "usage.sqlite3"
    for count in (1, 2, 3):
        berth.stop = Stop()
        async with berth.running():
            url = f"http://127.0.0.1:{berth.port}{CHAT}"
            async with berth.session.post(url, json=body, headers=USER) as answer:
                assert (await answer.content.read()).endswith(b"data: [DONE]\n\n")
            [row] = await berth.usage()
            assert row["requested_model"] == "coding"
            assert (row["client"], row["alias"], row["engine"]) == ("unnamed", "coder", "llama")
            assert (row["answered"], row["placed"], row["tokens_unknown"]) == (count, count, 0)
            assert (row["input_tokens"], row["output_tokens"]) == (3 * count, 5 * count)
    assert path.exists()


@run_async
async def test_berth_starts_and_answers_with_a_damaged_file_of_totals(berth: Berth) -> None:
    path = berth.files.root / "data" / "usage.sqlite3"
    path.write_bytes(b"no database " * 100)
    async with berth.running():
        assert (await berth.chat())[0] == 200
        assert [row["answered"] for row in await berth.usage()] == [1]
    assert len(list(path.parent.glob("usage.sqlite3.damaged-*"))) == 1


@run_async
async def test_a_second_berth_does_not_touch_the_totals_of_the_first(berth: Berth) -> None:
    """It could be a newer one, that would bring the file up to date."""
    checked = berth.files.check()
    async with berth.engine.launcher():
        with pytest.raises(ConfigError, match="another Berth is running"):
            await run(checked, "berth.yml", berth.stop)
    assert not (berth.files.root / "data" / "usage.sqlite3").exists()


@run_async
async def test_what_is_edited_while_serving_is_there_after_a_restart(berth: Berth) -> None:
    """Real processes: from nothing to a workload that moves to another model."""
    berth.files.store = {"version": 1}
    berth.files.add_file("second.gguf", 1_000_000)

    async def edit(path: str, body: Any) -> Any:
        version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR))[1]["version"]
        url = f"/api/v1/{path}?version={version}"
        status, answer = await berth.call("PUT", url, body, OPERATOR)
        assert status == 200, answer
        return answer

    berth.engine.use(ports=2)
    async with berth.running():
        for alias, file in (("first", "coder.gguf"), ("second", "second.gguf")):
            model = {"format": "gguf", "files": {"model": berth.files.path(file)}}
            await edit(f"models/{alias}", model)
        await edit("workloads/coding", {"alias": "first"})
        async with berth.stream() as answer:
            saved = await edit("workloads/coding", {"alias": "second"})
            status, second = await berth.chat()
            assert (status, second["request"]["model"]) == (200, "second")
            assert sorted(berth.engine.engines()) == ["first", "second"]
            assert (await answer.content.read()).endswith(b"data: 4\n\ndata: [DONE]\n\n")

    berth.files.store = json.loads(berth.files.store_path.read_text())
    berth.stop = Stop()
    async with berth.running():
        assert (await berth.call("GET", "/api/v1/entries", headers=OPERATOR))[1] == saved
        assert (await berth.chat())[1]["request"]["model"] == "second"


@run_async
async def test_the_first_start_takes_the_settings_over(
    berth: Berth, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    kept = berth.files.root / "data" / "settings.json"
    berth.files.host["hold_s"] = 77
    async with berth.running():
        assert json.loads(kept.read_text())["hold_s"] == 77
    assert "settings.json now has the settings of berth.yml" in caplog.text
    first = kept.read_bytes()
    berth.files.host["hold_s"] = 88
    berth.stop = Stop()
    async with berth.running():
        shown = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR))[1]
        assert shown["settings"]["hold_s"] == 77
    assert kept.read_bytes() == first
    assert "berth.yml: hold_s: is not used any more" in caplog.text


@pytest.mark.parametrize("how", ["limit", "asked twice"])
@run_async
async def test_an_answer_that_takes_too_long_is_cut_off(
    berth: Berth, how: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(serve_module, "FINISH_S", 0 if how == "limit" else 60)
    monkeypatch.setattr(serve_module, "CUT_OFF_S", 0.05)
    async with berth.running() as task, berth.stream() as answer:
        berth.stop.ask()
        if how == "asked twice":
            berth.stop.ask()
        before = time.monotonic()
        try:
            rest = await answer.content.read()
        except Exception:
            rest = b""
        assert b"[DONE]" not in rest
        await task
        assert time.monotonic() - before < 5
    assert "1 requests unanswered" in caplog.text
    # Its client was still there, so it is Berth that failed it.
    assert await outcomes_after_a_restart(berth) == {"placed": 1, "failed": 1}


async def outcomes_after_a_restart(berth: Berth) -> dict[str, int]:
    berth.stop = Stop()
    async with berth.running():
        [row] = await berth.usage()
    names = ("placed", "answered", "failed", "refused", "left")
    return {name: row[name] for name in names if row[name]}


@run_async
async def test_a_client_that_leaves_while_berth_stops_has_left(
    berth: Berth, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with berth.running() as task:
        async with berth.stream():
            berth.stop.ask()
            await asyncio.sleep(0.1)
        await task
    assert await outcomes_after_a_restart(berth) == {"placed": 1, "left": 1}


@pytest.fixture
def macos_in_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engines hang, and Berth has 4 s to stop, of which answers get 1 s: on every system."""
    will_not_stop(monkeypatch, 20 * GB, footprint=40 * GB)
    monkeypatch.setattr(launcher_module, "STOP_TIMEOUT_S", 60)
    monkeypatch.setattr(launcher_module, "GIVEN_BACK_S", 60)
    monkeypatch.setattr(serve_module, "FINISH_S", 1)
    monkeypatch.setattr(serve_module, "CUT_OFF_S", 0.05)
    monkeypatch.setattr(stopping_module, "WHOLE_S", 4)


@pytest.mark.usefixtures("macos_in_short")
@pytest.mark.parametrize(
    "when", ["idle", "during an answer", "asked twice", "being unloaded", "two", "one is starting"]
)
@run_async
async def test_berth_stops_in_time_although_an_engine_hangs(
    berth: Berth, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_second_engine(berth.engine)
    berth.files.store["workloads"]["second"] = {"alias": "other"}
    asked: list[tuple[int, bool, float]] = []
    stop_tree = launcher_module.stop_tree

    def noted(process: Any, *, force: bool) -> None:
        asked.append((process.pid, force, time.monotonic()))
        stop_tree(process, force=force)

    monkeypatch.setattr(launcher_module, "stop_tree", noted)
    if when == "one is starting":
        second = berth.files.host["engines"]["second"]
        second["program"] = second["program"].replace(" short", " never-ready")
    async with berth.running() as task:
        assert (await berth.chat())[0] == 200
        others: list[asyncio.Task[Any]] = []
        if when in ("during an answer", "asked twice"):
            others = [asyncio.create_task(berth.chat(wait=60))]
        elif when in ("two", "one is starting"):
            body = {"model": "second"}
            others = [asyncio.create_task(berth.call("POST", CHAT, body))]
            async with asyncio.timeout(10):
                while len(berth.engine.engines()) < 2:
                    await asyncio.sleep(0.05)
        elif when == "being unloaded":
            [load] = await berth.loads()
            path = f"/api/v1/loads/{load['id']}/unload"
            assert (await berth.call("POST", path, headers=OPERATOR))[0] in (200, 202)
            await asyncio.sleep(0.3)
            assert [force for _, force, _ in asked] == [False]
        if when == "two":
            assert (await others[0])[0] == 200
        else:
            await asyncio.sleep(0.3)  # the request has reached the engine
        began = time.monotonic()
        berth.stop.ask()
        if when == "asked twice":
            berth.stop.ask()
        await task
        took = time.monotonic() - began
        await asyncio.gather(*others, return_exceptions=True)
    assert berth.engine.running() == []
    assert berth.engine.on_file() == []
    assert 2.9 < took < 6  # the engine had the time that was left, and no more
    first = min(at for _, force, at in asked if not force)
    kills = [at for _, force, at in asked if force]
    assert len(kills) == (2 if when in ("two", "one is starting") else 1)
    assert all(2.9 < at - began < 4.5 for at in kills)
    if when == "asked twice":
        assert first - began < 0.9  # not after the time for answers
    if when == "one is starting":  # the one that is loaded did not wait for the other to end
        assert max(at for _, force, at in asked if not force) - began < 2


@pytest.mark.usefixtures("macos_in_short")
@run_async
async def test_a_start_does_not_wait_for_the_memory_of_an_engine_left_behind(
    berth: Berth, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(launcher_module, "GIVEN_BACK_S", 3)
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **own_group())
    try:
        berth.engine.file.parent.mkdir(exist_ok=True)
        berth.engine.file.write_text(json.dumps({"instances": [Started.of(left.pid)]}))
        async with berth.running():
            assert left.wait(timeout=1) is not None
            assert (await berth.call("GET", "/v1/models"))[0] == 200
            assert "did not come back" not in caplog.text
            assert (await berth.chat())[0] == 200  # held until then
            assert "did not come back" in caplog.text
    finally:
        left.kill()
        left.wait()


def test_the_times_on_macos_fit_into_what_launchd_gives() -> None:
    for_answers = serve_module.MACOS_FINISH_S + 4 * serve_module.CUT_OFF_S
    assert stopping_module.MACOS_WHOLE_S - stopping_module.KILL_S - for_answers >= 30
    assert stopping_module.MACOS_WHOLE_S + 5 < 60
    macos = sys.platform == "darwin"
    assert (15 if macos else 30) == serve_module.FINISH_S
    assert (stopping_module.WHOLE_S == 50) is macos
    assert LEFT_OVER_STOP_S == 10


@run_async
async def test_a_resident_model_loads_without_a_request(berth: Berth) -> None:
    berth.files.store["workloads"]["coding"]["profile"] = {"resident": True}
    async with berth.running():
        async with asyncio.timeout(10):
            while [load["phase"] for load in await berth.loads()] != ["loaded"]:
                await asyncio.sleep(0.05)
        assert berth.engine.engines() == ["coder"]


@pytest.mark.usefixtures("restored_logging")
def test_an_address_in_use(berth: Berth, capsys: pytest.CaptureFixture[str]) -> None:
    berth.files.store["workloads"]["coding"]["profile"] = {"resident": True}
    with socket.socket() as other:
        other.bind(("127.0.0.1", berth.port))
        other.listen()
        assert main(["serve", "--config", str(berth.files.write())]) == 1
    assert "error: berth.yml: listen: Berth cannot listen there" in capsys.readouterr().err
    assert not berth.engine.file.exists()  # nothing was started


@pytest.mark.usefixtures("restored_logging")
def test_a_key_file_without_a_key(berth: Berth, capsys: pytest.CaptureFixture[str]) -> None:
    (berth.files.root / "admin.key").write_text("")
    assert main(["serve", "--config", str(berth.files.write())]) == 1
    assert "keys.admin_file: the file holds no key" in capsys.readouterr().err


@pytest.mark.usefixtures("restored_logging")
def test_a_wrong_line_in_a_key_file(berth: Berth, capsys: pytest.CaptureFixture[str]) -> None:
    (berth.files.root / "inference.keys").write_text("a-key client=app\nSECRET SECRET\n")
    assert main(["serve", "--config", str(berth.files.write())]) == 1
    said = capsys.readouterr()
    assert "error: berth.yml: keys.inference_file: line 2 holds more than a key" in said.err
    assert "SECRET" not in said.out + said.err


@run_async
async def test_a_first_start_with_the_catalog_and_one_without_it(
    files: Files, berth: Berth
) -> None:
    """The whole program with the hooks: nothing on disk, then a restart from what was kept."""
    catalog = FakeCatalog(files.models)
    catalog.put("coder", "coder.gguf", on_tier=False, copied=1)
    catalog.retry_after_s = 0
    async with catalog.running():
        berth.use_catalog(catalog)
        async with berth.running():
            async with asyncio.timeout(10):
                while not (await berth.call("GET", "/v1/models"))[1]["data"][0]["berth"]["ready"]:
                    await asyncio.sleep(0.02)
                asked = asyncio.create_task(berth.chat())
                while not catalog.prepared():
                    await asyncio.sleep(0.02)
            catalog.artifacts["coder"].on_tier = True
            assert (await asked)[0] == 200
            [load] = await berth.loads()
            assert load["revisions"] == {"model": "coder@" + "a" * 40}
            async with asyncio.timeout(5):  # the list with its path, asked for after the prepare
                while b"coder.gguf" not in files.cache.read_bytes():
                    await asyncio.sleep(0.02)
    berth.stop = Stop()
    async with berth.running():
        assert (await berth.chat())[0] == 200
        assert (await berth.loads())[0]["revisions"] == {"model": "coder@" + "a" * 40}
    # And one from paths that the catalog had contradicted.
    (files.root / "data" / "catalog-doubts.json").write_text(
        json.dumps({"coder": "coder@" + "a" * 40})
    )
    kept = files.root / "data" / "settings.json"  # the host config's own counts no more
    kept.write_text(json.dumps(json.loads(kept.read_text()) | {"hold_s": 0.5}))
    berth.stop = Stop()
    async with berth.running():
        assert (await berth.chat())[0] == 503


@run_async
async def test_a_token_that_cannot_be_used_stops_the_start(files: Files, berth: Berth) -> None:
    berth.use_catalog(FakeCatalog(files.models))
    (files.root / "hook.token").write_text("two words")
    async with berth.running() as task:
        pass
    with pytest.raises(ConfigError, match="catalog.token_file: it must hold one key"):
        task.result()


@run_async
async def test_what_the_program_says_of_its_version_counts_for_the_size(
    files: Files, berth: Berth
) -> None:
    catalog = FakeCatalog(files.models)
    catalog.put("coder", "coder.gguf", on_demand_bytes=600_000)
    options = files.root / "custom.yml"
    options.write_text('engines: {llama: {lazy-mode: "on"}}\n', encoding="utf-8")
    files.host["custom_options_file"] = str(options)
    async with catalog.running():
        berth.use_catalog(catalog)
        async with berth.running(), asyncio.timeout(20):
            while True:
                _, page = await berth.call("GET", "/api/v1/entries", headers=OPERATOR)
                served = page["workloads"]["coding"]["served"]
                if served and served["on_demand_bytes"]:
                    break
                await asyncio.sleep(0.02)
            assert (await berth.chat())[0] == 200
            [load] = await berth.loads()
            assert load["size_bytes"] == served["size_bytes"] == 400_000 * 1.5


@run_async
async def test_the_catalog_sees_and_releases_a_real_process(files: Files, berth: Berth) -> None:
    """Over a restart, and until Berth stops: from then on it gets no answer."""
    catalog = FakeCatalog(files.models)
    catalog.put("coder", "coder.gguf")
    seen = []
    async with catalog.running():
        berth.use_catalog(catalog)
        for _ in range(2):
            berth.stop = Stop()
            async with berth.running() as task:
                async with asyncio.timeout(10):
                    while (await berth.chat())[0] != 200:  # until it has the inventory
                        await asyncio.sleep(0.02)
                status, state = await berth.hook("GET", "/v1/state")
                assert status == 200
                [workload], [load] = state["workloads"], state["loaded"]
                assert (workload["alias"], load["revision"]) == ("coder", "coder@" + "a" * 40)
                seen.append(load["id"])

                assert len(berth.engine.engines()) == 1
                body = {"alias": "coder"}
                assert await berth.hook("POST", "/v1/release", body) == (200, {"state": "released"})
                assert berth.engine.engines() == []
                assert (await berth.hook("GET", "/v1/state"))[1]["loaded"] == []

                assert (await berth.chat())[0] == 200
                async with berth.stream() as answer:
                    status, state = await berth.hook("POST", "/v1/release", body)
                    assert (status, state["reason"]) == (409, "coder has a request in flight")
                    berth.stop.ask()
                    await asyncio.sleep(0.2)
                    socket.create_server(("127.0.0.1", berth.hooks_port)).close()  # it is free
                    assert not task.done()  # while the answer goes on
                    assert (await answer.content.read()).endswith(b"data: [DONE]\n\n")
                await asyncio.wait({task})
    assert len(set(seen)) == 2


@run_async
async def test_an_address_for_the_catalog_that_is_in_use(
    files: Files, berth: Berth, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Berth serves without it, says so, and listens there as soon as it can."""
    monkeypatch.setattr("berth.hooks.AGAIN_S", 0.05)

    async def problems() -> str:
        status, entries = await berth.call("GET", "/api/v1/entries", headers=OPERATOR)
        assert status == 200
        return " ".join(entries["problems"])

    catalog = FakeCatalog(files.models)
    catalog.put("coder", "coder.gguf")
    async with catalog.running():
        berth.use_catalog(catalog)
        with socket.create_server(("127.0.0.1", berth.hooks_port)) as other:
            async with berth.running():
                assert "hooks_listen: Berth cannot listen there" in await problems()
                other.close()
                async with asyncio.timeout(10):
                    while "hooks_listen" in await problems():
                        await asyncio.sleep(0.02)
                assert (await berth.hook("GET", "/v1/state"))[0] == 200


@run_async
async def test_a_change_of_the_catalog_settings_counts_at_once(files: Files, berth: Berth) -> None:
    """The other catalog is asked, and calls at the other address."""
    first, second = FakeCatalog(files.models), FakeCatalog(files.models)
    first.put("coder", "coder.gguf")
    second.put("coder", "coder.gguf")
    second.put("late", "draft.gguf")
    async with first.running(), second.running():
        berth.use_catalog(first)
        async with berth.running():
            now = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR))[1]
            old_port, berth.hooks_port = berth.hooks_port, free_ports(1)

            async def save(**catalog: Any) -> tuple[int, Any]:
                new = {**now["settings"], "hooks_listen": f"127.0.0.1:{berth.hooks_port}"}
                new["catalog"] = new["catalog"] | catalog
                path = f"/api/v1/settings?version={now['version']}"
                return await berth.call("PUT", path, new, OPERATOR)

            with socket.create_server(("127.0.0.1", berth.hooks_port)):
                status, refused = await save()
                assert (status, refused["error"]["code"]) == (422, "cannot_be_served")
            assert (await berth.hook("GET", "/v1/state", port=old_port))[0] == 200

            assert (await save(url=f"http://127.0.0.1:{second.port}"))[0] == 200
            async with asyncio.timeout(10):
                while "late" not in str(await berth.call("GET", "/v1/models")):
                    await asyncio.sleep(0.02)
            assert (await berth.hook("GET", "/v1/state"))[0] == 200
            with pytest.raises(aiohttp.ClientConnectionError):
                await berth.hook("GET", "/v1/state", port=old_port)


@run_async
async def test_a_new_source_counts_after_a_restart(files: Files, berth: Berth) -> None:
    catalog = FakeCatalog(files.models)
    catalog.put("coder", "coder.gguf")
    async with catalog.running():
        models = files.store["models"]
        files.use_catalog(catalog)
        token_only = {"token_file": files.host["catalog"]["token_file"]}
        url = files.host["catalog"]["url"]
        files.host["models"] = {
            "folders": [str(files.models)],
            "default_engine": files.host["models"]["default_engine"],
        }
        del files.host["hooks_listen"]
        files.host["catalog"] = token_only
        files.store["models"] = models
        async with berth.running():
            assert (await berth.chat())[0] == 200
            now = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR))[1]
            new = now["settings"] | {
                "models": {"source": "catalog", "default_engine": {"gguf": "llama"}},
                "catalog": {"url": url},
                "hooks_listen": f"127.0.0.1:{berth.hooks_port}",
            }
            path = f"/api/v1/settings?version={now['version']}"
            status, saved = await berth.call("PUT", path, new, OPERATOR)
            assert (status, saved["after_restart"]) == (200, ["models.source"])
            assert saved["settings"]["models"]["source"] == "catalog"
            assert (await berth.call("GET", "/api/v1/host", headers=OPERATOR))[1][
                "model_source"
            ] == "local"
            assert (await berth.chat())[0] == 200  # still by its folder
            assert not catalog.asked
        berth.stop = Stop()
        async with berth.running():
            async with asyncio.timeout(10):
                while (await berth.chat())[0] != 200:
                    await asyncio.sleep(0.02)
            assert (await berth.hook("GET", "/v1/state"))[0] == 200
            shown = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR))[1]
            assert shown["after_restart"] == []


@run_async
async def test_with_the_local_source_nothing_listens_for_a_catalog(berth: Berth) -> None:
    berth.files.host["hooks_listen"] = f"127.0.0.1:{berth.hooks_port}"
    async with berth.running():
        with pytest.raises(aiohttp.ClientConnectionError):
            await berth.hook("GET", "/v1/state")
