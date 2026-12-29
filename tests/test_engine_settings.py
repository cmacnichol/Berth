"""The engines that Berth keeps itself: how they are taken over, what a bad one does, edits while
requests run, and the programs that only the host config names."""

import asyncio
import json
from typing import Any

import pytest
from conftest import FAKE_PROGRAM, Files, reasons
from fake_engine import LAST_CHUNK, FakeEngine, post
from fake_omlx import FakeOmlx
from scheduling import host, model
from serving import run_async
from test_front_door import CHAT, USER, door, echo, stream
from test_loads import Host
from test_management import Manager, code
from test_omlx import (
    both,
    omlx,  # noqa: F401  a fixture
    quick,  # noqa: F401  a fixture
)
from test_serve import OPERATOR as SERVE_OPERATOR
from test_serve import Berth
from test_serve import berth as processes  # noqa: F401  a fixture
from test_settings import keep, kept, kept_engines, of_the_host, save, shown

from berth import settings
from berth.entries import Entries
from berth.host_config import HostConfig
from berth.instance import EngineStatus
from berth.loads import NotPossible
from berth.problems import ConfigError

# --- At a start ---


def take_over(files: Files) -> None:
    Entries(files.check(), lambda *_: None).take_over()


def test_the_engines_are_taken_over_without_their_program_and_key(files: Files) -> None:
    before = files.check().config.engines
    take_over(files)
    text = (files.root / "data" / settings.FILE_NAME).read_text()
    engines = kept(files)["engines"]
    assert engines["llama"]["program"] == "llama"
    assert engines["llama"]["ports"] == "9100-9119"
    assert engines["omlx"]["endpoint"] == "http://127.0.0.1:8001"
    assert "fake engine.py" not in text
    assert "admin_key" not in text
    after = files.check()
    assert after.config.engines == before
    assert not after.problems
    assert not after.not_used


def test_a_file_from_before_berth_kept_the_engines(files: Files) -> None:
    keep(files, **{k: v for k, v in of_the_host(files).items() if k != "engines"})
    checked = files.check()
    assert not checked.problems
    assert not checked.has_settings  # so that the next start takes them over
    take_over(files)
    assert kept(files)["engines"] == kept_engines(files)


def test_the_host_config_can_name_only_the_programs(files: Files) -> None:
    take_over(files)
    del files.host["engines"]
    files.host["programs"] = {"llama": {"type": "llama-server", "program": FAKE_PROGRAM}}
    checked = files.check()
    assert not checked.problems
    assert set(checked.names) == {"coding", "coder", "chat", "small"}
    assert not checked.not_used


def test_what_the_host_config_says_of_an_engine_is_not_used_any_more(files: Files) -> None:
    take_over(files)
    files.host["engines"]["llama"]["overhead_factor"] = 3
    files.host["engines"]["llama"]["program"] = '"another program"'  # which does count
    checked = files.check()
    [note] = checked.not_used
    assert str(note).startswith("berth.yml: engines.llama: is not used any more, but for its")
    assert checked.config.engines["llama"].overhead_factor == 1.5
    assert checked.config.engines["llama"].program == ("another program",)


def test_an_engine_without_its_program_serves_nothing(files: Files) -> None:
    take_over(files)
    del files.host["engines"]
    checked = files.check()
    assert set(checked.names) == {"chat", "small"}
    said = "the host config has no program llama for llama-server, in programs"
    assert said in checked.rejected["coding"][0]
    assert said in reasons(checked)
    # A program of another type is none for it.
    files.host["programs"] = {"llama": {"type": "mlx-serve", "program": FAKE_PROGRAM}}
    assert set(files.check().names) == {"chat", "small"}


@pytest.mark.parametrize(
    "change",
    [
        {"overhead_factor": 0},
        {"ports": "9-1"},
        {"options": {"host": "0.0.0.0"}},
        {"program": "/bin/sh"},
        {"admin_key_file": "/etc/passwd"},
        {"type": "other"},
        {"ports": "8080-8090"},  # what Berth listens on
    ],
)
def test_a_bad_engine_leaves_only_itself_out(files: Files, change: dict[str, Any]) -> None:
    now = of_the_host(files)
    now["engines"]["llama"] |= change
    keep(files, **now)
    checked = files.check()
    assert set(checked.config.engines) == {"omlx"}
    assert {"chat", "small"} <= set(checked.names)
    assert "coding" in checked.rejected
    assert any("engines.llama" in str(one) for one in checked.setting_problems())
    assert "/bin/sh" not in reasons(checked)


