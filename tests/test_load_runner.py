"""The decisions carried out, with a fake engine on a clock that jumps."""

import asyncio
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import pytest
from scheduling import GB, FakeInstance, FakeLauncher, host, model, named, on_fake_clock

from berth.host_config import HostConfig
from berth.instance import EngineError, EngineStatus
from berth.load_runner import LoadRunner, ShuttingDown
from berth.loads import HoldExpired, LoadFailed, NotPossible, RequestRefused
from berth.resolve import Resolved


@asynccontextmanager
async def running(
    launcher: FakeLauncher, *models: Resolved, config: HostConfig | None = None
) -> AsyncIterator[LoadRunner]:
    async with LoadRunner(config or host(), named(*models), {}, launcher) as runner:
        yield runner
    assert launcher.alive() == []
    assert launcher.most_used <= launcher.budget


def now() -> float:
    return asyncio.get_running_loop().time()


async def ask(runner: LoadRunner, name: str, seconds: float = 1, streaming: bool = False) -> str:
    """One request that is answered in `seconds`. Gives the address it went to."""
    async with runner.place(name) as place:
        place.free_at_once = streaming
        await asyncio.sleep(seconds)
        return place.url


async def leave(task: asyncio.Task[str]) -> None:
    """The client goes away, which cancels its handler."""
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@on_fake_clock
async def test_requests_share_one_start_and_the_place_says_where_to_go() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("work", alias="a", parallel=2)) as runner:
        urls = await asyncio.gather(*(ask(runner, "work") for _ in range(3)))
        assert urls == ["http://127.0.0.1:9100"] * 3
        assert len(launcher.instances) == 1
        assert now() == 5 + 2
        async with runner.place("work") as place:
            assert place.model == "a"
            assert place.load_id == runner.state().loads[0].id


@on_fake_clock
async def test_a_load_goes_on_when_its_client_leaves() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(1)
        await leave(client)
        await asyncio.sleep(4.5)
        assert launcher.instances[0].state == "ready"
        await ask(runner, "a")
        assert len(launcher.instances) == 1


@on_fake_clock
async def test_a_load_goes_on_after_the_hold() -> None:
    launcher = FakeLauncher(start_s=200)
    async with running(launcher, model("a")) as runner:
        with pytest.raises(HoldExpired):
            await ask(runner, "a")
        assert now() == 120
        await ask(runner, "a")
        assert now() == 201


@on_fake_clock
async def test_a_client_that_leaves_the_queue_loses_only_its_own_position() -> None:
    async with running(FakeLauncher(), model("a")) as runner:
        clients = [asyncio.create_task(ask(runner, "a", 10)) for _ in range(3)]
        await asyncio.sleep(6)
        await leave(clients[1])
        await clients[2]
        assert now() == 25


@on_fake_clock
async def test_a_client_that_leaves_as_it_gets_its_place_gives_it_back() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        async with runner.place("a"):
            second = asyncio.create_task(ask(runner, "a"))
            await asyncio.sleep(1)
        second.cancel()  # it has been given the place and has not run since
        with pytest.raises(asyncio.CancelledError):
            await second
        await ask(runner, "a")
        assert launcher.instances[0].asked == 0  # it was never forwarded


@on_fake_clock
async def test_a_dropped_stream_frees_its_place_at_once() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100, streaming=True))
        await asyncio.sleep(10)
        await leave(client)
        assert runner.state().loads[0].in_flight == 0
        await ask(runner, "a")
        assert now() == 11
        assert launcher.instances[0].asked == 0


@on_fake_clock
async def test_a_dropped_answer_that_is_not_streamed_waits_for_the_engine() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100))
        await asyncio.sleep(10)
        engine = launcher.instances[0]
        engine.working_on = 1
        await leave(client)
        following = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(5)
        engine.working_on = -1  # it does not answer, which does not mean that it is idle
        await asyncio.sleep(5)
        assert runner.state().loads[0].in_flight == 1
        assert runner.state().loads[0].queued == 1
        engine.working_on = 0
        await following
        assert now() == pytest.approx(22, abs=1)
        asked = engine.asked
        await asyncio.sleep(10)
        assert engine.asked == asked  # asked in this case only


@on_fake_clock
async def test_unloading_waits_for_a_dropped_request() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100))
        await asyncio.sleep(10)
        launcher.instances[0].working_on = 1
        await leave(client)
        runner.unload(runner.state().loads[0].id)
        await asyncio.sleep(5)
        assert launcher.alive() == ["a"]
        launcher.instances[0].working_on = 0
        await asyncio.sleep(3)
        assert launcher.alive() == []


