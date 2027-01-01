"""The decisions carried out, with a fake engine on a clock that jumps."""

import asyncio
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import pytest
from scheduling import GB, FakeInstance, FakeLauncher, host, model, named, on_fake_clock, saying

from berth.host_config import HostConfig
from berth.instance import EngineError, EngineStatus, Measured
from berth.load_runner import LoadRunner, RequestStopped, ShuttingDown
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
        place.handed_over()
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
async def test_clients_that_leave_together_are_not_counted() -> None:
    """The place of the first goes from one to the next, and none of them is there to use it."""
    async with running(FakeLauncher(), model("a", revision="r1")) as runner:
        clients = [asyncio.create_task(ask(runner, "a", 100, streaming=True)) for _ in range(5)]
        await asyncio.sleep(10)
        for client in clients:
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        assert runner.state().loads[0].in_flight == 0
        assert runner.state().requests == {("a", "a@r1"): 1}
        await ask(runner, "a")
        assert runner.state().requests == {("a", "a@r1"): 2}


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


def only_request(runner: LoadRunner) -> str:
    """The ID of the one that is running."""
    [load] = runner.state().loads
    [request] = load.running_requests
    return request.id


@pytest.mark.parametrize("streaming", [True, False])
@on_fake_clock
async def test_a_stopped_request_gives_its_place_back_as_a_dropped_one_does(
    streaming: bool,
) -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100, streaming))
        await asyncio.sleep(10)
        engine = launcher.instances[0]
        engine.working_on = 1
        following = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(0)
        runner.stop_request(only_request(runner))
        with pytest.raises(RequestStopped):
            await client
        assert client.cancelling() == 0  # so that whatever it does next is not cancelled
        await asyncio.sleep(5)
        assert following.done() is streaming
        assert (engine.asked == 0) is streaming
        engine.working_on = 0
        await following
        assert not runner._handlers


@pytest.mark.parametrize("stop_first", [True, False])
@on_fake_clock
async def test_a_client_that_leaves_as_its_request_is_stopped_has_left(stop_first: bool) -> None:
    """Else Berth would write an error to a client that is gone."""
    async with running(FakeLauncher(), model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 100, streaming=True))
        await asyncio.sleep(10)
        request_id = only_request(runner)
        both = [lambda: runner.stop_request(request_id), client.cancel]
        for one in both if stop_first else reversed(both):
            one()
        with pytest.raises(asyncio.CancelledError):
            await client
        assert client.cancelled()
        assert runner.state().loads[0].in_flight == 0


@on_fake_clock
async def test_a_client_that_leaves_while_its_request_is_being_ended_has_left() -> None:
    async def slow_to_end(runner: LoadRunner) -> None:
        async with runner.place("a") as place:
            place.free_at_once = True
            try:
                await asyncio.sleep(100)
            finally:
                await asyncio.sleep(5)

    async with running(FakeLauncher(), model("a")) as runner:
        client = asyncio.create_task(slow_to_end(runner))
        await asyncio.sleep(10)
        request_id = only_request(runner)
        runner.stop_request(request_id)
        await asyncio.sleep(1)
        with pytest.raises(NotPossible, match="stopped already"):
            runner.stop_request(request_id)  # which would cut the clean-up short
        assert not client.done()
        client.cancel()
        with pytest.raises(asyncio.CancelledError):
            await client
        assert now() == 11
        assert runner.state().loads[0].in_flight == 0


@on_fake_clock
async def test_a_request_stopped_as_it_gets_its_place_never_reaches_the_engine() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a", revision="r1")) as runner:
        async with runner.place("a"):
            second = asyncio.create_task(ask(runner, "a"))
            await asyncio.sleep(1)
        runner.stop_request(only_request(runner))  # it has not run since it was given the place
        with pytest.raises(RequestStopped):
            await second
        assert runner.state().requests == {}
        await ask(runner, "a")
        assert launcher.instances[0].asked == 0


