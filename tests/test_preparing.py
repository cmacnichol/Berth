"""Loads whose files the catalog has to make ready first: the decisions alone, then carried out
against a catalog and an engine that are fakes, on a clock that jumps."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from scheduling import (
    GB,
    MODELS,
    FakeLauncher,
    at_paths,
    catalog_host,
    listed,
    named,
    on_fake_clock,
    without_files,
)
from serving import run_async
from test_load_runner import ask, leave, now
from test_loads import NOON, Host

from berth.catalog import Copying, NoAnswer, Ready, Refused
from berth.doubts import Doubts
from berth.instance import EngineError, EngineStatus
from berth.load_runner import LoadRunner
from berth.loads import HoldExpired, LoadFailed, LoadState, Preparation, Rejected, Request
from berth.resolve import DraftFile, Resolved


def berth_with(*models: Resolved, pool_gb: float | None = None, **changes: float) -> Host:
    return Host(*models, config=catalog_host(pool_gb=pool_gb, **changes))


# --- The decisions ---


def test_prepare_comes_before_eviction_and_is_shared() -> None:
    berth = berth_with(listed("a"), listed("b"), listed("work", alias="b"))
    berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    berth.finish(*berth.placed)

    waiting = [berth.ask("b"), berth.ask("work")]
    assert berth.log == ["prepare a", "start a", "prepare b"]
    assert berth.phases() == {"a": "loaded", "b": "preparing"}
    assert berth.state().rooms[0].used == 6 * GB
    berth.is_prepared("b")
    assert berth.log[3:] == ["stop a"]  # only now there is something to make room for
    berth.settle()
    berth.finish(waiting[0])
    assert berth.placed[1:] == waiting
    assert berth.log[3:] == ["stop a", "start b"]


def test_a_loaded_model_is_not_asked_about() -> None:
    berth = berth_with(listed("a", parallel=2))
    berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    for _ in range(3):
        berth.finish(berth.ask("a"))
    assert berth.log == ["prepare a", "start a"]


def test_waiting_for_files_does_not_drain_a_busy_model() -> None:
    berth = berth_with(listed("a"), listed("b"))
    running = berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    berth.ask("b")
    berth.wait(60)
    assert berth.load("a").draining is None
    berth.is_prepared("b")
    berth.wait(29)
    assert berth.load("a").draining is None
    berth.wait(1)
    assert berth.load("a").draining == "room"
    berth.finish(running)
    berth.settle()
    assert berth.phases() == {"b": "loaded"}


def test_the_hold_ends_with_what_the_catalog_said() -> None:
    berth = berth_with(listed("a"))
    first = berth.ask("a")
    berth.wait(60)
    later = berth.ask("a")
    berth.loads.preparing(berth.preparing["a"], Preparation(3 * GB, 6 * GB, retry_after_s=5))
    berth.wait(60)
    error = berth.refused[first]
    assert isinstance(error, HoldExpired)
    assert str(error) == "the catalog is making the model's files ready, 3 GB of 6 GB so far"
    assert error.retry_after_s == 5
    berth.loads.preparing(berth.preparing["a"], Preparation(problem="the catalog is away"))
    berth.wait(60)
    error = berth.refused[later]
    assert (str(error), error.retry_after_s) == ("the catalog is away", None)
    # Nobody waits any more, so Berth stops asking. The catalog goes on copying.
    assert berth.log == ["prepare a", "drop a"]
    assert berth.phases() == {}


def test_a_refusal_stands_until_the_next_request() -> None:
    berth = berth_with(listed("a"))
    waiting = [berth.ask("a"), berth.ask("a")]
    berth.wait(4)
    berth.loads.refused(berth.preparing.pop("a"), "it is retired")
    berth.decide()
    for request in waiting:
        assert isinstance(berth.refused[request], Rejected)
        assert str(berth.refused[request]) == "it is retired"
    assert berth.phases() == {}
    assert berth.state().failed == {"a": "it is retired"}
    berth.wait(1000)
    assert berth.state().failed_at == {"a": NOON + timedelta(seconds=4)}
    assert berth.log == ["prepare a"]
    berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    assert berth.state().failed == berth.state().failed_at == {}


def test_a_moved_alias_keeps_its_load_and_the_next_one_gets_the_new_files() -> None:
    berth = berth_with(listed("a", 6))
    berth.serve_prepared("a")
    berth.rename(listed("a", 8, revision="r2"))
    load = berth.load("a")
    assert load.revisions == {"model": "a@r1"}
    assert load.outdated and load.size == 6 * GB
    berth.finish(berth.ask("a"))
    assert berth.log == ["prepare a", "start a"]

    berth.loads.unload(load.id)
    berth.decide()
    berth.settle()
    berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    load = berth.load("a")
    assert load.revisions == {"model": "a@r2"}
    assert not load.outdated and load.size == 8 * GB


def wide(revision: str = "r1", **more: Any) -> Resolved:
    """Another workload for the model `a`, which needs a load of its own."""
    return listed("wide", 3, alias="a", revision=revision, context_length=8192, **more)


def one(berth: Host, workload: str) -> LoadState:
    [load] = [load for load in berth.state().loads if workload in load.names]
    return load


def by_workload(berth: Host) -> dict[str, str]:
    return {name: load.phase.value for load in berth.state().loads for name in load.names}


def waits_for_unload(berth: Host, alias: str = "a", says: bool = True) -> None:
    """What the catalog says of an update whose files are in memory."""
    waits = Preparation(0, 3 * GB, retry_after_s=5, waits_for_unload=says)
    berth.loads.preparing(berth.preparing[alias], waits)
    berth.decide()


def test_an_idle_load_of_an_older_revision_goes_for_one_that_waits_for_the_update() -> None:
    berth = berth_with(listed("a", 3), wide())
    berth.serve_prepared("a")
    berth.rename(listed("a", 3, revision="r2"), wide("r2"))
    waiting = berth.ask("wide")
    assert by_workload(berth) == {"a": "loaded", "wide": "preparing"}
    waits_for_unload(berth)
    assert berth.log == ["prepare a", "start a", "prepare a", "stop a"]
    assert berth.state().events[0].text == (
        "a is unloaded: the catalog can replace its files only once it is gone, and wide needs the "
        "new ones"
    )
    berth.settle()
    berth.is_prepared("a")
    berth.settle()
    assert waiting in berth.placed
    assert one(berth, "wide").revisions == {"model": "a@r2"}
    berth.serve_prepared("a")  # beside it, from the new files too
    assert one(berth, "a").revisions == {"model": "a@r2"}
    assert by_workload(berth) == {"a": "loaded", "wide": "loaded"}


def test_no_load_goes_for_a_copy_that_does_not_wait_for_it() -> None:
    berth = berth_with(listed("a", 3), wide())
    berth.serve_prepared("a")
    berth.rename(listed("a", 3, revision="r2"), wide("r2"))
    berth.ask("wide")
    waits_for_unload(berth, says=False)
    berth.wait(100)
    assert by_workload(berth) == {"a": "loaded", "wide": "preparing"}
    berth.loads.preparing(berth.preparing["a"], Preparation(problem="the catalog is away"))
    berth.decide()
    assert "stop a" not in berth.log


def test_a_busy_load_of_an_older_revision_goes_once_it_is_idle_and_is_not_drained() -> None:
    berth = berth_with(listed("a", 3), wide())
    running = berth.serve_prepared("a", finish=False)
    berth.rename(listed("a", 3, revision="r2"), wide("r2"))
    first = berth.ask("wide")
    waits_for_unload(berth)
    queued = berth.ask("a")
    berth.wait(100)
    assert one(berth, "a").draining is None
    berth.finish(running)
    assert queued in berth.placed  # it is served first, by the older one
    assert "stop a" not in berth.log
    berth.wait(20)
    error = berth.refused[first]
    assert isinstance(error, HoldExpired)
    assert str(error) == (
        "the catalog can replace the model's files only once its older revision is unloaded"
    )
    berth.finish(queued)
    assert "stop a" not in berth.log  # nobody waits for the newer one any more
    berth.ask("wide")
    waits_for_unload(berth)
    assert berth.log[-1] == "stop a"


def test_a_resident_load_of_an_older_revision_stays() -> None:
    berth = berth_with(listed("a", 3, resident=True), wide())
    berth.is_prepared("a")
    berth.settle()
    berth.rename(listed("a", 3, revision="r2", resident=True), wide("r2"))
    berth.ask("wide")
    waits_for_unload(berth)
    berth.wait(100)
    assert by_workload(berth) == {"a": "loaded", "wide": "preparing"}


def test_a_load_goes_only_for_another_revision_of_its_own_files() -> None:
    berth = berth_with(listed("a", 2), listed("b", 2), wide())
    berth.serve_prepared("a")
    berth.serve_prepared("b")
    berth.ask("wide")
    waits_for_unload(berth)  # and Berth has not heard of the newer one yet
    assert by_workload(berth) == {"a": "loaded", "b": "loaded", "wide": "preparing"}
    berth.rename(listed("a", 2, revision="r2"), listed("b", 2), wide("r2"))
    assert by_workload(berth) == {"a": "unloading", "b": "loaded", "wide": "preparing"}


def test_a_load_goes_for_a_newer_revision_of_its_draft() -> None:
    berth = berth_with(listed("a", 2, draft="d"), listed("b", 2, draft="d"))
    berth.serve_prepared("a")
    berth.rename(listed("a", 2, draft="d"), listed("b", 2, revision="r2", draft="d"))
    berth.ask("b")
    waits_for_unload(berth, "b")
    assert berth.log[-1] == "stop a"


def test_a_model_whose_engine_is_away_is_not_unloaded_for_an_update() -> None:
    small, large = on_omlx("a", 3), replace(wide(), engine="omlx")
    berth = pool_with(small, large)
    berth.serve_prepared("a")
    newer = {"revisions": {"model": "a@r2"}}
    berth.rename(replace(small, **newer), replace(large, **newer))
    berth.loads.engine_is("omlx", EngineStatus(away="it does not answer"), (), berth.now)
    berth.ask("wide")
    waits_for_unload(berth)
    assert "stop a" not in berth.log
    berth.loads.engine_is("omlx", EngineStatus(), (), berth.now)
    berth.decide()
    assert berth.log[-1] == "stop a"


def test_the_same_revision_is_not_outdated_wherever_its_files_are() -> None:
    berth = berth_with(listed("a"))
    berth.serve_prepared("a")
    berth.rename(listed("a", cached=True))
    assert not berth.load("a").outdated


def test_files_that_change_while_the_load_waits_for_room_are_prepared_again() -> None:
    berth = berth_with(listed("a"), listed("b"))
    running = berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    berth.ask("b")
    berth.is_prepared("b")
    assert berth.phases()["b"] == "waiting"
    berth.rename(listed("a"), listed("b", idle_unload_s=5))  # nothing about the files
    assert berth.phases()["b"] == "waiting"
    berth.rename(listed("a"), listed("b", 7, revision="r2"))
    assert berth.phases()["b"] == "preparing"
    berth.finish(running)
    assert "stop a" not in berth.log
    berth.is_prepared("b")
    berth.settle()
    assert berth.load("b").revisions == {"model": "b@r2"}
    assert berth.load("b").size == 7 * GB


def test_a_new_revision_that_can_never_fit_is_refused_before_room_is_made() -> None:
    berth = berth_with(listed("a", 5, resident=True), listed("b", 5))
    berth.is_prepared("a")
    berth.settle()
    request = berth.ask("b")
    berth.rename(listed("a", 5, resident=True), listed("b", 6, revision="r2"))
    assert isinstance(berth.refused[request], Rejected)
    assert berth.log == ["prepare a", "start a", "prepare b", "drop b"]


def test_a_resident_model_waits_for_its_files_without_a_request() -> None:
    berth = berth_with(listed("a", resident=True), listed("b"))
    berth.wait(10_000)
    assert berth.log == ["prepare a"]
    assert berth.phases() == {"a": "preparing"}


def test_a_refused_resident_is_tried_again_when_the_catalog_changes() -> None:
    berth = berth_with(listed("a", resident=True))
    berth.loads.refused(berth.preparing.pop("a"), "it waits for approval")
    berth.decide()
    berth.rename(listed("a", resident=True))
    assert berth.log == ["prepare a"]
    berth.rename(listed("a", resident=True, cached=True))
    assert berth.log == ["prepare a", "prepare a"]


def test_a_reload_asks_for_the_files_once_the_old_load_is_gone() -> None:
    """An update may need the old files gone."""
    berth = berth_with(listed("a"))
    running = berth.serve_prepared("a", finish=False)
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    berth.wait(5)
    assert berth.log == ["prepare a", "start a"]
    berth.finish(running)
    assert berth.log[2:] == ["stop a", "prepare a"]


def test_two_models_without_paths_are_two_models_to_an_engine() -> None:
    berth = berth_with(listed("a", 1, engine="omlx"), listed("b", 1, engine="omlx"), pool_gb=4)
    berth.loads.engine_is("omlx", EngineStatus(), (), 0)
    berth.serve_prepared("a")
    berth.serve_prepared("b")
    assert berth.phases() == {"a": "loaded", "b": "loaded"}


# A model that a multi-model engine does not know yet, and looks for only while it is empty.


def pool_with(*models: Resolved) -> Host:
    berth = berth_with(*models, pool_gb=9)
    berth.loads.engine_is("omlx", EngineStatus(), (), 0)
    return berth


def on_omlx(name: str, gb: float = 1, **more: object) -> Resolved:
    return listed(name, gb, engine="omlx", **more)


def start_needs_empty(berth: Host, alias: str) -> None:
    """The start of `alias` finds out, with others in memory."""
    [load] = [load for load in berth.starting if load.given.alias == alias]
    berth.starting.remove(load)
    berth.loads.needs_empty_engine(load, "it needs the engine empty", berth.now)
    berth.decide()


def test_idle_models_go_at_once_for_a_model_the_engine_has_to_look_for() -> None:
    berth = pool_with(on_omlx("a"), on_omlx("b"), on_omlx("new"))
    berth.serve_prepared("a")
    berth.serve_prepared("b")
    request = berth.ask("new")
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    assert berth.log[-3:] == ["start new", "stop a", "stop b"]
    berth.loads.stopped(berth.stopping.pop(0))
    berth.decide()
    assert berth.starting == []  # not before the last one is gone
    berth.settle()
    assert berth.log[-1] == "start new"
    assert request in berth.placed
    assert berth.log.count("prepare new") == 1
    berth.serve_prepared("a")  # and beside it there is room for others again
    assert berth.phases() == {"new": "loaded", "a": "loaded"}


def test_a_busy_model_is_drained_for_it_after_the_usual_time() -> None:
    berth = pool_with(on_omlx("a"), on_omlx("idle"), on_omlx("late"), on_omlx("new"))
    berth.serve_prepared("idle")
    running = berth.serve_prepared("a", finish=False)
    berth.ask("new")
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    berth.wait(29)
    assert berth.load("a").draining is None
    assert berth.phases()["idle"] == "loaded"  # nothing goes before all of it can
    berth.wait(1)
    assert berth.load("a").draining == "room"
    berth.ask("late")
    berth.is_prepared("late")
    assert berth.phases()["late"] == "waiting"  # there is room, and it is not its turn
    berth.finish(running)
    berth.settle()
    assert {"stop a", "stop idle"} < set(berth.log)
    started = [entry for entry in berth.log if entry.startswith("start")]
    assert started[-2:] == ["start new", "start late"]


@pytest.mark.parametrize("busy", [False, True])
def test_a_resident_model_is_never_unloaded_for_it(busy: bool) -> None:
    berth = pool_with(on_omlx("a"), on_omlx("r", resident=True), on_omlx("new"))
    berth.is_prepared("r")
    berth.settle()
    berth.serve_prepared("a", finish=not busy)
    request = berth.ask("new")
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    assert "a resident model stays there" in str(berth.refused[request])
    assert berth.phases() == {"r": "loaded", "a": "loaded"}
    berth.wait(100)
    assert berth.log.count("start new") == 1


def test_a_start_that_needs_an_empty_engine_twice_has_failed() -> None:
    berth = pool_with(on_omlx("a"), on_omlx("new"))
    berth.serve_prepared("a")
    request = berth.ask("new")
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    berth.loads.stopped(berth.stopping.pop())
    berth.decide()
    start_needs_empty(berth, "new")
    assert str(berth.refused[request]) == "it needs the engine empty"
    berth.wait(100)
    assert berth.log.count("start new") == 2


def test_nothing_is_unloaded_for_it_when_nobody_waits_any_more() -> None:
    berth = pool_with(on_omlx("a"), on_omlx("new"))
    berth.serve_prepared("a")
    request = berth.ask("new")
    berth.is_prepared("new")
    berth.finish(request)
    start_needs_empty(berth, "new")
    assert berth.phases() == {"a": "loaded"}


def test_a_new_resident_model_waits_for_it_without_a_request() -> None:
    berth = pool_with(on_omlx("a"))
    berth.serve_prepared("a")
    berth.rename(on_omlx("a"), on_omlx("new", resident=True))
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    berth.settle()
    assert berth.phases() == {"new": "loaded"}


def test_the_hold_can_end_while_it_waits() -> None:
    berth = berth_with(on_omlx("a"), on_omlx("new"), pool_gb=9, drain_after_s=500)
    berth.loads.engine_is("omlx", EngineStatus(), (), 0)
    berth.serve_prepared("a", finish=False)
    request = berth.ask("new")
    berth.is_prepared("new")
    start_needs_empty(berth, "new")
    berth.wait(120)
    assert "only once its others are unloaded" in str(berth.refused[request])
    assert berth.phases() == {"a": "loaded"}


def with_unknown(*aliases: str, models: list[Resolved], pool_gb: float = 9) -> Host:
    berth = berth_with(*models, pool_gb=pool_gb)
    berth.unknown = set(aliases)
    berth.loads.engine_is("omlx", EngineStatus(), (), 0)
    return berth


def ask_prepared(berth: Host, alias: str) -> Request:
    request = berth.ask(alias)
    berth.is_prepared(alias)
    return request


def test_no_model_is_lost_for_one_that_a_resident_model_keeps_out() -> None:
    """There is no room for it either, and room is made only once it is known to help."""
    berth = with_unknown("new", models=[on_omlx("a", 4), on_omlx("r", 4, resident=True)])
    berth.rename(on_omlx("a", 4), on_omlx("r", 4, resident=True), on_omlx("new", 4))
    berth.is_prepared("r")
    berth.settle()
    berth.serve_prepared("a")
    request = ask_prepared(berth, "new")
    assert "a resident model stays there" in str(berth.refused[request])
    assert berth.phases() == {"r": "loaded", "a": "loaded"}
    assert "start new" not in berth.log


def test_no_model_is_lost_for_one_that_the_engine_has_looked_for_in_vain() -> None:
    berth = with_unknown(models=[on_omlx("a", 6), on_omlx("gone", 6)])
    berth.not_there = {"gone"}
    berth.serve_prepared("a")
    for _ in range(3):
        request = ask_prepared(berth, "gone")
        assert isinstance(berth.refused[request], LoadFailed)
    assert berth.phases() == {"a": "loaded"}
    assert berth.log.count("stop a") == 0


def test_a_resident_model_that_is_not_there_is_not_tried_without_end() -> None:
    berth = with_unknown(models=[])
    berth.not_there = {"r"}
    berth.rename(on_omlx("r", resident=True))
    berth.is_prepared("r")
    berth.wait(100)
    assert berth.log == ["prepare r"]
    assert berth.state().failed == {"r": "it is not there"}
    assert berth.state().failed_at == {"r": NOON}


def test_new_models_that_wait_together_share_one_empty_engine() -> None:
    berth = with_unknown("n1", "n2", models=[on_omlx("a"), on_omlx("n1"), on_omlx("n2")])
    berth.serve_prepared("a")
    berth.answers_looks = False
    first, second = ask_prepared(berth, "n1"), ask_prepared(berth, "n2")
    for load in berth.looks[-2:]:
        berth.loads.looked(load, load.given, needs_empty=True)
    berth.answers_looks = True
    berth.decide()
    berth.loads.stopped(berth.stopping.pop())
    berth.decide()
    assert [load.given.alias for load in berth.starting] == ["n1"]
    berth.unknown.clear()  # its start has had the engine look
    berth.settle()
    assert first in berth.placed and second in berth.placed
    assert berth.phases() == {"n1": "loaded", "n2": "loaded"}
    assert [entry for entry in berth.log if entry.startswith("stop")] == ["stop a"]


def test_files_are_new_to_the_engine_only_once() -> None:
    """Else a model that a shared rescan did not find would have the engine emptied again."""
    berth = with_unknown("n1", "n2", models=[on_omlx("a"), on_omlx("n1"), on_omlx("n2")])
    berth.serve_prepared("a")
    berth.ask("n1")
    request = berth.ask("n2")
    for alias in ("n1", "n2"):
        load = berth.preparing.pop(alias)
        berth.loads.prepared(load, at_paths(load.given), berth.now, new_files=True)
    berth.decide()
    berth.not_there = {"n2"}
    berth.settle()
    assert berth.log.count("new files of n2") == 1
    assert request in berth.refused
    assert berth.phases() == {"n1": "loaded"}


def test_a_steady_stream_for_a_busy_model_does_not_keep_a_new_one_out() -> None:
    berth = with_unknown("new", models=[on_omlx("a", parallel=2), on_omlx("new")])
    running = [berth.serve_prepared("a", finish=False)]
    new = ask_prepared(berth, "new")
    streamed = []
    for _ in range(40):  # always one more arrives before the last one ends
        streamed.append(berth.ask("a"))
        if running and running[0] in berth.placed:
            berth.finish(running.pop(0))
        running.append(streamed[-1])
        berth.wait(1)
    for request in running:
        if request in berth.placed:
            berth.finish(request)
    berth.settle()
    assert new in berth.placed
    berth.finish(new)
    berth.is_prepared("a")
    berth.settle()
    for request in streamed:
        berth.finish(request)
    assert not berth.refused
    assert all(request in berth.placed for request in streamed)  # held, not cut off or refused


def test_loads_that_come_later_do_not_keep_a_new_one_out() -> None:
    """Else something could be loading there at every moment, which is never drained."""
    models = [on_omlx(alias) for alias in ("a", "slow", "late", "new")]
    berth = with_unknown("new", models=models)
    running = berth.serve_prepared("a", finish=False)
    new = ask_prepared(berth, "new")
    berth.wait(20)
    slow = ask_prepared(berth, "slow")
    assert berth.phases()["slow"] == "loading"  # its turn is not lost before the usual time
    berth.wait(11)
    late = ask_prepared(berth, "late")
    assert berth.phases()["late"] == "waiting"
    berth.settle()
    berth.finish(running, slow)
    berth.settle()
    assert new in berth.placed and late in berth.placed
    assert berth.log.index("start new") < berth.log.index("start late")


def test_time_stands_still_for_nobody_while_a_load_waits_for_an_empty_engine() -> None:
    """A time that has passed must not be given as the next one: the timer would never rest."""
    berth = with_unknown("new", models=[on_omlx("a"), on_omlx("late"), on_omlx("new")])
    berth.serve_prepared("a", finish=False)
    ask_prepared(berth, "new")
    berth.wait(31)
    ask_prepared(berth, "late")
    berth.now += 31
    berth.decide()
    at = berth.loads.next_time()
    assert at is not None and at > berth.now


def test_the_engine_is_asked_again_when_it_is_back() -> None:
    berth = with_unknown("new", models=[on_omlx("a"), on_omlx("new")])
    berth.serve_prepared("a", finish=False)
    request = ask_prepared(berth, "new")
    berth.loads.engine_is("omlx", EngineStatus(away="it does not answer"), (), berth.now)
    berth.decide()
    berth.unknown.clear()  # it has looked at its folders when it started
    berth.loads.engine_is("omlx", EngineStatus(), (), berth.now)
    berth.decide()
    berth.settle()
    assert request in berth.placed
    assert berth.phases() == {"a": "loaded", "new": "loaded"}


def test_an_answer_about_other_files_is_not_used() -> None:
    berth = with_unknown(models=[on_omlx("new")])
    berth.answers_looks = False
    ask_prepared(berth, "new")
    [load] = berth.looks
    given = load.given
    moved = replace(on_omlx("new"), revisions={"model": "new@r2"})
    berth.rename(moved)
    berth.is_prepared("new")
    berth.loads.looked(load, given, failure="it is not there")
    berth.decide()
    assert berth.phases() == {"new": "waiting"}
    berth.loads.looked(load, load.given)
    berth.decide()
    assert berth.log[-1] == "start new"


def test_state_says_what_a_load_waits_for() -> None:
    berth = with_unknown("new", models=[on_omlx("a", 6), on_omlx("b", 6), on_omlx("new")])
    berth.serve_prepared("a", finish=False)
    ask_prepared(berth, "new")
    assert "once its others are unloaded" in berth.load("new").waits_for
    ask_prepared(berth, "b")
    assert berth.load("b").waits_for == "the model is waiting for room in memory"
    assert berth.load("a").waits_for is None


def test_state_names_what_a_load_uses() -> None:
    berth = berth_with(
        replace(listed("a", draft="d"), dependencies={"mmproj": "eyes"}, needed_files={})
    )
    berth.ask("a")
    state = berth.load("a")
    assert state.phase == "preparing"
    assert state.preparation == Preparation()
    assert (state.draft, state.dependencies) == ("d", {"mmproj": "eyes"})
    assert state.revisions == {"model": "a@r1", "draft": "d@r1"}


# --- Carried out ---


class FakeSource:
    """A catalog that has an answer for each question, the last one for all that follow."""

    def __init__(self, *answers: Ready | Copying | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[float, str, str]] = []
        self.refreshed = 0
        self.takes_s = 1.0
        self.on_refresh = lambda: None

    async def prepare(self, load: Resolved, request_id: str) -> Ready | Copying:
        self.asked.append((now(), load.alias, request_id))
        await asyncio.sleep(self.takes_s)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def refresh(self) -> None:
        self.refreshed += 1
        self.on_refresh()

    @property
    def times(self) -> list[float]:
        return [at for at, _, _ in self.asked]


def ready(load: Resolved) -> Ready:
    files = {"model": at_paths(load).model}
    return Ready(files, dict(load.revisions))  # type: ignore[arg-type]


AWAY = NoAnswer("the catalog does not answer")


@asynccontextmanager
async def running(
    launcher: FakeLauncher, source: FakeSource, *models: Resolved
) -> AsyncIterator[LoadRunner]:
    async with LoadRunner(catalog_host(), named(*models), {}, launcher, source) as runner:
        yield runner
    assert launcher.alive() == []


@on_fake_clock
async def test_cold_requests_at_the_same_time_share_one_prepare() -> None:
    launcher, a = FakeLauncher(), listed("a", parallel=5)
    source = FakeSource(ready(a))
    async with running(launcher, source, a) as runner:
        await asyncio.gather(*(ask(runner, "a") for _ in range(5)))
        assert len(source.asked) == len(launcher.instances) == 1
        assert launcher.instances[0].load.model == at_paths(a).model
        assert now() == 1 + 5 + 1
        await ask(runner, "a")
        assert len(source.asked) == 1


@on_fake_clock
async def test_a_copy_is_asked_about_when_the_catalog_says_and_with_one_id() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(Copying(1, 4, 5), Copying(3, 4, 0), Copying(3, 4, 9999), ready(a))
    async with running(launcher, source, a) as runner:
        request = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(2)
        [load] = runner.state().loads
        assert load.preparation == Preparation(1, 4, retry_after_s=5)
        await request
        # At least a second and at most a minute after each answer, which takes a second itself.
        assert source.times == [0, 6, 8, 69]
        assert {asked[2] for asked in source.asked} == {load.id}


@on_fake_clock
async def test_two_workloads_for_one_model_do_not_hold_up_its_update() -> None:
    launcher = FakeLauncher()
    source = FakeSource(ready(listed("a", 3)))
    async with running(launcher, source, listed("a", 3), wide()) as runner:
        await ask(runner, "a")
        runner.set_names(named(listed("a", 3, revision="r2"), wide("r2")), {})
        source.answers = [Copying(0, 4, 5, waits_for_unload=True), ready(wide("r2"))]
        began = now()
        await ask(runner, "wide")
        # Two questions of a second, 5 s between them, then the start and the answer.
        assert now() - began < 20
        [load] = runner.state().loads
        assert (load.names, load.revisions) == (["wide"], {"model": "a@r2"})


@on_fake_clock
async def test_a_copy_longer_than_the_hold_and_a_later_request() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(Copying(1, 4, 5))
    async with running(launcher, source, a) as runner:
        with pytest.raises(HoldExpired) as stop:
            await ask(runner, "a")
        assert now() == 120
        assert stop.value.retry_after_s == 5
        asked = len(source.asked)
        await asyncio.sleep(500)
        assert len(source.asked) == asked  # nobody waits, and the catalog goes on by itself
        source.answers = [ready(a)]
        await ask(runner, "a")
        assert len(launcher.instances) == 1


@on_fake_clock
async def test_a_client_that_leaves_ends_the_question() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(Copying(1, 4, 5))
    async with running(launcher, source, a) as runner:
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(0.5)
        await leave(client)
        await asyncio.sleep(100)
        assert len(source.asked) == 1
        assert runner.state().loads == []


@on_fake_clock
async def test_a_refusal_reaches_every_request_that_waits() -> None:
    launcher, a = FakeLauncher(), listed("a", cached=True)
    source = FakeSource(Refused("it is retired"))
    async with running(launcher, source, a) as runner:
        results = await asyncio.gather(
            *(ask(runner, "a") for _ in range(3)), return_exceptions=True
        )
        assert [(type(one), str(one)) for one in results] == [(Rejected, "it is retired")] * 3
        assert len(source.asked) == 1
        assert launcher.instances == []  # not even from the paths the inventory has


@on_fake_clock
async def test_without_an_answer_the_paths_of_the_inventory_are_used() -> None:
    launcher, a = FakeLauncher(), listed("a", cached=True)
    async with running(launcher, FakeSource(AWAY), a) as runner:
        await ask(runner, "a")
        assert launcher.instances[0].load.model == a.model
        assert runner.state().loads[0].revisions == {"model": "a@r1"}


@on_fake_clock
async def test_without_an_answer_and_a_path_it_asks_until_the_hold_ends() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(AWAY)
    async with running(launcher, source, a) as runner:
        with pytest.raises(HoldExpired, match="the catalog does not answer"):
            await ask(runner, "a")
        assert source.times == [6 * n for n in range(20)]
        source.answers = [AWAY, AWAY, ready(a)]
        await ask(runner, "a")
        assert len(launcher.instances) == 1


@on_fake_clock
async def test_a_file_that_was_being_replaced_is_not_loaded_from_the_inventory() -> None:
    """The catalog goes away in the middle of an update. The path in the inventory is right, and
    what is there may be half a file."""
    launcher, a = FakeLauncher(), listed("a", cached=True)
    source = FakeSource(Copying(1, 4, 5), AWAY)
    async with running(launcher, source, a) as runner:
        with pytest.raises(HoldExpired):
            await ask(runner, "a")
        assert launcher.instances == []


OLD, NEW = listed("a", 4, cached=True), listed("a", 9, revision="r2", cached=True)
"""One path: the catalog replaces files in place."""


@pytest.mark.parametrize("answer", [ready(NEW), Copying(1, 4, 5)])
@on_fake_clock
async def test_paths_that_prepare_has_contradicted_are_not_used(answer: Ready | Copying) -> None:
    launcher, source = FakeLauncher(), FakeSource(answer, AWAY)
    async with running(launcher, source, OLD) as runner:
        for _ in range(2):  # the second request has a load of its own
            with pytest.raises(HoldExpired):
                await ask(runner, "a")
        assert launcher.instances == []


@on_fake_clock
async def test_the_next_revision_is_not_in_doubt() -> None:
    launcher, source = FakeLauncher(), FakeSource(ready(NEW), AWAY)
    async with running(launcher, source, OLD) as runner:
        request = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(20)
        assert launcher.instances == []
        runner.set_names(named(NEW), {})
        await request
        [load] = runner.state().loads
        assert (load.revisions, load.size) == ({"model": "a@r2"}, 9 * GB)


@pytest.mark.parametrize("answer", [ready(NEW), Copying(1, 4, 5)])
@on_fake_clock
async def test_ready_with_the_same_revision_ends_the_doubt(answer: Ready | Copying) -> None:
    launcher, source = FakeLauncher(), FakeSource(answer, ready(OLD), AWAY)
    async with running(launcher, source, OLD) as runner:
        await ask(runner, "a")
        [load] = runner.state().loads
        runner.unload(load.id)
        await asyncio.sleep(10)
        await ask(runner, "a")  # now without the catalog
        assert len(launcher.instances) == 2


@on_fake_clock
async def test_a_doubt_holds_for_every_load_that_uses_the_file() -> None:
    drafted = replace(listed("fast", 4, alias="a", draft="d", cached=True))
    moved = replace(drafted, revisions=drafted.revisions | {"model": "a@r2"})
    launcher = FakeLauncher()
    source = FakeSource(Ready({}, moved.revisions), AWAY)
    async with running(launcher, source, drafted, OLD, listed("b", 4, cached=True)) as runner:
        for name in ("fast", "a"):
            with pytest.raises(HoldExpired):
                await ask(runner, name)
        await ask(runner, "b")  # and for no other
        assert len(launcher.instances) == 1


def learned(load: Resolved, *answers: Ready | Copying) -> Doubts:
    doubts = Doubts()
    for answer in answers:
        doubts.learn(load, answer)
    return doubts


def test_a_needed_file_is_in_doubt_only_where_the_inventory_has_a_path_for_it() -> None:
    """A copy that runs does not say which file it is for."""
    eyes = {"dependencies": {"ple": "t"}, "revisions": {"model": "a@r1", "ple": "t@r1"}}
    table = {"needed_files": {"ple": MODELS / "t.gguf"}}
    other = replace(listed("b", cached=True), **eyes | table)
    other = replace(other, revisions={"model": "b@r1", "ple": "t@r1"})
    with_path = replace(listed("a", cached=True), **eyes | table)
    without = replace(listed("a", cached=True), **eyes)
    assert learned(with_path, Copying(0, 1, 5)).about(other)
    assert not learned(without, Copying(0, 1, 5)).about(other)


def test_only_the_file_that_prepare_contradicts_is_in_doubt() -> None:
    both = listed("a", draft="d", cached=True)
    other_draft = Ready({}, both.revisions | {"draft": "d@r2"})
    assert learned(both, other_draft).about(both)
    assert not learned(both, other_draft).about(listed("a", cached=True))
    one_more = Ready({}, both.revisions | {"mmproj": "eyes@r1"})
    assert learned(both, one_more).about(listed("a", cached=True))
    assert not learned(both, Ready({}, both.revisions)).about(both)


def test_a_file_the_inventory_has_no_path_for_is_not_in_doubt_after_a_copy() -> None:
    """It could not be used anyway, and once the inventory has its path it is there."""
    whole = listed("a", draft="d", cached=True)
    without_draft = replace(whole, draft=DraftFile("d", None), real_draft=None)
    doubts = learned(without_draft, Copying(1, 4, 5))
    assert doubts.about(listed("a", cached=True))  # the copy may be of either
    doubts.learn(listed("a", cached=True), Ready({}, {"model": "a@r1"}))
    assert not doubts.about(whole)


def test_doubts_that_cannot_be_read_are_about_everything(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kept = tmp_path / "catalog-doubts.json"
    assert not Doubts.read(kept).about(OLD)
    for text in ("{", "[]", '{"a": 1}', '{"a": [1]}'):
        kept.write_text(text)
        assert Doubts.read(kept).about(OLD)
    assert "catalog-doubts.json" in caplog.text and str(tmp_path) not in caplog.text


@run_async
async def test_doubts_are_kept_on_disk_until_they_end(tmp_path: Path) -> None:
    kept = tmp_path / "catalog-doubts.json"
    doubts = Doubts.read(kept)
    doubts.learn(OLD, ready(OLD))
    await doubts.close()
    assert not kept.exists()  # nothing to write
    doubts.learn(OLD, ready(NEW))
    doubts.learn(listed("b", cached=True), Copying(1, 4, 5))  # while the first is being written
    await doubts.close()
    again = Doubts.read(kept)
    assert again.about(OLD) and again.about(listed("b", cached=True)) and not again.about(NEW)
    again.learn(OLD, ready(OLD))
    await again.close()
    assert not Doubts.read(kept).about(OLD)


@run_async
async def test_doubts_that_cannot_be_written_still_count(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    doubts = Doubts(tmp_path / "gone" / "catalog-doubts.json")
    doubts.learn(OLD, ready(NEW))
    await doubts.close()
    assert doubts.about(OLD)
    assert "cannot be written" in caplog.text


def test_doubts_from_when_an_alias_had_only_one_are_read(tmp_path: Path) -> None:
    kept = tmp_path / "catalog-doubts.json"
    kept.write_text('{"a": "a@r1"}')
    doubts = Doubts.read(kept)
    assert doubts.about(OLD) and not doubts.about(NEW)


@on_fake_clock
async def test_an_alias_that_has_just_moved_is_counted_with_its_new_size() -> None:
    launcher, old = FakeLauncher(), listed("a", 4)
    new = listed("a", 9, revision="r2")
    source = FakeSource(ready(new))
    async with running(launcher, source, old, listed("b", 5)) as runner:
        source.on_refresh = lambda: runner.set_names(named(new, listed("b", 5)), {})
        await ask(runner, "a")
        [load] = runner.state().loads
        assert (load.revisions, load.size) == ({"model": "a@r2"}, 9 * GB)
        assert not load.outdated
        assert source.refreshed == 1


@on_fake_clock
async def test_files_that_the_inventory_does_not_have_yet_wait_for_it() -> None:
    launcher, old = FakeLauncher(), listed("a", cached=True)
    new = listed("a", revision="r2")
    source = FakeSource(ready(new))
    async with running(launcher, source, old) as runner:
        request = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(20)
        assert launcher.instances == []
        [load] = runner.state().loads
        assert "its list of models does not have yet" in str(load.preparation)
        source.on_refresh = lambda: runner.set_names(named(new), {})
        await request
        assert runner.state().loads[0].revisions == {"model": "a@r2"}


@on_fake_clock
async def test_a_path_that_cannot_be_the_model_never_reaches_an_engine() -> None:
    launcher, a = FakeLauncher(), listed("a")
    bad = ready(a)
    bad = Ready({"model": bad.files["model"].with_suffix(".safetensors")}, bad.revisions)
    async with running(launcher, FakeSource(bad), a) as runner:
        with pytest.raises(HoldExpired, match="its path for the model is not one of a gguf model"):
            await ask(runner, "a")
        assert launcher.instances == []


@on_fake_clock
async def test_a_projector_that_comes_with_the_new_revision_is_not_left_out() -> None:
    launcher, old = FakeLauncher(), listed("a")
    new = replace(
        listed("a"),
        dependencies={"mmproj": "eyes"},
        revisions={"model": "a@r2", "mmproj": "eyes@r2"},
    )
    path = at_paths(old).model
    assert path is not None
    source = FakeSource(Ready({"model": path, "mmproj": path}, new.revisions))
    async with running(launcher, source, old) as runner:
        source.on_refresh = lambda: runner.set_names(named(new), {})
        await ask(runner, "a")
        assert launcher.instances[0].load.needed_files == {"mmproj": path}


@on_fake_clock
async def test_a_loaded_model_answers_while_the_catalog_is_away() -> None:
    launcher, a = FakeLauncher(), listed("a")
    source = FakeSource(ready(a), AWAY)
    async with running(launcher, source, a) as runner:
        await ask(runner, "a")
        for _ in range(3):
            await ask(runner, "a")
        assert len(source.asked) == 1
        # Nor does it matter that the alias is only kept because it is loaded.
        runner.set_names(named(without_files(a)), {})
        await ask(runner, "a")
        assert len(source.asked) == 1


@on_fake_clock
async def test_a_failure_in_berth_does_not_end_the_wait_for_good() -> None:
    launcher, a = FakeLauncher(), listed("a", resident=True)
    source = FakeSource(RuntimeError("PRIVATE"), ready(a))
    async with running(launcher, source, a) as runner:
        await ask(runner, "a")
        assert len(source.asked) == 2


@on_fake_clock
async def test_stopping_ends_a_question_that_is_open() -> None:
    launcher, a = FakeLauncher(), listed("a", resident=True)
    source = FakeSource(Copying(1, 4, 5))
    source.takes_s = 1000
    async with running(launcher, source, a):
        await asyncio.sleep(1)
    assert now() < 10


def on_omlx_ready() -> tuple[FakeLauncher, Resolved, FakeSource]:
    launcher, a = FakeLauncher(), on_omlx("a")
    launcher.engines = {"omlx": EngineStatus()}
    return launcher, a, FakeSource(Copying(1, 4, 5), ready(a))


@asynccontextmanager
async def running_omlx(
    launcher: FakeLauncher, source: FakeSource, *models: Resolved
) -> AsyncIterator[LoadRunner]:
    config = catalog_host(pool_gb=9)
    async with LoadRunner(config, named(*models), {}, launcher, source) as runner:
        yield runner


@on_fake_clock
async def test_the_engine_is_asked_before_a_load_and_told_of_new_files() -> None:
    launcher, a, source = on_omlx_ready()
    async with running_omlx(launcher, source, a) as runner:
        await ask(runner, "a")
        await ask(runner, "a")
        assert launcher.looked_for == [("a", True)]


@on_fake_clock
async def test_a_model_the_engine_does_not_find_is_not_started() -> None:
    launcher, a, source = on_omlx_ready()
    launcher.look_error = EngineError("it is not there")
    async with running_omlx(launcher, source, a) as runner:
        with pytest.raises(LoadFailed, match="it is not there"):
            await ask(runner, "a")
        with pytest.raises(LoadFailed):
            await ask(runner, "a")
        assert launcher.instances == []
        assert launcher.looked_for == [("a", True), ("a", False)]


@on_fake_clock
async def test_a_question_to_the_engine_that_fails_holds_nothing_up() -> None:
    launcher, a, source = on_omlx_ready()
    launcher.look_error = RuntimeError("a mistake")
    async with running_omlx(launcher, source, a) as runner:
        await ask(runner, "a")
