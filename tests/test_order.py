"""One order of arrival across all models: who gets memory when not everything fits."""

import random

import pytest
from scheduling import GB, host, model
from test_keep_loaded import soft
from test_loads import AWAY, Host, engine_is, on, pooled, sharing
from test_preparing import berth_with, listed
from test_use import ask, config, grows, loaded, reserved

from berth.instance import EngineStatus
from berth.loads import HoldExpired, Load, Phase


def queue_of(berth: Host, alias: str) -> list[int]:
    return [one.number for one in berth.loads.find(berth.load(alias).id).group.queue]


# --- Requests whose context needs memory ---


def test_a_later_request_takes_no_memory_that_an_earlier_load_waits_for() -> None:
    berth = loaded(grows("a", parallel=3), model("b", 8))
    busy = ask(berth, "b")
    berth.now += 1
    first = ask(berth, "a")
    berth.rename(grows("a", parallel=3), model("b", 8), model("c", 10))
    waiting = berth.ask("c")  # 8 GB are free
    assert berth.load("b").draining == "room"
    same, more = ask(berth, "a"), ask(berth, "a", tokens=7000)
    assert same in berth.placed  # it needs no more
    assert more not in berth.placed
    assert "c was asked for before" in (berth.load("a").waits_for or "")
    berth.finish(busy)
    berth.settle()
    assert waiting in berth.placed and more not in berth.placed
    berth.finish(waiting, first, same)
    berth.settle()
    assert more in berth.placed


def test_a_later_request_that_fits_beside_all_that_wait_goes_on() -> None:
    berth = loaded(grows("a", parallel=4), model("b", 8))
    ask(berth, "b")
    berth.now += 1
    ask(berth, "a")
    berth.rename(grows("a", parallel=4), model("b", 8), model("c", 12))
    berth.ask("c")
    small = ask(berth, "a", tokens=3000)
    assert small in berth.placed
    assert reserved(berth, "a") == 7
    assert ask(berth, "a", tokens=3000) not in berth.placed


def test_a_later_load_does_not_take_what_a_request_waits_for() -> None:
    berth = loaded(grows("a"), model("b", 8))
    busy = ask(berth, "b")
    berth.rename(grows("a"), model("b", 8), model("c", 7))
    grown = ask(berth, "a", tokens=10_000)
    assert berth.load("b").draining == "room"
    assert "b has to finish first" in (berth.load("a").waits_for or "")
    later = berth.ask("c")
    assert berth.phases()["c"] == "waiting"
    berth.finish(busy)
    berth.settle()
    assert grown in berth.placed and later not in berth.placed
    berth.finish(grown)
    berth.settle()
    assert later in berth.placed


def test_a_load_goes_before_a_later_request_that_waits_for_the_same_memory() -> None:
    berth = loaded(grows("a"), model("b", 8), model("d", 6))
    busy = ask(berth, "b")
    berth.rename(grows("a"), model("b", 8), model("d", 6), model("c", 14))
    first = berth.ask("c")
    grown = ask(berth, "a", tokens=5000)
    berth.finish(busy)
    berth.settle()
    assert first in berth.placed
    assert grown not in berth.placed
    berth.finish(first)
    berth.settle()
    assert grown in berth.placed


def test_one_that_seems_too_long_has_the_budget_to_itself_and_is_not_refused() -> None:
    berth = loaded(grows("a"), model("b", 8))
    busy = ask(berth, "b")
    long = ask(berth, "a", tokens=1_000_000)
    later = ask(berth, "b")
    assert berth.load("b").draining == "room"
    berth.finish(busy)
    berth.settle()
    assert long in berth.placed and later not in berth.placed
    assert reserved(berth, "a") == 20
    berth.finish(long)
    berth.settle()
    assert later in berth.placed
    assert not berth.refused


def test_one_that_seems_too_long_is_not_squeezed_in_beside_an_earlier_one() -> None:
    """It would run at the same time with less than it is expected to take."""
    berth = loaded(grows("a"), model("b", 8))
    busy = ask(berth, "b")
    berth.rename(grows("a"), model("b", 8), model("c", 14))
    first = berth.ask("c")
    long = ask(berth, "a", tokens=12_000)
    assert long not in berth.placed
    berth.finish(busy)
    berth.settle()
    assert first in berth.placed and long not in berth.placed
    berth.finish(first)
    berth.settle()
    assert long in berth.placed
    assert reserved(berth, "a") == 16


# --- What came before goes on in a model that is drained ---


