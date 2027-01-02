"""What clients and the operator get over HTTP. The engine is a fake on plain sockets, and no
process is started; tests/test_serve.py has the whole program."""

import asyncio
import gzip
import json
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest
from aiohttp import web
from conftest import Files
from fake_engine import LAST_CHUNK, STREAM_HEAD, FakeEngine, chunk, post, read_head
from scheduling import FakeInstance, FakeLauncher
from serving import run_async

from berth import load_runner as load_runner_module
from berth import loads as loads_module
from berth.doubts import FILE_NAME, Doubts
from berth.entries import Entries
from berth.forward import new_engine_session, new_runner
from berth.front_door import INFERENCE_PATHS, OUTPUT_MODALITIES, FrontDoor
from berth.hooks import Hooks
from berth.instance import EngineError, Measured
from berth.load_runner import LoadRunner
from berth.profile import TEXT_TASKS, Task
from berth.resolve import Resolved
from berth.serve import catalog_of
from berth.usage import Usage
from berth.usage_file import FILE_NAME as USAGE_FILE

CHAT = "/v1/chat/completions"
STATE = "/api/v1/state"
USER = {"Authorization": "Bearer inference-key"}
OPERATOR = {"Authorization": "Bearer admin-key"}
# Those for images, video and speech have tests of their own: tests/test_mlx_serve_images.py,
# tests/test_mlx_serve_video.py and tests/test_speech.py.
TEXT_PATHS = {path: task for path, task in INFERENCE_PATHS.items() if task in TEXT_TASKS}


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    data: Any

    @property
    def error(self) -> tuple[int, str | None]:
        assert set(self.data) == {"error"}
        assert set(self.data["error"]) == {"message", "type", "param", "code"}
        return self.status, self.data["error"]["code"]

    @property
    def message(self) -> str:
        return self.data["error"]["message"]


class Launcher(FakeLauncher):
    """Every engine instance is the one fake engine."""

    def __init__(self, engine: FakeEngine) -> None:
        super().__init__(start_s=0.05, stop_s=0)
        self.engine = engine

    def new_instance(self, load: Resolved) -> FakeInstance:
        instance = super().new_instance(load)
        instance.url = self.engine.url
        return instance


class Door:
    def __init__(
        self, port: int, launcher: Launcher, loads: LoadRunner, front: FrontDoor | None = None
    ) -> None:
        self.port, self.launcher, self.loads, self.front = port, launcher, loads, front
        self.hooks_port = 0
        """Where the catalog calls, with the catalog source."""
        self.session = new_engine_session()

    async def call(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] = USER,
        port: int | None = None,
    ) -> Answer:
        url = f"http://127.0.0.1:{port or self.port}{path}"
        async with self.session.request(method, url, data=body, headers=headers) as answer:
            data = await answer.read()
            assert answer.content_type == "application/json"
            return Answer(answer.status, dict(answer.headers), json.loads(data) if data else None)

    async def chat(self, name: str = "coding", path: str = CHAT) -> Answer:
        return await self.call("POST", path, json.dumps({"model": name}).encode())

    async def state(self) -> Any:
        return (await self.call("GET", STATE, headers=OPERATOR)).data

    async def usage(self, by: str = "") -> list[dict[str, Any]]:
        """All there is, in one row for each combination: a test takes less than a month."""
        answer = await self.call("GET", f"/api/v1/usage?step=month&by={by}", headers=OPERATOR)
        assert (answer.status, answer.data["state"]) == (200, "ok")
        return answer.data["rows"]

    async def models(self) -> dict[str, dict[str, Any]]:
        data = (await self.call("GET", "/v1/models")).data
        assert data["object"] == "list"
        assert all(model["object"] == "model" for model in data["data"])
        return {model["id"]: model["berth"] for model in data["data"]}

    async def until_loads_are(self, *phases: str) -> list[dict[str, Any]]:
        async with asyncio.timeout(5):
            while True:
                loads = (await self.state())["loads"]
                if [load["phase"] for load in loads] == [*phases]:
                    return loads
                await asyncio.sleep(0.01)


async def only_these(berth: Door, *keys: str) -> None:
    """The operator replaces all inference keys. Each is as in a key file, with its client."""

    async def call(method: str, path: str, body: object = None) -> Any:
        data = json.dumps(body).encode()
        answer = await berth.call(method, f"/api/v1/keys{path}", data, OPERATOR)
        assert answer.status == 200, answer
        return answer.data

    shown = await call("GET", "")
    for one in shown["inference"]:
        shown = await call("DELETE", f"/inference/{one['id']}?version={shown['version']}")
    for line in keys:
        key, _, client = line.partition(" client=")
        body = {"key": key, "client": client or None}
        shown = await call("POST", f"/inference?version={shown['version']}", body)


