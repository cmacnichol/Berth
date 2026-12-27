"""Loading a model without a request, taking that back, and how long each part of a load took: the
decisions alone, then carried out, then over HTTP with every kind of engine."""

import asyncio
import json
import logging
import random
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

import pytest
from conftest import Files
from fake_catalog import FakeCatalog
from fake_engine import FakeEngine
from fake_omlx import FakeOmlx
from scheduling import (
    FakeLauncher,
    catalog_host,
    host,
    listed,
    model,
    named,
    on_fake_clock,
)
from serving import run_async
from test_catalog_serving import start as start_with_catalog
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, echo
from test_hooks import RELEASED, refused, release
from test_hooks import state as state_for_catalog
from test_load_runner import ask, leave, running
from test_loads import AWAY, NO_LIST, Host, attached, engine_is, pooled
from test_mlx_serve import cleaned, engines  # noqa: F401
from test_mlx_serve import get as get_from
from test_omlx import berth_with
from test_preparing import on_omlx, pool_with, start_needs_empty

from berth.instance import EngineStatus
from berth.load_runner import LoadRunner, ShuttingDown
from berth.loads import (
    NOT_IN_MEMORY,
    CannotLoadNow,
    HoldExpired,
    NotPossible,
    Phase,
    Rejected,
    Times,
    UnknownName,
)
from berth.resolve import Resolved

LOADS = "/api/v1/loads"


def with_catalog(*models: Resolved, **changes: Any) -> Host:
    return Host(*models, config=catalog_host(**changes))


# --- What a command does ---


@pytest.mark.parametrize("name", ["work", "a"], ids=["workload", "alias"])
def test_a_command_loads_a_model_and_is_no_request(name: str) -> None:
    berth = Host(model("a", revision="r1"), model("work", alias="a", revision="r1"))
    assert berth.command(name)
    berth.settle()
    assert berth.log == ["start a"]
    load = berth.load("a")
    assert (load.phase, load.in_flight, load.queued) == (Phase.LOADED, 0, 0)
    assert load.last_request_at is None
    assert not load.resident
    assert berth.placed == []
    assert berth.counts() == {}


def test_a_loaded_model_stays_as_it_is() -> None:
    berth = Host(model("a", idle_unload_s=60))
    berth.serve("a")
    before = berth.load("a")
    berth.wait(59)
    assert not berth.command("a")
    assert berth.load("a") == replace(before, unloads_in_s=1)
    berth.wait(1)  # its last use is still the request
    assert berth.log == ["start a", "stop a"]


@pytest.mark.parametrize("by_hand", ["unload", "reload"])
def test_a_load_that_is_drained_is_left_to_that(by_hand: str) -> None:
    berth = Host(model("a"))
    running = berth.ask("a")
    berth.settle()
    getattr(berth.loads, by_hand)(berth.load("a").id)
    berth.decide()
    assert not berth.command("a")
    assert berth.load("a").draining == by_hand
    berth.finish(running)
    berth.settle()
    assert berth.phases() == ({"a": "loaded"} if by_hand == "reload" else {})


def test_one_that_is_being_unloaded_is_loaded_again_once_it_is_gone() -> None:
    berth = Host(model("a", 3))  # there is room for both
    berth.serve("a")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    assert berth.phases() == {"a": "unloading"}
    assert berth.command("a")
    assert not berth.command("a")
    old, new = berth.state().loads
    assert (old.phase, old.by_command) == (Phase.UNLOADING, False)
    assert (new.phase, new.by_command) == (Phase.WAITING, True)
    assert berth.log == ["start a", "stop a"]
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]


def test_commands_and_requests_for_one_load_lead_to_one_start() -> None:
    berth = Host(model("a"), model("work", alias="a", idle_unload_s=60), model("b"))
    assert berth.command("a")
    assert [berth.command(name) for name in ("a", "work")] == [False, False]
    first = berth.ask("work")
    berth.settle()
    assert berth.placed == [first]
    berth.finish(first)

    busy = berth.ask("a")
    second = berth.ask("b")
    assert not berth.command("b")
    berth.finish(busy)
    berth.settle()
    assert second in berth.placed
    assert berth.log == ["start a", "stop a", "start b"]


def test_what_a_request_is_refused_for_a_command_is_too() -> None:
    models = model("r", 5, resident=True), model("big", 6)
    berth = Host(*models, rejected={"broken": ["its file is missing", "it has no engine"]})
    berth.settle()
    for name, kind in (("nothing", UnknownName), ("broken", Rejected), ("big", Rejected)):
        with pytest.raises(kind) as refusal:
            berth.command(name)
        try:
            by_request: Exception | None = berth.refused.get(berth.ask(name))
        except (UnknownName, Rejected) as error:
            by_request = error
        assert (type(refusal.value), str(refusal.value)) == (type(by_request), str(by_request))
    assert berth.log == ["start r"]
    assert berth.phases() == {"r": "loaded"}


