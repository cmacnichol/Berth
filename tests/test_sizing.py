"""The context that `llama-server` gets at each load: by the memory that is free then, at least
enough for the request that waits, and more once a longer one comes."""

import random
from dataclasses import replace
from typing import Any

import pytest
from scheduling import GB, host, model
from test_loads import NOON, Host

from berth.host_config import HostConfig
from berth.loads import ANSWER_TOKENS, Request
from berth.memory import ContextSizing
from berth.resolve import Resolved

MB = GB // 1000
K = 1024


def sized(
    name: str,
    gb: float = 4,
    most: int = 100 * K,
    each: int = 100_000,
    first: int = 4096,
    **more: Any,
) -> Resolved:
    """A model on `llama-server` whose context takes `each` bytes for a token."""
    plain = model(name, gb, context_length=most, **more)
    sizing = ContextSizing(plain.size.size, 0, each, min(first, most), most)
    size = sizing.size(sizing.first)
    stated = plain.size.stated
    size_of = plain.size if stated else replace(plain.size, size=size, context=size - sizing.least)
    return replace(
        plain,
        size=size_of,
        sizing=None if stated else sizing,
        context_bytes_per_token=each,
        longest_context=most,
    )


def config(budget: float = 20, **more: Any) -> HostConfig:
    return host(budget, **more)


def ask(berth: Host, name: str, tokens: int = 0) -> Request:
    """A request with a body of so many tokens, at 4 bytes for one."""
    request = berth.loads.arrive(name, berth.now, NOON, size=4 * tokens)
    berth.decide()
    return request


def now(berth: Host, alias: str) -> int | None:
    return next(one.context_now for one in berth.state().loads if one.alias == alias)


def reserved(berth: Host) -> float:
    return berth.state().rooms[0].used / GB


def ready(berth: Host, alias: str) -> None:
    [load] = [one for one in berth.starting if one.given.alias == alias]
    berth.starting.remove(load)
    berth.loads.ready(load, berth.now)
    berth.decide()


def stopped(berth: Host, alias: str) -> None:
    [load] = [one for one in berth.stopping if one.given.alias == alias]
    berth.stopping.remove(load)
    berth.loads.stopped(load)
    berth.decide()


# --- The numbers ---


def test_a_size_and_the_length_that_fits_in_it() -> None:
    one = ContextSizing(least=12 * GB, in_least=2 * GB, each=MB, first=4096, most=50_000)
    assert one.size(1000) == 12 * GB  # what is added to the files has room for it
    assert one.size(5000) == 15 * GB
    assert one.fits(15 * GB) == 4096  # 5,000 in steps of 1,024
    assert one.spare(15 * GB) == 2048  # and what is added to the files stays free
    assert one.fits(1000 * GB) == one.spare(1000 * GB) == 50_000
    assert one.fits(11 * GB) == one.spare(11 * GB) == 0


# --- At a load ---


def test_a_load_gets_all_the_context_that_fits() -> None:
    berth = Host(sized("a"), config=config())
    berth.serve("a")
    assert now(berth, "a") == 100 * K
    [load] = berth.state().loads
    assert (load.context_length, load.context_cut_to) == (100 * K, None)
    assert load.size == 4 * GB + 100 * K * 100_000
    assert load.context_size == 100 * K * 100_000


def test_with_little_memory_it_is_shorter_and_nothing_is_evicted() -> None:
    berth = Host(model("b", 14), sized("a"), config=config())
    berth.serve("b")
    berth.serve("a")
    assert berth.log == ["start b", "start a"]
    assert now(berth, "a") == 19 * K  # 2 GB
    assert reserved(berth) <= 20


def test_room_is_made_for_what_the_request_needs() -> None:
    berth = Host(model("b", 14), sized("a"), config=config())
    berth.serve("b")
    ask(berth, "a", tokens=30_000)
    assert berth.log == ["start b", "stop b"]
    stopped(berth, "b")
    ready(berth, "a")
    assert now(berth, "a") == 100 * K
    assert [one.name for one in berth.placed][-1] == "a"


def test_an_estimate_above_all_there_can_be_does_not_wait_for_ever() -> None:
    berth = Host(model("r", 12, resident=True), sized("a"), config=config())
    ready(berth, "r")
    request = ask(berth, "a", tokens=90_000)
    ready(berth, "a")
    assert now(berth, "a") == 39 * K  # 4 GB
    assert request in berth.placed