@on_fake_clock
async def test_a_request_can_be_stopped_until_its_answer_has_ended() -> None:
    async with running(FakeLauncher(), model("a")) as runner:
        client = asyncio.create_task(ask(runner, "a", 10))
        await asyncio.sleep(14)
        request_id = only_request(runner)
        asyncio.get_running_loop().call_at(15, runner.stop_request, request_id)
        # In the same moment the answer ends, and the handler is about to go on.
        with pytest.raises(RequestStopped):
            await client
        assert now() == 15

        await ask(runner, "a")
        client = asyncio.create_task(ask(runner, "a", 1))
        await asyncio.sleep(0.5)
        request_id = only_request(runner)
        assert await client
        with pytest.raises(NotPossible, match="not running"):
            runner.stop_request(request_id)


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
        stopped: list[str] = []

        async def client(name: str, request_id: str) -> None:
            streaming, seconds = chance.random() < 0.5, chance.uniform(0.1, 20)
            slow_client = chance.choice([0, 0, 15])  # still reads what the engine has finished
            try:
                async with (
                    asyncio.timeout(chance.choice([None, 3, 40])),
                    runner.place(name, request_id) as place,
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
            except RequestStopped:
                stopped.append(request_id)
                return
            served[name] += 1

        async with running(launcher, *models) as runner:
            async with asyncio.TaskGroup() as group:
                for number in range(300):
                    group.create_task(client(chance.choice("rabcd"), str(number)))
                    await asyncio.sleep(chance.expovariate(0.2))
                    if chance.random() < 0.05:
                        for load in runner.state().loads:
                            for request in load.running_requests[:1]:
                                with suppress(NotPossible):
                                    runner.stop_request(request.id)
                    if chance.random() < 0.03:
                        for load in runner.state().loads:
                            with suppress(NotPossible):
                                chance.choice([runner.unload, runner.reload])(load.id)
            await asyncio.sleep(2000)
            state = runner.state()
            assert all(load.names == ["r"] and load.in_flight == 0 for load in state.loads)
            assert all(count > 5 for count in served.values()), served
            assert len(set(stopped)) == len(stopped) > 0

    run()


class Machine(FakeLauncher):
    """A launcher on a host with real memory: models take other sizes than their estimates, and
    other programs take some too."""

    def __init__(self, chance: random.Random, total_gb: float, keep_free_gb: float) -> None:
        super().__init__(budget_gb=1000)
        self.chance = chance
        self.total, self.keep_free = total_gb * GB, keep_free_gb * GB
        self.others = self.others_seen = 0.0
        self.takes: dict[FakeInstance, float] = {}

    def new_instance(self, load: Resolved) -> FakeInstance:
        instance = super().new_instance(load)
        self.takes[instance] = load.size.size * self.chance.choice([0.5, 1, 1.5])
        instance.measured = Measured(0, "now")
        return instance

    def look_at_memory(self) -> tuple[int, int]:
        """What the runner measures. A model that has loaded has taken all it takes."""
        has = 0
        for instance in self.instances:
            if instance.state in ("ready", "stopping"):
                instance.measured = Measured(round(self.takes[instance]), "now")
                has += instance.measured.size
        self.others_seen = self.others
        return round(self.total), round(self.total - self.others - has)

    def measure(self) -> None:
        """An instance starts: all that is reserved or taken fits beside what must stay free."""
        super().measure()
        counted = 0.0
        for instance in self.instances:
            size = instance.load.size.size
            if instance.state == "starting":
                counted += size
            elif instance.state == "ready":
                counted += max(size, self.takes[instance])
            elif instance.state == "stopping":
                counted += self.takes[instance]
        assert counted + self.others_seen + self.keep_free <= self.total + 1


@pytest.mark.parametrize("seed", range(20))
def test_random_traffic_starts_no_model_the_host_has_too_little_memory_for(
    seed: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", "berth")
    idle_s = 30 if seed % 2 else 900  # with 900, only what Berth unloads for a load makes room

    @on_fake_clock
    async def run() -> None:
        chance = random.Random(seed)
        launcher = Machine(chance, total_gb=20, keep_free_gb=2)
        models = [
            model(name, gb, idle_unload_s=idle_s)
            for name, gb in zip("abcd", (3, 4, 6, 8), strict=True)
        ]
        served = dict.fromkeys("abcd", 0)

        async def client(name: str) -> None:
            with suppress(RequestRefused):
                await ask(runner, name, chance.uniform(0.1, 20))
                served[name] += 1

        config = host(budget_gb=1000, keep_free_gb=2)
        async with (
            LoadRunner(
                config, named(*models), {}, launcher, host_memory=saying(launcher.look_at_memory)
            ) as runner,
            asyncio.TaskGroup() as group,
        ):
            for _ in range(300):
                group.create_task(client(chance.choice("abcd")))
                await asyncio.sleep(chance.expovariate(0.1))
                if chance.random() < 0.1:
                    launcher.others = chance.uniform(0, 8) * GB
            launcher.others = 0
        assert launcher.alive() == []
        assert all(count > 5 for count in served.values()), served

    run()
    if idle_s == 900:
        assert "the host has too little free memory for" in caplog.text


@on_fake_clock
async def test_a_load_that_waits_for_free_memory_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", "berth")
    free = [5 * GB]
    config = host(keep_free_gb=2)
    async with LoadRunner(
        *(config, named(model("a", 6)), {}, FakeLauncher()),
        host_memory=saying(lambda: (20 * GB, free[0])),
    ) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(30)
        [load] = runner.state().loads
        assert "the model needs 6 GB, and 3 GB is free for it" in (load.waits_for or "")
        free[0] = 8 * GB
        await client
        assert now() <= 30 + 2 + 5 + 1
    assert caplog.text.count("waits: the host has too little free memory") == 1


@pytest.mark.parametrize("fails", [True, False])
def test_berth_goes_by_the_budget_when_free_memory_is_not_known(
    fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    private = "/".join(("", "private", "path"))  # not in the source lines of a traceback

    def look() -> None:
        if fails:
            raise OSError(private)

    @on_fake_clock
    async def run() -> None:
        async with LoadRunner(
            host(keep_free_gb=2),
            named(model("a", 6), model("b", 6)),
            {},
            FakeLauncher(),
            host_memory=saying(look),
        ) as runner:
            await ask(runner, "a")
            await ask(runner, "b")

    run()
    assert caplog.text.count("does not say how much memory is free") == 1
    assert private not in caplog.text


@on_fake_clock
async def test_berth_can_stop_while_memory_is_measured() -> None:
    launcher = FakeLauncher()

    class Slow(FakeInstance):
        async def measure(self) -> Measured | None:
            await asyncio.sleep(1000)
            return None

    launcher.new_instance = lambda load: (
        launcher.instances.append(  # type: ignore[method-assign]
            Slow(launcher, load, len(launcher.instances))
        )
        or launcher.instances[-1]
    )
    async with LoadRunner(
        host(keep_free_gb=0),
        named(model("a", 1), model("b", 1)),
        {},
        launcher,
        host_memory=saying(lambda: (20 * GB, 20 * GB)),
    ) as runner:
        await ask(runner, "a")
        waiting = asyncio.create_task(ask(runner, "b"))
        await asyncio.sleep(1)
    with pytest.raises(ShuttingDown):
        await waiting
    assert now() < 20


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