def test_a_loaded_model_that_could_not_be_loaded_again_is_no_error() -> None:
    berth = Host(model("a", 6))
    berth.ask("a")
    berth.settle()
    berth.rename(model("a", 6), model("r", 5, resident=True))
    assert not berth.command("a")


def test_a_command_ends_when_its_load_can_never_fit_any_more() -> None:
    berth = Host(model("a", 6), model("b", 6))
    berth.ask("a")
    berth.settle()
    berth.command("b")
    berth.rename(model("a", 6), model("b", 6), model("r", 5, resident=True))
    assert "b" not in berth.phases()
    assert "b" in berth.state().rejected
    berth.rename(model("a", 6), model("b", 6))
    assert "b" not in berth.phases()


# --- Making room for it ---


def test_an_idle_model_is_evicted_for_it() -> None:
    berth = Host(model("a"), model("b"))
    berth.serve("a")
    berth.command("b")
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_a_busy_model_is_drained_for_it_and_finishes_its_answer() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    berth.command("b")
    berth.wait(29)
    assert berth.load("a").draining is None
    berth.wait(1)
    assert berth.load("a").draining == "room"
    queued = berth.ask("a")
    berth.wait(20)
    assert berth.log == ["start a"]
    assert queued not in berth.placed
    berth.finish(running)
    berth.settle()
    # Nobody asks for `b`, so it is idle at once and makes room for the request that waited.
    assert berth.log == ["start a", "stop a", "start b", "stop b", "start a"]
    assert queued in berth.placed


def test_a_resident_model_is_never_unloaded_for_it() -> None:
    berth = Host(model("r", 5, resident=True), model("a", 5), model("b", 5))
    berth.settle()
    running = berth.ask("a")
    berth.settle()
    berth.command("b")
    berth.wait(1000)
    assert berth.load("r").draining is None
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start r", "start a", "stop a", "start b"]


def test_it_waits_longer_than_the_hold_and_requests_do_not() -> None:
    berth = Host(model("a"), model("b"), config=host(drain_after_s=120))  # never drained then
    running = berth.ask("a")
    berth.settle()
    berth.command("b")
    berth.wait(50)
    request = berth.ask("b")
    berth.wait(119)
    assert request not in berth.refused
    berth.wait(1)
    assert isinstance(berth.refused[request], HoldExpired)
    berth.wait(10_000)
    assert berth.phases() == {"a": "loaded", "b": "waiting"}
    berth.finish(running)
    berth.settle()
    assert berth.phases() == {"b": "loaded"}


def test_the_model_is_unloaded_after_its_idle_time_without_a_request() -> None:
    berth = Host(model("a", idle_unload_s=60))
    berth.command("a")
    berth.wait(40)  # it takes that long to load
    berth.settle()
    berth.wait(59)
    assert berth.log == ["start a"]
    berth.wait(1)
    assert berth.log == ["start a", "stop a"]
    berth.settle()
    berth.wait(1000)
    assert berth.log == ["start a", "stop a"]


def test_a_load_that_fails_is_shown_and_not_tried_again() -> None:
    berth = Host(model("a"))
    berth.command("a")
    berth.loads.failed(berth.starting.pop(), "bad file")
    berth.decide()
    berth.wait(1000)
    assert berth.log == ["start a"]
    assert berth.phases() == {}
    assert berth.state().failed == {"a": "bad file"}
    assert berth.command("a")
    berth.settle()
    assert berth.state().failed == {}


@pytest.mark.parametrize("status", [AWAY, NO_LIST, replace(NO_LIST, refuses=True)])
def test_it_waits_while_its_engine_can_load_nothing(status: EngineStatus) -> None:
    berth = attached(pooled("a"))
    engine_is(berth, status)
    berth.command("a")
    request = berth.ask("a")
    assert isinstance(berth.refused.get(request), CannotLoadNow) == status.refuses
    berth.wait(1000)
    load = berth.load("a")
    assert (load.phase, load.by_command) == (Phase.WAITING, True)
    assert load.waits_for == status.away or load.waits_for == status.blocked
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.phases() == {"a": "loaded"}


# --- What keeps it going, and what ends it ---


def waiting_for_room(*others: Resolved) -> Host:
    """`b` waits by command, while `a` is busy."""
    berth = Host(model("a"), model("b"), *others)
    berth.ask("a")
    berth.settle()
    assert berth.command("b")
    assert berth.phases() == {"a": "loaded", "b": "waiting"}
    return berth