def test_what_others_wait_for_is_left_to_them() -> None:
    berth = Host(sized("a"), model("b", 6), config=config())
    berth.loads.arrive("a", 0, NOON)
    berth.loads.arrive("b", 0, NOON)
    berth.decide()
    assert berth.log == ["start a", "start b"]
    ready(berth, "a")
    assert now(berth, "a") == 97 * K
    assert reserved(berth) <= 20


def test_models_to_be_kept_loaded_leave_each_other_room() -> None:
    both = [sized(name, keep_loaded="when_possible") for name in "ab"]
    berth = Host(*both, config=config(12))
    assert berth.log == ["start a", "start b"]
    assert reserved(berth) <= 12


def test_the_free_memory_of_the_host_counts() -> None:
    berth = Host(sized("a"), config=config(60, keep_free_gb=2))
    berth.memory_gb = 10
    ask(berth, "a")
    ready(berth, "a")
    assert now(berth, "a") == 19 * K  # 10 - 2 - 4 GB, and 2 GB stay free


def test_a_stated_size_is_not_changed() -> None:
    berth = Host(sized("a", memory_gb=7), config=config())
    berth.serve("a")
    assert (reserved(berth), now(berth, "a")) == (7, 100 * K)


# --- Loaded again ---


def squeezed(**more: Any) -> Host:
    """`a` has 19 K, because `b` was there first."""
    berth = Host(model("b", 14), sized("a", **more), config=config())
    berth.serve("b")
    berth.serve("a")
    assert now(berth, "a") == 19 * K
    berth.log.clear()
    return berth


def test_a_longer_conversation_has_it_loaded_again_once_it_is_idle() -> None:
    berth = squeezed(parallel=2)
    running = ask(berth, "a")
    assert running in berth.placed
    longer, later = ask(berth, "a", tokens=30_000), ask(berth, "a")
    assert berth.log == []
    [load] = [one for one in berth.state().loads if one.alias == "a"]
    assert load.waits_for is not None and "a longer context" in load.waits_for
    assert longer not in berth.placed and later not in berth.placed
    berth.finish(running)
    assert berth.log == ["stop a"]
    stopped(berth, "a")
    assert berth.log == ["stop a", "stop b"]
    stopped(berth, "b")
    ready(berth, "a")
    assert now(berth, "a") == 100 * K
    assert longer in berth.placed and later in berth.placed
    assert any("a request needs a longer context" in one.text for one in berth.state().events)


def test_one_that_fits_goes_on() -> None:
    berth = squeezed()
    request = ask(berth, "a", tokens=19 * K - ANSWER_TOKENS)
    assert request in berth.placed and berth.log == []


def test_it_is_not_loaded_again_to_be_shorter_or_without_a_request() -> None:
    berth = squeezed()
    berth.loads.unload(berth.load("b").id)
    berth.decide()
    stopped(berth, "b")
    berth.wait(60)
    assert now(berth, "a") == 19 * K
    request = ask(berth, "a")
    assert request in berth.placed
    assert berth.log == ["stop b"]


def test_when_no_more_can_be_had_the_engine_says_whether_it_fits() -> None:
    berth = Host(model("r", 14, resident=True), sized("a"), config=config())
    ready(berth, "r")
    berth.serve("a")
    berth.log.clear()
    request = ask(berth, "a", tokens=90_000)
    assert request in berth.placed and berth.log == []


def test_one_that_gets_a_model_of_its_own_length_is_not_loaded_again() -> None:
    berth = squeezed()
    load = berth.loads.find(berth.load("a").id)
    assert load is not None
    load.context_cut_to = 8192
    request = ask(berth, "a", tokens=30_000)
    assert request in berth.placed and berth.log == []


def test_names_that_share_a_load_go_on_sharing_it() -> None:
    berth = Host(model("b", 14), sized("x", alias="a"), sized("y", alias="a"), config=config())
    berth.serve("b")
    berth.serve("x")
    berth.serve("y")
    assert berth.log == ["start b", "start a"]


def test_the_order_of_requests_stays() -> None:
    """The one that needs a longer context came first, so its model is loaded again before the
    other one gets the memory."""
    berth = squeezed()
    running = ask(berth, "a")
    berth.wait(1)
    first = ask(berth, "a", tokens=30_000)
    berth.wait(1)
    berth.rename(model("b", 14), sized("a"), model("c", 14))
    other = ask(berth, "c")
    berth.finish(running)
    while berth.starting or berth.stopping:
        berth.settle()
        for one in (first, other):
            if one in berth.placed and one.load and one in one.load.in_flight:
                berth.finish(one)
    assert berth.placed[-2:] == [first, other]


