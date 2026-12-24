"""An oMLX that shares the memory budget, `memory_max_gb`, outside the scheduler: the checks, the
decisions carried out, and the whole of Berth with a fake oMLX beside a fake `llama-server`. The
scheduler's own tests are in test_loads.py. Nothing here has met a real engine."""

import asyncio
import random
import sys
from contextlib import suppress
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_omlx import FakeOmlx
from scheduling import GB, FakeInstance, host, model, named, on_fake_clock
from serving import run_async
from test_front_door import CHAT, USER, Door
from test_hooks import state as state_for_catalog
from test_launcher import FAKE as FAKE_LLAMA_SERVER
from test_launcher import free_ports
from test_load_runner import Machine
from test_omlx import (
    add_model,
    all_three,
    berth_with,
    both,
    engine_of,
    omlx,  # noqa: F401  a fixture
    prepared,  # noqa: F401  a fixture
    quick,  # noqa: F401  a fixture
    until_engine,
    until_problem,
)
from test_resolve import fatal

from berth.cli import main
from berth.instance import EngineMemory, EngineStatus
from berth.load_runner import LoadRunner
from berth.loads import RequestRefused
from berth.resolve import Resolved

# --- The checks ---


def share(files: Files, most: float | None, **changes: Any) -> dict[str, Any]:
    engine = files.host["engines"]["omlx"]
    del engine["memory_pool_gb"]
    engine |= {"memory_max_gb": most} | changes
    return engine


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"memory_max_gb": None}, "engines.omlx: give memory_pool_gb, the part of the budget kept"),
        ({"memory_pool_gb": 0.004}, "engines.omlx: give memory_pool_gb or memory_max_gb, not both"),
        ({"memory_max_gb": 0}, "engines.omlx.memory_max_gb: input should be greater than 0"),
        (
            {"memory_max_gb": 0.011},
            "engines.omlx.memory_max_gb: is 0.011 GB, more than the 0.01 GB of the budget that the "
            "engines without a pool share",
        ),
    ],
)
def test_a_maximum_that_makes_no_sense(
    files: Files, changes: dict[str, Any], expected: str
) -> None:
    share(files, 0.004, **changes)
    assert expected in fatal(files)


def test_a_maximum_has_to_fit_in_what_the_pools_leave(files: Files) -> None:
    pool = files.host["engines"]["omlx"] | {"endpoint": "http://127.0.0.1:8002"}
    files.host["engines"]["own"] = pool
    share(files, 0.006)
    assert not files.check().problems
    files.host["engines"]["omlx"]["memory_max_gb"] = 0.007
    assert "is 0.007 GB, more than the 0.006 GB of the budget" in fatal(files)


def give(files: Files, **sizes: tuple[float, bool]) -> None:
    for alias, (gb, resident) in sizes.items():
        files.store["model_defaults"][alias] = {"profile": {"memory_gb": gb, "resident": resident}}


def test_resident_models_are_checked_against_the_budget_they_share(files: Files) -> None:
    share(files, 0.008)
    give(files, coder=(0.007, True), small=(0.003, True))
    assert not files.check().problems  # 0.010 GB, where a pool of 0.004 leaves 0.006 for `coder`
    give(files, small=(0.004, True))
    message = "memory budget: the resident models need 0.011 GB together and there is 0.01 GB"
    assert message in fatal(files)
    give(files, coder=(0.001, False), small=(0.009, True))
    message = "memory_max_gb of engine omlx: the resident models need 0.009 GB together and there"
    assert message in fatal(files)


def test_a_model_that_can_never_be_loaded_beside_the_resident_ones(files: Files) -> None:
    add_model(files, "other")
    share(files, 0.007)
    give(files, coder=(0.007, False), small=(0.004, True), other=(0.005, False))
    checked = files.check()
    assert "coder, coding, needs 0.007 GB and the resident models leave 0.006 GB of 0.01 GB\n" in (
        reasons(checked) + "\n"
    )
    assert (
        "models.other: needs 0.005 GB and the resident models leave 0.003 GB of 0.007 GB, the "
        "memory_max_gb of engine omlx"
    ) in reasons(checked)
    give(files, small=(0.004, False))
    assert not files.check().problems

    give(files, coder=(0.001, False), small=(0.004, True), other=(0.007, False))
    assert reasons(files.check()).count("models.other") == 1  # it fits in neither, said once