async def set_key(berth: Door, path: str, key: str | None) -> Answer:
    """The operator sets a key that Berth sends, or with None removes it."""
    shown = await berth.call("GET", "/api/v1/keys", headers=OPERATOR)
    path = f"/api/v1/keys/{path}?version={shown.data['version']}"
    if key is None:
        return await berth.call("DELETE", path, headers=OPERATOR)
    return await berth.call("PUT", path, json.dumps({"key": key}).encode(), OPERATOR)


@asynccontextmanager
async def door(files: Files, engine: FakeEngine) -> AsyncIterator[Door]:
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    checked = files.check()
    launcher = Launcher(engine)
    keys = checked.keys.take_over(checked.config, "berth.yml")
    doubts = Doubts.read(checked.config.data_dir / FILE_NAME)
    async with (
        engine.running(),
        new_engine_session() as session,
        catalog_of(checked.config, session, keys, checked.keys) as catalog,
        LoadRunner(
            checked.config, checked.names, checked.rejected, launcher, catalog, doubts
        ) as loads,
        Usage(checked.config.data_dir / USAGE_FILE, checked.config.usage_keep_days) as usage,
        AsyncExitStack() as stack,
    ):
        entries = Entries(checked, loads.set_names, loads.names_with_a_load, loads)
        if catalog is not None:
            catalog.watch(entries.use_inventory)
        front = FrontDoor(entries, loads, keys, session, catalog, usage)
        runner = new_runner(front.app(), shutdown_timeout=1)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        opened = Door(runner.addresses[0][1], launcher, loads, front)
        if catalog is not None:
            address = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            opened.hooks_port = address.getsockname()[1]
            await stack.enter_async_context(Hooks(entries, loads, catalog).listening(address))
        try:
            yield opened
        finally:
            await opened.session.close()
            await runner.cleanup()


async def echo(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    body = engine.received[-1].body
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
        % (len(body), body)
    )
    await writer.drain()


async def stream(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
    writer.write(STREAM_HEAD + chunk(b"data: 1\n\n"))
    await writer.drain()
    await engine.go_on.wait()
    writer.write(chunk(b"data: 2\n\n") + LAST_CHUNK)
    await writer.drain()


@pytest.fixture
def quick_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_runner_module, "ASK_EVERY_S", 0.05)
    monkeypatch.setattr(loads_module, "SETTLE_S", 0.05)


@pytest.mark.parametrize(("path", "task"), TEXT_PATHS.items())
@run_async
async def test_each_endpoint_reaches_the_load_with_only_the_model_changed(
    files: Files, path: str, task: str
) -> None:
    files.store["workloads"]["coding"]["profile"] = {"task": task}
    body = b'{"input": "x",  "top_k":40, "model" : "coding", "seed":1.0}'
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        for _ in range(2):
            answer = await berth.call("POST", path + "?a=b", body, USER | {"X-Client": "yes"})
            assert answer.status == 200
        assert len(berth.launcher.instances) == 1  # the second one used the same load
    for received in engine.received:
        assert received.line == f"POST {path}?a=b HTTP/1.1"
        assert received.body == body.replace(b"coding", b"coder")
        assert received.headers["x-client"] == "yes"


# With NAME where the engine puts its name for the model. The other ones are not Berth's to change.
ANSWERS = {
    CHAT: b'{"choices":[{"message":{"content":"\\"model\\":\\"coder\\""}}],"model":"NAME"}',
    "/v1/completions": b'{"model": "NAME","choices":[{"text":"hi","model":"coder"}]}',
    "/v1/responses": b'{"id":"r","model":"NAME","output":[{"model":"coder"}],"tools":[]}',
    "/v1/embeddings": b'{"data":[{"embedding":[0.10,-2e-3]}],"model":"NAME","object":"list"}',
    "/v1/rerank": b'{"model":"NAME","results":[{"index":0,"relevance_score":1.0}]}',
}
EVENTS = {
    CHAT: b'data: {"model":"NAME","choices":[{"delta":{"text":"\\"model\\":\\"coder\\""}}]}\n\n'
    b"data: [DONE]\n\n",
    "/v1/completions": b'data: {"choices":[{"text":"hi"}],"model":"NAME"}\n\n',
    "/v1/responses": b"event: response.created\n"
    b'data: {"type":"response.created","response":{"id":"r","model":"NAME"}}\n\n'
    b"event: response.output_text.delta\n"
    b'data: {"type":"response.output_text.delta","delta":"{\\"model\\":\\"coder\\"}"}\n\n',
}