@pytest.mark.parametrize("ports", ["9-1", "8080-8090"])  # not a range; what Berth listens on
def test_the_name_of_an_engine_can_look_like_a_setting_of_another(files: Files, ports: str) -> None:
    take_over(files)
    engines = kept_engines(files)
    engines["llama.ports"] = {**engines["llama"], "ports": "9300-9309"}
    engines["llama"]["ports"] = ports
    keep(files, **of_the_host(files) | {"engines": engines})
    checked = files.check()
    assert set(checked.config.engines) == {"llama.ports", "omlx"}
    assert "settings.json: engines.llama.ports" in [one.where for one in checked.setting_problems()]


@pytest.mark.parametrize(
    ("programs", "expected"),
    [
        ({"x": {"type": "llama-server", "program": "llama-server --host 0.0.0.0"}}, "programs.x"),
        ({"x": {"type": "omlx", "program": "omlx"}}, "programs.x.type"),
        ({"x": {"type": "splash"}}, "programs.x.program"),
        (
            {"llama": {"type": "llama-server", "program": "other"}},
            "programs.llama: is another program than that of engine llama",
        ),
    ],
)
def test_programs_that_are_refused(files: Files, programs: Any, expected: str) -> None:
    files.host["programs"] = programs
    with pytest.raises(ConfigError) as error:
        files.check()
    assert expected in str(error.value)


# --- The scheduler ---


def with_engines(config: HostConfig, **changes: Any) -> HostConfig:
    """An engine that is None is removed."""
    engines = {**config.engines, **changes}
    return config.model_copy(update={"engines": {n: e for n, e in engines.items() if e}})


def change(berth: Host, config: HostConfig, *models: Any) -> None:
    berth.loads.close_engines(config)
    berth.loads.set_names({one.name: one for one in models}, {}, berth.now, config)
    berth.decide()


SHARED = [{}, {"pool_gb": 4.0}, {"max_gb": 4.0}]


@pytest.mark.parametrize("memory", SHARED)
def test_removing_an_engine_ends_no_request_on_it(memory: dict[str, float]) -> None:
    config = host(budget_gb=14, **memory)
    berth = Host(model("a", 6), model("b", 6, engine="llama"), config=config)
    running = berth.ask("a")
    berth.settle()
    assert berth.placed == [running]
    change(berth, with_engines(config, llama=None))
    assert berth.log == ["start a"]
    berth.finish(running)
    assert running not in berth.refused
    berth.wait(900)
    assert berth.log == ["start a", "stop a"]


@pytest.mark.parametrize("memory", SHARED)
def test_what_is_left_on_a_removed_engine_takes_room(memory: dict[str, float]) -> None:
    config = host(budget_gb=14, **memory)
    other = config.engines["llama"].model_copy(update={"ports": "9200-9219"})
    berth = Host(model("a", 6), config=config)
    running = berth.ask("a")
    berth.settle()
    now = with_engines(config, llama=None, second=other)
    change(berth, now, model("b", 9, engine="second"))
    berth.ask("b")
    assert berth.log == ["start a"]  # b waits: both do not fit
    berth.finish(running)
    assert berth.log == ["start a", "stop a"]
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_a_request_that_waits_for_a_removed_engine_is_refused() -> None:
    config = host(budget_gb=10)
    berth = Host(model("a", 6), model("b", 6), config=config)
    berth.ask("a")
    berth.settle()
    waits = berth.ask("b")
    change(berth, with_engines(config, llama=None))
    assert waits in berth.refused


def test_a_changed_engine_counts_for_new_loads_only() -> None:
    config = host(budget_gb=20)
    berth = Host(model("a", 6), config=config)
    running = berth.ask("a")
    berth.settle()
    options = {"cache-ram": 0, "threads": 4}
    changed = config.engines["llama"].model_copy(update={"options": options})
    change(berth, with_engines(config, llama=changed), model("a", 6))
    assert berth.log == ["start a"]
    second = berth.ask("a")
    assert berth.log == ["start a", "start a"]  # beside the one that is still answering
    berth.settle()
    assert second in berth.placed
    berth.finish(running)
    berth.wait(900)
    assert berth.log.count("stop a") == 1


def test_a_resident_model_is_loaded_again_with_the_changed_engine() -> None:
    config = host(budget_gb=10)
    berth = Host(model("a", 6, resident=True), config=config)
    berth.settle()
    running = berth.ask("a")
    options = {"cache-ram": 0, "threads": 4}
    changed = config.engines["llama"].model_copy(update={"options": options})
    change(berth, with_engines(config, llama=changed), model("a", 6, resident=True))
    assert berth.log == ["start a"]  # not both at once, and no request ends
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.load("a").resident


def test_a_change_that_no_instance_sees_keeps_the_load() -> None:
    config = host(budget_gb=20)
    berth = Host(model("a", 6), config=config)
    berth.serve("a")
    changed = config.engines["llama"].model_copy(update={"start_timeout_s": 1})
    change(berth, with_engines(config, llama=changed), model("a", 6))
    berth.ask("a")
    assert berth.log == ["start a"]