def test_a_drained_model_goes_on_with_what_came_before() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    before = berth.ask("a")
    berth.ask("b")
    after = berth.ask("a")
    assert berth.load("a").draining == "room"
    berth.finish(running)
    assert before in berth.placed and after not in berth.placed
    assert berth.log == ["start a"]
    berth.finish(before)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_a_load_answers_one_request_before_it_makes_way() -> None:
    """Also when another one came before and could not have the memory until now."""
    berth = sharing(pooled("p", 11), model("g", 12))
    engine_is(berth, AWAY)
    first = berth.ask("p")
    passed = [berth.ask("g") for _ in range(2)]
    engine_is(berth, EngineStatus())
    berth.settle()
    assert passed[0] in berth.placed and passed[1] not in berth.placed
    assert berth.load("g").draining == "room"
    berth.finish(passed[0])
    berth.settle()
    assert first in berth.placed


def test_a_model_to_keep_is_drained_too_and_a_resident_one_never() -> None:
    berth = Host(model("r", 3, resident=True), soft("s", 5), model("b", 6))
    berth.settle()
    busy = [berth.ask(name) for name in "rs"]
    berth.settle()
    waiting = berth.ask("b")
    assert berth.load("r").draining is None
    assert berth.load("s").draining == "room"
    berth.finish(*busy)
    berth.settle()
    assert waiting in berth.placed


# --- What must not keep the others out for good ---


def test_one_whose_client_leaves_lets_the_others_go_on() -> None:
    berth = Host(model("a", 6), model("b", 8), model("c", 3))
    berth.ask("a")
    berth.settle()
    waiting, later, queued = berth.ask("b"), berth.ask("c"), berth.ask("a")
    assert berth.log == ["start a"]
    berth.finish(waiting)
    berth.settle()
    assert later in berth.placed
    assert berth.load("a").draining is None
    assert queue_of(berth, "a") == [queued.number]


def test_one_whose_files_are_prepared_keeps_nobody_out() -> None:
    berth = berth_with(listed("a", 6), listed("b", 8), listed("c", 3))
    berth.ask("a")
    berth.is_prepared("a")
    berth.settle()
    berth.ask("b")
    later = berth.ask("c")
    berth.is_prepared("c")
    berth.settle()
    assert later in berth.placed
    assert berth.load("a").draining is None


def test_one_for_an_engine_in_trouble_keeps_nobody_out() -> None:
    berth = sharing(pooled("p", 11), model("g", 12))
    engine_is(berth, AWAY)
    berth.ask("p")
    later = berth.ask("g")
    berth.settle()
    assert later in berth.placed


def test_a_load_by_hand_that_cannot_have_its_room_keeps_nobody_out() -> None:
    """A resident model has grown, and nobody knows when it gives that back."""
    berth = loaded(grows("r", 4, per_token=None, resident=True), model("a", 4))
    berth.rename(grows("r", 4, per_token=None, resident=True), model("a", 4), model("b", 12))
    ask(berth, "r")
    berth.takes_gb["r"] = 10
    berth.wait(2)
    berth.command("b")
    assert "resident models have it" in (berth.load("b").waits_for or "")
    berth.rename(
        grows("r", 4, per_token=None, resident=True),
        model("a", 4),
        model("b", 12),
        model("c", 3),
    )
    later = berth.ask("c")
    berth.settle()
    assert later in berth.placed
    assert berth.load("a").draining is None


def test_one_that_the_host_has_too_little_memory_for_keeps_nobody_out() -> None:
    berth = on(20, model("a", 6), model("b", 9), model("c", 2))
    berth.others_gb = 5
    busy = berth.ask("a")
    berth.settle()
    berth.ask("b")
    later = berth.ask("c")
    berth.wait(3)
    berth.settle()
    assert later in berth.placed
    berth.wait(60)
    assert berth.load("a").draining is None  # nothing is drained for that alone
    berth.finish(busy)


def test_while_the_host_is_reserved_what_came_before_goes_on_in_order() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.loads.reserve("1", "timer", 60, berth.now, berth.time_of_day())
    berth.decide()
    berth.finish(running)
    berth.settle()
    assert waiting in berth.placed


# --- Two engines ---


def test_an_engine_with_a_pool_keeps_an_order_of_its_own() -> None:
    berth = Host(
        pooled("p", 6), pooled("q", 6), model("g", 6), config=host(budget_gb=20, pool_gb=10)
    )
    berth.engine_is(EngineStatus())
    berth.ask("p")
    berth.settle()
    berth.ask("q")
    other = berth.ask("g")  # its room is not in the pool
    berth.settle()
    assert berth.load("p").draining == "room"
    assert other in berth.placed


def test_the_order_goes_across_engines_that_share_the_budget() -> None:
    berth = sharing(pooled("p", 12), model("g", 12), model("h", 5))
    busy = berth.ask("p")
    berth.settle()
    first, later = berth.ask("g"), berth.ask("h")
    last = berth.ask("p")
    berth.settle()
    assert berth.log == ["start p", "start h"]  # which fits beside `g`
    berth.finish(busy)
    berth.settle()
    assert first in berth.placed and later in berth.placed and last not in berth.placed


# --- At random ---