def test_a_resident_model_keeps_out_its_other_load_in_a_shared_budget_too(files: Files) -> None:
    share(files, 0.008)
    files.store["workloads"]["chat"]["profile"] = {"resident": True}
    files.store["workloads"]["search"] = {"alias": "small", "profile": {"task": "embeddings"}}
    assert "workloads.search: its load settings differ from those of" in reasons(files.check())


def test_check_says_who_shares_the_budget(files: Files, capsys: pytest.CaptureFixture[str]) -> None:
    pool = files.host["engines"]["omlx"] | {"endpoint": "http://127.0.0.1:8002"}
    files.host["engines"]["own"] = pool
    share(files, 0.005)
    assert main(["check", "--config", str(files.write())]) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "memory budget: 0.006 GB, shared by llama, omlx (at most 0.005 GB)",
        "memory pool of engine own: 0.004 GB",
    ]


# --- The decisions carried out, on a clock that jumps ---


class SharedMachine(Machine):
    """A host where models inside one oMLX and engine instances share a budget."""

    def __init__(self, chance: random.Random, total_gb: float, keep_free_gb: float) -> None:
        super().__init__(chance, total_gb, keep_free_gb)
        self.engines = {"omlx": EngineStatus(away="not seen yet")}
        self.budget, self.most = 16 * GB, 10 * GB

    def memory(self) -> dict[str, EngineMemory]:
        there = [i for i in self.instances if i.load.engine == "omlx" and i.state == "ready"]
        return {"omlx": EngineMemory(round(sum(self.takes[one] for one in there)))}

    def measure(self) -> None:
        super().measure()
        assert self.most_used <= self.budget
        there = [i.load for i in self.instances if i.state not in ("new", "gone")]
        inside = [load for load in there if load.engine == "omlx"]
        assert sum(load.size.size for load in inside) <= self.most
        assert len({load.alias for load in inside}) == len(inside), "one model twice"

    def restart(self) -> list[FakeInstance]:
        """What was loaded in oMLX is gone. What is loading then is left out, as it is simpler."""
        lost = [i for i in self.instances if i.load.engine == "omlx" and i.state == "ready"]
        for instance in lost:
            instance.state = "gone"
        return lost


@pytest.mark.parametrize("seed", range(20))
def test_random_traffic_to_engines_that_share_the_budget(seed: int) -> None:
    @on_fake_clock
    async def run() -> None:
        chance = random.Random(seed)
        keep_free = 1 if seed % 2 else None
        launcher = SharedMachine(chance, 26 if keep_free else 1000, keep_free or 0)
        models: list[Resolved] = [
            model("a", 6, parallel=2),
            model("b", 9, idle_unload_s=30),
            model("r", 1, resident=True),
            model("m", 4, engine="omlx", parallel=2),
            model("embed", 4, engine="omlx", alias="m", task="embeddings"),
            model("n", 7, engine="omlx"),
            model("q", 1, engine="omlx", resident=True),
        ]
        served = dict.fromkeys((one.name for one in models), 0)

        async def client(name: str) -> None:
            with suppress(RequestRefused, TimeoutError):
                async with asyncio.timeout(chance.choice([None, 40])), runner.place(name) as place:
                    [engine] = [i for i in launcher.instances if i.url == place.url]
                    assert engine.load.name == name
                    await asyncio.sleep(chance.uniform(0.1, 20))
                served[name] += 1

        def engine_is(lost: list[FakeInstance], **status: Any) -> None:
            launcher.changed("omlx", EngineStatus(**status), lost)

        config = host(budget_gb=16, max_gb=10, keep_free_gb=keep_free)
        async with LoadRunner(
            config, named(*models), {}, launcher, host_memory=launcher.look_at_memory
        ) as runner:
            async with asyncio.TaskGroup() as group:
                engine_is([])
                for _ in range(300):
                    group.create_task(client(chance.choice(list(served))))
                    await asyncio.sleep(chance.expovariate(0.15))
                    if chance.random() < 0.05:
                        engine_is([], away="away")
                        await asyncio.sleep(chance.uniform(1, 200))
                        engine_is(launcher.restart() if chance.random() < 0.7 else [])
                    elif chance.random() < 0.05:
                        engine_is([], blocked="a stranger", may_have_others=True)
                        await asyncio.sleep(chance.uniform(1, 50))
                        engine_is([])
            await asyncio.sleep(2000)
            left = runner.state().loads
            assert sorted(load.alias for load in left) == ["q", "r"]
            assert not any(load.in_flight for load in left)
            assert all(count > 5 for count in served.values()), served
        assert launcher.alive() == []

    run()


