"""Names on oMLX that differ only in request settings share a load, by way of profiles that Berth
keeps there: the whole of Berth with the fake oMLX, as in `test_omlx`. The decisions alone are in
`test_shared_settings`."""

import asyncio
import json
import logging
import time
from contextlib import AsyncExitStack
from typing import Any

import pytest
from conftest import Files
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import CHAT, OPERATOR, USER, Answer, Door
from test_management import Manager
from test_omlx import (  # noqa: F401
    add_draft,
    berth_with,
    both,
    engine_of,
    give,
    omlx,
    prepared,
    quick,
    saved,
    until,
    until_engine,
    until_problem,
)

from berth import omlx as omlx_module
from berth.omlx_options import _FOR_A_REQUEST, for_a_request, settings_of
from berth.omlx_profiles import PREFIX, Profile, name_for

COLD, HOT, QUIET = {"temperature": 0}, {"temperature": 1.5}, {"enable_thinking": False}
MODEL = "small-mlx"


@pytest.fixture
def shared(files: Files, omlx: FakeOmlx) -> FakeOmlx:  # noqa: F811
    """`small` has no options, and three workloads for it differ in request settings."""
    files.host["engines"]["omlx"]["settings"].append("options")
    files.store["model_defaults"]["small"]["profile"]["parallel"] = 3
    del files.store["workloads"]["chat"]
    give(files, "cold", temperature=0)
    give(files, "hot", temperature=1.5)
    give(files, "quiet", **{"enable-thinking": False})
    return omlx


def kept(omlx: FakeOmlx, model: str = MODEL) -> list[str]:  # noqa: F811
    return sorted(omlx.known[model].profiles)


def named_for(*settings: dict[str, Any]) -> list[str]:
    return sorted(name_for(one) for one in settings)


def remembered(files: Files) -> list[str]:
    path = files.root / "data" / "omlx-profiles.json"
    for _ in range(100):
        try:
            text = path.read_text()
            break
        except PermissionError:  # Windows refuses it while Berth is replacing the file
            time.sleep(0.01)
    else:
        text = path.read_text()
    engines = json.loads(text)["engines"]
    return engines.get("omlx", {}).get(MODEL, [])


def loads_of(omlx: FakeOmlx) -> list[str]:  # noqa: F811
    """What it loaded and unloaded. Never by itself, for a request."""
    assert not [one for one in omlx.log if one.startswith("self-load")]
    return [one for one in omlx.log if one != "rescan"]


async def ask(berth: Door, *names: str) -> None:
    for name in names:
        answer = await berth.chat(name)
        assert (answer.status, answer.data["model"]) == (200, name), answer.data


def used(omlx: FakeOmlx) -> list[dict[str, Any]]:  # noqa: F811
    return [settings for _, settings in omlx.used]


async def with_hold(
    berth: Door,
    omlx: FakeOmlx,  # noqa: F811
    name: str,
    *,
    at_prompt: bool = False,
) -> asyncio.Task[Answer]:
    """A request that runs until `go_on`. With `at_prompt`, oMLX has still to look up a part of its
    settings then."""
    omlx.hold, omlx.holds_prompt = not at_prompt, at_prompt
    before = len(omlx.received)
    running = asyncio.create_task(berth.chat(name))
    await until(lambda: len(omlx.received) > before)
    return running


# --- One load for all of them ---