def test_a_later_load_leaves_the_memory_that_a_longer_context_needs() -> None:
    """The load goes on with a running request meanwhile, and another model is asked for."""
    berth = squeezed(parallel=2)
    berth.rename(model("b", 14), sized("a", parallel=2), model("c", 14))
    running = ask(berth, "a")
    berth.wait(1)
    first = ask(berth, "a", tokens=30_000)
    berth.wait(1)
    other = ask(berth, "c")
    assert berth.log == []
    berth.finish(running)
    berth.settle()
    assert first in berth.placed and other not in berth.placed
    berth.finish(first)
    berth.settle()
    assert other in berth.placed


def test_a_request_that_leaves_changes_nothing() -> None:
    berth = squeezed(parallel=2)
    running = ask(berth, "a")
    longer = ask(berth, "a", tokens=30_000)
    berth.loads.leave(longer, berth.now)
    berth.decide()
    berth.finish(running)
    assert berth.log == []


# --- Resident ---


def test_a_resident_model_leaves_the_others_their_room() -> None:
    berth = Host(sized("r", resident=True), model("b", 9), model("c", 5), config=config())
    ready(berth, "r")
    assert reserved(berth) <= 11
    assert (now(berth, "r") or 0) >= 60 * K
    berth.serve("b")
    assert berth.log == ["start r", "start b"]


def test_a_resident_model_gets_shorter_for_a_model_that_came_since() -> None:
    small = sized("r", resident=True)
    berth = Host(small, config=config())
    ready(berth, "r")
    berth.serve("r")
    assert now(berth, "r") == 100 * K
    berth.rename(small, model("b", 12))
    assert berth.log == ["start r"]
    request = ask(berth, "b")
    assert berth.log == ["start r", "stop r"]
    stopped(berth, "r")
    assert set(berth.log[2:]) <= {"start r", "start b"}
    ready(berth, "r")
    ready(berth, "b")
    assert request in berth.placed
    assert reserved(berth) <= 20


def test_a_resident_model_is_loaded_again_for_a_longer_request() -> None:
    small = sized("r", resident=True)
    berth = Host(small, model("b", 14), config=config())
    ready(berth, "r")
    assert now(berth, "r") == 19 * K
    berth.rename(small)
    longer = ask(berth, "r", tokens=50_000)
    berth.loads.leave(longer, berth.now)
    berth.decide()
    stopped(berth, "r")
    ready(berth, "r")
    assert now(berth, "r") == 100 * K


def test_a_busy_resident_model_gets_shorter_once_its_running_requests_are_over() -> None:
    small = sized("r", resident=True, parallel=2)
    berth = Host(small, config=config())
    ready(berth, "r")
    running = ask(berth, "r")
    berth.rename(small, model("b", 12))
    asked, later = ask(berth, "b"), ask(berth, "r")
    assert later not in berth.placed
    [load] = [one for one in berth.state().loads if one.alias == "r"]
    assert load.waits_for is not None and "a shorter context" in load.waits_for
    berth.finish(running)
    berth.settle()
    assert asked in berth.placed and later in berth.placed
    assert berth.log == ["start r", "stop r", "start r", "start b"]


def test_a_resident_model_gets_shorter_when_the_numbers_come_after_it_was_loaded() -> None:
    new = sized("r", most=200 * K, resident=True)
    old = replace(new, sizing=None, context_bytes_per_token=None, size=model("r", 4).size)
    berth = Host(old, model("b", 5), config=config())
    berth.may_be_over = True  # by what it really takes
    ready(berth, "r")
    berth.rename(new, model("b", 5))
    request = ask(berth, "b")
    berth.settle()
    assert request in berth.placed
    assert reserved(berth) <= 20


# --- When the free memory of the host is what bounds it ---


def on_host(*models: Resolved, memory_gb: float = 22) -> Host:
    berth = Host(config=config(60, keep_free_gb=2))
    berth.memory_gb = memory_gb
    berth.rename(*models)
    return berth


def test_a_resident_model_leaves_the_others_their_room_on_the_host() -> None:
    berth = on_host(sized("r", most=300 * K, resident=True), model("b", 5))
    ready(berth, "r")
    assert 90 * K < (now(berth, "r") or 0) < 110 * K  # 20 - 5 - 4 GB
    berth.wait(60)
    berth.serve("b")
    assert berth.log == ["start r", "start b"]


