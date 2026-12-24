"""A release and state as the catalog asks for them: the decisions alone, then carried out on a
clock that jumps. tests/test_hooks.py has them over HTTP."""

import asyncio
import errno
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from scheduling import FakeLauncher, catalog_host, listed, named, on_fake_clock
from serving import run_async
from test_load_runner import ask, leave, now
from test_loads import AWAY as ENGINE_AWAY
from test_loads import Host
from test_preparing import AWAY, FakeSource, berth_with, on_omlx, pool_with, ready, running

from berth import doubts as doubts_module
from berth.catalog import Copying, Ready, Refused
from berth.doubts import Doubts, NotKept
from berth.instance import EngineError, EngineStatus, OtherModel
from berth.load_runner import LoadRunner, NotKnownYet
from berth.loads import HoldExpired, NotPossible
from berth.resolve import Resolved

# --- The decisions ---


def drafted(name: str, gb: float = 3, **more: object) -> Resolved:
    """With `d` as its draft and `eyes` as its projector."""
    load = listed(name, gb, draft="d", **more)
    return replace(
        load,
        dependencies={"mmproj": "eyes"},
        revisions=load.revisions | {"mmproj": "eyes@r1"},
    )


def loaded(*models: Resolved) -> Host:
    """Every one of them in memory and idle. A name is its alias or has a load of its own."""
    berth = berth_with(*models)
    for one in models:
        request = berth.ask(one.name)
        berth.is_prepared(one.alias)
        berth.settle()
        berth.finish(request)
    assert set(berth.phases().values()) == {"loaded"}
    berth.log.clear()
    return berth


def release(berth: Host, alias: str) -> list[str]:
    released = berth.loads.release(alias, berth.now)
    berth.decide()
    return [load.group.names[0] for load in released]


async def let_go(runner: LoadRunner, alias: str, limit_s: float) -> None:
    """With an inventory that has a path for every alias."""
    await runner.release(alias, limit_s, lambda each: [f"{each}@r1"])


def refusal(berth: Host, alias: str) -> str:
    with pytest.raises(NotPossible) as stop:
        berth.loads.release(alias, berth.now)
    berth.decide()
    return str(stop.value)


def test_every_load_of_an_alias_is_released_and_no_other() -> None:
    berth = loaded(
        listed("a", 3), listed("long", 3, alias="a", context_length=8192), listed("b", 3)
    )
    assert release(berth, "a") == ["a", "long"]
    assert berth.log == ["stop a", "stop a"]
    berth.settle()
    assert berth.phases() == {"b": "loaded"}


@pytest.mark.parametrize("alias", ["d", "eyes"])
def test_a_dependency_is_released_with_the_loads_that_use_it(alias: str) -> None:
    berth = loaded(drafted("a"), drafted("c"), listed("plain", 3, alias="a"))
    assert release(berth, alias) == ["a", "c"]


def test_an_older_revision_is_released_by_its_alias() -> None:
    berth = loaded(listed("a"))
    berth.rename(listed("a", revision="r2"))
    assert release(berth, "a") == ["a"]


def test_a_load_that_no_name_leads_to_is_released() -> None:
    berth = loaded(listed("a"))
    berth.rename(listed("b"))
    berth.loads.release("a", berth.now)
    berth.decide()
    assert berth.log == ["stop a"]


def test_a_workload_is_no_alias_and_nothing_loaded_is_nothing_to_do() -> None:
    berth = loaded(listed("work", alias="a"))
    for name in ("work", "b", "nobody"):
        assert release(berth, name) == []
    assert berth.log == []


def test_one_that_is_busy_keeps_all_of_them() -> None:
    berth = loaded(listed("a", 3), listed("long", 3, alias="a", context_length=8192))
    running = berth.ask("a")
    assert refusal(berth, "a") == "a has a request in flight"
    assert berth.log == []
    assert [load.draining for load in berth.loads.state().loads] == [None, None]
    berth.finish(berth.ask("long"), running)  # both go on answering
    assert release(berth, "a") == ["a", "long"]


def test_a_request_the_engine_may_still_work_on_keeps_it() -> None:
    berth = loaded(listed("a"))
    berth.finish(berth.ask("a"), dropped=True)
    assert refusal(berth, "a") == "a has a request in flight"


