"""The management API: editing what Berth serves while it serves. The engine is a fake."""

import asyncio
import json
import logging
import os
import shutil
import socket
from typing import Any
from urllib.parse import quote

import pytest
from conftest import FAKE_PROGRAM, Files, has_number
from fake_engine import LAST_CHUNK, FakeEngine, post
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, echo, stream
from test_resolve import followed, link, outside_paths  # noqa: F401

from berth import entries as entries_module
from berth.resolve import check
from berth.workloads_file import write_workloads_file


class Manager:
    """The operator, who knows the version from the last entries they saw."""

    def __init__(self, berth: Door) -> None:
        self.berth = berth
        self.version = ""

    async def entries(self) -> Any:
        answer = await self.call("GET", "entries")
        assert answer.status == 200
        return answer.data

    async def call(self, method: str, path: str, body: Any = None) -> Answer:
        data = b"" if body is None else json.dumps(body).encode()
        answer = await self.berth.call(method, f"/api/v1/{path}", data, OPERATOR)
        if answer.status == 200 and "workloads" in answer.data and "version" in answer.data:
            self.version = answer.data["version"] if path != "export" else self.version
        return answer

    async def edit(
        self, method: str, path: str, body: Any = None, *, confirm: bool = False
    ) -> Answer:
        if not self.version:
            await self.entries()
        query = f"?version={self.version}" + ("&confirm=true" if confirm else "")
        return await self.call(method, path + query, body)


def code(answer: Answer) -> tuple[int, str]:
    return answer.status, answer.data["error"]["code"]


def on_disk(files: Files) -> Any:
    return json.loads(files.store_path.read_text(encoding="utf-8"))


@pytest.fixture
def empty(files: Files) -> Files:
    files.store = {"version": 1}
    files.add_file("second.gguf", 1_000_000)
    return files


def gguf(files: Files, name: str, **more: Any) -> dict[str, Any]:
    return {"format": "gguf", "files": {"model": files.path(name)}, **more}


# --- Edits that work ---


@run_async
async def test_from_empty_to_a_workload_that_moves_while_an_answer_runs(empty: Files) -> None:
    engine = FakeEngine(stream)
    async with door(empty, engine) as berth:
        manager = Manager(berth)
        assert (await berth.chat()).error == (404, "model_not_found")
        for alias, file in (("first", "coder.gguf"), ("second", "second.gguf")):
            answer = await manager.edit("PUT", f"models/{alias}", gguf(empty, file))
            assert answer.status == 200, answer.data
        assert (await manager.edit("PUT", "workloads/coding", {"alias": "first"})).status == 200

        async with post(berth.port, CHAT, b'{"model":"coding"}', USER) as answer:
            await answer.readuntil(b"data: 1\n\n")
            queued = asyncio.create_task(
                berth.session.post(
                    f"http://127.0.0.1:{berth.port}{CHAT}", data=b'{"model":"coding"}', headers=USER
                )
            )
            async with asyncio.timeout(5):
                while (await berth.state())["loads"][0]["queued"] != 1:
                    await asyncio.sleep(0.01)

            moved = await manager.edit("PUT", "workloads/coding", {"alias": "second"})
            assert moved.data["workloads"]["coding"]["alias"] == "second"
            new = asyncio.create_task(
                berth.session.post(
                    f"http://127.0.0.1:{berth.port}{CHAT}", data=b'{"model":"coding"}', headers=USER
                )
            )
            async with asyncio.timeout(5):
                while len(engine.received) < 2:  # the new request does not wait for the old load
                    await asyncio.sleep(0.01)
            assert [json.loads(one.body)["model"] for one in engine.received] == ["first", "second"]
            assert not engine.go_on.is_set()

            engine.go_on.set()
            assert b"data: 2\n\n" in await answer.readuntil(LAST_CHUNK)
        for asked in (queued, new):
            (await asked).release()
        # The one that was queued before the edit stayed with the load it was given.
        assert [json.loads(one.body)["model"] for one in engine.received][2:] == ["first"]
        assert on_disk(empty)["workloads"] == {"coding": {"alias": "second", "profile": {}}}

    # What was edited is there after a restart, and checked as if written by hand.
    checked = check(empty.config_path)
    assert not checked.problems
    assert checked.names["coding"].alias == "second"