@pytest.mark.parametrize("memory", SHARED[1:])
def test_an_omlx_with_a_model_stays(memory: dict[str, float]) -> None:
    config = host(budget_gb=20, **memory)
    berth = Host(model("m", 3, engine="omlx"), config=config)
    running = berth.ask("m")
    berth.settle()
    old = config.engines["omlx"]
    moved = old.model_copy(update={"endpoint": "http://127.0.0.1:8009"})
    for new in (None, moved, config.engines["llama"]):
        with pytest.raises(NotPossible, match="engine omlx has a model in memory"):
            berth.loads.close_engines(with_engines(config, omlx=new))
    berth.finish(running)
    # What it may take can change at any time.
    larger = {
        name: value * 2
        for name in ("memory_pool_gb", "memory_max_gb")
        if (value := getattr(old, name)) is not None
    }
    change(
        berth,
        with_engines(config, omlx=old.model_copy(update=larger)),
        model("m", 3, engine="omlx"),
    )
    berth.loads.unload(berth.load("m").id)
    berth.decide()
    berth.settle()
    change(berth, with_engines(config, omlx=None))
    assert "omlx" not in berth.state().engines


def test_nothing_starts_on_an_engine_that_is_about_to_change() -> None:
    config = host(budget_gb=20, pool_gb=4)
    berth = Host(model("m", 3, engine="omlx"), config=config)
    berth.loads.close_engines(with_engines(config, omlx=None))
    berth.ask("m")
    assert berth.log == []
    berth.loads.open_engines()  # the change was not made
    berth.decide()
    assert berth.log == ["start m"]


def test_an_engine_that_was_added_can_be_used() -> None:
    config = host(budget_gb=20)
    berth = Host(model("a", 6), config=config)
    added = host(budget_gb=20, max_gb=8)
    change(berth, added, model("a", 6), model("m", 3, engine="omlx"))
    berth.engine_is(EngineStatus())
    berth.ask("m")
    assert berth.log == ["start m"]


# --- The API ---


async def with_engine(berth: Any, name: str, engine: Any, more: str = "") -> Any:
    now = (await shown(berth))["settings"]
    engines = {n: e for n, e in {**now["engines"], name: engine}.items() if e is not None}
    return await save(berth, {**now, "engines": engines}, more=more)


@run_async
async def test_an_engine_is_added_used_and_removed(files: Files) -> None:
    files.host["programs"] = {"new-llama": {"type": "llama-server", "program": FAKE_PROGRAM}}
    async with door(files, FakeEngine(echo)) as berth:
        page = await shown(berth)
        assert "fake engine.py" not in json.dumps(page)
        assert {one["name"]: one["type"] for one in page["programs"]} == {
            "llama": "llama-server",
            "new-llama": "llama-server",
        }
        new = page["settings"]["engines"]["llama"] | {"program": "new-llama", "ports": "9200-9201"}
        assert (await with_engine(berth, "second", new)).status == 200
        manager = Manager(berth)
        workload = {"alias": "coder", "engine": "second"}
        assert (await manager.edit("PUT", "workloads/coding", workload)).status == 200
        assert (await berth.chat()).status == 200
        [load] = (await berth.state())["loads"]
        assert load["engine"] == "second"
        # Its names are asked about first.
        answer = await with_engine(berth, "second", None)
        assert code(answer) == (409, "confirm_needed")
        assert list(answer.data["unavailable"]) == ["coding"]
        assert (await with_engine(berth, "second", None, "&confirm=true")).status == 200
        assert (await berth.chat()).status == 503
        assert (await berth.chat("coder")).status == 200
    assert set(files.check().config.engines) == {"llama", "omlx"}


@run_async
async def test_a_running_answer_outlives_its_engine(files: Files) -> None:
    engine = FakeEngine(stream)
    async with door(files, engine) as berth:
        body = b'{"model":"coding"}'
        async with post(berth.port, CHAT, body, USER) as answer:
            await answer.readuntil(b"data: 1\n\n")
            now = (await shown(berth))["settings"]
            now["models"]["default_engine"] = {"mlx": "omlx"}
            now["engines"].pop("llama")
            assert (await save(berth, now, more="&confirm=true")).status == 200
            state = await berth.state()
            assert [one["name"] for one in state["loads"][0]["running_requests"]] == ["coding"]
            engine.go_on.set()
            assert b"data: 2" in await answer.readuntil(LAST_CHUNK)