def test_a_resident_model_gets_shorter_when_the_host_has_less() -> None:
    berth = on_host(sized("r", most=300 * K, resident=True), model("b", 5))
    ready(berth, "r")
    berth.others_gb = 4
    berth.wait(60)
    request = ask(berth, "b")
    for _ in range(10):
        berth.wait(2)
        berth.settle()
    assert request in berth.placed
    assert berth.log[:2] == ["start r", "stop r"]
    assert sorted(berth.log[2:]) == ["start b", "start r"]


def test_memory_that_is_not_counted_as_free_yet_makes_no_context_shorter() -> None:
    berth = on_host(model("b", 14), sized("a"))
    berth.serve("b")
    berth.wait(40)
    request = ask(berth, "a", tokens=60_000)
    berth.wait(31)
    berth.late_gb = 14
    stopped(berth, "b")
    assert not berth.starting
    berth.late_gb = 0
    berth.wait(5)
    ready(berth, "a")
    assert now(berth, "a") == 100 * K and request in berth.placed


def test_the_same_when_it_is_loaded_again() -> None:
    berth = on_host(sized("a"), memory_gb=30)
    berth.others_gb = 20
    berth.serve("a")
    berth.others_gb = 0
    berth.wait(40)
    ask(berth, "a", tokens=60_000)
    berth.late_gb = 22
    stopped(berth, "a")
    berth.late_gb = 0
    berth.wait(5)
    ready(berth, "a")
    assert now(berth, "a") == 100 * K


def test_an_idle_model_with_more_context_than_it_needed_makes_way_at_once() -> None:
    berth = on_host(sized("a", most=300 * K), model("c", 5))
    berth.serve("a")
    berth.wait(5)
    asked_at = berth.now
    ask(berth, "c")
    berth.wait(3)
    assert berth.log == ["start a", "stop a"]
    stopped(berth, "a")
    berth.wait(4)
    assert berth.log[-1] == "start c" and berth.now - asked_at < 10


def test_a_model_that_takes_more_than_its_process_shows_stays_loaded() -> None:
    """As `llama-server` on macOS: the host loses up to 2 GB more than the process has."""
    berth = on_host(sized("a", most=300 * K))
    berth.serve("a")
    berth.others_gb = 1.9
    berth.wait(300)
    assert berth.log == ["start a"]


def test_with_a_size_stated_since_it_is_loaded_again_once() -> None:
    berth = squeezed()
    berth.rename(model("b", 14), sized("a", memory_gb=6))
    request = ask(berth, "a", tokens=60_000)
    assert berth.log == ["stop a"]
    berth.settle()
    assert request in berth.placed and now(berth, "a") == 100 * K
    berth.finish(request)
    berth.log.clear()
    ask(berth, "a", tokens=90_000)
    assert berth.log == []


# --- All of it together ---


@pytest.mark.parametrize("seed", range(40))
def test_random_requests_come_to_rest(seed: int) -> None:
    """Every request is answered or refused for its time, never more is reserved than there is, and
    no model is loaded again without an end."""
    rng = random.Random(seed)
    models = [
        sized(
            "a", rng.choice([2, 4]), rng.choice([30, 60, 200]) * K, rng.choice([20_000, 200_000])
        ),
        sized("b", 5, 64 * K, 50_000, parallel=2),
        model("c", rng.choice([3, 9])),
        sized("d", 2, 40 * K, resident=rng.random() < 0.4),
    ]
    keep_free = rng.choice([None, 2])
    berth = Host(*models, config=config(20, keep_free_gb=keep_free))
    berth.memory_gb = rng.choice([22, 40])
    berth.decide()
    asked: list[Request] = []
    for _ in range(80):
        match rng.randrange(6):
            case 0 | 1:
                tokens = rng.choice([10, 5_000, 40_000, 300_000])
                asked.append(ask(berth, rng.choice("abcd"), tokens))
            case 2 if berth.starting:
                ready(berth, rng.choice(berth.starting).given.alias)
            case 3 if berth.stopping:
                berth.loads.stopped(berth.stopping.pop(0))
                berth.decide()
            case 4:
                if flying := [one for one in asked if one.load and one in one.load.in_flight]:
                    berth.finish(rng.choice(flying))
            case _:
                berth.wait(rng.choice([1, 5]))
        assert all(not load.in_flight for load in berth.stopping)
    for _ in range(300):
        berth.settle()
        for one in asked:
            if one.load is not None and one in one.load.in_flight:
                berth.finish(one)
        berth.wait(1)
    assert all(one in berth.placed or one in berth.refused for one in asked)
    assert not any(load.in_flight or load.queued for load in berth.state().loads)
    if keep_free is None:
        assert not berth.refused
    assert len(berth.log) < 6 * len(asked)