@on_fake_clock
async def test_a_failed_start_reaches_those_waiting_and_the_next_request_retries() -> None:
    launcher = FakeLauncher()
    launcher.start_error = EngineError("the model file is broken")
    async with running(launcher, model("a")) as runner:
        results = await asyncio.gather(ask(runner, "a"), ask(runner, "a"), return_exceptions=True)
        assert [type(result) for result in results] == [LoadFailed] * 2
        assert str(results[0]) == "the model file is broken"
        assert runner.state().failed == {"a": "the model file is broken"}
        launcher.start_error = None
        await ask(runner, "a")
        assert runner.state().failed == {}


@on_fake_clock
async def test_an_unexpected_error_is_not_shown_to_clients() -> None:
    launcher = FakeLauncher()
    launcher.start_error = OSError("/opt/secret/path")
    async with running(launcher, model("a")) as runner:
        with pytest.raises(LoadFailed, match="^the engine could not be started$"):
            await ask(runner, "a")


@on_fake_clock
async def test_an_engine_that_dies_is_started_again_by_the_next_request_only() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a", resident=True)) as runner:
        answered = asyncio.create_task(ask(runner, "a", 20))
        queued = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(10)
        launcher.instances[0].die("it ran out of memory")
        with pytest.raises(LoadFailed, match="out of memory"):
            await queued
        await answered
        await asyncio.sleep(100)
        assert len(launcher.instances) == 1
        await ask(runner, "a")
        assert len(launcher.instances) == 2


@on_fake_clock
async def test_a_client_that_leaves_after_its_engine_died_is_not_asked_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100))
        await asyncio.sleep(10)
        launcher.instances[0].die("it ran out of memory")
        await asyncio.sleep(3)
        await leave(client)
        await asyncio.sleep(10)
        assert launcher.instances[0].asked == 0
    assert "failed" not in caplog.text


@on_fake_clock
async def test_before_stopping_waiting_requests_are_refused_and_running_ones_go_on() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        answered = asyncio.create_task(ask(runner, "a", 20))
        queued = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(10)
        runner.refuse_waiting()
        with pytest.raises(ShuttingDown):
            await queued
        with pytest.raises(ShuttingDown):
            await ask(runner, "a")
        assert now() == 10
        await answered
        assert launcher.alive() == ["a"]


@on_fake_clock
async def test_a_stop_that_fails_is_tried_again_and_its_memory_stays_reserved() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a"), model("b")) as runner:
        await ask(runner, "a")
        launcher.stop_errors = [OSError(), OSError()]
        await ask(runner, "b")
        assert now() == 6 + 10 + 1 + 5 + 1


@on_fake_clock
async def test_resident_models_load_on_entering_and_idle_ones_go() -> None:
    launcher = FakeLauncher()
    models = model("r", 3, resident=True), model("a", 3, idle_unload_s=60)
    async with running(launcher, *models) as runner:
        await ask(runner, "a")
        assert sorted(launcher.alive()) == ["a", "r"]
        await asyncio.sleep(62)
        assert launcher.alive() == ["r"]


@on_fake_clock
async def test_reload_and_cancel() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 50))
        await asyncio.sleep(10)
        [load] = runner.state().loads
        runner.reload(load.id)
        runner.cancel(load.id)
        runner.reload(load.id)
        await client
        await asyncio.sleep(10)
        assert [instance.state for instance in launcher.instances] == ["gone", "ready"]


@on_fake_clock
async def test_stopping_berth_ends_loads_that_start_and_requests_that_wait() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a", 4), model("b", 4)) as runner:
        await ask(runner, "a")
        waiting = asyncio.create_task(ask(runner, "b"))
        await asyncio.sleep(1)
        assert sorted(launcher.alive()) == ["a", "b"]
    with pytest.raises(ShuttingDown):
        await waiting
    with pytest.raises(ShuttingDown):
        await ask(runner, "a")