# --- The whole of Berth ---


@pytest.fixture
def shared(files: Files, omlx: FakeOmlx) -> FakeOmlx:  # noqa: F811
    """`small` and `other` on oMLX and `coder` on `llama-server` take 2 GB each of a budget of 5, of
    which oMLX may have 4."""
    first = free_ports(3)
    files.host["engines"]["llama"] |= {
        "ports": f"{first}-{first + 2}",
        "command": f'"{sys.executable}" "{FAKE_LLAMA_SERVER}" well --port {{port}} '
        "--model {model} --alias {alias} --fit off --cache-ram 0 --ctx-size {total_context} "
        "--parallel {parallel}",
    }
    files.host["memory"]["budget_gb"] = 5
    share(files, 4)
    files.store["model_defaults"]["coder"] = {"profile": {"memory_gb": 2}}
    return omlx


async def chat(berth: Door, name: str) -> tuple[int, str]:
    """The status and text of the answer, in whatever form the engine gives it."""
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    async with berth.session.post(url, json={"model": name}, headers=USER) as answer:
        return answer.status, await answer.text()


async def loaded(berth: Door) -> list[str]:
    loads = (await berth.state())["loads"]
    return sorted(load["alias"] for load in loads if load["phase"] == "loaded")


async def until_waits(berth: Door, why: str) -> None:
    """Until `coder` waits for this."""
    async with asyncio.timeout(15):
        while not any(
            load["alias"] == "coder" and why in (load["waits_for"] or "")
            for load in (await berth.state())["loads"]
        ):
            await asyncio.sleep(0.02)


async def most(berth: Door) -> dict[str, Any]:
    [one] = (await berth.state())["memory_maxima"]
    return one


@run_async
async def test_models_of_both_engines_make_room_for_each_other(
    files: Files, shared: FakeOmlx
) -> None:
    shared.takes = 3_000_000_000
    async with both(files, shared) as berth:
        for name, now in (
            ("small", ["small"]),
            ("other", ["other", "small"]),
            ("coder", ["coder", "other"]),
            ("small", ["coder", "small"]),
        ):
            assert (await chat(berth, name))[0] == 200
            assert await loaded(berth) == now
        assert shared.log[:4] == [
            "load small-mlx",
            "load other-mlx",
            "unload small-mlx",
            ("unload other-mlx"),
        ]
        state = await berth.state()
        [part] = state["memory"]
        assert (part["engine"], part["capacity_bytes"], part["used_bytes"]) == (
            None,
            5_000_000_000,
            4_000_000_000,
        )
        [llama] = [load for load in state["loads"] if load["engine"] == "llama"]
        assert part["measured_bytes"] >= 3_000_000_000 + llama["measured"]["bytes"] / 2
        assert state["memory_maxima"] == [
            {
                "engine": "omlx",
                "max_bytes": 4_000_000_000,
                "used_bytes": 2_000_000_000,
                "measured_bytes": 3_000_000_000,
                "counts_in_full": False,
            }
        ]


@run_async
async def test_without_a_maximum_state_lists_none(files: Files, omlx: FakeOmlx) -> None:  # noqa: F811
    async with both(files, omlx) as berth:
        assert (await berth.state())["memory_maxima"] == []