def test_a_command_keeps_a_load_going_whose_request_leaves() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    request = berth.ask("b")
    assert not berth.load("b").by_command
    assert not berth.command("b")
    assert berth.load("b").by_command
    berth.finish(request)
    assert berth.phases()["b"] == "waiting"
    berth.finish(running)
    berth.settle()
    assert berth.phases() == {"b": "loaded"}
    assert not berth.load("b").by_command


def test_cancel_drops_a_load_that_waits_for_nobody_else() -> None:
    berth = waiting_for_room()
    berth.wait(40)
    assert berth.load("a").draining == "room"
    load_id = berth.load("b").id
    berth.cancel("b")
    assert berth.phases() == {"a": "loaded"}
    assert berth.load("a").draining is None
    berth.finish(*berth.placed)
    berth.settle()
    assert berth.log == ["start a"]
    with pytest.raises(NotPossible):
        berth.loads.cancel(load_id)


def test_cancel_takes_back_the_commands_of_all_names_of_the_load() -> None:
    berth = waiting_for_room(model("work", alias="b"))
    assert not berth.command("work")
    berth.cancel("b")
    assert "b" not in berth.phases()


def test_cancel_leaves_a_load_that_a_request_waits_for() -> None:
    berth = waiting_for_room()
    request = berth.ask("b")
    berth.cancel("b")
    load = berth.load("b")
    assert (load.phase, load.by_command, load.queued) == (Phase.WAITING, False, 1)
    with pytest.raises(NotPossible, match="nothing was asked"):
        berth.loads.cancel(load.id)
    berth.finish(*berth.placed)
    berth.settle()
    assert request in berth.placed


def test_cancel_leaves_a_load_that_a_resident_mark_wants() -> None:
    berth = attached(pooled("r"))
    engine_is(berth, AWAY)
    berth.command("r")
    berth.rename(pooled("r", resident=True))
    assert berth.load("r").by_command
    berth.cancel("r")
    load = berth.load("r")
    assert (load.phase, load.by_command) == (Phase.WAITING, False)
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.phases() == {"r": "loaded"}


def test_a_resident_mark_that_goes_leaves_the_command() -> None:
    berth = attached()
    engine_is(berth, AWAY)
    berth.rename(pooled("r", resident=True), pooled("s", 1, resident=True))
    assert berth.phases() == {"r": "waiting", "s": "waiting"}
    assert not berth.command("r")
    berth.rename(pooled("r"), pooled("s", 1))
    assert berth.phases() == {"r": "waiting"}
    assert berth.load("r").by_command


def test_a_resident_model_that_was_unloaded_by_hand_is_as_before_after_a_cancel() -> None:
    berth = Host(model("r", resident=True))
    berth.settle()
    berth.loads.unload(berth.load("r").id)
    berth.decide()
    berth.command("r")  # it waits until the old one is gone
    [_, new] = berth.state().loads
    berth.loads.cancel(new.id)
    berth.decide()
    berth.settle()
    berth.wait(1000)
    assert berth.phases() == {}


def test_a_reload_by_hand_is_not_taken_back_as_a_command() -> None:
    berth = Host(model("a"))
    berth.serve("a")
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    [_, new] = berth.state().loads
    assert (new.phase, new.by_command) == (Phase.WAITING, False)
    with pytest.raises(NotPossible):
        berth.loads.cancel(new.id)
    berth.command("a")
    berth.loads.cancel(new.id)
    berth.decide()
    berth.settle()
    assert berth.phases() == {"a": "loaded"}


def test_a_load_that_is_loading_or_loaded_cannot_be_taken_back() -> None:
    berth = Host(model("a"))
    berth.command("a")
    load = berth.load("a")
    assert (load.phase, load.by_command) == (Phase.LOADING, False)
    with pytest.raises(NotPossible, match="loading already"):
        berth.loads.cancel(load.id)
    berth.settle()
    with pytest.raises(NotPossible, match="nothing was asked"):
        berth.loads.cancel(load.id)
    assert berth.phases() == {"a": "loaded"}


def test_deleting_the_name_ends_its_command() -> None:
    berth = waiting_for_room()
    berth.rename(model("a"))
    assert berth.phases() == {"a": "loaded"}
    berth.rename(model("a"), model("b"))  # and it does not come back with the name
    berth.wait(1000)
    assert berth.phases() == {"a": "loaded"}