@pytest.mark.parametrize("name", ["coding", "coder"], ids=["workload", "alias"])
@pytest.mark.parametrize("path", TEXT_PATHS)
@run_async
async def test_the_answer_has_the_name_the_client_asked_for(
    files: Files, path: str, name: str
) -> None:
    task = {"profile": {"task": TEXT_PATHS[path]}}
    files.store["workloads"]["coding"] |= task
    files.store["model_defaults"]["coder"] = task

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if b"stream" in engine.received[-1].body:
            events = EVENTS[path].replace(b"NAME", b"coder")
            writer.write(STREAM_HEAD + chunk(events) + LAST_CHUNK)
        else:
            body = ANSWERS[path].replace(b"NAME", b"coder")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        await writer.drain()

    async with door(files, FakeEngine(script)) as berth:
        for stream, sent in ((b"", ANSWERS), (b',"stream":true', EVENTS)):
            if path in sent:
                url = f"http://127.0.0.1:{berth.port}{path}"
                asked = b'{"model":"%s"%s}' % (name.encode(), stream)
                async with berth.session.post(url, data=asked, headers=USER) as answer:
                    assert answer.headers["Berth-Alias"] == "coder"
                    assert await answer.read() == sent[path].replace(b"NAME", name.encode())


@run_async
async def test_names_that_share_a_load_each_get_their_own_at_the_same_time(files: Files) -> None:
    names = ["coding", "other", "coder"]
    files.store["workloads"]["other"] = {"alias": "coder"}
    files.store["model_defaults"]["coder"] = {"profile": {"parallel": 3}}
    event = b'data: {"model":"coder"}\n\n'

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(STREAM_HEAD + chunk(event))
        await writer.drain()
        await engine.go_on.wait()
        writer.write(chunk(event) + LAST_CHUNK)
        await writer.drain()

    engine = FakeEngine(script)
    async with door(files, engine) as berth:

        async def ask(name: str) -> bytes:
            url = f"http://127.0.0.1:{berth.port}{CHAT}"
            data = json.dumps({"model": name})
            async with berth.session.post(url, data=data, headers=USER) as answer:
                assert answer.headers["Berth-Alias"] == "coder"
                return await answer.read()

        asking = [asyncio.create_task(ask(name)) for name in names]
        async with asyncio.timeout(5):
            while len(engine.received) < 3:
                await asyncio.sleep(0.01)
        [load] = (await berth.state())["loads"]
        assert load["in_flight"] == 3
        engine.go_on.set()
        assert await asyncio.gather(*asking) == [
            event.replace(b"coder", name.encode()) * 2 for name in names
        ]