@run_async
async def test_llama_server_goes_on_while_an_omlx_that_shares_the_budget_is_away(
    files: Files, shared: FakeOmlx
) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"memory_gb": 3}}
    async with shared.running():
        pass  # it has a port now, and does not run
    async with berth_with(files, shared) as berth:
        await until_engine(berth, answers=False)
        async with asyncio.timeout(15):
            while (await most(berth))["counts_in_full"]:  # until it is known that it does not run
                await asyncio.sleep(0.02)
        async with shared.running():
            assert (await chat(berth, "small"))[0] == 200
            assert (await chat(berth, "other"))[0] == 200
        await until_engine(berth, answers=False)
        waiting = asyncio.create_task(chat(berth, "coder"))  # 1 GB is left
        await until_waits(berth, "room that it cannot have now: engine omlx does not answer")
        assert (await most(berth))["used_bytes"] == 4_000_000_000
        async with shared.running():
            assert (await waiting)[0] == 200


@run_async
async def test_what_an_omlx_has_that_never_answered_counts_as_its_whole_maximum(
    files: Files, shared: FakeOmlx
) -> None:
    async with shared.running():
        shared.silent = True  # it runs, and may have models from before Berth started
        async with berth_with(files, shared) as berth:
            await until_engine(berth, waits_for="engine omlx does not answer")
            one = await most(berth)
            assert (one["used_bytes"], one["counts_in_full"]) == (0, True)
            waiting = asyncio.create_task(chat(berth, "coder"))
            await until_waits(berth, "room that it cannot have now: engine omlx does not answer")
            shared.silent = False
            assert (await waiting)[0] == 200
            assert not (await most(berth))["counts_in_full"]


@run_async
async def test_a_model_from_outside_keeps_the_whole_maximum_from_others_until_it_is_gone(
    files: Files, shared: FakeOmlx
) -> None:
    stranger = shared.known["other-mlx"]
    async with shared.running():
        await shared.load_from_outside("other-mlx")
        stranger.active = 1  # busy, so it stays
        async with berth_with(files, shared) as berth:
            engine = await until_engine(
                berth, others=[{"model": "other-mlx", "measured_bytes": 1000}]
            )
            assert (await most(berth))["counts_in_full"]
            waiting = asyncio.create_task(chat(berth, "coder"))
            await asyncio.sleep(0.2)
            [load] = (await berth.state())["loads"]
            assert load["waits_for"].endswith(f"cannot have now: {engine['waits_for']}")
            stranger.active = 0
            assert (await waiting)[0] == 200
            assert "unload other-mlx" in shared.log  # Berth still unloads what it did not load
            assert not (await most(berth))["counts_in_full"]


@run_async
async def test_a_load_that_omlx_may_still_have_counts_when_it_stops_answering(
    files: Files, shared: FakeOmlx
) -> None:
    files.host["hold_s"] = 1

    def goes(_: object) -> None:
        shared.silent = True

    shared.before_load = goes
    async with both(files, shared) as berth:
        await until_engine(berth, answers=True)
        shared.load_s = 0.3
        waiting = asyncio.create_task(chat(berth, "small"))
        await until_engine(berth, answers=False)
        await waiting
        await berth.until_loads_are()  # Berth has given it up, and oMLX has it
        one = await most(berth)
        assert (one["used_bytes"], one["counts_in_full"]) == (0, True)


@run_async
async def test_a_memory_guard_below_the_maximum_is_shown(files: Files, shared: FakeOmlx) -> None:
    shared.guard_from = 3_900_000_000
    async with both(files, shared) as berth:
        shown = await until_problem(berth, "memory guard acts before memory_max_gb is full")
        assert "lower the maximum" in shown
        shared.guard_from = 4_000_000_000
        await until_engine(berth, problems=[])
        assert (await engine_of(berth))["answers"]


@run_async
async def test_the_catalog_is_told_of_the_budget_as_it_is_used(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    prepared: FakeCatalog,  # noqa: F811
) -> None:
    files.host["memory"]["budget_gb"] = 5
    share(files, 4)
    async with all_three(files, omlx, prepared) as berth:
        assert (await chat(berth, "chat"))[0] == 200
        told = await state_for_catalog(berth)
        assert told["memory"] == {"budget_bytes": 5_000_000_000, "used_bytes": 2_000_000_000}
        assert (await most(berth))["used_bytes"] == 2_000_000_000  # counted once
