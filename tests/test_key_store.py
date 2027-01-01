"""The keys that Berth keeps itself: how they are taken over, what a bad file does, and edits."""

import asyncio
import json
import logging
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import Files
from fake_catalog import FakeCatalog
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import OPERATOR, Answer, Door, door, echo, only_these, set_key
from test_management import code

from berth.cli import main
from berth.key_store import FILE_NAME, KeyStore
from berth.problems import ConfigError
from berth.resolve import Checked


@pytest.fixture(autouse=True)
def keys_of_the_host(files: Files) -> None:
    (files.root / "inference.keys").write_text("inference-key client=story-app\nkey-two\n")
    (files.root / "admin.key").write_text("admin-key\n")
    (files.root / "omlx.key").write_text("omlx-key\n")


def file_of(files: Files) -> Path:
    return files.root / "data" / FILE_NAME


def started(files: Files) -> Checked:
    """As after a start."""
    checked = files.check()
    checked.keys.take_over(checked.config, "berth.yml")
    checked.keys.write_taken()
    return checked


def clients(store: KeyStore) -> list[str]:
    return sorted(store.clients.values())


async def call(berth: Door, method: str, path: str = "", body: Any = None) -> Answer:
    data = b"" if body is None else json.dumps(body).encode()
    return await berth.call(method, f"/api/v1/keys{path}", data, OPERATOR)


async def shown(berth: Door) -> Any:
    answer = await call(berth, "GET")
    assert answer.status == 200
    return answer.data


# --- At a start ---