@run_async
async def test_options_are_kept_as_they_were_given(files: Files) -> None:
    given = {
        "threads": 4,
        "temp": 0.5,
        "swa-full": True,
        "no-warmup": False,
        "cache-type-k": "q8_0",
    }
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        body = {"alias": "coder", "profile": {"options": given}}
        assert (await manager.edit("PUT", "workloads/new", body)).status == 200
        shown = (await manager.entries())["workloads"]["new"]
        assert shown["profile"] == {"options": given}
        assert shown["served"]["options"] == {
            "cache-type-k": "q8_0",
            "no-warmup": False,
            "swa-full": True,
            "temp": 0.5,
            "threads": 4,
        }


@run_async
async def test_what_the_entries_show(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"context_length": 8192}}
    files.store["workloads"]["coding"]["profile"] = {"parallel": 2, "memory_gb": 0.003}
    files.store["workloads"]["broken"] = {"alias": "gone"}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        entries = await manager.entries()
        assert entries["version"] == (await berth.state())["version"]
        assert entries["problems"] == []
        assert entries["workloads"]["coding"] == {
            "alias": "coder",
            "profile": {"parallel": 2, "memory_gb": 0.003},
            "reasons": [],
            "switches_with": [],
            "served": {
                "engine": "llama",
                "engine_from": "host",
                "next_engine": None,
                "task": "chat",
                "context_length": 8192,
                "context": {
                    "supported": None,
                    "bound": None,
                    "model": None,
                    "set_by": "profile",
                    "picked_at_load": False,
                    "sized_at_load": False,
                    "warnings": [],
                },
                "parallel": 2,
                "drafting": False,
                "draft": None,
                "gpu_layers": None,
                "idle_unload_s": 900,
                "resident": False,
                "keep_loaded": "no",
                "prompt_cache": None,
                "options": {},
                "custom_options": [],
                "size_bytes": 3_000_000,
                "size_stated": True,
                "on_demand_bytes": 0,
            },
        }
        assert entries["models"]["coder"]["files"] == {"model": files.path("coder.gguf")}
        assert entries["models"]["coder"]["served"]["size_stated"] is False
        assert entries["model_defaults"]["coder"]["profile"] == {"context_length": 8192}
        broken = entries["workloads"]["broken"]
        assert broken["served"] is None
        assert broken["reasons"] == ["there is no registered model with the alias gone"]
        assert entries["workloads"]["chat"]["reasons"] == []
        assert entries["workloads"]["chat"]["served"]["context_length"] is None  # oMLX's own


@run_async
async def test_an_estimate_with_overhead_gb_is_shown(files: Files) -> None:
    files.host["engines"]["llama"]["overhead_gb"] = 0.002
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        served = (await Manager(berth).entries())["workloads"]["coding"]["served"]
        [load] = (await berth.state())["loads"]
        for shown in (served, load):
            assert (shown["size_bytes"], shown["size_stated"]) == (3_500_000, False)