def test_one_that_the_user_drains_is_not_released_before_it_is_done() -> None:
    berth = loaded(listed("a"))
    running = berth.ask("a")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    assert refusal(berth, "a") == "a has a request in flight"
    berth.finish(running)
    assert berth.log == ["stop a"]
    assert release(berth, "a") == ["a"]  # to wait for
    assert berth.log == ["stop a"]


def test_a_load_is_kept_from_the_moment_its_paths_are_known() -> None:
    berth = berth_with(listed("a"), listed("b"))
    berth.ask("a")
    assert release(berth, "a") == []  # the catalog has not said "ready"
    assert berth.phases() == {"a": "preparing"}
    berth.is_prepared("a")
    assert refusal(berth, "a") == "a is loading"
    berth.settle()
    berth.ask("b")
    berth.is_prepared("b")
    assert berth.phases()["b"] == "waiting"
    assert refusal(berth, "b") == "b is loading"


def test_every_reason_is_given_once() -> None:
    berth = loaded(drafted("a", 2, resident=True), drafted("b", 2), drafted("c", 2, parallel=2))
    berth.ask("c")
    berth.ask("c")
    assert refusal(berth, "d") == "a is resident; c has a request in flight"


def test_a_resident_model_is_kept_until_its_mark_is_gone() -> None:
    berth = loaded(listed("a", resident=True))
    assert refusal(berth, "a") == "a is resident"
    berth.rename(listed("a"))
    assert release(berth, "a") == ["a"]
    berth.settle()
    berth.wait(1000)
    assert berth.log == ["stop a"]  # and it does not come back by itself


def test_nothing_is_released_from_an_engine_that_is_away() -> None:
    berth = pool_with(on_omlx("a"))
    berth.serve_prepared("a")
    berth.loads.engine_is("omlx", ENGINE_AWAY, (), berth.now)
    berth.decide()
    assert refusal(berth, "a") == "a cannot be unloaded: engine omlx does not answer"
    assert berth.phases() == {"a": "loaded"}
    berth.loads.engine_is("omlx", EngineStatus(), (), berth.now)
    assert release(berth, "a") == ["a"]


def test_a_request_during_a_release_has_the_files_prepared_again() -> None:
    berth = loaded(listed("a"))
    release(berth, "a")
    request = berth.ask("a")
    assert berth.log == ["stop a", "prepare a"]
    assert release(berth, "a") == ["a"]  # still only the one that is going
    berth.is_prepared("a")
    assert refusal(berth, "a") == "a is loading"
    berth.settle()
    assert berth.placed[-1] is request
    assert berth.log == ["stop a", "prepare a", "start a"]


# --- Carried out ---


@on_fake_clock
async def test_a_release_ends_when_the_engine_has_let_go() -> None:
    launcher, a = FakeLauncher(stop_s=2), listed("a", cached=True)
    async with running(launcher, FakeSource(ready(a)), a) as runner:
        await ask(runner, "a")
        before = now()
        await let_go(runner, "a", 3)
        assert now() == before + 2
        assert runner.state().loads == launcher.alive() == []
        await let_go(runner, "a", 3)
        assert now() == before + 2


@on_fake_clock
async def test_a_release_that_takes_too_long_goes_on() -> None:
    launcher, a = FakeLauncher(stop_s=2), listed("a")
    async with running(launcher, FakeSource(ready(a)), a) as runner:
        await ask(runner, "a")
        launcher.stop_errors = [EngineError("not yet")]  # and it is tried again after 5 s
        both = await asyncio.gather(
            let_go(runner, "a", 3), let_go(runner, "a", 3), return_exceptions=True
        )
        assert [str(one) for one in both] == ["a is still being unloaded"] * 2
        assert [load.phase for load in runner.state().loads] == ["unloading"]
        await asyncio.sleep(1)
        await let_go(runner, "a", 3.5)
        assert launcher.alive() == []


@on_fake_clock
async def test_a_catalog_that_leaves_does_not_stop_the_unloading() -> None:
    launcher, a = FakeLauncher(stop_s=2), listed("a")
    async with running(launcher, FakeSource(ready(a)), a) as runner:
        await ask(runner, "a")
        asked = asyncio.create_task(let_go(runner, "a", 3))
        await asyncio.sleep(1)
        asked.cancel()
        await asyncio.sleep(2)
        assert runner.state().loads == launcher.alive() == []