def test_a_name_that_moves_ends_its_command() -> None:
    berth = Host(model("a"), model("b"), model("c"), model("work", alias="b"))
    berth.ask("a")
    berth.settle()
    berth.command("work")
    berth.rename(model("a"), model("b"), model("c"), model("work", alias="c"))
    assert berth.phases() == {"a": "loaded"}


def test_only_the_name_of_the_command_counts() -> None:
    """The alias shares the load, and nobody has asked for it."""
    berth = waiting_for_room(model("work", alias="b"))
    berth.command("work")
    berth.rename(model("a"), model("work", alias="b"))
    assert berth.load("b").by_command  # `work` still wants it
    berth.rename(model("a"), model("b"))
    assert berth.phases() == {"a": "loaded"}


def test_a_request_that_waits_outlives_the_name_and_its_command() -> None:
    berth = waiting_for_room()
    request = berth.ask("b")
    berth.rename(model("a"))
    assert not berth.load("b").by_command
    berth.finish(*berth.placed)
    berth.settle()
    assert request in berth.placed


def test_a_load_that_has_started_goes_on_without_its_name() -> None:
    berth = Host(model("a"), model("b", 3))
    berth.command("b")
    berth.rename(model("a"))
    berth.settle()
    assert berth.phases() == {"b": "loaded"}


# --- With the catalog ---


def test_the_files_are_prepared_and_nothing_goes_before_that() -> None:
    berth = with_catalog(listed("a"), listed("b"))
    berth.serve_prepared("a")
    berth.command("b")
    berth.wait(300)
    assert berth.phases() == {"a": "loaded", "b": "preparing"}
    berth.is_prepared("b")
    berth.settle()
    assert berth.phases() == {"b": "loaded"}


def test_a_command_goes_on_preparing_when_the_request_leaves() -> None:
    berth = with_catalog(listed("a"))
    request = berth.ask("a")
    berth.command("a")
    berth.wait(120)
    assert isinstance(berth.refused[request], HoldExpired)
    berth.wait(10_000)
    assert berth.log == ["prepare a"]
    berth.is_prepared("a")
    berth.settle()
    assert berth.phases() == {"a": "loaded"}


def test_cancel_and_deleting_the_name_while_files_are_prepared() -> None:
    berth = with_catalog(listed("a"), listed("r", 1, resident=True), listed("b"))
    berth.command("a")
    berth.cancel("a")
    assert berth.log[-1] == "drop a"
    berth.command("b")
    berth.rename(listed("a"), listed("r", 1, resident=True))
    assert berth.log[-1] == "drop b"

    berth.command("r")
    berth.cancel("r")
    request = berth.ask("a")
    berth.command("a")
    berth.cancel("a")
    assert berth.phases() == {"r": "preparing", "a": "preparing"}
    berth.finish(request)
    assert berth.phases() == {"r": "preparing"}


def test_a_refusal_ends_the_command() -> None:
    berth = with_catalog(listed("a"))
    berth.command("a")
    berth.loads.refused(berth.preparing.pop("a"), "it is retired")
    berth.decide()
    berth.wait(1000)
    assert berth.log == ["prepare a"]
    assert berth.phases() == {}
    assert berth.state().failed == {"a": "it is retired"}


# --- How long it took ---


def test_the_times_of_a_load_without_a_wait() -> None:
    berth = Host(model("a"))
    berth.wait(100)
    berth.command("a")
    assert berth.load("a").times == Times(None, 0, 0)
    berth.wait(2.5)
    assert berth.load("a").times == Times(None, 0, 2.5)
    berth.wait(1.25)
    berth.settle()
    assert berth.load("a").times == Times(None, 0, 3.75)
    berth.wait(500)
    berth.finish(berth.ask("a"))
    assert berth.load("a").times == Times(None, 0, 3.75)
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.wait(3)
    assert berth.load("a").phase is Phase.UNLOADING
    assert berth.load("a").times == Times(None, 0, 3.75)


@pytest.mark.parametrize("by", ["request", "command", "resident"])
def test_the_times_with_a_copy_and_a_wait_for_room(by: str) -> None:
    berth = with_catalog(listed("a"))
    running = berth.serve_prepared("a", finish=False)
    begun = berth.now
    berth.rename(listed("a"), listed("b", resident=by == "resident"))
    if by == "request":
        berth.ask("b")
    elif by == "command":
        berth.command("b")
    berth.wait(7)
    assert berth.load("b").times == Times(7, None, None)
    berth.wait(13)
    berth.is_prepared("b")
    assert berth.load("b").times == Times(20, 0, None)
    berth.wait(4)
    berth.finish(running)
    berth.wait(1)  # the other one is idle now, and is being unloaded
    assert berth.load("b").times == Times(20, 5, None)
    berth.loads.stopped(berth.stopping.pop())
    berth.decide()
    berth.wait(9)
    assert berth.load("b").times == Times(20, 5, 9)
    berth.settle()
    berth.wait(50)
    assert berth.load("b").times == Times(20, 5, 9)
    assert berth.now == begun + 84