@pytest.mark.parametrize(
    ("change", "status", "reason"),
    [
        ({"program": "gone"}, 422, "no program gone for llama-server"),
        ({"program": "/bin/sh"}, 400, "engines.llama.program"),
        ({"program": FAKE_PROGRAM}, 400, "engines.llama.program"),
        ({"command": "x"}, 400, "engines.llama"),
        ({"ports": "8080-8090"}, 422, "engines.llama.ports"),
        ({"options": {"host": "0.0.0.0"}}, 400, "engines.llama.options"),
        ({"admin_key_file": "/etc/passwd"}, 400, "admin_key_file"),
    ],
)
@run_async
async def test_an_engine_that_is_refused(
    files: Files, change: dict[str, Any], status: int, reason: str
) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        answer = await with_engine(berth, "llama", before["settings"]["engines"]["llama"] | change)
        assert answer.status == status
        assert reason in " ".join(answer.data["reasons"])
        assert await shown(berth) == before
        assert (await berth.chat()).status == 200
    assert not (files.root / "data" / settings.FILE_NAME).exists()


@run_async
async def test_an_engine_that_a_setting_names_cannot_go(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        answer = await with_engine(berth, "llama", None, "&confirm=true")
        assert code(answer) == (422, "cannot_be_served")
        assert "models.default_engine.gguf: there is no engine llama" in answer.data["reasons"][0]


@run_async
async def test_an_engine_that_lost_its_program_holds_up_no_other_edit(files: Files) -> None:
    take_over(files)
    del files.host["engines"]
    async with door(files, FakeEngine(echo)) as berth:
        now = (await shown(berth))["settings"]
        assert now["engines"]["llama"]["program"] == "llama"
        assert (await save(berth, now | {"hold_s": 77})).status == 200
    assert kept(files)["engines"]["llama"]["program"] == "llama"


@run_async
async def test_what_a_form_has_to_know(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        types = (await Manager(berth).call("GET", "host")).data["engine_types"]
        assert set(types) == {
            *("llama-server", "mlx-serve", "omlx", "basalt", "splash", "rapid-mlx"),
        }
        assert types["mlx-serve"]["formats"] == ["mlx"]
        assert "tasks" in types["mlx-serve"]["settings"]
        assert "endpoint" in types["omlx"]["settings"]
        assert not any("admin_key" in one for one in types["omlx"]["settings"])


# --- With a fake oMLX ---


@run_async
async def test_an_omlx_moves_to_another_address(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    quick: None,  # noqa: F811
) -> None:
    other = FakeOmlx()
    other.put(files.path("small-mlx"))
    async with both(files, omlx) as berth, other.running():
        assert (await berth.chat("chat")).status == 200
        now = (await shown(berth))["settings"]["engines"]["omlx"]
        moved = now | {"endpoint": other.url}
        answer = await with_engine(berth, "omlx", moved)
        assert code(answer) == (422, "cannot_be_served")
        assert "engine omlx has a model in memory" in answer.data["reasons"][0]
        [load] = (await berth.state())["loads"]
        manager = Manager(berth)
        assert (await manager.call("POST", f"loads/{load['id']}/unload")).status == 202
        async with asyncio.timeout(8):
            while (await berth.state())["loads"]:
                await asyncio.sleep(0.02)
        assert (await with_engine(berth, "omlx", moved)).status == 200
        assert (await berth.chat("chat")).status == 200
        assert "load small-mlx" in other.log
        assert omlx.log.count("load small-mlx") == 1


@run_async
async def test_an_omlx_is_removed_and_added_again(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    quick: None,  # noqa: F811
) -> None:
    async with both(files, omlx) as berth:
        now = (await shown(berth))["settings"]
        engine = now["engines"].pop("omlx")
        now["models"]["default_engine"] = {"gguf": "llama"}
        assert (await save(berth, now, more="&confirm=true")).status == 200
        assert (await berth.state())["engines"] == []
        assert (await berth.chat("chat")).status == 503
        now["engines"]["omlx"] = engine
        now["models"]["default_engine"]["mlx"] = "omlx"
        assert (await save(berth, now)).status == 200
        assert (await berth.chat("chat")).status == 200  # with the key that Berth still has


# --- With real processes ---


@run_async
async def test_a_changed_option_reaches_the_next_instance(processes: Berth) -> None:  # noqa: F811
    berth = processes
    berth.engine.use(ports=2)
    async with berth.running():
        assert (await berth.chat())[0] == 200
        [before] = await berth.loads()

        async def settings_now() -> Any:
            return (await berth.call("GET", "/api/v1/settings", headers=SERVE_OPERATOR))[1]

        page = await settings_now()
        page["settings"]["engines"]["llama"]["options"] = {"cache-ram": 0, "threads": 3}
        path = f"/api/v1/settings?version={page['version']}&confirm=true"
        status, _ = await berth.call("PUT", path, page["settings"], SERVE_OPERATOR)
        assert status == 200
        assert (await berth.chat())[0] == 200
        assert before["id"] not in [one["id"] for one in await berth.loads() if one["names"]]


def test_the_types_agree(files: Files) -> None:
    """Each kept engine is again what it was in the host config."""
    config = files.check().config
    again = settings.applied(config, settings.of(config))
    assert again.engines == config.engines
