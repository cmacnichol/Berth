"""Free memory that stays low while nothing waits to be loaded: idle models go for it, one at a
time, and no more once that does not help."""

import random

import pytest
from scheduling import model
from test_loads import Host
from test_use import config, last_event

from berth.instance import EngineStatus

KEEP = 10


def with_idle(*names: str, keep: float | None = KEEP, **more: float) -> Host:
    """A host of 100 GB with these models of 10 GB, all idle, and enough free memory."""
    models = [model(name, 10, idle_unload_s=100_000) for name in names]
    berth = Host(*models, config=config(90, keep_free_gb=keep, **more))
    berth.memory_gb = 100
    for name in names:
        berth.serve(name)
        berth.now += 1
    berth.wait(10)
    return berth


def low(berth: Host, by: float = 1) -> None:
    """Another program takes so much that the host is short by this."""
    berth.others_gb = 100 - KEEP - 10 * len(berth.phases()) + by


def test_memory_that_is_low_for_a_moment_unloads_nothing() -> None:
    berth = with_idle("a", "b")
    for _ in range(5):
        low(berth)
        berth.wait(29)
        berth.others_gb = 0
        berth.wait(6)
    assert berth.stopping == []


def test_one_idle_model_goes_when_memory_stays_low_and_another_only_after_a_whole_wait() -> None:
    berth = with_idle("a", "b", "c")
    low(berth, by=25)
    berth.wait(29)
    assert berth.stopping == []
    berth.wait(7)
    assert berth.log[-1] == "stop a"  # the one that was used longest ago
    assert "the host has had less than 10 GB of free memory for 30 s" in last_event(berth)
    berth.settle()
    berth.wait(29)
    assert berth.log[-1] == "stop a"
    berth.wait(10)
    assert berth.log[-1] == "stop b"
    berth.settle()


def test_it_ends_once_there_is_enough() -> None:
    berth = with_idle("a", "b")
    low(berth)
    berth.wait(36)
    berth.settle()
    berth.wait(300)
    assert list(berth.phases()) == ["b"]


def test_an_unload_that_does_not_help_is_the_last_until_there_was_enough_once() -> None:
    berth = with_idle("a", "b", "c")
    low(berth, by=5)
    berth.wait(36)
    berth.others_gb += 9  # what takes the memory goes on growing
    berth.settle()
    berth.wait(600)
    assert list(berth.phases()) == ["b", "c"]
    events = [one.text for one in berth.state().events if "has not helped" in one.text]
    assert len(events) == 1
    berth.others_gb = 0
    berth.wait(6)
    low(berth)
    berth.wait(36)
    assert berth.log[-1] == "stop b"


def test_a_model_that_came_meanwhile_does_not_make_it_look_useless() -> None:
    berth = with_idle("a", "b")
    low(berth, by=15)
    berth.wait(36)
    assert berth.log[-1] == "stop a"
    berth.loads.stopped(berth.stopping.pop())
    berth.others_gb -= 20
    berth.ask("a")
    berth.settle()
    berth.others_gb += 25
    berth.wait(20)
    assert not [one for one in berth.state().events if "has not helped" in one.text]


def test_what_nobody_measured_is_not_taken_for_low_memory() -> None:
    """While a request for pictures runs, no model is idle and nothing is measured."""
    berth = Host(model("a", 10, task="images"), config=config(90, keep_free_gb=KEEP))
    berth.memory_gb = 100
    berth.serve("a")
    low(berth)
    berth.wait(20)
    request = berth.ask("a")
    berth.others_gb = 0
    berth.wait(600)
    low(berth)
    berth.finish(request)
    berth.wait(28)
    assert berth.stopping == []
    berth.wait(10)
    assert berth.log[-1] == "stop a"


def test_resident_and_busy_models_stay() -> None:
    models = [model("r", 10, resident=True), model("busy", 10)]
    berth = Host(*models, config=config(90, keep_free_gb=KEEP))
    berth.memory_gb = 100
    berth.settle()
    berth.serve("busy")
    request = berth.ask("busy")
    low(berth)
    berth.wait(100)
    assert berth.stopping == [] and berth.load("busy").draining is None
    berth.finish(request)
    berth.wait(40)
    assert berth.log[-1] == "stop busy"


def test_one_that_is_kept_loaded_when_possible_goes_last() -> None:
    models = [model("soft", 10, keep_loaded="when_possible"), model("a", 10)]
    berth = Host(*models, config=config(90, keep_free_gb=KEEP))
    berth.memory_gb = 100
    berth.settle()
    berth.serve("a")
    low(berth)
    berth.wait(40)
    assert berth.log[-1] == "stop a"


@pytest.mark.parametrize("keep", [None, KEEP])
def test_nothing_is_measured_without_the_setting_or_an_idle_model(keep: float | None) -> None:
    berth = Host(model("r", 10, resident=True), config=config(90, keep_free_gb=keep))
    berth.memory_gb = 100
    berth.settle()
    berth.wait(20)
    before = berth.measured
    berth.wait(300)
    assert berth.measured == before
    if keep is None:
        berth = with_idle("a", keep=None)
        before = berth.measured
        low(berth)
        berth.wait(300)
        assert berth.measured == before and berth.stopping == []


def test_it_is_measured_every_5_s_with_an_idle_model() -> None:
    berth = with_idle("a")
    before = berth.measured
    berth.wait(100)
    assert 19 <= berth.measured - before <= 21


def test_what_waits_for_memory_goes_by_its_own_rules() -> None:
    """The load that waits has idle models unloaded only when that is enough for it."""
    berth = with_idle("a", "b")
    berth.rename(*(model(name, 10) for name in "ab"), model("big", 60))
    low(berth, by=45)
    berth.ask("big")
    berth.wait(100)
    assert berth.stopping == []


@pytest.mark.parametrize("seed", range(20))
def test_random_memory_never_unloads_what_has_to_stay(seed: int) -> None:
    chance = random.Random(seed)
    names = "abc"
    models = [model(n, 10, idle_unload_s=chance.choice([20, 9000])) for n in names]
    shared = [model("x", 5, engine="omlx"), model("y", 5, engine="omlx")]
    berth = Host(
        *(*models, *shared, model("r", 10, resident=True)),
        config=config(90, keep_free_gb=KEEP, max_gb=20, drain_after_s=chance.choice([0, 5, 30])),
    )
    berth.memory_gb = 100
    berth.engine_is(EngineStatus())
    berth.settle()
    running = []
    for _ in range(150):
        step = chance.randrange(5)
        if step == 0:
            running.append(berth.ask(chance.choice("abcxyr")))
        elif step == 1 and running:
            request = running.pop(chance.randrange(len(running)))
            if request.load is not None and request in request.load.in_flight:
                berth.finish(request)
        elif step == 2:
            berth.others_gb = chance.choice([0, 30, 60, 80])
        elif step == 3:
            berth.settle()
        else:
            berth.wait(chance.choice([1, 7, 40]))
        for load in berth.stopping:
            assert not load.in_flight and not load.resident
        at = berth.loads.next_time()
        berth.decide()
        again = berth.loads.next_time()
        assert at is None or again is None or again > berth.now or berth.measuring
