"""Drafts on `mlx-serve`: the configuration, and a fake engine behind the launcher and the whole of
Berth. Nothing here has met a real one."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import OPERATOR, Door
from test_management import Manager
from test_mlx_serve import (
    OPTIONS,
    SETTINGS,
    add_engine,
    chat,
    cleaned,  # noqa: F401  a fixture
    engines,  # noqa: F401  a fixture
    get,
    launcher,
    profile,
    running,
)
from test_omlx import berth_with

from berth.command_template import split_command
from berth.instance import EngineError
from berth.mlx_serve import build_command
from berth.units import gb_to_bytes

DRAFTING = [*SETTINGS, "drafting"]
UNUSABLE = "the engine cannot use the draft with this model"


def add_draft(files: Files, name: str = "quick-draft", size: int = 500) -> None:
    """A draft of `small`. `name` is also its folder, and tells the fake which kind it is."""
    files.add_file(f"{name}/config.json", 0)
    files.add_file(f"{name}/model.safetensors", size)
    drafts = files.store["models"]["small"].setdefault("drafts", {})
    drafts[name.rpartition("/")[2]] = files.path(name)


def draft_with(files: Files, **settings: Any) -> None:
    """The workload `fast` is `small` with a draft; `chat` is `small` without one."""
    files.store["workloads"]["fast"] = {
        "alias": "small",
        "engine": "quick",
        "profile": {"drafting": True, **settings},
    }


# --- The configuration ---


def test_the_command_line() -> None:
    """`--no-drafter` would override `--drafter`, so only one of them is given."""
    command = split_command(f"mlx-serve {OPTIONS}")
    model, draft = Path("m"), Path("a folder") / "draft --lora x"
    plain = build_command(command, port=9300, model=model, draft=None, profile=profile())
    wanted = profile(drafting=True, options=(("no-mtp", True),))
    given = build_command(command, port=9300, model=model, draft=draft, profile=wanted)
    assert plain[-3:] == ["--no-drafter", "--no-plugins", "--metrics"]
    assert given == [
        *plain[:-3],
        *("--drafter", str(draft), "--no-plugins", "--metrics", "--no-mtp"),
    ]


def test_the_files_of_the_draft_count(files: Files) -> None:
    add_engine(files, settings=DRAFTING)
    draft_with(files)
    alone = files.check().names["chat"].size.size
    add_draft(files, size=1_000_000)
    checked = files.check()
    assert not checked.problems
    fast, plain = checked.names["fast"], checked.names["chat"]
    assert fast.draft is not None and fast.draft.path == Path(files.path("quick-draft"))
    assert plain.draft is None
    assert plain.size.size == alone
    assert fast.size.size == alone + 1_200_000  # with the engine's factor of 1.2
    engine = checked.config.engines["quick"]
    assert fast.load_key(engine) != plain.load_key(engine)


def test_a_draft_in_the_models_folder_counts_once(files: Files) -> None:
    """Berth counts every file in that folder, whether the draft is used or not."""
    add_engine(files, settings=DRAFTING)
    draft_with(files)
    add_draft(files, "small-mlx/drafter", size=1_000_000)
    checked = files.check()
    assert not checked.problems
    assert checked.names["fast"].size.size == checked.names["chat"].size.size > 1_200_000


@pytest.mark.parametrize(
    ("drafts", "settings", "expected"),
    [
        ([], {}, "drafting is on and the model has no draft"),
        (["a", "b"], {}, "several drafts; name one with draft"),
        (["a"], {"draft": "b"}, "the model has no draft b"),
    ],
)
def test_there_has_to_be_one_draft(
    files: Files, drafts: list[str], settings: dict[str, Any], expected: str
) -> None:
    add_engine(files, settings=DRAFTING)
    draft_with(files, **settings)
    for name in drafts:
        add_draft(files, name)
    checked = files.check()
    assert "fast" not in checked.names and "chat" in checked.names
    assert expected in reasons(checked)


def test_a_draft_has_to_be_a_folder(files: Files) -> None:
    add_engine(files, settings=DRAFTING)
    draft_with(files)
    files.add_file("draft.gguf", 1_000)
    files.store["models"]["small"]["drafts"] = {"wrong": files.path("draft.gguf")}
    assert "drafts.wrong: draft.gguf is not a folder" in reasons(files.check())


# --- One engine instance ---


async def seen_of(files: Files, how: str, name: str = "fast") -> dict[str, Any]:
    """What an engine that behaves like `how` was given, once it has started."""
    add_engine(files, how, settings=[*DRAFTING, "options"])
    async with launcher(files) as opened:
        instance = opened.new_instance(files.check().names[name])
        await instance.start()
        return await get(instance.url + "/seen")


@pytest.mark.parametrize(
    ("how", "draft", "kind"),
    [
        ("well", "quick-draft", "dflash"),
        ("well", "assistant-draft", "assistant"),
        ("has-mtp", "quick-draft", "dflash"),
        ("has-experts", "quick-draft", "dflash"),
    ],
)
@run_async
async def test_a_draft_that_is_used(
    files: Files,
    cleaned: None,  # noqa: F811
    how: str,
    draft: str,
    kind: str,
) -> None:
    add_draft(files, draft)
    draft_with(files)
    seen = await seen_of(files, how)
    assert seen["draft"] == kind
    at = seen["arguments"].index("--drafter")
    assert seen["arguments"][at + 1] == files.path(draft)
    assert "--no-drafter" not in seen["arguments"]


@pytest.mark.parametrize(
    ("how", "draft", "expected"),
    [
        ("skips", "quick-draft", UNUSABLE),
        ("well", "other-draft", "the engine ended with exit code 1"),
        ("older", "quick-draft", "the engine does not say whether it uses the draft"),
        # These two are in memory, and the engine uses them only for a request that asks for it.
        ("has-mtp", "assistant-draft", "the engine drafts with the model's own MTP, not with"),
        ("has-experts", "assistant-draft", "does not use this kind of draft with a mixture-of-"),
    ],
)
@run_async
async def test_a_draft_that_is_not_used_is_a_failed_load(
    files: Files,
    cleaned: None,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    how: str,
    draft: str,
    expected: str,
) -> None:
    add_engine(files, how, ports=1, settings=DRAFTING)
    add_draft(files, draft)
    draft_with(files)
    async with launcher(files) as opened:
        for _ in range(2):  # the port was given back
            instance = opened.new_instance(files.check().names["fast"])
            with pytest.raises(EngineError) as failed:
                await instance.start()
            assert expected in str(failed.value)
            assert running(files) == []
            assert await instance.wait_exited() in (None, "the engine ended with exit code 1")
        await opened.new_instance(files.check().names["chat"]).start()  # without one it works
    if how == "skips":
        assert "is skipped: served without it" in caplog.text
    assert "is started again" not in caplog.text  # this engine finds out the kind by itself
    for written in (str(files.models), json.dumps(str(files.models))[1:-1]):
        assert written not in caplog.text


@run_async
async def test_an_assistant_is_used_once_the_models_own_mtp_is_off(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_draft(files, "assistant-draft")
    draft_with(files, options={"no-mtp": True})
    assert (await seen_of(files, "has-mtp"))["draft"] == "assistant"


@run_async
async def test_a_draft_in_the_models_folder_is_used_only_when_it_is_chosen(
    files: Files,
    cleaned: None,  # noqa: F811
) -> None:
    add_draft(files, "small-mlx/drafter")
    draft_with(files)
    plain = await seen_of(files, "well", "chat")
    assert (plain["draft"], "--no-drafter" in plain["arguments"]) == ("none", True)
    chosen = await seen_of(files, "well")
    assert chosen["draft"] == "dflash"
    assert files.path("small-mlx/drafter") in chosen["arguments"]
    add_draft(files, "assistant-draft")
    draft_with(files, draft="assistant-draft")
    assert (await seen_of(files, "well"))["draft"] == "assistant"


# --- Behind the whole of Berth ---


@asynccontextmanager
async def opened_with(files: Files, omlx: FakeOmlx, how: str = "well") -> AsyncIterator[Door]:
    default = files.store["model_defaults"]["small"]
    add_engine(files, how, settings=DRAFTING)
    files.store["model_defaults"]["small"] = default
    add_draft(files)
    draft_with(files)
    async with omlx.running(), berth_with(files, omlx) as berth:
        yield berth


async def drafts(berth: Door) -> list[str | None]:
    """The draft of each model in memory."""
    state = (await berth.call("GET", "/api/v1/state", headers=OPERATOR)).data
    assert all(load["alias"] == "small" for load in state["loads"])
    names = [load["draft"] for load in state["loads"] if load["phase"] == "loaded"]
    return sorted(names, key=str)


@run_async
async def test_one_model_with_and_without_a_draft(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    """Both of 2 GB fit in the 5 GB beside oMLX's pool."""
    async with opened_with(files, engines) as berth:
        plain, fast = await asyncio.gather(
            chat(berth, "chat", wait=0.5), chat(berth, "fast", wait=0.5)
        )
        assert plain["choices"] != fast["choices"]  # a process each
        assert fast["model"] == "fast"
        assert await drafts(berth) == [None, "quick-draft"]
        assert (await chat(berth, "fast"))["choices"] == fast["choices"]
        assert (await chat(berth, "chat"))["choices"] == plain["choices"]