def test_going_back_to_preparing_and_waiting_adds_up() -> None:
    berth = with_catalog(listed("a"), listed("b"))
    running = berth.serve_prepared("a", finish=False)
    berth.command("b")
    berth.wait(2)
    berth.is_prepared("b")
    berth.wait(3)
    berth.rename(listed("a"), listed("b", 7, revision="r2"))
    assert berth.phases()["b"] == "preparing"
    berth.wait(10)
    assert berth.load("b").times == Times(12, 3, None)
    berth.is_prepared("b")
    berth.wait(5)
    assert berth.load("b").times == Times(12, 8, None)
    berth.finish(running)
    berth.settle()
    assert berth.load("b").times == Times(12, 8, 0)


def test_only_the_last_start_counts_and_the_command_outlives_the_first() -> None:
    berth = pool_with(on_omlx("a"), on_omlx("new"))
    running = berth.serve_prepared("a", finish=False)
    request = berth.ask("new")
    berth.is_prepared("new")
    assert not berth.command("new")  # while it is loading
    berth.finish(request)
    berth.wait(6)
    assert berth.load("new").times == Times(0, 0, 6)
    start_needs_empty(berth, "new")
    load = berth.load("new")
    assert (load.phase, load.by_command) == (Phase.WAITING, True)
    assert load.times == Times(0, 0, None)
    berth.wait(2)
    berth.finish(running)
    berth.settle()  # the other one goes
    assert berth.load("new").times == Times(0, 2, 0)
    assert berth.log[-2:] == ["stop a", "start new"]


# --- Anything in any order ---


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("source", ["local", "catalog"])
def test_random_commands(seed: int, source: str) -> None:
    """A load that is not started is there exactly while something needs it, one name has never two
    that are not being unloaded, and in the end every command has been carried out or is over."""
    chance = random.Random(seed)
    from_catalog = source == "catalog"
    make = listed if from_catalog else model
    models = [make("a", 6), make("b", 5), make("work", 5, alias="b"), make("c", 9)]
    models.append(make("r", 1, resident=True))
    berth = with_catalog(*models) if from_catalog else Host(*models)
    wanted: set[str] = set()
    """Names with a command that is not over, by what is documented."""
    there = models

    def settle_one() -> None:
        if berth.preparing and chance.random() < 0.5:
            berth.is_prepared(chance.choice(list(berth.preparing)))
        elif berth.stopping and chance.random() < 0.5:
            berth.loads.stopped(berth.stopping.pop(0))
            berth.decide()
        elif berth.starting:
            load = berth.starting.pop(0)
            if chance.random() < 0.2:
                berth.loads.failed(load, "it did not start")
            else:
                berth.loads.ready(load, berth.now)
            berth.decide()

    def check() -> None:
        loads = berth.state().loads
        for name in (one.name for one in there):
            assert sum(name in one.names and one.phase is not Phase.UNLOADING for one in loads) <= 1
        for one in loads:
            if one.phase in NOT_IN_MEMORY:
                assert one.by_command == bool(wanted & set(one.names))
                assert one.by_command or one.queued or one.resident
            else:
                assert not one.by_command
                wanted.difference_update(one.names if one.phase is not Phase.UNLOADING else ())
        by_name = {name for one in loads for name in one.names if one.phase in NOT_IN_MEMORY}
        assert wanted <= by_name | set(berth.state().failed)

    for _ in range(300):
        berth.wait(chance.choice([0, 1, 5, 31]))
        what = chance.random()
        if what < 0.2:
            name = chance.choice(there).name
            berth.command(name)
            wanted.add(name)
        elif what < 0.35:
            berth.ask(chance.choice(there).name)
        elif what < 0.45:
            by_command = [one for one in berth.state().loads if one.by_command]
            if by_command:
                one = chance.choice(by_command)
                berth.loads.cancel(one.id)
                berth.decide()
                wanted.difference_update(one.names)
        elif what < 0.5:
            there = [one for one in models if one.name != "work" or chance.random() < 0.5]
            berth.rename(*there)
            wanted &= {one.name for one in there}
        elif what < 0.7:
            berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        else:
            settle_one()
        check()
        wanted -= set(berth.state().failed) - {
            name for one in berth.state().loads for name in one.names
        }

    for _ in range(20):
        for alias in list(berth.preparing):
            berth.is_prepared(alias)
        berth.settle()
        berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        berth.wait(35)
    assert not [one for one in berth.state().loads if one.phase is not Phase.LOADED]