@run_async
async def test_names_asked_in_turn_load_the_model_once_and_get_their_own_settings(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot", "small", "quiet", "cold", "small")
        assert loads_of(shared) == [f"load {MODEL}"]
        assert used(shared) == [COLD, HOT, {}, QUIET, COLD, {}]
        [load] = (await berth.state())["loads"]
        assert sorted(load["names"]) == ["cold", "hot", "quiet", "small"]
        assert (await engine_of(berth))["problems"] == []
    assert kept(shared) == remembered(files) == named_for(COLD, HOT, QUIET)
    assert shared.written == []  # nothing in the settings that count for all


EACH_OPTION: dict[str, Any] = {
    "cache-reasoning-output": False,
    "chat-template-kwargs": '{"tone": "kind"}',
    "enable-thinking": False,
    "force-sampling": True,
    "forced-ct-kwargs": '["tone"]',
    "guided-grammar": 'root ::= "yes"',
    "guided-grammar-enabled": True,
    "max-tokens": 100,
    "max-tool-result-tokens": 4000,
    "min-p": 0.05,
    "presence-penalty": -1.5,
    "preserve-thinking": True,
    "reasoning-parser": "qwen_3",
    "repetition-penalty": 1.05,
    "temperature": 0,
    "thinking-budget-enabled": True,
    "thinking-budget-tokens": 512,
    "top-k": 0,
    "top-p": 0.95,
}


@run_async
async def test_each_option_for_requests_arrives_without_another_load(
    files: Files, shared: FakeOmlx
) -> None:
    for name, value in EACH_OPTION.items():
        assert for_a_request(name, value)
        give(files, f"with-{name}", **{name: value})
    async with both(files, shared) as berth:
        await ask(berth, *(f"with-{name}" for name in EACH_OPTION))
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [settings_of([one]) for one in EACH_OPTION.items()]


def test_the_fake_knows_each_option_for_requests() -> None:
    assert EACH_OPTION.keys() == _FOR_A_REQUEST


@run_async
async def test_a_request_changes_nothing_but_the_name_of_the_model(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        body = b'{"messages": [], "model" : "cold", "temperature": 0.25}'
        assert (await berth.call("POST", CHAT, body)).status == 200
    [(received, _)] = shared.received
    name = f"{MODEL}:{name_for(COLD)}"
    assert received == {"messages": [], "model": name, "temperature": 0.25}


@run_async
async def test_a_streamed_answer_and_other_chat_endpoints_go_the_same_way(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        assert (await berth.chat("hot", "/v1/completions")).status == 200
        body = json.dumps({"model": "cold", "stream": True}).encode()
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        async with berth.session.post(url, data=body, headers=USER) as answer:
            assert answer.status == 200
            assert PREFIX.encode() not in await answer.read()
    assert used(shared) == [HOT, COLD]


@run_async
async def test_they_run_at_the_same_time_inside_one_parallel_limit(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot", "small")
        shared.hold = True
        names = ("cold", "hot", "small", "hot")
        running = [asyncio.create_task(berth.chat(name)) for name in names]
        await until(lambda: len(shared.received) == 6)
        await asyncio.sleep(0.1)
        [load] = (await berth.state())["loads"]
        assert (load["in_flight"], load["queued"]) == (3, 1)
        shared.go_on.set()
        assert [one.status for one in await asyncio.gather(*running)] == [200] * 4
    assert shared.most_active == 3
    assert sorted(map(str, used(shared)[3:])) == sorted(map(str, [COLD, HOT, {}, HOT]))


@run_async
async def test_once_a_profile_is_there_no_request_asks_about_it(
    files: Files, shared: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot")
        monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 60)
        await asyncio.sleep(0.1)
        calls = list(shared.profile_calls)
        await ask(berth, *["cold", "hot"] * 5)
        assert shared.profile_calls == calls


@pytest.mark.parametrize("option", [{"turboquant-kv-enabled": True}, {"max-context-window": 500}])
@run_async
async def test_names_that_also_differ_in_a_load_option_take_turns(
    files: Files, shared: FakeOmlx, option: dict[str, Any]
) -> None:
    give(files, "apart", temperature=0, **option)
    async with both(files, shared) as berth:
        await ask(berth, "cold", "apart", "cold")
        assert loads_of(shared) == [f"load {MODEL}", f"unload {MODEL}"] * 2 + [f"load {MODEL}"]
        assert [one["temperature"] for one in used(shared)] == [0, 0, 0]
    assert saved(shared, "temperature") == [None]


@run_async
async def test_the_warning_is_only_for_names_that_take_turns(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        manager = Manager(berth)
        body: Any = {"alias": "small", "profile": {"options": {"top-k": 5}}}
        assert (await manager.edit("PUT", "workloads/new", body)).status == 200  # no question
        workloads = (await manager.entries())["workloads"]
        assert [workloads[name]["switches_with"] for name in ("cold", "hot", "new")] == [[]] * 3
        body["profile"]["options"]["mtp-enabled"] = True
        question = await manager.edit("PUT", "workloads/new", body)
        assert question.data["error"]["code"] == "confirm_needed"
        assert question.data["switches_with"] == ["cold", "hot", "quiet"]
        assert (await manager.edit("PUT", "workloads/new", body, confirm=True)).status == 200
        workloads = (await manager.entries())["workloads"]
        assert workloads["new"]["switches_with"] == ["cold", "hot", "quiet"]


@run_async
async def test_what_an_earlier_berth_wrote_for_all_names_goes_back(
    files: Files, shared: FakeOmlx
) -> None:
    """It gave request settings to the model itself, and remembered what was there."""
    shared.known[MODEL].set(temperature=0, top_k=20)
    before = {"temperature": {"before": 0.9, "written": [0]}}
    engines = {"omlx": {files.path(MODEL): before}}
    path = files.root / "data" / "omlx-settings.json"
    path.write_text(json.dumps({"version": 1, "engines": engines}))
    async with both(files, shared) as berth:
        await ask(berth, "small", "cold")
    assert used(shared) == [{"temperature": 0.9, "top_k": 20}, {"temperature": 0, "top_k": 20}]


@run_async
async def test_a_draft_keeps_all_options_with_the_load(files: Files, shared: FakeOmlx) -> None:
    add_draft(files, "small-draft")
    shared.put(files.path("small-draft"), dflash_draft=True)
    files.host["engines"]["omlx"]["memory_pool_gb"] = 5
    files.host["engines"]["omlx"]["settings"].append("drafting")
    for name in ("cold", "hot"):
        files.store["workloads"][name]["profile"]["drafting"] = True
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot")
        load = f"load {MODEL} with small-draft"
        assert loads_of(shared) == [load, f"unload {MODEL}", load]
    assert used(shared) == [COLD, HOT]
    assert kept(shared) == []


@run_async
async def test_another_name_for_a_loaded_model_asks_the_catalog_nothing(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    prepared: FakeCatalog,  # noqa: F811
    stack: AsyncExitStack,
) -> None:
    files.host["engines"]["omlx"]["settings"].append("options")
    give(files, "cold", temperature=0)
    give(files, "hot", temperature=1.5)
    async with omlx.running(), stack:
        async with prepared.running():
            files.host["catalog"]["url"] = prepared.url
            berth = await stack.enter_async_context(berth_with(files, omlx))
            await ask(berth, "cold")
        await ask(berth, "hot", "small", "cold")  # and it is down now
        assert prepared.prepared() == ["prepare small None"]
        assert loads_of(omlx) == [f"load {MODEL}"]
    assert used(omlx) == [COLD, HOT, {}, COLD]


# --- Edits ---


@run_async
async def test_an_edit_reaches_new_requests_without_a_reload(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        manager = Manager(berth)
        running = await with_hold(berth, shared, "cold")
        body = {"alias": "small", "profile": {"options": {"temperature": 0.3}}}
        assert (await manager.edit("PUT", "workloads/cold", body)).status == 200
        later = await with_hold(berth, shared, "cold")
        assert name_for(COLD) in kept(shared)  # a request uses it still
        shared.go_on.set()
        assert [(await one).status for one in (running, later)] == [200, 200]
        assert used(shared) == [COLD, {"temperature": 0.3}]
        await until(lambda: kept(shared) == named_for({"temperature": 0.3}))
        assert loads_of(shared) == [f"load {MODEL}"]
        await until(lambda: remembered(files) == named_for({"temperature": 0.3}))


@run_async
async def test_a_new_name_for_a_loaded_model_uses_the_load(files: Files, shared: FakeOmlx) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "small")
        body = {"alias": "small", "profile": {"options": {"top-k": 7}}}
        assert (await Manager(berth).edit("PUT", "workloads/new", body)).status == 200
        await ask(berth, "new")
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [{}, {"top_k": 7}]


async def move_model(files: Files, omlx: FakeOmlx, berth: Door) -> None:  # noqa: F811
    """`small` gets another folder, as with an update, while the old one is in memory."""
    for file in ("config.json", "model.safetensors"):
        files.add_file(f"newer-mlx/{file}", 1000)
    omlx.put(files.path("newer-mlx"))
    body = {"format": "mlx", "files": {"model": files.path("newer-mlx")}}
    assert (await Manager(berth).edit("PUT", "models/small", body, confirm=True)).status == 200


@run_async
async def test_a_profile_stays_as_long_as_the_loaded_model_can_be_asked_for_it(
    files: Files, shared: FakeOmlx
) -> None:
    """The alias has another folder by now, and the model in memory answers for it all the same."""
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        await move_model(files, shared, berth)
        shared.profile_calls.clear()
        for _ in range(3):
            await ask(berth, "cold")
            await asyncio.sleep(0.1)
        assert set(shared.profile_calls) <= {"GET"}
        shared.unload_from_outside(MODEL)
        await berth.until_loads_are()
        await until(lambda: kept(shared) == [])
        await ask(berth, "cold")
        assert kept(shared, "newer-mlx") == named_for(COLD)
    assert used(shared) == [COLD] * 5


@run_async
async def test_no_profile_goes_while_a_request_that_uses_it_is_prepared(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX would answer it with its own defaults, and `200`."""
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        await move_model(files, shared, berth)
        running = await with_hold(berth, shared, "cold", at_prompt=True)
        for name in ("cold", "hot", "quiet"):  # and no name needs it any more either
            assert (await Manager(berth).edit("DELETE", f"workloads/{name}")).status == 200
        await asyncio.sleep(0.2)
        shared.go_on.set()
        assert (await running).status == 200
        await until(lambda: kept(shared) == [])
    assert used(shared) == [COLD, COLD]


@run_async
async def test_a_profile_that_was_changed_by_hand_is_put_right_at_once(
    files: Files, shared: FakeOmlx
) -> None:
    """A request that is still being prepared may be using it, so it is not deleted before."""
    async with both(files, shared) as berth:
        running = await with_hold(berth, shared, "cold", at_prompt=True)
        shared.known[MODEL].profiles[name_for(COLD)]["settings"] = {"temperature": 1.9}
        await until_problem(berth, "was changed or deleted")
        later = await with_hold(berth, shared, "cold", at_prompt=True)
        assert not [one for one in shared.profile_calls if one.startswith("DELETE")]
        shared.go_on.set()
        assert [(await one).status for one in (running, later)] == [200, 200]
    assert used(shared) == [COLD, COLD]


# --- Berth's own, and those of others ---


@run_async
async def test_those_of_a_model_that_was_moved_to_another_folder(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX knows a model by the name of its folder alone, and keeps its profiles by that."""
    async with shared.running():
        async with berth_with(files, shared) as berth:
            await ask(berth, "cold", "hot")
        for file in ("config.json", "model.safetensors"):
            files.add_file(f"moved/{MODEL}/{file}", 1000)
        files.store["models"]["small"]["files"]["model"] = files.path(f"moved/{MODEL}")
        shared.known[MODEL].path = files.path(f"moved/{MODEL}")
        del files.store["workloads"]["hot"]
        async with berth_with(files, shared) as berth:
            await ask(berth, "cold")
            await until(lambda: kept(shared) == named_for(COLD))
            assert (await Manager(berth).edit("DELETE", "workloads/cold")).status == 200
            await until(lambda: kept(shared) == remembered(files) == [])


@run_async
async def test_one_that_omlx_kept_although_it_said_that_it_failed(
    files: Files, shared: FakeOmlx
) -> None:
    shared.profiles_fail_late = True
    async with both(files, shared) as berth:
        await ask(berth, "small", "cold")
        assert kept(shared) == named_for(COLD)
        for name in ("cold", "hot", "quiet"):
            assert (await Manager(berth).edit("DELETE", f"workloads/{name}")).status == 200
        await until(lambda: kept(shared) == remembered(files) == [])


@run_async
async def test_one_of_a_model_that_omlx_does_not_know_now_is_not_forgotten(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX says `404` for the model as for the profile, and has it still when the model is back."""
    async with both(files, shared) as berth:
        await ask(berth, "cold", "other")
        gone = shared.known.pop(MODEL)
        assert (await Manager(berth).edit("DELETE", "workloads/cold")).status == 200
        await asyncio.sleep(0.3)
        assert remembered(files) == named_for(COLD)
        shared.known[MODEL] = gone


@run_async
async def test_profiles_of_the_operator_are_left_alone(files: Files, shared: FakeOmlx) -> None:
    """Also those named like Berth's: it did not make them."""
    mine = {
        "mine": shared.make_profile(MODEL, "mine", temperature=0.8),
        "berth-mine": shared.make_profile(MODEL, "berth-mine", top_k=1),
        name_for(COLD): shared.make_profile(MODEL, name_for(COLD), temperature=0),
    }
    before = json.dumps(mine)
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot")  # the one for `cold` is as Berth wants it, so it is used
        manager = Manager(berth)
        for name in ("cold", "hot", "quiet"):
            assert (await manager.edit("DELETE", f"workloads/{name}")).status == 200
        await until(lambda: name_for(HOT) not in kept(shared))
        await asyncio.sleep(0.1)
        assert loads_of(shared) == [f"load {MODEL}"]
    assert json.dumps(shared.known[MODEL].profiles) == before
    assert used(shared) == [COLD, HOT]


@pytest.mark.parametrize("change", [{"temperature": 0.9}, {"temperature": 0, "top_k": 3}])
@run_async
async def test_a_profile_of_another_with_the_name_that_berth_needs(
    files: Files, shared: FakeOmlx, change: dict[str, Any]
) -> None:
    theirs = name_for(COLD)
    shared.make_profile(MODEL, theirs, **change)
    async with both(files, shared) as berth:
        await ask(berth, "hot", "cold", "small")  # the names take turns, with the right settings
        shown = await until_problem(berth, "there is no profile with temperature for small-mlx")
        assert f"there is another one named {theirs}, which Berth did not make" in shown
        assert loads_of(shared) == [f"load {MODEL}", f"unload {MODEL}"] * 2 + [f"load {MODEL}"]
        assert shared.known[MODEL].profiles[theirs]["settings"] == change
    assert used(shared) == [HOT, COLD, {}]


@run_async
async def test_a_reason_that_is_over_ends_the_turns(
    files: Files, shared: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    shared.profiles_fail = 500
    async with both(files, shared) as berth:
        await ask(berth, "small", "cold")
        assert loads_of(shared) == [f"load {MODEL}", f"unload {MODEL}", f"load {MODEL}"]
        shown = await until_problem(berth, "there is no profile with temperature")
        assert "/private" not in shown
        shared.profiles_fail = None
        await until_engine(berth, problems=[])
        await ask(berth, "small", "cold", "hot")
        assert len(loads_of(shared)) == 5  # once more, without the settings of `cold`
    assert used(shared) == [{}, COLD, {}, COLD, HOT]


@run_async
async def test_an_omlx_that_answers_nothing_about_profiles_and_all_else(
    files: Files, shared: FakeOmlx
) -> None:
    shared.profiles_unclear = True
    async with both(files, shared) as berth:
        await ask(berth, "hot", "small")
        await until_problem(berth, "it does not answer when it is asked for one")
        assert len(loads_of(shared)) == 5  # without a profile, with it for the load, and without
    assert used(shared) == [HOT, {}]


@run_async
async def test_a_value_that_omlx_refuses(files: Files, shared: FakeOmlx) -> None:
    """The model cannot be loaded with it either, and the others go on."""
    give(files, "cold", **{"reasoning-parser": "warm"})
    async with both(files, shared) as berth:
        await ask(berth, "hot")
        answer = await berth.chat("cold")
        assert answer.status == 502
        assert "oMLX refuses the change of reasoning-parser" in answer.message
        await ask(berth, "hot", "small")
        shown = await until_problem(berth, "it refuses reasoning-parser: a value cannot be used")
        assert "warm" not in shown + answer.message
    assert used(shared) == [HOT, HOT, {}]


@run_async
async def test_a_request_setting_that_this_omlx_does_not_know(
    files: Files, shared: FakeOmlx
) -> None:
    """An older one leaves it out of the profile, and says nothing."""
    shared.lacks.add("min_p")
    give(files, "cold", **{"temperature": 0, "min-p": 0.1})
    async with both(files, shared) as berth:
        await ask(berth, "hot")
        answer = await berth.chat("cold")
        assert answer.status == 502
        assert "this oMLX does not know the option min-p" in answer.message
        await until_problem(berth, "it does not keep these settings as they are given")
        await ask(berth, "small", "hot")
    assert used(shared) == [HOT, {}, HOT]
    assert kept(shared) == named_for(HOT)


@pytest.mark.parametrize("down", ["berth", "omlx", "both"])
@run_async
async def test_what_nobody_needs_goes_also_when_one_was_down(
    files: Files, shared: FakeOmlx, down: str
) -> None:
    async with shared.running():
        async with berth_with(files, shared) as berth:
            await ask(berth, "cold", "hot")
            if down == "omlx":
                manager = Manager(berth)
                await manager.entries()
        if down != "omlx":
            del files.store["workloads"]["hot"]
    assert kept(shared) == named_for(COLD, HOT)
    if down == "both":
        async with berth_with(files, shared):
            await asyncio.sleep(0.1)  # oMLX is away, so Berth keeps in mind what it has there
    elif down == "omlx":
        async with berth_with(files, shared) as berth:
            assert (await Manager(berth).edit("DELETE", "workloads/hot")).status == 200
            async with shared.running():
                await until(lambda: kept(shared) == named_for(COLD))
        return
    assert remembered(files) == named_for(COLD, HOT)
    async with shared.running(), berth_with(files, shared) as berth:
        await until(lambda: kept(shared) == named_for(COLD))
        await until(lambda: remembered(files) == named_for(COLD))
        await ask(berth, "cold")
    assert shared.profile_calls.count(f"POST {name_for(COLD)}") == 1


@run_async
async def test_one_that_is_gone_already_is_forgotten(files: Files, shared: FakeOmlx) -> None:
    async with shared.running():
        async with berth_with(files, shared) as berth:
            await ask(berth, "cold")
        shared.delete_profile(MODEL, name_for(COLD))
        del files.store["workloads"]["cold"]
        async with berth_with(files, shared):
            await until(lambda: remembered(files) == [])


@run_async
async def test_a_crash_between_remembering_and_making(files: Files, shared: FakeOmlx) -> None:
    """The first was never made, and of the second only a half."""
    shared.make_profile(MODEL, name_for(HOT), top_k=1)
    engines = {"omlx": {MODEL: named_for(COLD, HOT)}}
    path = files.root / "data" / "omlx-profiles.json"
    path.write_text(json.dumps({"version": 1, "engines": engines}))
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot")
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [COLD, HOT]


@run_async
async def test_none_is_made_that_cannot_be_remembered(files: Files, shared: FakeOmlx) -> None:
    (files.root / "data" / "omlx-profiles.json.new").mkdir()
    async with both(files, shared) as berth:
        await ask(berth, "small", "cold")
        await until_problem(berth, "the data folder cannot be written")
        assert len(loads_of(shared)) == 3
    assert kept(shared) == []
    assert used(shared) == [{}, COLD]


@pytest.mark.parametrize(
    "text",
    [
        *("{", "[]", '{"version": 2}', '{"version": 1, "engines": 3}'),
        '{"version": 1, "engines": {"omlx": {"/a": ["mine"]}}}',
    ],
)
@run_async
async def test_a_file_that_cannot_be_read(
    files: Files, shared: FakeOmlx, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    (files.root / "data" / "omlx-profiles.json").write_text(text)
    shared.make_profile(MODEL, "mine", temperature=0.8)
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        await asyncio.sleep(0.1)
    assert "omlx-profiles.json in the data folder cannot be read" in caplog.text
    assert kept(shared) == sorted(["mine", *named_for(COLD)])


# --- Changes by hand, and an oMLX that goes away ---


@pytest.mark.parametrize("how", ["changed", "deleted", "hidden"])
@run_async
async def test_a_profile_that_was_changed_by_hand_is_made_again(
    files: Files, shared: FakeOmlx, how: str
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        name = name_for(COLD)
        if how == "deleted":
            shared.delete_profile(MODEL, name)
        elif how == "hidden":
            shared.known[MODEL].profiles[name]["expose_as_model"] = False
        else:
            shared.known[MODEL].profiles[name]["settings"] = {"temperature": 1.9}
        await until_problem(
            berth, "a profile that Berth keeps for small-mlx was changed or deleted"
        )
        await ask(berth, "cold", "small")
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [COLD, COLD, {}]


@run_async
async def test_a_request_right_after_a_profile_was_deleted_gets_a_clear_error(
    files: Files, shared: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        monkeypatch.setattr(omlx_module, "LOOK_EVERY_S", 60)
        await asyncio.sleep(0.1)
        shared.delete_profile(MODEL, name_for(COLD))
        answer = await berth.chat("cold")
        assert answer.status == 404
        assert "not found" in json.dumps(answer.data)
        assert loads_of(shared) == [f"load {MODEL}"]


@run_async
async def test_a_profile_that_was_renamed_by_hand(
    files: Files, shared: FakeOmlx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests find it by a name that oMLX does not change then, so no other can have that."""
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        shared.rename_profile(MODEL, name_for(COLD), "mine")
        await until_problem(berth, "was changed or deleted")
        await ask(berth, "small", "cold")
        shown = await until_problem(berth, "there is no profile with temperature for small-mlx")
        assert "the profile mine there has its name for requests" in shown
        assert len(loads_of(shared)) == 3
        assert kept(shared) == ["mine"]
        shared.delete_profile(MODEL, "mine")
        await until(lambda: kept(shared) == named_for(COLD))
        await ask(berth, "small", "cold")
        assert len(loads_of(shared)) == 5  # once more, without the settings of `cold`
    assert used(shared) == [COLD, {}, COLD, {}, COLD]


APPLIED = "a profile that Berth keeps was applied to small-mlx in oMLX"


@pytest.fixture
def looks_often(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)


@pytest.mark.usefixtures("looks_often")
@run_async
async def test_a_profile_of_berths_that_is_applied_to_the_model_is_a_problem(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX then uses its settings for every name of the model, until they are set back there. When
    it deletes the profile, it forgets where they came from."""
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        shared.apply_profile(MODEL, name_for(COLD))
        shown = await until_problem(berth, APPLIED)
        assert f"set back each setting that {name_for(COLD)} has" in shown
        assert "oMLX has cleared others that were saved" in shown
        assert (await Manager(berth).edit("DELETE", "workloads/cold")).status == 200
        await asyncio.sleep(0.4)
        shared.unload_from_outside(MODEL)
        await berth.until_loads_are()
        await asyncio.sleep(0.4)
        await until_problem(berth, APPLIED)
        assert kept(shared) == named_for(COLD)

        shared.known[MODEL].set(temperature=None, active_profile_name=None)
        await until_engine(berth, problems=[])
        await until(lambda: kept(shared) == remembered(files) == [])


@pytest.mark.usefixtures("looks_often")
@run_async
async def test_a_profile_that_is_applied_and_then_changed_is_not_made_again(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX adds what is saved for the model after that to the profile."""
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        shared.apply_profile(MODEL, name_for(COLD))
        await until_problem(berth, APPLIED)
        shared.known[MODEL].profiles[name_for(COLD)]["settings"]["top_k"] = 5
        await until_problem(berth, "was changed or deleted")
        await ask(berth, "hot", "cold", "hot")
        shown = await until_problem(berth, "there is no profile with temperature for small-mlx")
        assert "it is applied to the model itself" in shown
        assert len(loads_of(shared)) == 5
        await asyncio.sleep(0.3)
        await until_problem(berth, APPLIED)
    assert used(shared) == [COLD, HOT, COLD, HOT]


@pytest.mark.usefixtures("looks_often")
@run_async
async def test_berth_changes_no_settings_of_a_model_that_its_profile_is_applied_to(
    files: Files, shared: FakeOmlx
) -> None:
    """oMLX would write them into the profile, or forget that it is applied."""
    give(files, "apart", **{"turboquant-kv-enabled": True})
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        shared.apply_profile(MODEL, name_for(COLD))
        answer = await berth.chat("apart")
        assert answer.status == 502
        assert "a profile that Berth keeps is applied to the model itself" in answer.message
        await ask(berth, "cold", "hot")
        await until_problem(berth, APPLIED)
        assert shared.written == []
    assert used(shared) == [COLD, COLD, HOT]


@pytest.mark.parametrize("fallback", [True, None, "off"])
@run_async
async def test_with_model_fallback_the_names_take_turns(
    files: Files, shared: FakeOmlx, fallback: Any
) -> None:
    shared.model_fallback = fallback
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot", "small")
        assert loads_of(shared) == [f"load {MODEL}", f"unload {MODEL}"] * 2 + [f"load {MODEL}"]
        shown = await until_problem(berth, "model fallback")
        assert "take turns, each time with a load" in shown
        shared.model_fallback = False
        await until_engine(berth, problems=[])
        await ask(berth, "cold", "hot", "small")
        assert len(loads_of(shared)) == 5
    assert used(shared) == [COLD, HOT, {}] * 2
    assert saved(shared, "temperature") == [None]


@run_async
async def test_model_fallback_is_no_problem_while_no_name_has_request_settings(
    files: Files, shared: FakeOmlx
) -> None:
    for name in ("cold", "hot", "quiet"):
        del files.store["workloads"][name]
    shared.model_fallback = True
    async with both(files, shared) as berth:
        await ask(berth, "small")
        assert (await engine_of(berth))["problems"] == []
        body = {"alias": "small", "profile": {"options": {"top-k": 7}}}
        assert (await Manager(berth).edit("PUT", "workloads/new", body)).status == 200
        await ask(berth, "new")
        await until_problem(berth, "model fallback is on")
    assert used(shared) == [{}, {"top_k": 7}]
    assert kept(shared) == []


@run_async
async def test_settings_of_omlx_that_cannot_be_read(files: Files, shared: FakeOmlx) -> None:
    shared.settings_status = 500
    async with both(files, shared) as berth:
        await ask(berth, "cold", "hot")
        assert len(loads_of(shared)) == 3
        await until_problem(berth, "oMLX does not show its settings")
    assert used(shared) == [COLD, HOT]
    assert kept(shared) == []


@run_async
async def test_one_answer_that_cannot_be_read_changes_nothing(
    files: Files, shared: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        for failures in (1, 2):
            assert "oMLX does not show its settings" not in caplog.text
            shared.settings_failures = failures
            await until(lambda: shared.settings_failures == 0)
            await asyncio.sleep(0.2)
        assert "oMLX does not show its settings" in caplog.text
        await ask(berth, "hot", "cold")
        assert loads_of(shared) == [f"load {MODEL}"]


@run_async
async def test_after_omlx_was_away_no_profile_is_used_before_its_settings_are_read(
    files: Files, shared: FakeOmlx
) -> None:
    async with shared.running():
        pass  # it has a port now
    files.host["engines"]["omlx"]["endpoint"] = shared.url
    async with berth_with(files, shared) as berth:
        async with shared.running():
            await ask(berth, "cold", "hot")
        await until_engine(berth, answers=False)
        shared.settings_status = 500
        before = len(loads_of(shared))
        async with shared.running():
            await ask(berth, "cold", "hot")
            assert len(loads_of(shared)) == before + 3
    assert used(shared) == [COLD, HOT] * 2


@run_async
async def test_a_value_of_a_resident_name_that_omlx_refuses_costs_the_others_nothing(
    files: Files, shared: FakeOmlx
) -> None:
    give(files, "cold", **{"reasoning-parser": "warm"})
    files.store["workloads"]["cold"]["profile"]["resident"] = True
    del files.store["models"]["other"], files.store["model_defaults"]["other"]
    async with both(files, shared) as berth:
        await ask(berth, "small", "quiet")
        for _ in range(2):
            answer = await berth.chat("cold")
            assert answer.status == 503
            assert "cannot give single requests this reasoning-parser" in answer.message
        await until_problem(berth, "it refuses reasoning-parser: a value cannot be used")
        state = (await berth.state())["rejected"]
        assert "cannot give single requests this reasoning-parser" in str(state)
        await ask(berth, "small", "quiet")
        assert loads_of(shared) == [f"load {MODEL}"]


@run_async
async def test_model_fallback_that_is_turned_on_while_requests_run(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        running = await with_hold(berth, shared, "cold")
        shared.model_fallback = True
        await until_problem(berth, "model fallback is on")
        shared.delete_profile(MODEL, name_for(COLD))  # it would now answer without it
        waiting = asyncio.create_task(berth.chat("hot"))
        await asyncio.sleep(0.1)
        assert len(shared.received) == 1
        shared.go_on.set()
        assert [(await one).status for one in (running, waiting)] == [200, 200]
        await ask(berth, "cold")
        assert loads_of(shared) == [f"load {MODEL}", f"unload {MODEL}"] * 2 + [f"load {MODEL}"]
    assert used(shared) == [COLD, HOT, COLD]


@run_async
async def test_after_a_restart_of_omlx_no_request_loads_the_model_by_itself(
    files: Files, shared: FakeOmlx
) -> None:
    async with shared.running():
        pass  # it has a port now
    files.host["engines"]["omlx"]["endpoint"] = shared.url
    async with berth_with(files, shared) as berth:
        async with shared.running():
            await ask(berth, "cold", "small")
        await until_engine(berth, answers=False)
        waiting = asyncio.create_task(berth.chat("cold"))
        await asyncio.sleep(0.1)
        async with shared.running():
            assert (await waiting).status == 200
            assert loads_of(shared) == [f"load {MODEL}"] * 2
            assert shared.profile_calls.count(f"POST {name_for(COLD)}") == 1  # it was there still
    assert used(shared) == [COLD, {}, COLD]


@run_async
async def test_a_model_that_somebody_unloads_is_loaded_before_its_profile_is_used(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "cold")
        shared.unload_from_outside(MODEL)
        await berth.until_loads_are()
        await ask(berth, "cold")
        assert loads_of(shared)[-1] == f"load {MODEL}"
    assert used(shared) == [COLD, COLD]


@run_async
async def test_a_client_that_leaves_while_its_profile_is_made(
    files: Files, shared: FakeOmlx
) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "small")
        shared.profile_s = 0.2
        leaves = asyncio.create_task(berth.chat("cold"))
        await until(lambda: any(one.startswith("POST") for one in shared.profile_calls))
        leaves.cancel()
        await ask(berth, "small", "hot", "cold")
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [{}, {}, HOT, COLD]


@run_async
async def test_a_measurement_uses_the_settings_of_its_name(files: Files, shared: FakeOmlx) -> None:
    async with both(files, shared) as berth:
        await ask(berth, "small")
        body = json.dumps({"model": "cold"}).encode()
        begun = await berth.call("POST", "/api/v1/measurements", body, headers=OPERATOR)
        assert begun.status in (200, 201, 202), begun.data
        await until(lambda: len(shared.used) == 2)
        assert loads_of(shared) == [f"load {MODEL}"]
    assert used(shared) == [{}, COLD]


@run_async
async def test_nothing_of_a_request_or_a_setting_is_in_the_log(
    files: Files, shared: FakeOmlx, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    give(files, "secret", **{"chat-template-kwargs": '{"tone": "a-secret-tone"}'})
    async with both(files, shared) as berth:
        await ask(berth, "secret")
    assert used(shared) == [{"chat_template_kwargs": {"tone": "a-secret-tone"}}]
    assert "a-secret-tone" not in caplog.text + (files.root / "data/omlx-profiles.json").read_text()


# --- Names and comparison ---


def test_a_name_follows_from_the_settings_and_is_one_that_omlx_takes() -> None:
    names = [
        name_for(settings_of(one))
        for one in (
            [("temperature", 1)],
            [("temperature", 1.5)],
            [("force-sampling", True)],
            [("temperature", 1), ("top-k", 1)],
            [("chat-template-kwargs", '{"a": 1, "b": 2}')],
        )
    ]
    assert len(set(names)) == 5
    assert all(len(name) <= 32 and name.startswith(PREFIX) for name in names)
    other = settings_of([("chat-template-kwargs", '{ "b": 2, "a": 1 }')])
    assert name_for(other) == names[-1]
    assert name_for({"top_k": 1, "temperature": 1}) == names[3]


@pytest.mark.parametrize(
    ("change", "gives"),
    [
        ({}, True),
        ({"exposed": False}, False),
        ({"api_name": "other"}, False),
        ({"api_name": None}, False),
        ({"settings": {"top_k": 1}}, False),
        ({"settings": {"top_k": 1, "forced_ct_kwargs": [1]}}, False),
        ({"settings": {"top_k": True, "forced_ct_kwargs": [True]}}, False),
        ({"settings": {"top_k": 1, "forced_ct_kwargs": [True], "seed": 1}}, False),
        ({"settings": {"top_k": 1.0, "forced_ct_kwargs": [True]}}, True),
    ],
)
def test_whether_a_profile_gives_exactly_the_settings(change: dict[str, Any], gives: bool) -> None:
    settings = {"top_k": 1, "forced_ct_kwargs": [True]}
    name = name_for(settings)
    given = {"name": name, "api_name": name, "exposed": True, "settings": settings} | change
    assert Profile(**given).gives(settings) is gives