@pytest.mark.parametrize("alias", ["a", "d"])
@on_fake_clock
async def test_released_files_are_not_loaded_from_the_inventory(alias: str) -> None:
    """The catalog has them released, starts to remove them and goes away."""
    launcher = FakeLauncher()
    a, b = listed("a", 3, draft="d", cached=True), listed("b", 3, cached=True)
    files = Ready({"model": a.model, "draft": a.draft.path}, a.revisions)  # type: ignore[union-attr, dict-item]
    source = FakeSource(files, AWAY)
    async with running(launcher, source, a, b) as runner:
        await ask(runner, "a")
        await let_go(runner, alias, 3)
        with pytest.raises(HoldExpired, match="the catalog does not answer"):
            await ask(runner, "a")
        await ask(runner, "b")
        source.answers = [files, AWAY]
        await ask(runner, "a")  # the catalog says that they are there after all
        await let_go(runner, "nobody", 3)
        runner.unload(next(load.id for load in runner.state().loads if load.alias == "a"))
        await asyncio.sleep(5)
        await ask(runner, "a")


@on_fake_clock
async def test_a_refused_release_puts_nothing_in_doubt() -> None:
    launcher, a = FakeLauncher(), listed("a", cached=True)
    async with running(launcher, FakeSource(ready(a), AWAY), a) as runner:
        await ask(runner, "a")
        async with runner.place("a"):
            with pytest.raises(NotPossible):
                await let_go(runner, "a", 3)
        runner.unload(runner.state().loads[0].id)
        await asyncio.sleep(5)
        await ask(runner, "a")


# --- What a release leaves on disk ---

A = listed("a", cached=True)