# --- Carried out ---


@on_fake_clock
async def test_it_is_carried_out_without_a_client(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, "berth")
    launcher = FakeLauncher()
    async with running(launcher, model("a", idle_unload_s=60), model("b")) as runner:
        client = asyncio.create_task(ask(runner, "a", 200))
        await asyncio.sleep(10)
        load_id, is_new = runner.load("b")
        assert is_new
        assert runner.load("b") == (load_id, False)
        await asyncio.sleep(180)
        [_, waits] = runner.state().loads
        assert (waits.phase, waits.id) == (Phase.WAITING, load_id)
        await client
        await asyncio.sleep(1 + 5 + 0.1)  # the one is unloaded, the other starts
        [load] = runner.state().loads
        assert (load.phase, load.id) == (Phase.LOADED, load_id)
        # The answer began after 5 s and took 200, and unloading takes 1.
        assert load.times == Times(None, pytest.approx(196), pytest.approx(5))
        assert "is ready after 5.0 s" in caplog.text
        assert f"load {load_id[:8]}, b on llama is asked for by hand" in caplog.text


@on_fake_clock
async def test_cancel_ends_the_question_to_the_catalog() -> None:
    class Copies:
        asked = 0

        async def prepare(self, load: Resolved, request_id: str) -> Any:
            self.asked += 1
            await asyncio.sleep(1_000)

        async def refresh(self) -> None:
            raise AssertionError

    source = Copies()
    launcher = FakeLauncher()
    config = catalog_host()
    async with LoadRunner(config, named(listed("a")), {}, launcher, source) as runner:
        load_id, _ = runner.load("a")
        client = asyncio.create_task(ask(runner, "a"))
        await asyncio.sleep(10)
        await leave(client)
        [load] = runner.state().loads
        assert (load.phase, load.times) == (Phase.PREPARING, Times(10, None, None))
        assert source.asked == 1
        runner.cancel(load_id)
        await asyncio.sleep(1)
        assert runner.state().loads == []
        assert runner._preparing == {}


@on_fake_clock
async def test_nothing_new_is_loaded_while_berth_stops() -> None:
    launcher = FakeLauncher()
    async with running(launcher, model("a")) as runner:
        runner.refuse_waiting()
        with pytest.raises(ShuttingDown):
            runner.load("a")
    assert launcher.instances == []


# --- Over HTTP ---


async def command(berth: Door, name: str, headers: dict[str, str] = OPERATOR) -> Answer:
    return await berth.call("POST", LOADS, json.dumps({"model": name}).encode(), headers)


async def until_loaded(berth: Door, load_id: str, seconds: float = 10) -> dict[str, Any]:
    async with asyncio.timeout(seconds):
        while True:
            state = await berth.state()
            [load] = [load for load in state["loads"] if load["id"] == load_id] or [None]
            assert load is not None, state["failed"]
            if load["phase"] == "loaded":
                return load
            await asyncio.sleep(0.02)


@run_async
async def test_what_the_command_answers(files: Files) -> None:
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        first = await command(berth, "coding")
        assert first.status == 202
        assert first.data["names"] == ["coder", "coding"]
        assert first.data["phase"] == "loading"
        again = await command(berth, "coder")
        assert (again.status, again.data["id"]) == (200, first.data["id"])
        load = await until_loaded(berth, first.data["id"])
        assert (load["in_flight"], load["queued"], load["last_request_at"]) == (0, 0, None)
        assert load["by_command"] is False
        assert load["times"]["preparing_s"] is None
        assert 0 <= load["times"]["waiting_s"] < 1
        assert 0.02 < load["times"]["loading_s"] < 5
        assert load["times"]["loading_s"] % 1

        loaded = await command(berth, "coding")
        assert loaded.status == 200
        [shown] = (await berth.state())["loads"]
        left = [one.pop("unloads_in_s") for one in (load, loaded.data, shown)]
        assert 900 >= left[0] >= left[1] >= left[2] > 890
        assert loaded.data == shown == load
        assert len(berth.launcher.instances) == 1
        assert engine.received == []

        # In state it has the form it has in the answer, and an answer that is given stays given.
        assert (await berth.chat()).status == 200
        [served] = (await berth.state())["loads"]
        assert served["id"] == load["id"]
        assert served["times"] == load["times"]


