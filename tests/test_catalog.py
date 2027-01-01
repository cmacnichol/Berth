"""The questions Berth asks the catalog, and which answers count. The catalog is a fake that answers
as ModelHarbor's agent does, on a real socket."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from aiohttp import web
from conftest import Files
from fake_catalog import TOKEN, FakeCatalog
from fake_engine import FakeEngine
from serving import run_async

from berth import catalog as catalog_module
from berth.catalog import Catalog, Copying, NoAnswer, Ready, Refused
from berth.forward import new_engine_session
from berth.inventory import Inventory
from berth.key_store import KeyStore
from berth.problems import ConfigError
from berth.resolve import Resolved


class Berth:
    def __init__(self, asker: Catalog, load: Resolved, keys: KeyStore) -> None:
        self.catalog = asker
        self.keys = keys
        self.load = load
        self.used: list[Inventory] = []

    async def use(self, inventory: Inventory, url: str | None) -> None:
        self.used.append(inventory)


@asynccontextmanager
async def asking(
    files: Files, catalog: FakeCatalog, name: str = "coding", poll_s: float = 30
) -> AsyncIterator[Berth]:
    files.cache_inventory(catalog)
    files.use_catalog(catalog)
    files.host["catalog"]["inventory_poll_s"] = poll_s
    (files.root / "inference.keys").write_text("inference-key\n")
    (files.root / "admin.key").write_text("admin-key\n")
    checked = files.check()
    assert checked.config.catalog is not None
    store = checked.keys
    keys = store.take_over(checked.config, "berth.yml")
    async with (
        new_engine_session() as session,
        Catalog(checked.config.catalog, session, keys, lambda: store.catalog_token) as asker,
    ):
        yield Berth(asker, checked.names[name], store)


async def until(true: Any, seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not true():
            await asyncio.sleep(0.01)


def answer(status: int, body: Any, **headers: str) -> web.Response:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return web.Response(status=status, body=data, headers=headers)


@run_async
async def test_the_questions_are_what_the_catalog_takes(files: Files, catalog: FakeCatalog) -> None:
    catalog.put("quick", "quick.gguf", listed=False)
    catalog.artifacts["coder"].drafts.append("quick")
    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    async with catalog.running():
        async with asking(files, catalog) as berth:
            ready = await berth.catalog.prepare(berth.load, "id-1")
            assert ready == Ready(
                {"model": catalog.root / "coder.gguf", "draft": catalog.root / "quick.gguf"},
                berth.load.revisions,
            )
        async with asking(files, catalog, "coder") as berth:
            assert isinstance(await berth.catalog.prepare(berth.load, "id-2"), Ready)
    assert catalog.bodies == [
        {"alias": "coder", "draft": "quick", "request_id": "id-1"},
        {"alias": "coder", "draft": None, "request_id": "id-2"},
    ]
    assert [set(said.split(",")) for said in catalog.roles] == [
        {"model", "mmproj", "draft", "ple", "codec"}
    ] * 2
    for headers in catalog.headers:
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert headers["Content-Type"] == "application/json"
        assert "User-Agent" not in headers


@run_async
async def test_a_copy_and_a_refusal(files: Files, catalog: FakeCatalog) -> None:
    coder = catalog.put("coder", "coder.gguf", on_tier=False, copied=400_000)
    async with catalog.running(), asking(files, catalog) as berth:
        copying = await berth.catalog.prepare(berth.load, "1")
        assert copying == Copying(400_000, 1_000_000, 5)
        for says in (True, False):
            coder.waits_for_unload = says
            copying = await berth.catalog.prepare(berth.load, "1")
            assert copying == Copying(400_000, 1_000_000, 5, waits_for_unload=says)
        coder.refusal = "it waits for the user's approval."
        with pytest.raises(Refused) as stop:
            await berth.catalog.prepare(berth.load, "1")
        assert str(stop.value) == "it waits for the user's approval"
        assert berth.catalog.status.answers
        catalog.artifacts.clear()
        with pytest.raises(Refused, match="unknown alias 'coder'"):
            await berth.catalog.prepare(berth.load, "1")


LEAKS = [
    ("GET http://catalog.example.lan:8190/files?token=abc123 failed", "GET ... failed"),
    ("cannot connect to 192.0.2.20:8190", "cannot connect to ..."),
    ("cannot open \\\\nas.example.lan\\models\\model.gguf", "cannot open .../model.gguf"),
    ("cannot open file:///srv/models/model.gguf", "cannot open .../model.gguf"),
    ("~/models/hf/model.gguf is gone", ".../model.gguf is gone"),
    ("[/srv/models/model.gguf] is gone", "[.../model.gguf] is gone"),
    ("the key sk-test-1234567890 is not valid", "the key ... is not valid"),
    ("no room for /srv/my models/hf/model.gguf", "no room for .../model.gguf"),
]
"""A reason with something private in it, and what is shown of it."""
PRIVATE = re.compile(
    r"://|token|nas|example|srv|models|hf|my|~|sk-"
    r"|(?<![0-9a-f])(abc123|192|8190|1234567890)(?![0-9a-f])"  # not by chance inside an ID
)


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        *LEAKS,
        ("no room on /srv/store/hf/x for a.gguf", "no room on ... for a.gguf"),
        ("'C:\\ai\\models\\a.gguf' is in the way", "'.../a.gguf' is in the way"),
        ("coder is retired", "coder is retired"),
        ("it is retired", "it is retired"),
        ("two\nlines\x1b[31m", "two lines ..."),
        ("  ", "the catalog gives no reason"),
        ("/srv/models: 192.0.2.20", "the catalog gives a reason that Berth does not show"),
        ("word " * 100, "word " * 59 + "word..."),
    ],
)
@run_async
async def test_a_reason_is_shown_without_folders_and_on_one_line(
    files: Files, catalog: FakeCatalog, reason: str, shown: str
) -> None:
    catalog.artifacts["coder"].refusal = reason
    async with catalog.running(), asking(files, catalog) as berth:
        with pytest.raises(Refused) as stop:
            await berth.catalog.prepare(berth.load, "1")
    assert str(stop.value) == shown


@run_async
async def test_a_reason_keeps_the_aliases_that_berth_knows(
    files: Files, catalog: FakeCatalog
) -> None:
    """Those of the load at once, and any other once the inventory has it."""
    catalog.put("team/writer-7b", "writer.gguf")
    catalog.put("quick-1b", "quick.gguf", listed=False)
    catalog.artifacts["coder"].drafts.append("quick-1b")
    files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    catalog.artifacts["coder"].refusal = "coder, 'quick-1b' and team/writer-7b, not other-7b"
    async with catalog.running(), asking(files, catalog) as berth:
        with pytest.raises(Refused) as stop:
            await berth.catalog.prepare(berth.load, "1")
        assert str(stop.value) == "coder, 'quick-1b' and ... not ..."
        berth.catalog.watch(berth.use)
        await until(lambda: berth.used)
        with pytest.raises(Refused) as stop:
            await berth.catalog.prepare(berth.load, "1")
        assert str(stop.value) == "coder, 'quick-1b' and team/writer-7b, not ..."


READY = {"state": "ready", "files": {"model": "/x.gguf"}, "revisions": {"model": "r"}}
COPYING = {"state": "preparing", "done_bytes": 1, "total_bytes": 2, "retry_after_s": 5}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, READY | {"state": "done"}, "cannot be used: prepare: state"),
        (200, READY | {"files": {"model": "x.gguf"}}, "prepare: files.model: must be an absolute"),
        (200, {"state": "ready", "revisions": {"model": "r"}}, "prepare: files: is required"),
        (200, {"state": "ready", "files": {}, "revisions": {"model": "r"}}, "the same roles"),
        (200, {"state": "preparing", "done_bytes": 1}, "cannot be used"),
        (200, b"<html>", "prepare: is not valid JSON"),
        (202, {"state": "preparing", "done_bytes": 1, "total_bytes": 2}, "retry_after_s: is req"),
        (202, READY, "cannot be used"),
        (202, COPYING | {"waits_for_unload": "no"}, "waits_for_unload: "),
        (409, {"error": "another request is running"}, "prepare: state: is required"),
        (409, {"state": "refused"}, "reason: is required"),
        (400, {"error": "x"}, "status 400: it does not take Berth's question"),
        (401, {"error": "x"}, "status 401: it does not accept the token"),
        (403, {"error": "x"}, "status 403: it does not accept the token"),
        (404, {"error": "x"}, "status 404: it has no such hook"),
        (415, {"error": "x"}, "status 415: it does not take Berth's question"),
        (422, {"error": "x"}, "status 422: it does not take Berth's question"),
        (502, {"error": "PRIVATE"}, "status 502"),
        (201, READY, "status 201"),
        (500, b"PRIVATE", "status 500"),
    ],
)
@run_async
async def test_anything_else_is_no_answer(
    files: Files,
    catalog: FakeCatalog,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: Any,
    expected: str,
) -> None:
    async with catalog.running(), asking(files, catalog) as berth:
        catalog.answers["prepare"] = answer(status, body)
        for _ in range(2):
            with pytest.raises(NoAnswer) as stop:
                await berth.catalog.prepare(berth.load, "1")
            assert expected in str(stop.value)
        assert berth.catalog.status.problem == str(stop.value)
        assert not berth.catalog.status.answers
        del catalog.answers["prepare"]
        assert isinstance(await berth.catalog.prepare(berth.load, "1"), Ready)
        assert berth.catalog.status.answers
    assert caplog.text.count(expected) == 1  # once, and not for every request
    for private in (TOKEN, "PRIVATE", str(files.root)):
        assert private not in caplog.text + str(stop.value)


NAMES = ("/srv/models/x.gguf", "sk-test-1234567890", "http://192.0.2.20:8190/?token=abc123")
"""That a catalog could send where Berth expects a role, or a name of its own."""


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("where", ["a role of files", "a role of revisions", "twice"])
@run_async
async def test_an_answer_that_cannot_be_used_is_not_quoted(
    files: Files, catalog: FakeCatalog, caplog: pytest.LogCaptureFixture, where: str, name: str
) -> None:
    bodies = {
        "a role of files": json.dumps(READY | {"files": {name: "x"}}),
        "a role of revisions": json.dumps(READY | {"files": {}, "revisions": {name: 1}}),
        "twice": f'{{"state": "ready", "{name}": 1, "{name}": 2}}',
    }
    async with catalog.running(), asking(files, catalog) as berth:
        catalog.answers["prepare"] = answer(200, bodies[where].encode())
        with pytest.raises(NoAnswer) as stop:
            await berth.catalog.prepare(berth.load, "1")
    said = str(stop.value)
    assert said.startswith("the catalog's answer cannot be used: prepare: ")
    assert berth.catalog.status.problem == said
    assert said in caplog.text
    assert name not in caplog.text


@run_async
async def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(
    files: Files, catalog: FakeCatalog
) -> None:
    async def nothing(engine: FakeEngine, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

    elsewhere = FakeEngine(nothing)
    async with elsewhere.running(), catalog.running(), asking(files, catalog) as berth:
        for hook in ("inventory", "prepare"):
            catalog.answers[hook] = answer(307, b"", Location=f"{elsewhere.url}/v1/{hook}")
        berth.catalog.watch(berth.use)
        with pytest.raises(NoAnswer, match="status 307"):
            await berth.catalog.prepare(berth.load, "1")
        await until(lambda: "inventory" in catalog.asked)
        await berth.catalog.refresh()
    assert elsewhere.received == []
    assert berth.used == []


@run_async
async def test_no_connection_a_slow_and_an_endless_answer(
    files: Files, catalog: FakeCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_module, "PREPARE_S", 0.2)
    monkeypatch.setattr(catalog_module, "LONGEST_ANSWER", 1000)
    async with catalog.running():
        catalog.artifacts["coder"].on_tier = False
        async with asking(files, catalog) as berth:
            catalog.answers["prepare"] = None
            with pytest.raises(NoAnswer, match="does not answer in time"):
                await berth.catalog.prepare(berth.load, "1")
            catalog.answers["prepare"] = answer(200, b" " * 2000)
            with pytest.raises(NoAnswer, match="too long"):
                await berth.catalog.prepare(berth.load, "1")
    monkeypatch.setattr(catalog_module, "PREPARE_S", 10)  # Windows takes 2 s to refuse
    async with asking(files, catalog) as berth:
        with pytest.raises(NoAnswer) as stop:
            await berth.catalog.prepare(berth.load, "1")
        assert str(stop.value) == "the catalog does not answer"


@run_async
async def test_the_inventory_is_asked_for_on_a_timer_and_after_a_prepare(
    files: Files, catalog: FakeCatalog
) -> None:
    async with catalog.running(), asking(files, catalog) as berth:
        berth.catalog.watch(berth.use)
        await until(lambda: len(berth.used) == 1)
        await berth.catalog.prepare(berth.load, "1")
        await until(lambda: len(berth.used) == 2)
        assert catalog.asked == ["inventory", "prepare coder None", "inventory"]
        catalog.artifacts["coder"].refusal = "no"
        with pytest.raises(Refused):
            await berth.catalog.prepare(berth.load, "1")
        await until(lambda: len(berth.used) == 3)

    catalog.asked.clear()
    async with catalog.running(), asking(files, catalog, poll_s=0.05) as berth:
        berth.catalog.watch(berth.use)
        await until(lambda: len(berth.used) == 3)


@run_async
async def test_a_bad_inventory_is_not_used_and_the_next_good_one_is(
    files: Files, catalog: FakeCatalog, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with catalog.running(), asking(files, catalog) as berth:
        whole = json.dumps(catalog.inventory()).encode()
        berth.catalog.watch(berth.use)
        await until(lambda: len(berth.used) == 1)
        for bad in (
            answer(200, whole[: len(whole) // 2]),
            answer(200, {"generated_at": "now"}),
            answer(202, whole),
            answer(502, {"error": "catalog is not reachable"}),
        ):
            catalog.answers["inventory"] = bad
            await berth.catalog.refresh()
            assert not berth.catalog.status.answers
        assert len(berth.used) == 1
        del catalog.answers["inventory"]
        await berth.catalog.refresh()
        assert len(berth.used) == 2 and berth.catalog.status.answers
    assert "the catalog answers inventory again" in caplog.text


@run_async
async def test_questions_for_the_inventory_at_the_same_time_share_one(
    files: Files, catalog: FakeCatalog
) -> None:
    async with catalog.running(), asking(files, catalog) as berth:
        berth.catalog.watch(berth.use)
        await until(lambda: len(berth.used) == 1)
        await asyncio.gather(*(berth.catalog.refresh() for _ in range(10)))
        assert len(berth.used) == 3  # the first of them, and one for all that came after it


@run_async
async def test_an_inventory_whose_address_is_changed_while_it_is_read_is_not_used(
    files: Files, catalog: FakeCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop, read = asyncio.get_running_loop(), catalog_module.read_inventory
    changed = []

    def slowly(data: bytes) -> Inventory:
        async def change() -> None:
            changed.append(1)
            berth.catalog.use(berth.catalog._config.model_copy(update={"url": "http://[::1]:1"}))

        if not changed:
            asyncio.run_coroutine_threadsafe(change(), loop).result(5)
        return read(data)

    monkeypatch.setattr(catalog_module, "read_inventory", slowly)
    async with catalog.running(), asking(files, catalog) as berth:
        berth.catalog.watch(berth.use)
        await until(lambda: "does not answer" in str(berth.catalog.status.problem))
        assert changed and berth.used == []


# --- The token ---


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("", "catalog.token_file: it holds no key"),
        ("two words", "catalog.token_file: it must hold one key"),
        ("a\nb", "catalog.token_file: it must hold one key"),
        ("admin-key", "catalog.token_file: this is also one of Berth's own keys"),
        ("inference-key", "catalog.token_file: this is also one of Berth's own keys"),
    ],
)
@run_async
async def test_a_token_that_cannot_be_used_stops_the_start(
    files: Files, catalog: FakeCatalog, monkeypatch: pytest.MonkeyPatch, token: str, expected: str
) -> None:
    write = files.write

    def with_token() -> Any:
        (files.root / "hook.token").write_text(token)
        return write()

    monkeypatch.setattr(files, "write", with_token)
    with pytest.raises(ConfigError, match=expected) as stop:
        async with asking(files, catalog):
            pass
    assert "words" not in str(stop.value)


@run_async
async def test_a_new_token_works_at_once_and_none_asks_nothing(
    files: Files, catalog: FakeCatalog, caplog: pytest.LogCaptureFixture
) -> None:
    async with catalog.running(), asking(files, catalog) as berth:
        await berth.keys.set_catalog("wrong-token", berth.keys.version)
        with pytest.raises(NoAnswer, match="does not accept the token"):
            await berth.catalog.prepare(berth.load, "1")
        await berth.keys.set_catalog(TOKEN, berth.keys.version)
        assert isinstance(await berth.catalog.prepare(berth.load, "1"), Ready)
        await berth.keys.set_catalog(None, berth.keys.version)
        with pytest.raises(NoAnswer, match="has no token for the catalog"):
            await berth.catalog.prepare(berth.load, "1")
    assert "wrong-token" not in caplog.text