@run_async
async def test_host_name_and_api_version(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        host = (await Manager(berth).call("GET", "host")).data
        assert (host["host"], host["api_version"]) == (socket.gethostname(), 1)
        assert host["model_source"] == "local"
        assert host["default_engine"] == {"gguf": "llama", "mlx": "omlx"}
        [llama, omlx] = host["engines"]
        assert llama["context_length"] == {"default": 4096, "max": 32768}
        assert set(llama) - {"support_options"} == {
            *("name", "formats", "settings", "tasks", "context_length")
        }
        assert "cache-ram" in [one["name"] for one in llama["support_options"]]
        assert llama["tasks"] == ["chat", "embeddings", "rerank"]
        assert (omlx["formats"], omlx["context_length"]) == (["mlx"], None)
        assert host["max_parallel"] == 256
        # They are what a name gets that states nothing.
        entries = (await Manager(berth).call("GET", "entries")).data
        served = entries["models"]["coder"]["served"]
        assert host["setting_defaults"].items() <= served.items()
        assert len(host["setting_defaults"]) == 5


@pytest.mark.parametrize("escaped", [True, False])
@run_async
async def test_a_name_with_a_slash(empty: Files, escaped: bool) -> None:
    async with door(empty, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        path = "models/" + quote("owner/repo:Q4@1", safe="" if escaped else "/:@")
        assert (await manager.edit("PUT", path, gguf(empty, "coder.gguf"))).status == 200
        assert (await berth.chat("owner/repo:Q4@1")).status == 200
        assert (await manager.edit("DELETE", path)).data["models"] == {}
        assert (await berth.chat("owner/repo:Q4@1")).status == 404


@run_async
async def test_a_model_default_applies_to_the_next_request(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await berth.chat("coder")
        profile = {"profile": {"context_length": 8192}}
        saved = await manager.edit("PUT", "model-defaults/coder", profile)
        assert saved.data["workloads"]["coding"]["served"]["context_length"] == 8192
        await berth.chat("coder")
        lengths = [one.load.profile.context_length for one in berth.launcher.instances]
        assert lengths == [4096, 8192]
        gone = await manager.edit("DELETE", "model-defaults/coder")
        assert gone.data["model_defaults"] == {}


# --- Versions ---


@run_async
async def test_a_stale_edit_is_refused_and_shown_the_newer_version(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        mine, theirs = Manager(berth), Manager(berth)
        await mine.entries()
        await theirs.entries()
        await theirs.edit("PUT", "workloads/coding", {"alias": "coder", "profile": {"parallel": 3}})
        for method, path, body in (
            ("PUT", "workloads/coding", {"alias": "coder"}),
            ("PUT", "workloads/other", {"alias": "coder"}),
            ("DELETE", "workloads/coding", None),
            ("POST", "import", {"version": 1}),
        ):
            answer = await mine.edit(method, path, body, confirm=True)
            assert code(answer) == (409, "stale_version")
            assert answer.data["entries"]["version"] == theirs.version != mine.version
            shown = answer.data["entries"]["workloads"]["coding"]
            assert shown["profile"] == {"parallel": 3}
        assert on_disk(files)["workloads"]["coding"]["profile"] == {"parallel": 3}

        answer = await mine.call("PUT", "workloads/coding", {"alias": "coder"})
        assert code(answer) == (400, "version_required")


@run_async
async def test_of_edits_at_the_same_moment_one_succeeds(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await manager.entries()
        query = f"?version={manager.version}"
        answers = await asyncio.gather(
            *(
                manager.call("PUT", f"workloads/new-{number}{query}", {"alias": "coder"})
                for number in range(8)
            )
        )
        assert sorted(answer.status for answer in answers) == [200] + [409] * 7
        assert len([name for name in on_disk(files)["workloads"] if name.startswith("new")]) == 1


@run_async
async def test_the_version_outlives_a_restart(files: Files) -> None:
    versions = []
    for _ in range(2):
        async with door(files, FakeEngine(echo)) as berth:
            versions.append((await Manager(berth).entries())["version"])
    assert versions[0] == versions[1]


# --- Edits that are refused ---


@pytest.mark.parametrize(
    ("path", "body", "status", "expected"),
    [
        ("workloads/new", {"alias": "gone"}, 422, "no registered model with the alias gone"),
        ("workloads/new", {"alias": "coder", "engine": "gone"}, 422, "there is no engine gone"),
        ("workloads/new", {"alias": "coder", "engine": "omlx"}, 422, "does not serve gguf"),
        (
            "workloads/new",
            {"alias": "small", "profile": {"drafting": True}},
            422,
            "drafting is on and the model has no draft",
        ),
        (
            "workloads/new",
            {"alias": "coder", "profile": {"gpu_layers": 1}},
            422,
            "does not allow the setting gpu_layers",
        ),
        ("workloads/new", {"alias": "coder", "profile": {"memory_gb": 5}}, 422, "needs 5 GB"),
        (
            "workloads/new",
            {"alias": "coder", "profile": {"options": {"tools": "all"}}},
            422,
            "options.tools (workload new): is not allowed: it lets a model run commands",
        ),
        (
            "workloads/new",
            {"alias": "coder", "profile": {"options": {"mlock": "--tools"}}},
            400,
            "options: mlock: may not start with -",
        ),
        (
            "workloads/new",
            {"alias": "coder", "profile": {"memory_gb": 5, "resident": True}},
            422,
            "the resident models need 5 GB together",
        ),
        ("workloads/coder", {"alias": "coder"}, 422, "coder is the alias of a model"),
        ("workloads/new", {"alias": "coder", "profile": {"parallel": 0}}, 400, "parallel"),
        ("workloads/new", {"alias": "coder", "profile": {"args": "-x"}}, 400, "not a known"),
        ("workloads/new", {}, 400, "alias: is required"),
        ("workloads/new", [], 400, "must be a group"),
        ("workloads/-new", {"alias": "coder"}, 400, "starts with a letter or digit"),
        ("model-defaults/gone", {}, 422, "no registered model with the alias gone"),
        ("model-defaults/coder", {"engine": "gone"}, 422, "there is no engine gone"),
        ("models/coding", "coder.gguf", 422, "a workload has the same name"),
        ("models/new", "gone.gguf", 422, "gone.gguf not found"),
        ("models/new", "../outside.gguf", 422, "outside the model folders"),
        ("models/new", "small-mlx", 422, "is not a .gguf file"),
        ("models/new", {"format": "gguf", "files": {"model": "a.gguf"}}, 400, "absolute path"),
        ("models/new", {"format": "exe", "files": {"model": "a"}}, 400, "format"),
    ],
)
@run_async
async def test_an_edit_that_cannot_run(
    files: Files, path: str, body: Any, status: int, expected: str
) -> None:
    files.host["engines"]["llama"]["settings"].remove("gpu_layers")
    files.host["engines"]["omlx"]["settings"].append("drafting")
    (files.root / "outside.gguf").write_bytes(b"\0")
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        before = await manager.entries()
        text = files.store_path.read_bytes()
        answer = await manager.edit("PUT", path, gguf(files, body) if type(body) is str else body)
        assert answer.status == status
        assert expected in answer.message
        assert any(expected in reason for reason in answer.data["reasons"])
        assert await manager.entries() == before
        assert files.store_path.read_bytes() == text


@run_async
async def test_a_path_outside_is_not_followed(files: Files, followed: list[str]) -> None:  # noqa: F811
    good = files.path("coder.gguf")
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        exported = (await manager.call("GET", "export")).data
        for path in outside_paths(files):
            followed.clear()
            on = {"profile": {"drafting": True}}
            for model in (
                {"files": {"model": path}},
                {"files": {"model": good, "projector": path}},
            ):
                answer = await manager.edit("PUT", "models/new", {"format": "gguf", **model})
                assert code(answer) == (422, "cannot_be_served")
                assert "outside.gguf is outside the model folders" in answer.message
            # A draft is looked at when a profile uses it.
            drafted = gguf(files, "coder.gguf", drafts={"fast": path})
            assert (await manager.edit("PUT", "models/coder", drafted)).status == 200
            answer = await manager.edit("PUT", "workloads/new", {"alias": "coder", **on})
            assert "drafts.fast: outside.gguf is outside" in answer.message
            exported["models"]["coder"]["files"]["model"] = path
            answer = await manager.edit("POST", "import", exported, confirm=True)
            assert "is outside" in answer.data["models"]["coder"]["reasons"][0]
            exported["models"]["coder"]["files"]["model"] = good
            await manager.edit("POST", "import", exported, confirm=True)
            assert followed and not any("outside.gguf" in one for one in followed)


@run_async
async def test_deleting_what_is_not_there(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        answer = await Manager(berth).edit("DELETE", "workloads/gone")
        assert code(answer) == (404, "entry_not_found")


@run_async
async def test_a_file_that_cannot_be_written_changes_nothing(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object) -> None:
        raise OSError(28, "No space left on device", str(files.root))

    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await manager.entries()
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", full)
            answer = await manager.edit("PUT", "workloads/new", {"alias": "coder"})
        assert code(answer) == (500, "not_saved")
        assert "No space left" in answer.message and files.root.name not in answer.message
        assert (await berth.chat("new")).status == 404
        assert (await manager.edit("PUT", "workloads/new", {"alias": "coder"})).status == 200


@run_async
async def test_a_client_that_leaves_does_not_stop_an_edit_halfway(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    writing = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow(*args: Any) -> None:
        write_workloads_file(*args)
        loop.call_soon_threadsafe(writing.set)
        import time

        time.sleep(0.3)

    monkeypatch.setattr(entries_module, "write_workloads_file", slow)
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await manager.entries()
        editing = asyncio.create_task(manager.edit("PUT", "workloads/new", {"alias": "coder"}))
        await writing.wait()
        editing.cancel()
        await asyncio.sleep(0.5)
        assert (await berth.chat("new")).status == 200


# --- Edits that affect other names ---


@run_async
async def test_a_resident_mark_that_leaves_too_little_for_others(files: Files) -> None:
    files.add_file("large.gguf", 3_000_000)
    files.store["models"]["large"] = gguf(files, "large.gguf")
    files.store["workloads"]["large-chat"] = {"alias": "large"}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        resident = {"alias": "coder", "profile": {"resident": True, "memory_gb": 0.002}}
        answer = await manager.edit("PUT", "workloads/coding", resident)
        assert code(answer) == (409, "confirm_needed")
        assert sorted(answer.data["unavailable"]) == ["large", "large-chat"]
        assert "the resident models leave 0.004 GB" in answer.data["unavailable"]["large"][0]
        assert (await berth.state())["loads"] == []

        answer = await manager.edit("PUT", "workloads/coding", resident, confirm=True)
        assert answer.status == 200
        assert "leave 0.004 GB" in answer.data["workloads"]["large-chat"]["reasons"][0]
        assert (await berth.chat("large-chat")).error == (503, "model_unavailable")
        await berth.until_loads_are("loaded")  # without a request

        # They were unavailable before this one, so it asks nothing.
        resident["profile"]["idle_unload_s"] = 60
        assert (await manager.edit("PUT", "workloads/coding", resident)).status == 200
        answer = await manager.edit("PUT", "workloads/coding", {"alias": "coder"})
        assert answer.data["workloads"]["large-chat"]["reasons"] == []
        assert (await berth.chat("large-chat")).status == 200


@run_async
async def test_a_workload_whose_model_is_deleted_is_kept(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        answer = await manager.edit("DELETE", "models/coder")
        assert code(answer) == (409, "confirm_needed")
        assert list(answer.data["unavailable"]) == ["coding"]
        answer = await manager.edit("DELETE", "models/coder", confirm=True)
        assert "coder" not in answer.data["models"]
        assert answer.data["workloads"]["coding"]["served"] is None
        assert "alias coder" in answer.data["workloads"]["coding"]["reasons"][0]
        await manager.edit("PUT", "models/coder", gguf(files, "coder.gguf"))
        assert (await berth.chat()).status == 200


@run_async
async def test_workloads_that_would_switch_one_model_back_and_forth(files: Files) -> None:
    embed = {"alias": "small", "profile": {"task": "embeddings"}}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        same = {"alias": "small", "profile": {"parallel": 4}}  # not a load setting there
        assert (await manager.edit("PUT", "workloads/same", same)).status == 200
        await manager.edit("DELETE", "workloads/same")

        answer = await manager.edit("PUT", "workloads/embed", embed)
        assert code(answer) == (409, "confirm_needed")
        assert answer.data["switches_with"] == ["chat"]
        answer = await manager.edit("PUT", "workloads/embed", embed, confirm=True)
        assert answer.data["workloads"]["chat"]["switches_with"] == ["embed"]
        assert (await manager.edit("PUT", "workloads/embed", embed)).status == 200

        await manager.edit("DELETE", "workloads/embed")
        resident = {"alias": "small", "profile": {"resident": True}}
        assert (await manager.edit("PUT", "workloads/chat", resident)).status == 200
        answer = await manager.edit("PUT", "workloads/embed", embed, confirm=True)
        assert code(answer) == (422, "cannot_be_served")
        assert "cannot hold one model twice" in answer.message


# --- Drafts ---


@run_async
async def test_the_only_draft_is_recorded_when_an_entry_is_saved(files: Files) -> None:
    files.add_draft("fast")
    files.add_file("other.gguf", 100_000)
    drafting = {"drafting": True}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)

        async def save(path: str, body: Any) -> Any:
            answer = await manager.edit("PUT", path, body)
            assert answer.status == 200, answer.data
            return answer.data

        saved = await save("workloads/on", {"alias": "coder", "profile": drafting})
        assert saved["workloads"]["on"]["profile"] == {**drafting, "draft": "fast"}
        saved = await save("workloads/off", {"alias": "coder", "profile": {"drafting": False}})
        assert "draft" not in saved["workloads"]["off"]["profile"]
        assert saved["workloads"]["off"]["served"]["draft"] is None
        assert saved["workloads"]["coding"]["profile"] == {}

        saved = await save("model-defaults/coder", {"profile": drafting})
        assert saved["model_defaults"]["coder"]["profile"] == {**drafting, "draft": "fast"}
        # The model's default names it, so the workload goes on following the default.
        saved = await save("workloads/coding", {"alias": "coder"})
        assert saved["workloads"]["coding"]["profile"] == {}
        assert saved["workloads"]["coding"]["served"]["draft"] == "fast"
        assert on_disk(files)["workloads"]["on"]["profile"]["draft"] == "fast"

        # A draft added later changes nothing for these, and a new entry has to name one.
        drafts = {"fast": files.path("draft.gguf"), "faster": files.path("other.gguf")}
        saved = await save("models/coder", gguf(files, "coder.gguf", drafts=drafts))
        for name in ("on", "coding"):
            assert saved["workloads"][name]["served"]["draft"] == "fast"
        assert (await manager.edit("DELETE", "model-defaults/coder")).status == 200
        answer = await manager.edit("PUT", "workloads/new", {"alias": "coder", "profile": drafting})
        assert code(answer) == (422, "cannot_be_served")
        assert "several drafts; name one" in answer.message
        await save("workloads/new", {"alias": "coder", "profile": {**drafting, "draft": "faster"}})

        # Taking away a draft that is in use asks first.
        one = gguf(files, "coder.gguf", drafts={"fast": files.path("draft.gguf")})
        answer = await manager.edit("PUT", "models/coder", one)
        assert code(answer) == (409, "confirm_needed")
        assert "the model has no draft faster" in answer.data["unavailable"]["new"][0]


@run_async
async def test_a_default_that_turns_drafting_on_for_a_workload(files: Files) -> None:
    files.add_draft("fast")
    files.store["model_defaults"]["coder"] = {"profile": {"drafting": True}}  # by hand, unnamed
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        answer = await manager.edit("PUT", "workloads/coding", {"alias": "coder"})
        assert answer.data["workloads"]["coding"]["profile"] == {"draft": "fast"}
        assert answer.data["model_defaults"]["coder"]["profile"] == {"drafting": True}

        exported = (await manager.call("GET", "export")).data
        del exported["workloads"]["coding"]["profile"]["draft"]
        answer = await manager.edit("POST", "import", exported, confirm=True)
        # An import saves every entry, and the default comes first.
        assert answer.data["model_defaults"]["coder"]["profile"]["draft"] == "fast"
        assert answer.data["workloads"]["coding"]["profile"] == {}


# --- Export and import ---


@run_async
async def test_a_backup_restored_into_an_empty_data_folder(files: Files) -> None:
    """In both ways that docs/configuration.md gives, "Backup"."""
    data = files.root / "data"
    files.add_draft("fast")
    files.store["model_defaults"]["coder"] = {"engine": "llama", "profile": {"gpu_layers": "all"}}
    draft = {"drafting": True, "draft": "fast"}
    files.store["workloads"]["coding"]["profile"] = {**draft, "memory_gb": 0.0015}
    files.store["workloads"]["broken"] = {"alias": "gone"}
    async with door(files, FakeEngine(echo)) as berth:
        before = await Manager(berth).entries()
        exported = (await Manager(berth).call("GET", "export")).data

    shutil.rmtree(data)
    data.mkdir()
    files.store = {"version": 1}
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        answer = await manager.edit("POST", "import", exported)
        assert answer.status == 200
        assert answer.data == before  # `broken` included, with its reason
        assert (await berth.chat()).status == 200
        assert (await berth.chat("broken")).error == (503, "model_unavailable")
        assert on_disk(files) == exported

    shutil.rmtree(data)
    data.mkdir()
    files.store = exported
    async with door(files, FakeEngine(echo)) as berth:
        assert await Manager(berth).entries() == before


@run_async
async def test_an_import_replaces_everything_after_asking(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        exported = (await manager.call("GET", "export")).data
        assert (await manager.edit("POST", "import", exported)).status == 200  # changes nothing

        del exported["workloads"]["chat"]
        exported["workloads"]["coding"]["profile"] = {"parallel": 2}
        exported["workloads"]["new"] = {"alias": "coder"}
        answer = await manager.edit("POST", "import", exported)
        assert code(answer) == (409, "confirm_needed")
        assert answer.data["replaces"] == {"workloads": ["coding", "chat"]}
        answer = await manager.edit("POST", "import", exported, confirm=True)
        assert list(answer.data["workloads"]) == ["coding", "new"]


@run_async
async def test_an_import_that_cannot_be_used(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await manager.entries()
        url = f"/api/v1/import?confirm=true&version={manager.version}"
        for body, expected in (
            (b"{", "is not valid JSON"),
            (b'{"version":1,"workloads":{"a":{"alias":"x"},"a":{"alias":"y"}}}', "twice"),
            (b'{"version":2}', "version"),
            (b"\xff", "is not UTF-8"),
        ):
            answer = await berth.call("POST", url, body, OPERATOR)
            assert code(answer) == (400, "invalid_entry")
            assert expected in answer.message
        # Berth could not start with this one.
        exported = (await manager.call("GET", "export")).data
        exported["workloads"]["coding"]["profile"] = {"resident": True, "memory_gb": 1}
        answer = await manager.edit("POST", "import", exported, confirm=True)
        assert code(answer) == (422, "cannot_be_served")


# --- Files that come and go ---


@run_async
async def test_a_model_file_that_goes_and_comes_back(files: Files) -> None:
    file = files.models / "coder.gguf"
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        assert (await berth.chat()).status == 200
        file.rename(files.models / "away")
        entries = await manager.entries()
        assert entries["workloads"]["coding"]["reasons"] == ["files.model: coder.gguf not found"]
        # It is still loaded, so it still answers, also after an edit of something else.
        assert (await berth.chat()).status == 200
        new = {"alias": "coder"}
        assert code(await manager.edit("PUT", "workloads/new", new)) == (422, "cannot_be_served")
        assert (await manager.edit("DELETE", "workloads/chat")).status == 200
        assert (await berth.chat()).status == 200

        (files.models / "away").rename(file)
        assert (await manager.entries())["workloads"]["coding"]["reasons"] == []
        assert (await manager.edit("PUT", "workloads/new", new)).status == 200


@run_async
async def test_a_name_that_answers_without_its_file_is_not_taken_away_unasked(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        assert (await berth.chat()).status == 200
        (files.models / "coder.gguf").unlink()
        assert (await manager.entries())["workloads"]["coding"]["reasons"]
        answer = await manager.edit("DELETE", "models/coder")
        assert code(answer) == (409, "confirm_needed")
        assert "no registered model" in answer.data["unavailable"]["coding"][0]
        assert (await berth.chat()).status == 200
        assert (await manager.edit("DELETE", "models/coder", confirm=True)).status == 200
        assert (await berth.chat()).error == (503, "model_unavailable")


@run_async
async def test_a_file_that_was_missing_at_the_start_is_found_without_a_restart(
    files: Files,
) -> None:
    (files.models / "coder.gguf").rename(files.models / "away")
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).error == (503, "model_unavailable")
        (files.models / "away").rename(files.models / "coder.gguf")
        await Manager(berth).entries()
        assert (await berth.chat()).status == 200


@run_async
async def test_resident_models_that_grew_and_no_longer_fit(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"resident": True}
    async with door(files, FakeEngine(echo)) as berth:
        await berth.until_loads_are("loaded")
        manager = Manager(berth)
        files.add_file("coder.gguf", 9_000_000)
        assert "the resident models need" in (await manager.entries())["problems"][0]
        assert (await berth.chat()).status == 200
        # Only an edit that puts it right is accepted.
        assert (await manager.edit("DELETE", "workloads/chat")).status == 422
        answer = await manager.edit("DELETE", "workloads/coding", confirm=True)
        assert answer.status == 200 and answer.data["problems"] == []


# --- Unload, reload and cancel ---


@run_async
async def test_reload_after_an_alias_has_moved(files: Files) -> None:
    files.add_file("newer.gguf", 1_100_000)
    engine = FakeEngine(stream)
    async with door(files, engine) as berth:
        manager = Manager(berth)
        async with post(berth.port, CHAT, b'{"model":"coding"}', USER) as answer:
            await answer.readuntil(b"data: 1\n\n")
            [load] = (await berth.state())["loads"]
            assert not load["outdated"]
            await manager.edit("PUT", "models/coder", gguf(files, "newer.gguf"))
            [load] = (await berth.state())["loads"]
            assert load["outdated"] and not load["draining"]  # Berth never reloads by itself

            path = f"loads/{load['id']}"
            waiting = await manager.call("POST", f"{path}/reload")
            assert (waiting.status, waiting.data["draining"]) == (202, "reload")
            assert waiting.data["in_flight"] == 1
            back = await manager.call("POST", f"{path}/cancel")
            assert (back.status, back.data["draining"]) == (202, None)
            assert code(await manager.call("POST", f"{path}/cancel")) == (409, "not_possible")

            await manager.call("POST", f"{path}/reload")
            engine.go_on.set()
            await answer.readuntil(LAST_CHUNK)
        async with asyncio.timeout(5):
            while [one["id"] for one in (await berth.state())["loads"]] in ([load["id"]], []):
                await asyncio.sleep(0.01)
        [new] = await berth.until_loads_are("loaded")
        assert not new["outdated"]
        files_used = [one.load.model.name for one in berth.launcher.instances]
        assert files_used == ["coder.gguf", "newer.gguf"]
        assert code(await manager.call("POST", f"{path}/reload")) == (404, "load_not_found")


# --- Listing model files ---


@run_async
async def test_listing_files(files: Files) -> None:
    outside = files.root / "outside"
    outside.mkdir()
    (outside / "private.gguf").write_bytes(b"\0")
    link(files.models / "z-out", outside)
    link(files.models / "b-in", files.models / "small-mlx")
    async with door(files, FakeEngine(echo)) as berth:

        async def listing(folder: object = None) -> Answer:
            query = "" if folder is None else f"?folder={quote(str(folder), safe='')}"
            return await Manager(berth).call("GET", f"files{query}")

        [root] = (await listing()).data["contents"]
        assert (root["path"], root["kind"]) == (str(files.models), "folder")
        found = (await listing(root["path"])).data["contents"]
        assert [(one["name"], one["kind"], one["size_bytes"]) for one in found] == [
            ("b-in", "folder", None),
            ("small-mlx", "folder", None),
            ("coder.gguf", "file", 1_000_000),
            ("draft.gguf", "file", 200_000),
            ("z-out", "link", None),
        ]
        inside = (await listing(found[0]["path"])).data["contents"]
        assert inside[0]["path"] == str(files.models / "b-in" / "config.json")

        for folder in (
            files.root,
            outside,
            files.models / "z-out",
            files.models / ".." / "outside",
            f"{files.models}-other",
            files.models / "gone",
            files.models / "coder.gguf",
            "models",
            "",
            f"{files.models}\0",
            r"\\192.0.2.1\share",
        ):
            answer = await listing(folder)
            assert code(answer) == (400, "invalid_folder"), folder
            assert "private" not in str(answer.data)


@run_async
async def test_listing_opens_no_file_and_follows_nothing_outside(
    files: Files, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        followed = []
        real = os.path.realpath

        def watch(path: Any, **more: Any) -> str:
            followed.append(str(path))
            return real(path, **more)

        monkeypatch.setattr(os.path, "realpath", watch)
        await Manager(berth).call("GET", f"files?folder={quote(str(files.root / 'x'), safe='')}")
        assert all(path.startswith(str(files.models)) for path in followed)


# --- Private things ---


@run_async
async def test_no_answer_holds_a_command_an_address_or_a_key(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    files.store["workloads"]["broken"] = {"alias": "gone"}
    seen = []
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        await berth.chat()
        for path in ("host", "state", "entries", "export", "files"):
            seen.append((await manager.call("GET", path)).data)
        bad = {"alias": "coder", "engine": "gone"}
        seen.append((await manager.edit("PUT", "workloads/new", bad)).data)
        seen.append((await manager.edit("PUT", "workloads/new", {"alias": "coder"})).data)
        seen.append((await manager.edit("PUT", "models/new", gguf(files, "gone.gguf"))).data)
        seen.append((await manager.edit("DELETE", "models/coder")).data)
        seen.append((await manager.call("PUT", "workloads/new", {"alias": "coder"})).data)
        url = berth.launcher.instances[0].url
    text = json.dumps(seen) + caplog.text
    assert "saved workloads.new" in caplog.text
    keys = files.host["keys"]
    for private in (
        *("inference-key", "admin-key", "fake engine", "--port", url, "127.0.0.1:8001"),
        *(json.dumps(path)[1:-1] for path in (*keys.values(), str(files.root / "omlx.key"))),
        FAKE_PROGRAM,
    ):
        assert private not in text
    assert not has_number(text, 9100)  # an engine's port
    assert files.root.name not in "\n".join(record.getMessage() for record in caplog.records)