class Disk:
    """Writes the doubts when it is allowed to, and keeps count."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.writes = 0
        self.free = threading.Event()
        self.free.set()
        self.problem: OSError | None = None
        self._write: Callable[[Path, str], None] = doubts_module.replace_file
        monkeypatch.setattr(doubts_module, "replace_file", self._replace)

    def _replace(self, path: Path, text: str) -> None:
        self.writes += 1
        assert self.free.wait(5)
        if self.problem is not None:
            raise self.problem
        self._write(path, text)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    return Disk(monkeypatch)


def after_a_crash(path: Path) -> Doubts:
    return Doubts.read(path)


@run_async
async def test_a_doubt_that_is_expected_is_on_disk_and_written_once(
    tmp_path: Path, disk: Disk
) -> None:
    kept = tmp_path / "doubts.json"
    doubts = Doubts.read(kept)
    await doubts.expect_change("a", ["a@r1", "a@r2"], 3)
    later = after_a_crash(kept)
    assert later.about(A) and later.about(listed("a", revision="r2", cached=True))
    for each in (doubts, later):
        await each.expect_change("a", ["a@r2", "a@r1"], 0)
        await each.expect_change("nobody", [], 0)
    assert disk.writes == 1


@run_async
async def test_a_doubt_that_is_being_taken_off_the_disk_is_not_there(
    tmp_path: Path, disk: Disk
) -> None:
    """Prepare has just ended it, and that is being written when the next release comes."""
    kept = tmp_path / "doubts.json"
    doubts = Doubts.read(kept)
    await doubts.expect_change("a", ["a@r1"], 3)
    disk.free.clear()
    doubts.learn(A, ready(A))
    await asyncio.sleep(0.05)
    with pytest.raises(NotKept, match="still writing"):
        await doubts.expect_change("a", ["a@r1"], 0.05)
    disk.free.set()
    await doubts.expect_change("a", ["a@r1"], 3)
    assert after_a_crash(kept).about(A)


@run_async
async def test_a_doubt_that_prepare_ends_meanwhile_need_not_be_kept(
    tmp_path: Path, disk: Disk
) -> None:
    doubts = Doubts.read(tmp_path / "doubts.json")
    disk.free.clear()
    expected = asyncio.create_task(doubts.expect_change("a", ["a@r1"], 3))
    await asyncio.sleep(0.05)
    doubts.learn(A, ready(A))  # which does not wait
    disk.free.set()
    await expected
    await doubts.close()
    assert not doubts.about(A) and not after_a_crash(tmp_path / "doubts.json").about(A)


@run_async
async def test_doubts_that_could_not_be_read(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    doubts = Doubts.read(broken)
    await doubts.expect_change("a", ["a@r1"], 3)  # about everything, and so after a restart
    assert after_a_crash(broken).about(A)
    locked = tmp_path / "locked.json"
    locked.mkdir()
    doubts = Doubts.read(locked)
    with pytest.raises(NotKept, match=r"^Berth cannot read locked.json in its data folder$"):
        await doubts.expect_change("a", ["a@r1"], 3)


@run_async
async def test_a_release_waits_for_the_engine_and_the_disk_together(
    tmp_path: Path, disk: Disk
) -> None:
    kept = tmp_path / "doubts.json"
    launcher = FakeLauncher(start_s=0, stop_s=0.3)
    source = FakeSource(ready(A))
    source.takes_s = 0
    runner = LoadRunner(catalog_host(), named(A), {}, launcher, source, Doubts.read(kept))
    async with runner:
        await ask(runner, "a", 0)
        disk.free.clear()
        begun = now()
        with pytest.raises(NotPossible, match="still writing doubts.json in its data folder"):
            await let_go(runner, "a", 0.6)
        assert 0.5 < now() - begun < 0.85  # not 0.3 s and then 0.6 s more
        assert runner.state().loads == []
        asked = asyncio.create_task(let_go(runner, "a", 3))
        await asyncio.sleep(0.05)
        asked.cancel()  # the catalog leaves
        disk.free.set()
        await let_go(runner, "a", 3)
        assert disk.writes == 1
        assert after_a_crash(kept).about(A)


@run_async
async def test_a_release_that_cannot_be_written_is_refused_until_it_can(
    tmp_path: Path, disk: Disk, caplog: pytest.LogCaptureFixture
) -> None:
    kept = tmp_path / "doubts.json"
    disk.problem = OSError(errno.ENOSPC, "No space left on device", str(kept))
    source = FakeSource(ready(A))
    runner = LoadRunner(catalog_host(), named(A), {}, FakeLauncher(), source, Doubts.read(kept))
    async with runner:
        for _ in range(2):  # each time it is tried again
            with pytest.raises(NotPossible) as stop:
                await let_go(runner, "a", 3)
        assert str(stop.value) == (
            "Berth cannot write doubts.json in its data folder: No space left on device"
        )
        assert disk.writes == 2
        await runner.release("nobody", 3, lambda _: [])  # nothing to keep
        disk.problem = None
        await let_go(runner, "a", 3)
        assert after_a_crash(kept).about(A)
    assert str(tmp_path) not in caplog.text


# --- State and a "ready" that is on its way ---


async def shown(runner: LoadRunner) -> list[str]:
    return [load.phase for load in (await runner.state_for_catalog(3))[0].loads]


@pytest.mark.parametrize(
    ("answer", "phases"),
    [
        (ready(listed("a")), ["loading"]),
        (AWAY, ["loading"]),  # from the paths of the inventory
        (Copying(1, 4, 5), ["preparing"]),
        (Refused("it is retired"), []),
    ],
)
@on_fake_clock
async def test_state_waits_for_the_answer_of_an_open_question(
    answer: Ready | Copying | Exception, phases: Sequence[str]
) -> None:
    launcher, a = FakeLauncher(), listed("a", cached=True)
    async with running(launcher, FakeSource(answer), a) as runner:
        assert await shown(runner) == []
        assert now() == 0
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(0.5)
        assert await shown(runner) == phases
        assert now() == 1
        assert await shown(runner) == phases  # between two questions there is nothing to wait for
        assert now() == 1
        client.cancel()
        await asyncio.gather(client, return_exceptions=True)


@on_fake_clock
async def test_state_does_not_wait_for_a_question_that_was_given_up() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(ready(a))
    source.takes_s = 60
    async with running(launcher, source, a) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(1)
        with pytest.raises(NotKnownYet):
            await runner.state_for_catalog(3)
        assert now() == 4
        state = asyncio.create_task(runner.state_for_catalog(3))
        await asyncio.sleep(1)
        await leave(client)
        assert (await state)[0].loads == []
        assert now() == 5


@pytest.mark.parametrize(
    ("prepare_s", "engines_s", "expected"),
    [(2, 2.5, 2.5), (2.5, 2, 2.5), (2, 60, 3), (0, 60, 3)],
)
@on_fake_clock
async def test_state_waits_for_prepare_and_the_engines_in_the_same_three_seconds(
    prepare_s: float, engines_s: float, expected: float
) -> None:
    """An engine that takes longer is said to be unknown, and the rest is answered."""
    launcher, a = FakeLauncher(), listed("a")
    launcher.others, launcher.look_inside_s = {"omlx": []}, engines_s
    source = FakeSource(ready(a))
    source.takes_s = prepare_s
    async with running(launcher, source, a) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(0)
        state, others = await runner.state_for_catalog(3)
        assert now() == expected
        assert others == {"omlx": [] if engines_s < 3 else None}
        assert [load.phase for load in state.loads] == ["loading"]
        await client


@on_fake_clock
async def test_state_has_the_loads_and_what_the_engines_have_of_one_moment() -> None:
    launcher, a = FakeLauncher(start_s=1), listed("a", cached=True)
    launcher.start_error, launcher.look_inside_s = EngineError("it took too long"), 2.5
    source = FakeSource(ready(a))
    source.takes_s = 0
    left = [OtherModel("a", None)]
    async with running(launcher, source, a) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        state = asyncio.create_task(runner.state_for_catalog(3))
        await asyncio.gather(client, return_exceptions=True)
        launcher.others = {"omlx": left}  # its engine goes on with it
        assert now() == 1
        after, others = await state
        assert (after.loads, others) == ([], {"omlx": left})


@on_fake_clock
async def test_state_waits_while_the_inventory_is_asked_for_the_new_revision() -> None:
    launcher, old, new = FakeLauncher(), listed("a"), listed("a", revision="r2")
    source = FakeSource(ready(new))
    async with running(launcher, source, old) as runner:
        slow = asyncio.Event()

        async def refresh() -> None:
            await slow.wait()
            runner.set_names(named(new), {})

        source.refresh = refresh  # type: ignore[method-assign]
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(1.5)
        with pytest.raises(NotKnownYet):
            await runner.state_for_catalog(3)
        slow.set()
        [load] = (await runner.state_for_catalog(3))[0].loads
        assert (load.phase, load.revisions) == ("loading", {"model": "a@r2"})
        await client


class RemovingSource(FakeSource):
    """A catalog that removes the files of `a` in the order the contract asks for: it stops saying
    "ready", reads state, and touches the files only when nothing uses them."""

    def __init__(self, load: Resolved, way_s: float) -> None:
        super().__init__(ready(load))
        self.way_s = way_s
        """How long an answer is on its way, after it was made."""
        self.there = True
        self.removed_at: float | None = None

    async def prepare(self, load: Resolved, request_id: str) -> Ready | Copying:
        await asyncio.sleep(0.25)
        answer = self.answers[0] if self.there else None
        await asyncio.sleep(self.way_s)
        if answer is None:
            raise Refused("it is being removed")
        assert not isinstance(answer, Exception)
        return answer

    async def remove(self, runner: LoadRunner) -> None:
        self.there = False
        while True:
            try:
                await let_go(runner, "a", 3)
                loads = (await runner.state_for_catalog(3))[0].loads
                if all(load.phase == "preparing" for load in loads):  # which it is not told of
                    self.removed_at = now()
                    return
            except (NotPossible, NotKnownYet):
                pass
            await asyncio.sleep(1)


@pytest.mark.parametrize("way_s", [0.0, 0.5, 2.0, 8.0])
@on_fake_clock
async def test_no_file_is_removed_that_berth_is_about_to_open(way_s: float) -> None:
    """The removal begins before, during and after each step of a load. Whatever it meets, no engine
    has the files open once they are removed."""
    met = set()
    for tenths in range(120):
        launcher, a = FakeLauncher(start_s=0.7, stop_s=0.4), listed("a", cached=True)
        source = RemovingSource(a, way_s)
        async with running(launcher, source, a) as runner:
            begun = now()
            client = asyncio.create_task(ask(runner, "a", 0.3))
            await asyncio.sleep(tenths / 10)
            await source.remove(runner)
            assert launcher.alive() == [], f"in use when removed, {tenths / 10} s after a request"
            started = len(launcher.instances)
            [result] = await asyncio.gather(client, return_exceptions=True)
            with pytest.raises(Exception, match="it is being removed"):
                await ask(runner, "a")
            assert len(launcher.instances) == started, "opened after they were removed"
            met.add((started, isinstance(result, str)))
            assert source.removed_at is not None and source.removed_at >= begun
    assert met == {(0, False), (1, True)}