def test_the_first_start_takes_the_keys_over(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    files.check()
    assert not file_of(files).exists()  # checking writes nothing
    keys = started(files).keys
    assert clients(keys) == ["story-app", "unnamed"]
    assert keys.engine_key("omlx") == "omlx-key"
    text = file_of(files).read_text(encoding="utf-8")
    for key in ("inference-key", "key-two", "admin-key"):
        assert key not in text  # a digest is enough for these
    assert "keys.json now has the keys of the host config" in caplog.text
    for secret in ("inference-key", "omlx-key", str(files.root)):
        assert secret not in caplog.text
    if sys.platform != "win32":
        assert stat.S_IMODE(file_of(files).stat().st_mode) == 0o600


def test_from_then_on_only_the_file_counts(files: Files) -> None:
    started(files)
    (files.root / "inference.keys").unlink()
    (files.root / "omlx.key").write_text("another")
    checked = started(files)
    assert clients(checked.keys) == ["story-app", "unnamed"]
    assert checked.keys.engine_key("omlx") == "omlx-key"
    notes = [str(one) for one in checked.not_used if "Keys page" in str(one)]
    assert [one.partition(": is not used")[0] for one in notes] == [
        "berth.yml: keys.inference_file",
        "berth.yml: engines.omlx.admin_key_file",
    ]
    assert str(files.root) not in str(notes)


def test_a_host_config_without_any_key_but_the_admins(files: Files) -> None:
    del files.host["keys"]["inference_file"]
    del files.host["engines"]["omlx"]["admin_key_file"]
    checked = started(files)
    assert (checked.keys.clients, checked.keys.engine_key("omlx")) == ({}, None)
    assert not checked.problems
    assert not file_of(files).exists()


def test_what_the_host_config_names_later_is_taken_over_then(files: Files) -> None:
    where = files.host["keys"].pop("inference_file")
    assert clients(started(files).keys) == []
    files.host["keys"]["inference_file"] = where
    assert clients(started(files).keys) == ["story-app", "unnamed"]


@pytest.mark.parametrize(
    ("name", "text", "problem"),
    [
        ("inference.keys", "a-key\nSECRET SECRET\n", "inference_file: line 2 holds more than"),
        ("inference.keys", "a-key client=SECRET app\n", "line 1 has a wrong .* contain spaces"),
        ("admin.key", "key-two\n", "admin_file: line 1: this key is also an inference key"),
        ("omlx.key", "SECRET SECRET", "engines.omlx.admin_key_file: it must hold one key"),
    ],
)
def test_a_wrong_key_file_of_the_host_config_stops_the_first_start(
    files: Files, name: str, text: str, problem: str
) -> None:
    (files.root / name).write_text(text)
    with pytest.raises(ConfigError, match=problem) as stop:
        started(files)
    assert "SECRET" not in str(stop.value)
    assert not file_of(files).exists()


@pytest.mark.parametrize(
    "text",
    [
        "SECRET",
        "[]",
        '{"version": 1, "SECRET": 1}',
        '{"version": 1, "catalog": {"id": "0123456789abcdef", "key": "SECRET SECRET"}}',
        '{"version": 1, "inference": [{"id": "0123456789abcdef", "digest": "SECRET"}]}',
    ],
)
@run_async
async def test_berth_starts_with_a_file_it_cannot_use(
    files: Files, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    """No key counts then, also none of the host config: one of them may have been removed."""
    file_of(files).write_text(text)
    assert main(["check", "--config", str(files.write())]) == 1
    said = capsys.readouterr()
    assert "keys.json: cannot be used" in said.err
    assert "SECRET" not in said.out + said.err
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 401
        now = await shown(berth)
        [problem] = now["problems"]
        assert "SECRET" not in problem
        entries = await berth.call("GET", "/api/v1/entries", headers=OPERATOR)
        assert problem in entries.data["problems"]
        assert (now["inference"], now["engines"]) == ([], {"omlx": None})
        assert file_of(files).read_text() == text  # until the first edit
        await only_these(berth, "inference-key")
        assert (await berth.chat()).status == 200
        assert (await shown(berth))["problems"] == []
    checked = started(files)
    assert clients(checked.keys) == ["unnamed"]
    assert checked.keys.engine_key("omlx") is None


@run_async
async def test_the_catalog_as_the_source_without_a_token(
    files: Files, catalog: FakeCatalog
) -> None:
    async with catalog.running():
        files.use_catalog(catalog)
        del files.host["catalog"]["token_file"]
        async with door(files, FakeEngine(echo)) as berth:
            assert any(
                "no token for the catalog" in one for one in (await shown(berth))["problems"]
            )
            answer = await set_key(berth, "catalog", "hook-token")
            assert (answer.status, answer.data["problems"]) == (200, [])
            async with asyncio.timeout(5):  # it asks at once, and not in 30 s
                while (await berth.state())["catalog"]["inventory_at"] is None:
                    await asyncio.sleep(0.01)


# --- Edits ---


@run_async
async def test_a_key_is_added_changed_and_removed(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:

        async def status(key: str) -> int:
            headers = {"Authorization": f"Bearer {key}"}
            return (await berth.call("GET", "/v1/models", headers=headers)).status

        now = await shown(berth)
        assert now["inference"][0].keys() == {"id", "client", "set_at"}
        body = {"key": "new-key", "client": "app"}
        now = (await call(berth, "POST", f"/inference?version={now['version']}", body)).data
        assert await status("new-key") == 200
        new = now["inference"][-1]
        assert new["client"] == "app"

        # Only the name.
        path = f"/inference/{new['id']}?version="
        now = (await call(berth, "PUT", path + now["version"], {"client": None})).data
        assert now["inference"][-1] == {**new, "client": None}
        assert await status("new-key") == 200

        body = {"key": "newer-key", "client": "app"}
        now = (await call(berth, "PUT", path + now["version"], body)).data
        assert [await status("new-key"), await status("newer-key")] == [401, 200]
        assert (await call(berth, "PUT", path + now["version"], body)).status == 404

        path = f"/inference/{now['inference'][-1]['id']}?version={now['version']}"
        assert (await call(berth, "DELETE", path)).status == 200
        assert await status("newer-key") == 401
        await only_these(berth)
        assert await status("inference-key") == 401
    assert clients(started(files).keys) == []  # and none comes back from the host config


@run_async
async def test_a_removed_key_of_an_engine_stays_away(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        assert (await set_key(berth, "engines/omlx", None)).data["engines"] == {"omlx": None}
        assert code(await set_key(berth, "engines/omlx", None)) == (404, "key_not_found")
        assert code(await set_key(berth, "engines/llama", "a-key")) == (404, "key_not_found")
    assert started(files).keys.engine_key("omlx") is None


@pytest.mark.parametrize(
    ("method", "path", "body", "error", "reason"),
    [
        ("POST", "/inference", {"key": "SECRET SECRET"}, "invalid_key", "one key"),
        ("POST", "/inference", {"key": ""}, "invalid_key", "no key"),
        ("POST", "/inference", {"key": "admin-key"}, "invalid_key", "admin key"),
        ("POST", "/inference", {"key": "inference-key"}, "invalid_key", "already"),
        ("POST", "/inference", {"SECRET": "x"}, "invalid_entry", "key: is required"),
        ("POST", "/inference", {"key": ["SECRET"]}, "invalid_entry", "key"),
        ("PUT", "/catalog", {"key": "admin-key"}, "invalid_key", "Berth's own keys"),
        ("PUT", "/catalog", {"key": "inference-key"}, "invalid_key", "Berth's own keys"),
        ("PUT", "/engines/omlx", {"key": "SECRET\nSECRET"}, "invalid_key", "one key"),
    ],
)
@run_async
async def test_edits_that_are_refused(
    files: Files,
    caplog: pytest.LogCaptureFixture,
    method: str,
    path: str,
    body: Any,
    error: str,
    reason: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        answer = await call(berth, method, f"{path}?version={before['version']}", body)
        assert code(answer) == (400, error)
        assert reason in " ".join(answer.data["reasons"])
        assert await shown(berth) == before
        assert "SECRET" not in str(answer.data) + caplog.text
    assert not file_of(files).exists()


WRONG_CLIENTS = {
    "a space": ("SECRET app", "cannot contain spaces. Use '-', '_' or '.' instead, as in 'my-app'"),
    "a space and more": ("SECRET /" + "x" * 40, "cannot contain spaces. Use"),
    "another character": (
        "SECRET/app",
        "can have only the letters A to Z, digits, '-', '_' and '.",
    ),
    "too long": ("SECRET" + "x" * 35, "can have at most 40 characters"),
    "reserved": ("unnamed", "cannot be 'unnamed': Berth uses it for keys without a name"),
    "empty": ("", "cannot be empty"),
    "no text": (["SECRET"], "input should be a valid string"),
}


@pytest.mark.parametrize("edit", ["add", "change", "rename"])
@pytest.mark.parametrize(("name", "reason"), WRONG_CLIENTS.values(), ids=WRONG_CLIENTS)
@run_async
async def test_what_is_wrong_with_the_name_of_a_client(
    files: Files, caplog: pytest.LogCaptureFixture, edit: str, name: Any, reason: str
) -> None:
    caplog.set_level(logging.DEBUG)
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        body = {"client": name} if edit == "rename" else {"key": "SECRET-key", "client": name}
        path = "/inference" if edit == "add" else f"/inference/{before['inference'][0]['id']}"
        method = "POST" if edit == "add" else "PUT"
        answer = await call(berth, method, f"{path}?version={before['version']}", body)
        assert code(answer) == (400, "invalid_entry")
        [said] = answer.data["reasons"]
        assert said.startswith(f"Client: {reason}")
        assert answer.data["error"]["message"] == f"Not saved: {said}."
        assert await shown(berth) == before
        assert "SECRET" not in str(answer.data) + caplog.text
    assert not file_of(files).exists()


def test_a_wrong_name_in_the_file_is_said_to_be_one(files: Files) -> None:
    key = {"id": "0123456789abcdef", "digest": "0" * 64, "set_at": "2026-12-28T18:04:11+00:00"}
    file_of(files).parent.mkdir(exist_ok=True)
    text = json.dumps({"version": 1, "inference": [{**key, "client": "SECRET app"}]})
    file_of(files).write_text(text)
    problem = KeyStore.read(file_of(files)).problem
    assert problem is not None
    assert problem.startswith("cannot be used: the name of a client cannot contain spaces")
    assert "SECRET" not in problem


@run_async
async def test_a_stale_edit_changes_nothing_and_is_told_the_current_keys(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        old = (await shown(berth))["version"]
        await only_these(berth, "a-key client=app")
        answer = await call(berth, "PUT", f"/catalog?version={old}", {"key": "a-token"})
        assert code(answer) == (409, "stale_version")
        assert answer.data["keys"] == await shown(berth)
        assert answer.data["keys"]["catalog"] is None
        assert code(await call(berth, "PUT", "/catalog", {"key": "a-token"}))[0] == 400
        assert (await berth.state())["keys_version"] == answer.data["keys"]["version"]


@run_async
async def test_a_key_that_cannot_be_written_does_not_count(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        (files.root / "data" / f"{FILE_NAME}.new").mkdir()
        path = f"/inference?version={before['version']}"
        assert code(await call(berth, "POST", path, {"key": "a-key"})) == (500, "not_saved")
        assert await shown(berth) == before
        headers = {"Authorization": "Bearer a-key"}
        assert (await berth.call("GET", "/v1/models", headers=headers)).status == 401


@run_async
async def test_only_the_operator_sees_or_changes_keys_and_nothing_has_one(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with door(files, FakeEngine(echo)) as berth:
        for method, path in (
            ("GET", ""),
            ("POST", "/inference"),
            ("PUT", "/inference/x"),
            ("DELETE", "/inference/x"),
            ("PUT", "/catalog"),
            ("DELETE", "/catalog"),
            ("PUT", "/engines/omlx"),
            ("DELETE", "/engines/omlx"),
        ):
            assert (await berth.call(method, f"/api/v1/keys{path}")).status == 401
        seen = [
            (await set_key(berth, "catalog", "SECRET-a")).data,
            (await set_key(berth, "engines/omlx", "SECRET-b")).data,
        ]
        await only_these(berth, "SECRET-c client=app")
        for path in ("keys", "host", "state", "entries", "export", "settings", "settings/export"):
            seen.append((await berth.call("GET", f"/api/v1/{path}", headers=OPERATOR)).data)
        store = KeyStore.read(file_of(files))
    text = str(seen) + caplog.text + repr(vars(store)["_file"])
    assert "added an inference key" in caplog.text
    assert store.catalog_token == "SECRET-a"
    for private in ("SECRET", "omlx-key", *(digest.hex() for digest in store.clients)):
        assert private not in text
