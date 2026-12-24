"""The transport, the launcher, the scheduler and all of Berth against a real `llama-server`.

Skipped unless both are set:

BERTH_TEST_LLAMA_SERVER   the path of the `llama-server` program
BERTH_TEST_CHAT_MODEL     the path of a GGUF chat model; a small one is enough

BERTH_TEST_EMBEDDING_MODEL, the path of a GGUF embedding model, adds embeddings and rerank.

Findings, with the version they were seen on: docs/design.md, "What `llama-server` does".
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from conftest import Files
from fake_engine import LAST_CHUNK, post, read_head
from serving import run_async, serving
from test_serve import USER, Berth

from berth.command_template import split_command
from berth.forward import is_ready, new_engine_session
from berth.instance import EngineError
from berth.launcher import OneModelLauncher
from berth.llama_server import build_command, check_command
from berth.load_runner import LoadRunner
from berth.processes import FILE_NAME, Started
from berth.profile import ALL_SETTINGS, EngineProfile, Layer, resolve_profile

PROGRAM = os.environ.get("BERTH_TEST_LLAMA_SERVER")
MODEL = os.environ.get("BERTH_TEST_CHAT_MODEL")
EMBEDDING_MODEL = os.environ.get("BERTH_TEST_EMBEDDING_MODEL")
CHAT = "/v1/chat/completions"

pytestmark = pytest.mark.skipif(
    not (PROGRAM and MODEL), reason="BERTH_TEST_LLAMA_SERVER and BERTH_TEST_CHAT_MODEL are not set"
)


def folders_of(model: str) -> list[str]:
    """The model's folder, and the one its file is in once links are followed, as in the Hugging
    Face cache, where a snapshot's files are links into its blobs."""
    given, real = Path(model).parent, Path(os.path.realpath(model)).parent
    return [str(given)] if given == real else [str(given), str(real)]


def chat(**settings: object) -> bytes:
    messages = [{"role": "user", "content": "Count upwards from one."}]
    return json.dumps({"model": "workload", "messages": messages, **settings}).encode()


@asynccontextmanager
async def llama_server(log: Path) -> AsyncIterator[tuple[str, aiohttp.ClientSession]]:
    """Start an instance with 2 parallel requests of 2048 tokens each and wait until it is ready."""
    assert PROGRAM and MODEL
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    template = (
        "llama-server --host 127.0.0.1 --port {port} --model {model} --alias {alias} --fit off "
        "--cache-ram 0 --ctx-size {total_context} --parallel {parallel}"
    )
    # The program is put in after splitting, because its path may hold spaces.
    command = (PROGRAM, *split_command(template)[1:])
    check_command(command)
    profile, reasons = resolve_profile(
        [Layer("test", EngineProfile(context_length=2048, parallel=2))],
        engine="llama-server",
        allowed=ALL_SETTINGS,
        context=None,
    )
    assert profile is not None, reasons
    arguments = build_command(
        command,
        port=port,
        alias="engine-name",
        model=Path(MODEL),
        projector=None,
        draft=None,
        profile=profile,
    )
    url = f"http://127.0.0.1:{port}"
    with log.open("wb") as output:
        process = subprocess.Popen(
            arguments, stdout=output, stderr=output, stdin=subprocess.DEVNULL
        )
        try:
            async with new_engine_session() as session:
                while not await is_ready(url, session):
                    assert process.poll() is None, log.read_text(errors="replace")[-2000:]
                    await asyncio.sleep(0.05)
                yield url, session
        finally:
            process.terminate()
            process.wait(10)


async def slots(url: str, session: aiohttp.ClientSession) -> list[dict[str, object]]:
    async with session.get(url + "/slots") as answer:
        return await answer.json()


async def wait_busy(url: str, session: aiohttp.ClientSession, count: int) -> None:
    async with asyncio.timeout(15):
        while sum(bool(slot["is_processing"]) for slot in await slots(url, session)) != count:
            await asyncio.sleep(0.02)


@run_async
async def test_llama_server_through_berth(tmp_path: Path) -> None:
    async with llama_server(tmp_path / "engine.log") as (url, session), serving(url) as port:
        # --ctx-size is the total: each parallel request gets its share.
        assert [slot["n_ctx"] for slot in await slots(url, session)] == [2048, 2048]

        # The first chunk arrives while the engine is still working on the answer.
        body = chat(stream=True, max_tokens=40, ignore_eos=True)
        async with post(port, CHAT, body) as answer:
            line, headers = await read_head(answer)
            assert line == "HTTP/1.1 200 OK"
            assert headers["content-type"].startswith("text/event-stream")
            await answer.readuntil(b"data: ")
            await wait_busy(url, session, 1)
            rest = await answer.readuntil(LAST_CHUNK)
            assert b"[DONE]" in rest

        # An engine error is passed on.
        async with post(port, CHAT, b'{"model":"workload"}') as answer:
            line, headers = await read_head(answer)
            assert line == "HTTP/1.1 400 Bad Request"
            error = json.loads(await answer.readexactly(int(headers["content-length"])))
            assert error["error"]["type"] == "invalid_request_error"

        # A client that leaves a streamed answer frees the engine. `llama-server` does not notice
        # one that leaves an answer that is not streamed, so that is not tested here.
        body = chat(stream=True, max_tokens=1500, ignore_eos=True)
        async with post(port, CHAT, body) as answer:
            await answer.readuntil(b"data: ")
            await wait_busy(url, session, 1)
        await wait_busy(url, session, 0)