@run_async
async def test_they_take_turns_when_one_fits(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    files.store["model_defaults"]["small"]["profile"]["memory_gb"] = 3
    async with opened_with(files, engines) as berth:
        for name, draft in (("chat", None), ("fast", "quick-draft"), ("chat", None)):
            await chat(berth, name)
            assert await drafts(berth) == [draft]


@run_async
async def test_a_request_is_not_answered_without_the_draft(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    async with opened_with(files, engines, "skips") as berth:
        answer = await berth.chat("fast")
        assert answer.error == (502, "load_failed")
        assert UNUSABLE in answer.message
        assert await drafts(berth) == []
        assert running(files) == []
        await chat(berth, "chat")
        assert await drafts(berth) == [None]


@run_async
async def test_drafting_through_the_management_api(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
) -> None:
    del files.store["model_defaults"]["small"]["profile"]
    async with opened_with(files, engines) as berth:
        manager = Manager(berth)
        host = (await manager.call("GET", "host")).data
        [quick] = [one for one in host["engines"] if one["name"] == "quick"]
        assert "drafting" in quick["settings"]  # what the form offers
        body = {"alias": "small", "engine": "quick", "profile": {"drafting": True}}
        saved = await manager.edit("PUT", "workloads/new", body)
        assert saved.status == 200, saved.data
        new = saved.data["workloads"]["new"]
        # The only draft is written in, so that one added later changes nothing.
        assert new["profile"] == {"drafting": True, "draft": "quick-draft"}
        assert (new["served"]["drafting"], new["served"]["draft"]) == (True, "quick-draft")
        assert new["served"]["size_bytes"] < gb_to_bytes(1)

        body["profile"]["task"] = "embeddings"
        refused = await manager.edit("PUT", "workloads/new", body)
        assert refused.status == 422
        assert "drafting is for chat, not for embeddings" in json.dumps(refused.data)