@pytest.mark.parametrize("seed", range(20))
def test_nothing_that_came_later_is_in_the_way(seed: int) -> None:
    """With requests of any size for models of any size, every one gets its answer, and what is
    given to a later one always leaves enough for those before, once the busy ones are done."""
    chance = random.Random(seed)
    models = [
        model("r", 2, resident=True),
        *(grows(name, chance.randint(2, 9), parallel=chance.randint(1, 3)) for name in "abc"),
        *(model(name, chance.randint(2, 15), parallel=chance.randint(1, 2)) for name in "def"),
    ]
    berth = Host(*models, config=config(20, hold_s=100_000))
    berth.settle()
    sizes = {one.alias: one.size.size for one in models}
    asked = []

    def check(started: list[Load]) -> None:
        waits = [one for one in berth.state().loads if one.phase is Phase.WAITING]
        for load in started:
            for other in waits:
                queue = berth.loads.find(other.id).group.queue
                if (
                    not queue
                    or not load.group.queue
                    or queue[0].number > load.group.queue[0].number
                ):
                    continue
                # Beside the resident model and this one.
                assert sizes["r"] + load.size + sizes[other.alias] <= 20 * GB

    for _ in range(300):
        berth.now += chance.choice([0, 0, 1])
        before = list(berth.starting)
        what = chance.random()
        running = [one for one in berth.placed if one.load and one in one.load.in_flight]
        if what < 0.35 and len(running) + len(asked) < 1000:
            asked.append(
                ask(berth, chance.choice(models).name, chance.choice([0, 0, 2000, 30_000]))
            )
        elif what < 0.6 and running:
            berth.finish(chance.choice(running))
        elif what < 0.8 and berth.starting:
            berth.loads.ready(berth.starting.pop(0), berth.now)
            berth.decide()
        elif berth.stopping:
            berth.loads.stopped(berth.stopping.pop(0))
            berth.decide()
        check([one for one in berth.starting if one not in before])
    for _ in range(2 * len(asked)):
        berth.settle()
        # The one that came first is never kept waiting by a later one that runs.
        berth.finish(*(one for one in berth.placed if one.load and one in one.load.in_flight))
        berth.wait(1)
    assert all(one in berth.placed for one in asked)
    assert not any(isinstance(one, HoldExpired) for one in berth.refused.values())


# --- Nobody is kept out by later requests ---


@pytest.mark.parametrize(
    ("busy", "wanted", "tokens", "settings"),
    [
        ([model("d", 4), model("s", 8)], model("b", 18), 0, {}),
        ([soft("d", 4), model("s", 8)], model("b", 18), 0, {}),
        ([model("d", 4), model("s", 8)], grows("b", 6), 14_000, {}),
        ([pooled("d", 4), pooled("s", 4)], pooled("b", 10), 0, {"pool_gb": 12}),
        ([pooled("d", 4), pooled("s", 4)], pooled("b", 10), 0, {"max_gb": 12}),
    ],
    ids=["load", "when possible", "request", "pool", "maximum"],
)
def test_models_in_use_all_the_time_all_make_way(busy, wanted, tokens, settings) -> None:
    """They are done at different times. The first one must not be given new requests meanwhile."""
    berth = Host(*busy, wanted, config=config(20, hold_s=300, **settings))
    if settings:
        berth.engine_is(EngineStatus())
    if tokens:
        berth.serve(wanted.name)
    running = {one.name: ask(berth, one.name) for one in busy}
    berth.settle()
    berth.now += 1
    big = ask(berth, wanted.name, tokens=tokens)
    later = []
    for name, request in running.items():
        later.append(ask(berth, name))
        berth.wait(1)
        berth.finish(request)
        berth.settle()
        assert not any(one in berth.placed for one in later)
    assert big in berth.placed


def test_a_later_load_leaves_room_for_the_context_of_the_first_request() -> None:
    berth = Host(grows("a", 7), model("d", 11), config=config(20))
    first = ask(berth, "a", tokens=10_000)
    berth.now += 1
    later = ask(berth, "d")
    berth.settle()
    assert berth.log == ["start a"]
    assert first in berth.placed
    berth.finish(first)
    berth.settle()
    assert later in berth.placed


def test_what_can_go_on_goes_on_at_once() -> None:
    """A request that waited for a drain needs only an idle model gone, once that drain is over."""
    models = [grows("a", 4, parallel=2), model("s", 4), model("d", 6)]
    berth = Host(*models, config=config(20, hold_s=300))
    berth.serve("s")
    ask(berth, "a", tokens=4000)
    berth.settle()
    ask(berth, "d")
    berth.settle()
    berth.now += 1
    berth.rename(*models, model("b", 7))
    left = ask(berth, "b")
    berth.now += 1
    waits = ask(berth, "a", tokens=5000)
    assert waits not in berth.placed
    berth.finish(left)
    berth.settle()
    assert waits in berth.placed