def on_file(files: Files) -> list[Started]:
    text = (files.root / "data" / FILE_NAME).read_text()
    return [Started(*each) for each in json.loads(text)["instances"]]


@run_async
async def test_the_launcher(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    assert PROGRAM and MODEL
    engine = files.host["engines"]["llama"]
    engine["command"] = engine["command"].replace(
        f'"{sys.executable}" "fake engine.py"', f'"{PROGRAM}"'
    )
    engine["ports"] = "29100-29101"
    engine["context_length"]["default"] = 2048
    files.host["models"]["folders"] += folders_of(MODEL)
    files.host["memory"]["budget_gb"] = 100
    files.store["models"]["coder"]["files"]["model"] = MODEL
    files.store["models"]["broken"] = {
        "format": "gguf",
        "files": {"model": files.path("draft.gguf")},
    }
    checked = files.check()
    assert not checked.problems

    # A Berth that crashes leaves its engine instance running.
    helper = Path(__file__).parent / "crashing_berth.py"
    crashed = await asyncio.to_thread(
        subprocess.run, [sys.executable, helper, files.config_path], capture_output=True, text=True
    )
    assert crashed.stdout, crashed.stderr
    [left] = on_file(files)
    assert left.running()

    async with (
        new_engine_session() as session,
        OneModelLauncher(checked.config, session) as launcher,
    ):
        assert not left.running()

        # A failed load.
        with pytest.raises(EngineError, match="ended with exit code"):
            await launcher.new_instance(checked.names["broken"]).start()
        assert "error loading model" in caplog.text

        # On the port of the instance that was left over.
        instance = launcher.new_instance(checked.names["coder"])
        await instance.start()
        assert instance.url == crashed.stdout.strip()
        assert await instance.running_requests() == 0

        # A client that leaves an answer that is not streamed: the engine works on.
        async with serving(instance.url) as port:
            async with post(port, CHAT, chat(max_tokens=60, ignore_eos=True)):
                while await instance.running_requests() == 0:
                    await asyncio.sleep(0.05)
            assert await instance.running_requests() == 1
            while await instance.running_requests() == 1:
                await asyncio.sleep(0.05)
            # The engine repeats this one in its output.
            async with post(port, CHAT, chat(max_tokens=1, grammar="PRIVATE")) as answer:
                assert (await read_head(answer))[0] == "HTTP/1.1 400 Bad Request"

        # It ends by itself.
        [running] = on_file(files)
        process = running.running()
        assert process is not None
        process.kill()
        assert "ended with exit code" in str(await instance.wait_exited())
        assert "PRIVATE" not in caplog.text

        # The next start works, and stopping it leaves nothing.
        instance = launcher.new_instance(checked.names["coder"])
        await instance.start()
        [running] = on_file(files)
        await instance.stop()
        assert await instance.wait_exited() is None
        assert not running.running()

        # The scheduler starts it for a request, and stops it at the end.
        async with LoadRunner(checked.config, checked.names, checked.rejected, launcher) as runner:
            async with (
                runner.place("coding") as place,
                serving(place.url, place.model) as port,
                post(port, CHAT, chat(max_tokens=5)) as answer,
            ):
                assert (await read_head(answer))[0] == "HTTP/1.1 200 OK"
            [running] = on_file(files)

            # A client that leaves keeps its place until the engine is done.
            async def client() -> None:
                async with (
                    runner.place("coding") as place,
                    serving(place.url) as port,
                    post(port, CHAT, chat(max_tokens=60, ignore_eos=True)) as answer,
                ):
                    await read_head(answer)

            leaving = asyncio.create_task(client())
            await wait_busy(place.url, session, 1)
            leaving.cancel()
            await asyncio.wait({leaving})
            assert [load.in_flight for load in runner.state().loads] == [1]
            async with asyncio.timeout(60):
                while runner.state().loads[0].in_flight:
                    await asyncio.sleep(0.05)
            await wait_busy(place.url, session, 0)
        assert not running.running()


@run_async
async def test_drafts(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    """The model as its own draft, and an embedding model as one that cannot be used."""
    assert PROGRAM and MODEL
    berth = Berth(files)
    use_real_models(berth)
    drafts = {"itself": MODEL}
    if EMBEDDING_MODEL:
        drafts["other"] = EMBEDDING_MODEL
    files.store["models"]["coder"]["drafts"] = drafts
    files.host["engines"]["llama"]["context_length"]["default"] = 512
    for name in drafts:
        profile = {"drafting": True, "draft": name}
        files.store["workloads"][name] = {"alias": "coder", "profile": profile}
    async with berth.running() as task:
        for name in drafts:
            body = {"model": name, "max_tokens": 20, "messages": [{"role": "user", "content": "1"}]}
            status, answer = await berth.call("POST", CHAT, body)
            if name == "other":
                assert status == 502
                assert "cannot use the draft" in answer["error"]["message"]
                assert "vocab" in caplog.text
                continue
            assert status == 200, answer
            assert answer["timings"]["draft_n"] > 0
            [load] = [load for load in await berth.loads() if name in load["names"]]
            assert load["draft"] == name
            assert load["size_bytes"] > 0
        berth.stop.ask()
        await task


def use_real_models(berth: Berth) -> None:
    assert PROGRAM and MODEL
    files = berth.files
    engine = files.host["engines"]["llama"]
    engine["command"] = (
        f'"{PROGRAM}" --host 127.0.0.1 --port {{port}} --model {{model}} --alias {{alias}} '
        "--fit off --cache-ram 0 --ctx-size {total_context} --parallel {parallel}"
    )
    engine["start_timeout_s"] = 300
    berth.engine.use(ports=3)
    files.host["memory"]["budget_gb"] = 100
    files.host["models"]["folders"] += folders_of(MODEL)
    files.store["models"]["coder"]["files"]["model"] = MODEL
    if EMBEDDING_MODEL:
        files.host["models"]["folders"] += folders_of(EMBEDDING_MODEL)
        files.store["models"]["vectors"] = {
            "format": "gguf",
            "files": {"model": EMBEDDING_MODEL},
        }
        for name, task in (("search", "embeddings"), ("sort", "rerank")):
            files.store["workloads"][name] = {
                "alias": "vectors",
                "profile": {"task": task, "context_length": 512},
            }


@run_async
async def test_all_of_berth(files: Files, caplog: pytest.LogCaptureFixture) -> None:
    berth = Berth(files)
    use_real_models(berth)
    async with berth.running() as task:

        async def ask(name: str, path: str, **body: object) -> dict[str, Any]:
            status, answer = await berth.call("POST", path, {"model": name, **body})
            assert status == 200, answer
            return answer

        async def in_flight() -> int:
            [load] = [load for load in await berth.loads() if "coding" in load["names"]]
            return load["in_flight"]

        def body(prompt: str, **settings: object) -> dict[str, object]:
            messages = [{"role": "user", "content": prompt}]
            return {"messages": messages, "max_tokens": 5, **settings}

        # Every endpoint, from a cold start.
        answer = await ask("coding", CHAT, **body("Say hello."))
        assert answer["model"] == "coding"
        assert (await ask("coding", "/v1/completions", prompt="One, two,", max_tokens=5))["choices"]
        assert (await ask("coding", "/v1/responses", input="Hello.", max_output_tokens=5))["output"]
        if EMBEDDING_MODEL:
            vectors = await ask("search", "/v1/embeddings", input=["one", "two"])
            assert len(vectors["data"]) == 2
            ranked = await ask("sort", "/v1/rerank", query="one", documents=["two", "one"])
            assert len(ranked["results"]) == 2

        @asynccontextmanager
        async def stream(prompt: str, **settings: object) -> AsyncIterator[aiohttp.ClientResponse]:
            url = f"http://127.0.0.1:{berth.port}{CHAT}"
            sent = {"model": "coding", **body(prompt, stream=True, max_tokens=400, **settings)}
            async with berth.session.post(url, json=sent, headers=USER) as answer:
                assert answer.status == 200
                yield answer

        # A client that leaves in the middle of a stream: its place is free at once.
        async with stream("Count from one to fifty in words.") as answer:
            await answer.content.readuntil(b"\n\n")
            assert await in_flight() == 1
        await asyncio.sleep(0.1)
        assert await in_flight() == 0
        await ask("coding", CHAT, **body("Say hello."))

        # One that leaves while the engine reads the prompt: once the engine says it is free.
        async with stream("PRIVATE " * 900, return_progress=True) as answer:
            assert b"prompt_progress" in await answer.content.readuntil(b"\n\n")
            assert await in_flight() == 1
        await asyncio.sleep(0.1)
        assert await in_flight() == 1
        while await in_flight():
            await asyncio.sleep(0.1)
        await ask("coding", CHAT, **body("Say hello."))

        # An engine that is gone in the middle of a stream, and the next request.
        async with stream("Count from one to fifty in words.") as answer:
            await answer.content.readuntil(b"\n\n")
            engines = [started.running() for started in berth.engine.on_file()]
            [engine] = [each for each in engines if each and "coder" in each.cmdline()]
            engine.kill()
            with pytest.raises(aiohttp.ClientError):
                await answer.content.read()
        while any("coding" in load["names"] for load in await berth.loads()):
            await asyncio.sleep(0.05)  # until then a request gets 502
        await ask("coding", CHAT, **body("Say hello."))

        # A stop lets the answer end.
        async with stream("Count from one to twenty in words.") as answer:
            await answer.content.readuntil(b"\n\n")
            berth.stop.ask()
            assert (await answer.content.read()).rstrip().endswith(b"data: [DONE]")
        await task
    assert berth.engine.on_file() == []
    assert "PRIVATE" not in caplog.text
