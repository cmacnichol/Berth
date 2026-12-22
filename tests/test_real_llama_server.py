"""The transport against a real `llama-server`. Skipped unless both variables are set:

BERTH_TEST_LLAMA_SERVER   the path of the `llama-server` program
BERTH_TEST_CHAT_MODEL     the path of a GGUF chat model; a small one is enough

Findings, with the version they were seen on: docs/design.md, "What `llama-server` does".
"""

import asyncio
import json
import os
import socket
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
from fake_engine import LAST_CHUNK, post, read_head
from serving import run_async, serving

from berth.forward import is_ready, new_engine_session
from berth.llama_server import build_command, check_command, split_command
from berth.profile import ALL_SETTINGS, EngineProfile, Layer, resolve_profile

PROGRAM = os.environ.get("BERTH_TEST_LLAMA_SERVER")
MODEL = os.environ.get("BERTH_TEST_CHAT_MODEL")
CHAT = "/v1/chat/completions"

pytestmark = pytest.mark.skipif(
    not (PROGRAM and MODEL), reason="BERTH_TEST_LLAMA_SERVER and BERTH_TEST_CHAT_MODEL are not set"
)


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
        "--ctx-size {total_context} --parallel {parallel}"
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