@run_async
async def test_the_alias_is_the_one_that_answered_and_not_the_workloads_new_one(
    files: Files,
) -> None:
    files.add_file("second.gguf", 1_000_000)
    files.store["models"]["second"] = {
        "format": "gguf",
        "files": {"model": files.path("second.gguf")},
    }

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if len(engine.received) == 1:
            await engine.go_on.wait()
        body = b'{"error":{"message":"no"},"model":"x"}'
        writer.write(b"HTTP/1.1 500 Oops\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        await writer.drain()

    engine = FakeEngine(script)
    async with door(files, engine) as berth:
        first = asyncio.create_task(ask_coding(berth))
        await asyncio.wait_for(engine.got_request.wait(), 5)
        version = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data["version"]
        url = f"/api/v1/workloads/coding?version={version}&confirm=true"
        assert (await berth.call("PUT", url, b'{"alias":"second"}', OPERATOR)).status == 200
        assert await ask_coding(berth) == (500, "second", "coding")
        engine.go_on.set()
        assert await first == (500, "coder", "coding")
        # Berth's own errors name none.
        for name, path in (("nobody", CHAT), ("coding", "/v1/rerank")):
            assert "Berth-Alias" not in (await berth.chat(name, path)).headers


async def ask_coding(berth: Door) -> tuple[int, str, str]:
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    async with berth.session.post(url, data=b'{"model":"coding"}', headers=USER) as answer:
        model = json.loads(await answer.read())["model"]
        return answer.status, answer.headers["Berth-Alias"], model


@run_async
async def test_the_first_byte_arrives_while_the_engine_is_answering(files: Files) -> None:
    engine = FakeEngine(stream)
    async with (
        door(files, engine) as berth,
        post(berth.port, CHAT, b'{"model":"coding","stream":true}', USER) as answer,
    ):
        line, headers = await read_head(answer)
        assert line == "HTTP/1.1 200 OK"
        assert headers["content-type"] == "text/event-stream"
        await answer.readuntil(b"data: 1\n\n")
        [load] = (await berth.state())["loads"]
        assert load["in_flight"] == 1
        assert not engine.go_on.is_set()
        engine.go_on.set()
        assert b"data: 2\n\n" in await answer.readuntil(LAST_CHUNK)
        await asyncio.sleep(0.05)
        assert (await berth.state())["loads"][0]["in_flight"] == 0


@run_async
async def test_a_request_for_another_task_is_refused_and_loads_nothing(files: Files) -> None:
    files.store["workloads"]["search"] = {"alias": "coder", "profile": {"task": "embeddings"}}
    async with door(files, FakeEngine(echo)) as berth:
        for name, path in (("search", CHAT), ("search", "/v1/rerank"), ("coding", "/v1/rerank")):
            answer = await berth.chat(name, path)
            assert answer.error == (400, "wrong_task")
        assert answer.message == "coding is for chat, and this endpoint is for rerank."
        assert berth.launcher.instances == []


@run_async
async def test_what_berth_refuses(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "gone"}
    async with door(files, FakeEngine(echo)) as berth:
        answer = await berth.chat("nobody")
        assert answer.error == (404, "model_not_found")
        assert answer.message == "There is no workload or model named nobody."

        answer = await berth.chat("broken")
        assert answer.error == (503, "model_unavailable")
        assert "no registered model with the alias gone" in answer.message
        assert "Retry-After" not in answer.headers

        for body in (b"", b"[]", b'{"model":7}', b'{"messages":[]}', b'{"model":"a","model":"b"}'):
            assert (await berth.call("POST", CHAT, body)).status == 400
        zipped = USER | {"Content-Encoding": "gzip"}
        assert (await berth.call("POST", CHAT, b"not gzip!", zipped)).error == (400, None)

        assert (await berth.call("POST", "/v1/messages", b"{}")).error == (404, None)
        answer = await berth.call("GET", CHAT)
        assert answer.error == (405, None)
        assert answer.headers["Allow"] == "POST"
        assert berth.launcher.instances == []


@run_async
async def test_a_request_that_is_too_large(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("berth.forward.MAX_REQUEST_BYTES", 1000)
    async with door(files, FakeEngine(echo)) as berth:
        bomb = gzip.compress(b'{"model":"coding","x":"%s"}' % (b"x" * 2000))
        answer = await berth.call("POST", CHAT, bomb, USER | {"Content-Encoding": "gzip"})
        assert answer.error == (413, None)


@run_async
async def test_a_model_that_can_never_fit(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"memory_gb": 5}
    async with door(files, FakeEngine(echo)) as berth:
        answer = await berth.chat()
        assert answer.error == (503, "model_unavailable")
        assert "needs 5 GB" in answer.message
        assert "Retry-After" not in answer.headers
        assert "needs 5 GB" in (await berth.state())["rejected"]["coding"][0]


@run_async
async def test_the_hold_ends_and_the_load_goes_on(files: Files) -> None:
    files.host["hold_s"] = 0.2
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.start_s = 0.6
        answer = await berth.chat()
        assert answer.error == (503, "model_not_ready")
        assert answer.headers["Retry-After"] == "10"
        assert "still loading" in answer.message
        await berth.until_loads_are("loaded")
        assert (await berth.chat()).status == 200
        assert len(berth.launcher.instances) == 1


@run_async
async def test_an_engine_that_fails(files: Files) -> None:
    async def hang_up(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.transport.abort()

    async with door(files, FakeEngine(hang_up)) as berth:
        berth.launcher.start_error = EngineError("the engine ended with exit code 3")
        answer = await berth.chat()
        assert answer.error == (502, "load_failed")
        assert "exit code 3" in answer.message
        state = await berth.state()
        assert state["failed"]["coding"] == "the engine ended with exit code 3"
        assert state["failed_at"].keys() == state["failed"].keys()
        failed_at = datetime.fromisoformat(state["failed_at"]["coding"])
        assert timedelta(0) <= datetime.now(UTC) - failed_at < timedelta(seconds=10)

        berth.launcher.start_error = None
        answer = await berth.chat()  # the next request tries again
        assert answer.error == (502, None)
        assert answer.message == "The engine did not answer."
        [load] = await berth.until_loads_are("loaded")
        assert load["in_flight"] == 0
        state = await berth.state()
        assert state["failed"] == state["failed_at"] == {}


@pytest.mark.usefixtures("quick_questions")
@run_async
async def test_a_client_that_leaves_a_streamed_answer_frees_its_place_at_once(files: Files) -> None:
    engine = FakeEngine(stream)
    async with door(files, engine) as berth:
        async with post(berth.port, CHAT, b'{"model":"coding"}', USER) as answer:
            await answer.readuntil(b"data: 1\n\n")
            instance = berth.launcher.instances[0]
            instance.working_on = 1  # were it asked, the place would stay taken
        await asyncio.wait_for(engine.caller_left.wait(), 30)
        await asyncio.sleep(0.1)
        assert (await berth.state())["loads"][0]["in_flight"] == 0
        assert instance.asked == 0


@pytest.mark.parametrize(
    "head",
    [b"", STREAM_HEAD, STREAM_HEAD + chunk(b":\n\n")],
    ids=["no answer yet", "only the status", "only a ping"],
)
@pytest.mark.usefixtures("quick_questions")
@run_async
async def test_a_client_that_leaves_before_the_answer_keeps_its_place_until_the_engine_is_done(
    files: Files, head: bytes
) -> None:
    async def slow(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(head)
        await writer.drain()
        await engine.go_on.wait()

    engine = FakeEngine(slow)
    async with door(files, engine) as berth:
        async with post(berth.port, CHAT, b'{"model":"coding"}', USER) as answer:
            await engine.got_request.wait()
            instance = berth.launcher.instances[0]
            instance.working_on = 1
            if head:
                await read_head(answer)
            if head.endswith(chunk(b":\n\n")):
                await answer.readuntil(b":\n\n")
        await asyncio.wait_for(engine.caller_left.wait(), 30)
        await asyncio.sleep(0.2)
        assert (await berth.state())["loads"][0]["in_flight"] == 1
        instance.working_on = 0
        async with asyncio.timeout(5):
            while (await berth.state())["loads"][0]["in_flight"]:
                await asyncio.sleep(0.02)


@run_async
async def test_a_client_that_leaves_while_it_waits(files: Files) -> None:
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        berth.launcher.start_s = 0.4
        async with post(berth.port, CHAT, b'{"model":"coding"}', USER):
            [load] = await berth.until_loads_are("loading")
            assert load["queued"] == 1
        [load] = await berth.until_loads_are("loaded")
        assert (load["queued"], load["in_flight"]) == (0, 0)
        assert engine.received == []


@run_async
async def test_no_key_and_the_wrong_key_open_nothing(files: Files) -> None:
    by_hand = [("POST", "/api/v1/loads/x/unload"), ("POST", "/api/v1/requests/x/stop")]
    by_hand += [("POST", "/api/v1/measurements"), ("POST", "/api/v1/measurements/x/cancel")]
    everything = [("POST", path) for path in INFERENCE_PATHS]
    everything += [("GET", "/v1/models"), ("GET", STATE), *by_hand, ("GET", "/nothing")]
    async with door(files, FakeEngine(echo)) as berth:

        async def refused(method: str, path: str, headers: dict[str, str]) -> None:
            answer = await berth.call(method, path, b'{"model":"coding"}', headers)
            assert answer.error == (401, "invalid_api_key"), (method, path)
            assert answer.headers["WWW-Authenticate"] == "Bearer"

        for method, path in everything:
            await refused(method, path, {})
            await refused(method, path, {"Authorization": "Bearer guess"})
        for method, path in everything[:-1]:
            operator = path.startswith("/api/")
            await refused(method, path, USER if operator else OPERATOR)
        for path in ("/%61pi/v1/state", "/api/v1/st%61te", "/v1/../api/v1/state", "//api/v1/state"):
            reader, writer = await asyncio.open_connection("127.0.0.1", berth.port)
            key = "Authorization: Bearer inference-key"
            writer.write(f"GET {path} HTTP/1.1\r\nHost: a\r\n{key}\r\n\r\n".encode())
            line, _ = await read_head(reader)
            assert line.split()[1] in ("401", "404"), path
            writer.close()
        assert berth.launcher.instances == []


@run_async
async def test_keys_change_without_a_restart(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 200
        await only_these(berth, "new-key")
        assert (await berth.chat()).status == 401
        new = {"Authorization": "Bearer new-key"}
        assert (await berth.call("GET", "/v1/models", headers=new)).status == 200


@run_async
async def test_a_key_opens_the_same_with_a_name_and_without(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    files.store["workloads"]["words"] = {"alias": "coder", "profile": {"task": "embeddings"}}
    async with door(files, FakeEngine(echo)) as berth:
        await only_these(berth, "a-key client=story-app", "b-key")
        for key in ("a-key", "b-key"):
            headers = {"Authorization": f"Bearer {key}"}
            for path, task in INFERENCE_PATHS.items():
                name = "words" if task == "embeddings" else "coding"
                body = json.dumps({"model": name}).encode()
                answer = await berth.call("POST", path, body, headers)
                assert answer.status == (200 if task in ("chat", "embeddings") else 400), path
            assert (await berth.call("GET", "/v1/models", headers=headers)).status == 200
            assert (await berth.call("GET", "/nothing", headers=headers)).status == 404
            for method, path in (("GET", STATE), ("POST", "/api/v1/measurements")):
                assert (await berth.call(method, path, headers=headers)).status == 401


@run_async
async def test_no_client_and_no_engine_is_told_a_clients_name(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def script(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        if len(engine.received) == 1:
            await echo(engine, writer)
        else:
            writer.transport.abort()

    engine = FakeEngine(script)
    async with door(files, engine) as berth:
        await only_these(berth, "inference-key client=story-app")
        answers = [
            await berth.chat(),
            await berth.chat(),  # which the engine does not answer
            await berth.chat("nobody"),
            await berth.chat("coding", "/v1/rerank"),
            await berth.call("POST", CHAT, b"no JSON"),
            await berth.call("GET", "/v1/models"),
            await berth.call("GET", CHAT),
            await berth.call("GET", "/nothing"),
            await berth.call("GET", STATE),
        ]
    assert [one.status for one in answers] == [200, 502, 404, 400, 400, 200, 405, 404, 401]
    assert len(engine.received) == 2
    for text in (str(answers), str(engine.received)):
        assert "story-app" not in text


@run_async
async def test_no_key_reaches_the_engine(files: Files) -> None:
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        headers = USER | {"X-Api-Key": "inference-key"}
        assert (await berth.call("POST", CHAT, b'{"model":"coding"}', headers)).status == 200
    [received] = engine.received
    assert "inference-key" not in str(received.headers)


@run_async
async def test_the_model_list(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "gone"}
    files.store["workloads"]["search"] = {"alias": "coder", "profile": {"task": "embeddings"}}
    async with door(files, FakeEngine(echo)) as berth:
        models = await berth.models()
        assert models == {
            "coding": {"kind": "workload", "task": "chat", "ready": True, "load": "unloaded"},
            "chat": {"kind": "workload", "task": "chat", "ready": True, "load": "unloaded"},
            "broken": {"kind": "workload", "task": None, "ready": False, "load": "unloaded"},
            "search": {
                "kind": "workload",
                "task": "embeddings",
                "ready": True,
                "load": "unloaded",
            },
            "coder": {"kind": "alias", "task": "chat", "ready": True, "load": "unloaded"},
            "small": {"kind": "alias", "task": "chat", "ready": True, "load": "unloaded"},
        }
        berth.launcher.start_s = 0.3
        asking = asyncio.create_task(berth.chat())
        await berth.until_loads_are("loading")
        assert (await berth.models())["coder"]["load"] == "loading"
        await asking
        models = await berth.models()
        # The alias shares the workload's load, and the embeddings one does not.
        assert [models[name]["load"] for name in ("coding", "coder", "search")] == [
            *("loaded", "loaded", "unloaded")
        ]


@pytest.mark.parametrize(
    ("hide", "listed"),
    [
        ({}, {"coding", "chat", "broken", "coder", "small", "moved"}),
        ({"hide_without_workload": True}, {"coding", "chat", "broken"}),
        ({"hide_unservable": True}, {"coding", "chat", "coder", "small"}),
        ({"hide_without_workload": True, "hide_unservable": True}, {"coding", "chat"}),
    ],
)
@run_async
async def test_the_model_list_leaves_out_what_is_hidden(
    files: Files, hide: dict[str, bool], listed: set[str]
) -> None:
    files.store["workloads"]["broken"] = {"alias": "gone"}
    gone = {"format": "gguf", "files": {"model": files.path("moved.gguf")}}
    files.store["models"]["moved"] = gone
    async with door(files, FakeEngine(echo)) as berth:
        assert len(await berth.models()) == 6
        entries = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
        now = (await berth.call("GET", "/api/v1/settings", headers=OPERATOR)).data
        body = json.dumps(now["settings"] | {"model_list": hide}).encode()
        path = f"/api/v1/settings?version={now['version']}"
        assert (await berth.call("PUT", path, body, OPERATOR)).status == 200
        assert set(await berth.models()) == listed  # none of them is loaded
        # Nothing else changes.
        assert (await berth.chat("coder")).status == 200
        assert set(await berth.models()) == listed
        assert (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data == entries


async def context_lengths(berth: Door) -> dict[str, int | None]:
    listed = (await berth.call("GET", "/v1/models")).data["data"]
    fields = {"id", "object", "created", "owned_by", "max_model_len", "context_length"}
    fields |= {"architecture", "berth"}
    assert all(set(model) == fields for model in listed)
    # The same number under the name that other clients read.
    assert all(model["context_length"] == model["max_model_len"] for model in listed)
    return {model["id"]: model["max_model_len"] for model in listed}


def test_every_task_has_a_type_in_the_model_list() -> None:
    assert set(OUTPUT_MODALITIES) == set(get_args(Task))


@run_async
async def test_the_model_list_says_what_each_name_answers_with(files: Files) -> None:
    files.store["workloads"] |= {
        "search": {"alias": "coder", "profile": {"task": "embeddings"}},
        "order": {"alias": "coder", "profile": {"task": "rerank"}},
        "broken": {"alias": "gone"},
        # Its task is known, but it cannot be served.
        "no-draft": {"alias": "coder", "profile": {"drafting": True}},
    }
    async with door(files, FakeEngine(echo)) as berth:
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        assert {model["id"]: model["architecture"] for model in listed} == {
            **{
                name: {"output_modalities": ["text"]}
                for name in ("coding", "chat", "coder", "small")
            },
            "search": {"output_modalities": ["embeddings"]},
            "order": {"output_modalities": ["rerank"]},
            "broken": {"output_modalities": []},
            "no-draft": {"output_modalities": []},
        }


@run_async
async def test_the_model_list_has_the_context_length_of_each_name(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"context_length": 8192}}
    files.store["workloads"] |= {
        # For one request, so not the 65536 that the engine is given for both together.
        "long": {"alias": "coder", "profile": {"context_length": 32768, "parallel": 2}},
        "broken": {"alias": "gone"},
        "longer": {"alias": "coder", "profile": {"context_length": 65536}},
        "too-large": {"alias": "coder", "profile": {"context_length": 2048, "memory_gb": 1}},
    }
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        assert await context_lengths(berth) == {
            "coding": 8192,
            "coder": 8192,
            "long": 32768,
            "longer": 65536,  # above the engine's maximum, which is only for what Berth chooses
            # oMLX is told none, and these cannot be served.
            **dict.fromkeys(("chat", "small", "broken", "too-large")),
        }
        assert berth.launcher.instances == []
        assert engine.received == []


@run_async
async def test_the_model_list_has_the_default_context_length_of_the_engine(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        assert (await context_lengths(berth))["coding"] == 4096


@run_async
async def test_the_model_list_has_what_the_engine_gives_while_the_model_is_loaded(
    files: Files,
) -> None:
    files.store["workloads"]["long"] = {"alias": "coder", "profile": {"context_length": 32768}}
    async with door(files, FakeEngine(echo)) as berth:
        berth.launcher.context_cut_to = 2048
        berth.launcher.start_s = 0.3
        asking = asyncio.create_task(berth.chat())
        await berth.until_loads_are("loading")
        assert (await context_lengths(berth))["coding"] == 4096  # not known yet
        await asking
        lengths = await context_lengths(berth)
        # The alias shares the load, and the other workload has one of its own.
        assert [lengths[name] for name in ("coding", "coder", "long")] == [2048, 2048, 32768]

        berth.launcher.stop_s = 0.3
        [load] = (await berth.state())["loads"]
        unloading = asyncio.create_task(
            berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        )
        await berth.until_loads_are("unloading")
        assert (await context_lengths(berth))["coding"] == 4096
        # The next load of the same names, beside the one that is still unloading.
        berth.launcher.start_s, berth.launcher.context_cut_to = 0, 1024
        await unloading
        await berth.chat()
        assert (await context_lengths(berth))["coding"] == 1024


@run_async
async def test_state_and_unload(files: Files) -> None:
    engine = FakeEngine(stream)
    async with door(files, engine) as berth:
        state = await berth.state()
        assert state["loads"] == []
        assert state["memory"] == [
            {
                "engine": None,
                "capacity_bytes": 6_000_000,
                "used_bytes": 0,
                "measured_bytes": 0,
            },
            {
                "engine": "omlx",
                "capacity_bytes": 4_000_000,
                "used_bytes": 0,
                "measured_bytes": None,
            },
        ]
        host_memory = state["host_memory"]
        assert 0 < host_memory["available_bytes"] < host_memory["total_bytes"]  # of this machine
        assert host_memory["keep_free_bytes"] is None
        assert state["engines"] == [
            {
                "name": "omlx",
                "answers": True,
                "waits_for": None,
                "memory_pressure": None,
                "problems": [],
                "others": [],
            }
        ]
        assert state["workloads"][0] == {
            "name": "coding",
            "alias": "coder",
            "task": "chat",
            "engine": "llama",
            "draft": None,
        }

        async with post(berth.port, CHAT, b'{"model":"coding"}', USER) as answer:
            await answer.readuntil(b"data: 1\n\n")
            [load] = (await berth.state())["loads"]
            assert load["last_request_at"].endswith("+00:00")
            unload = f"/api/v1/loads/{load['id']}/unload"

            # A busy load is drained: its answer goes on, and it is still there.
            result = await berth.call("POST", unload, headers=OPERATOR)
            assert result.status == 202
            [before], [after] = load.pop("running_requests"), result.data.pop("running_requests")
            for time in ("age_s", "last_output_s"):
                assert 0 <= before.pop(time) <= after.pop(time) < 10
            assert before == after
            assert result.data == load | {"draining": "unload"}
            assert berth.launcher.alive() != []
            engine.go_on.set()
            await answer.readuntil(LAST_CHUNK)
        await berth.until_loads_are()
        assert berth.launcher.alive() == []

        result = await berth.call("POST", unload, headers=OPERATOR)
        assert result.error == (404, "load_not_found")

        # The next request loads it again. One that is loading cannot be unloaded.
        berth.launcher.start_s = 0.3
        asking = asyncio.create_task(berth.chat())
        [load] = await berth.until_loads_are("loading")
        result = await berth.call("POST", f"/api/v1/loads/{load['id']}/unload", headers=OPERATOR)
        assert result.error == (409, "not_possible")
        async with asyncio.timeout(5):
            while len(engine.received) < 2:
                await asyncio.sleep(0.01)
        asking.cancel()


@run_async
async def test_nothing_private_is_answered_or_logged(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    seen = []
    async with door(files, FakeEngine(echo)) as berth:
        for body in (
            b'{"model":"coding","p":"PRIVATE"}',
            b'{"p":"PRIVATE"',
            b'{"model":"PRIVATE"}',
        ):
            await berth.call("POST", CHAT, body)
        # The errors aiohttp has for these quote the request.
        for head in ("Authorization: Bearer PRIVATE\x01", "Authorization Bearer PRIVATE"):
            reader, writer = await asyncio.open_connection("127.0.0.1", berth.port)
            writer.write(f"POST {CHAT} HTTP/1.1\r\nHost: a\r\n{head}\r\n\r\n".encode())
            assert "400" in (await read_head(reader))[0]
            writer.close()
        seen.append(await berth.state())
        seen.append(await berth.models())
        seen.append((await berth.chat("small")).data)
    assert "berth.http" in caplog.text
    for text in (caplog.text, json.dumps(seen)):
        for private in ("PRIVATE", "inference-key", "admin-key", "fake engine", "--port"):
            assert private not in text
    for text in (json.dumps(seen), "\n".join(r.getMessage() for r in caplog.records)):
        assert files.root.name not in text


@run_async
async def test_an_error_in_berth_itself_is_a_500_that_says_nothing(
    files: Files, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    quoted = "PRIVATE"  # not in the line below, which the log shows

    def fail(*args: object) -> None:
        raise ValueError(quoted)

    async with door(files, FakeEngine(echo)) as berth:
        monkeypatch.setattr(berth.loads, "state", fail)
        answer = await berth.call("GET", "/v1/models")
        assert answer.status == 500
        assert "PRIVATE" not in str(answer.data) + caplog.text
        assert "ValueError" in caplog.text
        assert "front_door.py" in caplog.text
        monkeypatch.undo()


# --- Measured memory ---


@run_async
async def test_state_has_measured_memory_beside_what_is_reserved(files: Files) -> None:
    files.store["workloads"]["search"] = {"alias": "coder", "profile": {"task": "embeddings"}}
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        # Far more than the budget: it is shown, and changes nothing.
        berth.launcher.instances[0].measured = Measured(50_000_000, "now")
        state = await berth.state()
        [load] = state["loads"]
        assert load["measured"] == {"bytes": 50_000_000, "when": "now"}
        assert state["memory"][0]["measured_bytes"] == 50_000_000
        assert state["memory"][0]["used_bytes"] == load["size_bytes"] < 6_000_000

        await berth.call("POST", "/v1/embeddings", b'{"model":"search"}')
        assert len(berth.launcher.alive()) == 2  # the other one was not evicted for it
        state = await berth.state()
        assert [load["measured"] is None for load in state["loads"]] == [False, True]
        assert state["memory"][0]["measured_bytes"] is None  # not known of one, so not of both

        berth.launcher.instances[1].measured = Measured(1_000_000, "now")
        assert (await berth.state())["memory"][0]["measured_bytes"] == 51_000_000


@run_async
async def test_a_load_is_held_back_while_the_host_would_not_keep_enough_free(files: Files) -> None:
    files.host["memory"]["keep_free_gb"] = 1_000_000  # more than any host has
    async with door(files, FakeEngine(echo)) as berth:
        chat = asyncio.create_task(berth.chat())
        [load] = await berth.until_loads_are("waiting")
        async with asyncio.timeout(5):
            while "too little free memory" not in (load["waits_for"] or ""):
                [load] = (await berth.state())["loads"]
        state = await berth.state()
        assert state["host_memory"]["keep_free_bytes"] == 10**15
        assert state["memory"][0]["used_bytes"] == 0
        assert berth.launcher.instances == []
        chat.cancel()


@run_async
async def test_a_measurement_that_fails_is_not_known_and_logged_without_its_text(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        berth.launcher.instances[0].measured = OSError("/private/path")
        [load] = (await berth.state())["loads"]
        assert (load["phase"], load["measured"]) == ("loaded", None)
        assert (await berth.chat()).status == 200
    assert "cannot be measured: OSError" in caplog.text
    assert "/private/path" not in caplog.text