@run_async
async def test_a_command_is_refused_as_a_request_is(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "gone"}
    files.add_file("large.gguf", 9_000_000)
    files.store["models"]["large"] = {
        "format": "gguf",
        "files": {"model": files.path("large.gguf")},
    }
    async with door(files, FakeEngine(echo)) as berth:
        for name, expected in (
            ("nothing", (404, "model_not_found")),
            ("broken", (503, "model_unavailable")),
            ("large", (503, "model_unavailable")),
        ):
            by_command, by_request = await command(berth, name), await berth.chat(name)
            assert by_command.error == expected
            assert by_command.data == by_request.data
            assert "Retry-After" not in by_command.headers
        assert (await berth.state())["loads"] == []


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"coding",
        b"[]",
        b"{}",
        b'{"model": ""}',
        b'{"model": 5}',
        b'{"model": ["coding"]}',
        b'{"model": "coding", "wait": true}',
        b'{"model": "coding", "model": "coder"}',
        b"\xff",
    ],
)
@run_async
async def test_a_wrong_body(files: Files, body: bytes) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        answer = await berth.call("POST", LOADS, body, OPERATOR)
        assert (answer.status, answer.data["error"]["code"]) == (400, "invalid_body")
        assert answer.data["reasons"]
        assert (await berth.state())["loads"] == []