@pytest.mark.parametrize("seed", range(20))
def test_random_traffic_never_overspends_and_leaves_nothing_behind(seed: int) -> None:
    @on_fake_clock
    async def run() -> None:
        chance = random.Random(seed)
        launcher = FakeLauncher()
        models = [
            model("r", 2, resident=True, parallel=2),
            model("a", 5, parallel=2),
            model("b", 5),
            model("c", 3),
            model("d", 8, idle_unload_s=20),
        ]
        served = dict.fromkeys("rabcd", 0)

        async def client(name: str) -> None:
            streaming, seconds = chance.random() < 0.5, chance.uniform(0.1, 20)
            slow_client = chance.choice([0, 0, 15])  # still reads what the engine has finished
            try:
                async with (
                    asyncio.timeout(chance.choice([None, 3, 40])),
                    runner.place(name) as place,
                ):
                    place.free_at_once = streaming
                    [engine] = [i for i in launcher.instances if i.url == place.url]
                    engine.working_on += 1
                    assert engine.working_on <= engine.load.profile.parallel
                    # An answer that is not streamed is generated to its end, client or not.
                    end = asyncio.get_running_loop().call_later(seconds, engine.finish_one)
                    try:
                        await asyncio.sleep(seconds + slow_client)
                    except asyncio.CancelledError:
                        if streaming and end.when() > now():
                            end.cancel()
                            engine.finish_one()
                        raise
            except (TimeoutError, RequestRefused):
                return
            served[name] += 1

        async with running(launcher, *models) as runner:
            async with asyncio.TaskGroup() as group:
                for _ in range(300):
                    group.create_task(client(chance.choice("rabcd")))
                    await asyncio.sleep(chance.expovariate(0.2))
                    if chance.random() < 0.03:
                        for load in runner.state().loads:
                            with suppress(NotPossible):
                                chance.choice([runner.unload, runner.reload])(load.id)
            await asyncio.sleep(2000)
            state = runner.state()
            assert all(load.names == ["r"] and load.in_flight == 0 for load in state.loads)
            assert all(count > 5 for count in served.values()), served

    run()


class OneModelOnce(FakeLauncher):
    """All its instances are models inside one multi-model engine."""

    def measure(self) -> None:
        super().measure()
        aliases = [i.load.alias for i in self.instances if i.state not in ("new", "gone")]
        assert len(aliases) == len(set(aliases)), "one model twice"

    def restart(self) -> list[FakeInstance]:
        """What was loaded is gone. What is loading then is left out, to keep the fake simple."""
        lost = [i for i in self.instances if i.state == "ready"]
        for instance in lost:
            instance.state = "gone"
        return lost


@pytest.mark.parametrize("seed", range(20))
def test_random_traffic_to_a_multi_model_engine_that_comes_and_goes(seed: int) -> None:
    @on_fake_clock
    async def run() -> None:
        chance = random.Random(seed)
        launcher = OneModelOnce(budget_gb=8)
        launcher.engines = {"omlx": EngineStatus(away="not seen yet")}
        names = [
            model("r", 1, engine="omlx", resident=True),
            model("a", 3, engine="omlx", parallel=2),
            model("embed", 3, engine="omlx", alias="a", task="embeddings"),
            model("b", 5, engine="omlx", idle_unload_s=30),
        ]
        served = dict.fromkeys(["r", "a", "embed", "b"], 0)

        async def client(name: str) -> None:
            try:
                async with asyncio.timeout(chance.choice([None, 40])), runner.place(name) as place:
                    [engine] = [i for i in launcher.instances if i.url == place.url]
                    assert engine.load.name == name
                    await asyncio.sleep(chance.uniform(0.1, 20))
            except (TimeoutError, RequestRefused):
                return
            served[name] += 1

        def engine_is(lost: list[FakeInstance], **status: str) -> None:
            launcher.changed("omlx", EngineStatus(**status), lost)

        config = host(budget_gb=10, pool_gb=8)
        async with running(launcher, *names, config=config) as runner:
            async with asyncio.TaskGroup() as group:
                engine_is([])
                for _ in range(300):
                    group.create_task(client(chance.choice(list(served))))
                    await asyncio.sleep(chance.expovariate(0.2))
                    if chance.random() < 0.05:
                        engine_is([], away="away")
                        await asyncio.sleep(chance.uniform(1, 200))
                        engine_is(launcher.restart() if chance.random() < 0.7 else [])
                    elif chance.random() < 0.05:
                        engine_is([], blocked="a stranger")
                        await asyncio.sleep(chance.uniform(1, 50))
                        engine_is([])
            await asyncio.sleep(2000)
            [load] = runner.state().loads
            assert (load.names, load.in_flight) == (["r"], 0)
            assert all(count > 5 for count in served.values()), served
            assert launcher.most_used <= 8 * GB

    run()