@run_async
async def test_only_the_operator_loads(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for headers in (USER, {}):
            refused_here = await command(berth, "coding", headers)
            elsewhere = await berth.call("GET", "/api/v1/entries", headers=headers)
            assert refused_here.error == elsewhere.error == (401, "invalid_api_key")
            assert refused_here.data == elsewhere.data
        assert (await berth.state())["loads"] == []


@run_async
async def test_cancel_over_http(files: Files) -> None:
    files.host["memory"]["budget_gb"] = 0.006  # room for one beside the pool of oMLX
    files.add_file("second.gguf", 1_000_000)
    files.store["models"]["second"] = {
        "format": "gguf",
        "files": {"model": files.path("second.gguf")},
    }
    engine = FakeEngine(lambda engine, writer: engine.go_on.wait())
    async with door(files, engine) as berth:
        chat = asyncio.create_task(berth.chat())
        async with asyncio.timeout(5):
            await engine.got_request.wait()
        waits = await command(berth, "second")
        assert (waits.status, waits.data["phase"], waits.data["by_command"]) == (
            202,
            "waiting",
            True,
        )
        assert waits.data["waits_for"] == "the model is waiting for room in memory"
        cancel = f"{LOADS}/{waits.data['id']}/cancel"

        queued = asyncio.create_task(berth.chat("second"))
        async with asyncio.timeout(5):
            while (await berth.state())["loads"][1]["queued"] != 1:
                await asyncio.sleep(0.01)
        goes_on = await berth.call("POST", cancel, headers=OPERATOR)
        assert (goes_on.status, goes_on.data["by_command"]) == (202, False)
        again = await berth.call("POST", cancel, headers=OPERATOR)
        assert again.error == (409, "not_possible")

        assert (await command(berth, "second")).status == 200
        queued.cancel()
        async with asyncio.timeout(5):
            while (await berth.state())["loads"][1]["queued"]:
                await asyncio.sleep(0.01)
        dropped = await berth.call("POST", cancel, headers=OPERATOR)
        assert (dropped.status, dropped.data["id"]) == (200, waits.data["id"])
        assert [load["alias"] for load in (await berth.state())["loads"]] == ["coder"]
        gone = await berth.call("POST", cancel, headers=OPERATOR)
        assert gone.error == (404, "load_not_found")

        [load] = (await berth.state())["loads"]
        loaded = await berth.call("POST", f"{LOADS}/{load['id']}/cancel", headers=OPERATOR)
        assert loaded.error == (409, "not_possible")
        chat.cancel()


@run_async
async def test_what_the_log_says_of_a_command(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, "berth")
    files.store["workloads"]["broken"] = {"alias": "gone"}
    async with door(files, FakeEngine(echo)) as berth:
        load = (await command(berth, "coding")).data
        await until_loaded(berth, load["id"])
        await command(berth, "broken")
        await command(berth, "PRIVATE")
        await berth.call("POST", LOADS, b'{"model": "coding", "PRIVATE": "PRIVATE"}', OPERATOR)
        berth.loads.refuse_waiting()
        assert (await command(berth, "PRIVATE")).error == (503, "shutting_down")
    assert "answered: POST /api/v1/loads for coding, 202" in caplog.text
    [line] = [one for one in caplog.messages if "for broken" in one]
    assert "503 model_unavailable" in line
    assert "there is no registered model with the alias gone" in line
    assert "404 model_not_found" in caplog.text
    assert "400 invalid_body" in caplog.text
    assert "PRIVATE" not in caplog.text


# --- Every kind of engine ---


async def requests_seen(berth: Door, omlx: FakeOmlx, load: dict[str, Any]) -> int:
    """How many requests to answer the engine of this load has had, from anybody."""
    if load["engine"] == "omlx":
        return len(omlx.received)
    return (await get_from(berth.loads._instances[load["id"]].url + "/seen"))["requests"]


async def answered(berth: Door, name: str) -> None:
    """A request, whose answer has the form the fake engine gives it."""
    url = f"http://127.0.0.1:{berth.port}{CHAT}"
    async with berth.session.post(url, json={"model": name}, headers=USER) as answer:
        assert answer.status == 200, await answer.text()
        await answer.read()


@pytest.mark.parametrize("by", ["workload", "alias"])
@run_async
async def test_a_load_on_each_engine_sends_it_no_request(
    files: Files,
    engines: FakeOmlx,  # noqa: F811
    by: str,
) -> None:
    files.store["workloads"]["third"] = {"alias": "other"}
    names = {"workload": ("coding", "chat", "third"), "alias": ("coder", "small", "other")}[by]
    engines.load_s = 0.1
    async with engines.running(), berth_with(files, engines) as berth:
        begun = [await command(berth, name) for name in names]
        assert [answer.status for answer in begun] == [202] * 3
        loads = [await until_loaded(berth, answer.data["id"]) for answer in begun]
        assert [load["engine"] for load in loads] == ["llama", "quick", "omlx"]
        for name, load in zip(names, loads, strict=True):
            assert await requests_seen(berth, engines, load) == 0
            # The fakes that are processes say they are ready 0.4 s after they have started. The
            # clock of Windows goes in steps of 16 ms, so a wait can look shorter by one of them.
            assert load["times"]["loading_s"] >= (0.08 if load["engine"] == "omlx" else 0.4)
            assert (load["times"]["preparing_s"], load["last_request_at"]) == (None, None)

            await answered(berth, name)
            assert await requests_seen(berth, engines, load) == 1
        assert {load["id"] for load in (await berth.state())["loads"]} == {
            load["id"] for load in loads
        }


# --- The catalog, over HTTP ---


@run_async
async def test_a_command_with_the_catalog(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    """A copy, a load, and what the catalog reads and may release meanwhile."""
    catalog.artifacts["coder"].on_tier = False
    catalog.retry_after_s = 1
    async with stack:
        berth = await start_with_catalog(stack, files, catalog)
        begun = await command(berth, "coding")
        assert (begun.status, begun.data["phase"]) == (202, "preparing")
        assert begun.data["by_command"] is True
        async with asyncio.timeout(5):
            while not catalog.prepared():
                await asyncio.sleep(0.01)
        shown = await state_for_catalog(berth)
        assert (shown["loading"], shown["loaded"]) == ([], [])  # Berth has no path yet
        catalog.artifacts["coder"].on_tier = True

        load = await until_loaded(berth, begun.data["id"])
        assert load["times"]["preparing_s"] >= 0.9  # it asks again after a second
        assert load["times"]["loading_s"] < load["times"]["preparing_s"]
        shown = await state_for_catalog(berth)
        [there] = shown["loaded"]
        assert (there["id"], there["alias"], there["last_request_at"]) == (
            load["id"],
            "coder",
            None,
        )
        assert shown["requests"]["counts"] == []
        assert await release(berth, "coder") == RELEASED


@run_async
async def test_a_load_that_waits_by_command_is_not_released(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    files.host["memory"]["budget_gb"] = 0.006
    catalog.put("second", "coder.gguf")
    async with stack:
        berth = await start_with_catalog(stack, files, catalog)
        async with berth.loads.place("coding"):
            begun = await command(berth, "second")
            await berth.until_loads_are("loaded", "waiting")
            [waits] = (await state_for_catalog(berth))["loading"]
            assert waits["id"] == begun.data["id"]
            assert await release(berth, "second") == refused("second is loading")


@run_async
async def test_a_refusal_of_the_catalog_is_shown_as_failed(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    catalog.artifacts["coder"].on_tier = False
    catalog.artifacts["coder"].refusal = "coder is retired"
    async with stack:
        berth = await start_with_catalog(stack, files, catalog)
        assert (await command(berth, "coding")).status == 202
        async with asyncio.timeout(5):
            while not (await berth.state())["failed"]:
                await asyncio.sleep(0.01)
        state = await berth.state()
        assert state["loads"] == []
        assert "coder is retired" in state["failed"]["coding"]
        assert state["failed_at"].keys() == state["failed"].keys()
        assert catalog.prepared() == ["prepare coder None"]
