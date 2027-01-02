"""Names that differ only in request settings, in one load: the decisions alone, as in `test_loads`,
whose `Host` checks at each request that it gets exactly the options its name had when it came."""

import contextlib
import random
from typing import Any

import pytest
from scheduling import GB, catalog_host, host, listed, model
from test_loads import AWAY, NO_LIST, NOON, Host, attached, engine_is, pooled

from berth.instance import EngineStatus
from berth.loads import NOT_IN_MEMORY, HoldExpired, Load, NotPossible, Phase, Rejected
from berth.resolve import Resolved

NO_PROFILES = EngineStatus(no_profiles=True)
COLD, HOT = (("temperature", 0),), (("temperature", 1.5),)
THINKS = (("chat-template-kwargs", '{"a": 1}'), ("enable-thinking", True))


def named_so(name: str, *options: tuple[str, Any], **more: Any) -> Resolved:
    return pooled(name, **{"alias": "a", "options": tuple(sorted(options))} | more)


@pytest.fixture
def berth() -> Host:
    """`a` without options, and three names for it that differ in request settings."""
    names = [pooled("a"), named_so("cold", *COLD), named_so("hot", *HOT)]
    return attached(*names, named_so("thinks", *THINKS))


def settings_used(berth: Host) -> list[dict[str, Any]]:
    """Those that each request was given on top of what the model was loaded with, in order."""
    used = []
    for request in berth.placed:
        name = berth.names[request]
        used.append({} if name is None else dict(berth.profiles[int(name)][1]))
    return used


def test_names_with_other_request_settings_share_a_load_and_get_their_own(berth: Host) -> None:
    for name in ("cold", "hot", "a", "thinks", "cold"):
        berth.serve(name)
    assert berth.log == ["start a"]
    assert settings_used(berth) == [dict(COLD), dict(HOT), {}, dict(THINKS), dict(COLD)]
    assert len(berth.profiles) == 3  # it is asked once for each
    [load] = berth.state().loads
    assert load.names == ["a", "cold", "hot", "thinks"]
    given = berth.loads.find(load.id).given  # type: ignore[union-attr]
    assert given.profile.options == ()


def test_they_run_at_the_same_time_up_to_the_highest_parallel() -> None:
    berth = attached(named_so("cold", *COLD, parallel=2), named_so("hot", *HOT))
    berth.serve("cold")
    berth.serve("hot")
    asked = [berth.ask(name) for name in ("hot", "cold", "hot")]
    assert berth.placed[2:] == asked[:2]
    berth.finish(asked[0])
    assert berth.placed[2:] == asked
    assert berth.log == ["start a"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ((*COLD, ("turboquant-kv-enabled", True)), HOT),
        ((("no-such-option", 1),), ()),
        ((("max-context-window", 1000),), ()),
        ((("gpu-power-limit-w", 50),), ()),
        ((("max-tool-result-tokens", 0),), ()),
        ((("thinking-budget-tokens", 0),), ()),
        ((("guided-grammar", " "),), ()),
    ],
)
def test_any_other_option_needs_a_load_of_its_own(first: Any, second: Any) -> None:
    berth = attached(named_so("first", *first), named_so("second", *second))
    for name in ("first", "second", "first"):
        berth.serve(name)
    assert berth.log == ["start a", "stop a"] * 2 + ["start a"]


@pytest.mark.parametrize("more", [{"draft": "d"}, {"task": "embeddings"}])
def test_with_a_draft_or_another_task_each_option_needs_a_load_of_its_own(more: Any) -> None:
    berth = attached(named_so("cold", *COLD, **more), named_so("hot", *HOT, **more))
    berth.serve("cold")
    berth.serve("hot")
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.profiles == []


def test_values_that_python_takes_for_equal_are_other_settings() -> None:
    berth = attached(named_so("one", ("top-k", 1)), named_so("yes", ("top-k", True)))
    berth.serve("one")
    berth.serve("yes")
    assert len(berth.profiles) == 2


def test_on_another_engine_nothing_changes() -> None:
    berth = Host(model("cold", options=COLD), model("hot", alias="cold", options=HOT))
    berth.serve("cold")
    berth.serve("hot")
    assert berth.log == ["start cold", "stop cold", "start cold"]


# --- Until the engine has the profile ---


def test_a_request_that_waits_for_its_profile_keeps_its_place() -> None:
    """One behind it passes only while that leaves a place free for it."""
    berth = attached(named_so("cold", *COLD, parallel=3), pooled("a"))
    berth.serve("a")
    berth.answers_profiles = False
    waiting = [berth.ask("cold"), berth.ask("cold")]
    passes, waits_too = berth.ask("a"), berth.ask("a")
    assert berth.placed[1:] == [passes]
    assert len(berth.profiles) == 1  # one question for both
    berth.keep(0)
    assert berth.placed[2:] == waiting
    berth.finish(passes)
    assert berth.placed[4:] == [waits_too]


def test_with_one_request_at_a_time_nobody_passes(berth: Host) -> None:
    berth.answers_profiles = False
    first = berth.ask("cold")
    berth.wait(5)
    second = berth.ask("a")
    berth.settle()
    assert berth.placed == []
    berth.keep(0)
    assert berth.placed == [first]
    berth.finish(first)
    assert berth.placed == [first, second]


def test_a_model_is_not_unloaded_under_a_request_that_waits_for_its_profile() -> None:
    names = [named_so("cold", *COLD, idle_unload_s=20), pooled("a", idle_unload_s=20)]
    berth = attached(*names, pooled("b", 6), pool_gb=8)
    berth.serve("a")
    berth.answers_profiles = False
    berth.ask("cold")
    berth.ask("b")
    berth.wait(100)  # also longer than an idle model stays, and than until a drain
    assert berth.log == ["start a"]
    berth.keep(0)
    [_, running] = berth.placed
    berth.finish(running)
    assert berth.log == ["start a", "stop a"]


def test_a_hold_that_ends_before_there_is_a_profile_says_so(berth: Host) -> None:
    berth.answers_profiles = False
    requests = [berth.ask("cold"), berth.ask("a")]
    berth.settle()
    berth.wait(120)
    for request in requests:
        assert isinstance(berth.refused[request], HoldExpired)
        assert "has not taken the settings for this request, or for one before it, yet" in str(
            berth.refused[request]
        )


def test_the_catalog_gets_no_files_that_a_waiting_request_needs() -> None:
    names = [listed(name, 5, alias="a", engine="omlx", options=o) for name, o in (("cold", COLD),)]
    berth = Host(*names, config=catalog_host(20, pool_gb=8))
    berth.answers_profiles = False
    request = berth.ask("cold")
    berth.is_prepared("a")
    berth.settle()
    with pytest.raises(NotPossible, match="a has a request in flight"):
        berth.loads.release("a", berth.now)
    berth.keep(0)
    berth.finish(request)
    assert berth.loads.release("a", berth.now)


def test_a_profile_that_was_right_is_not_used_once_it_is_not(berth: Host) -> None:
    berth.serve("cold")
    berth.answers_profiles = False
    engine_is(berth, EngineStatus())  # it was changed or deleted by hand
    berth.ask("cold")
    assert len(berth.placed) == 1
    berth.keep(1)
    assert len(berth.placed) == 2
    assert berth.log == ["start a"]


def test_after_the_engine_was_away_it_is_asked_again(berth: Host) -> None:
    berth.serve("cold")
    engine_is(berth, AWAY)
    request = berth.ask("cold")
    assert request not in berth.placed
    engine_is(berth, EngineStatus())
    assert request in berth.placed
    assert len(berth.profiles) == 2


# --- Edits ---


def test_an_edit_reaches_new_requests_and_no_others(berth: Host) -> None:
    running, queued = berth.ask("cold"), berth.ask("cold")
    berth.settle()
    berth.rename(pooled("a"), named_so("cold", ("temperature", 0.3)))
    berth.finish(running)
    berth.finish(queued)
    berth.serve("cold")
    assert settings_used(berth) == [dict(COLD), dict(COLD), {"temperature": 0.3}]
    assert berth.log == ["start a"]


def test_a_name_that_comes_to_a_loaded_model_uses_it(berth: Host) -> None:
    berth.serve("a")
    berth.rename(pooled("a"), named_so("new", ("top-k", 5)))
    berth.serve("new")
    assert berth.log == ["start a"]
    assert settings_used(berth) == [{}, {"top-k": 5}]


def test_an_edit_of_a_load_option_too_needs_another_load(berth: Host) -> None:
    berth.serve("cold")
    berth.rename(pooled("a"), named_so("cold", *COLD, ("mtp-enabled", True)))
    berth.serve("cold")
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.names[berth.placed[-1]] is not None  # and the temperature is no load setting


def test_what_is_in_use_are_the_names_and_the_requests_that_are_not_over(berth: Host) -> None:
    running, waiting = berth.ask("cold"), berth.ask("hot")
    berth.settle()
    berth.rename(pooled("a"), pooled("b"), model("other"))

    def used() -> list[str]:
        return [one.name for one in berth.loads.in_use("omlx")]

    assert used() == ["a", "b", "hot", "cold"]
    berth.finish(running)
    assert used() == ["a", "b", "hot"]
    berth.finish(waiting)
    assert used() == ["a", "b"]


# --- When the engine can have no profiles ---


def test_without_profiles_the_names_take_turns(berth: Host) -> None:
    engine_is(berth, NO_PROFILES)
    for name in ("cold", "hot", "a"):
        berth.serve(name)
    assert berth.log == ["start a", "stop a"] * 2 + ["start a"]
    assert settings_used(berth) == [{}, {}, {}]  # each model was loaded with them
    assert berth.profiles == []
    engine_is(berth, EngineStatus())
    berth.serve("cold")
    assert berth.log[5:] == []  # `a` was loaded without any
    assert berth.state().loads[0].names == ["a", "cold", "hot", "thinks"]


def test_a_model_loaded_with_settings_of_one_name_is_not_used_for_the_others(berth: Host) -> None:
    engine_is(berth, NO_PROFILES)
    berth.serve("cold")
    engine_is(berth, EngineStatus())
    berth.serve("a")
    berth.serve("cold")
    assert berth.log == ["start a", "stop a", "start a"]
    assert settings_used(berth) == [{}, {}, dict(COLD)]


def test_settings_that_the_engine_refuses_concern_only_the_names_with_them(berth: Host) -> None:
    berth.refuses = {"enable-thinking"}
    berth.serve("cold")
    running, moved = berth.ask("a"), berth.ask("thinks")
    berth.settle()
    berth.wait(10)
    assert moved not in berth.placed
    berth.finish(running)
    berth.settle()
    assert moved in berth.placed
    assert berth.names[moved] is None
    assert berth.log == ["start a", "stop a", "start a"]
    berth.finish(moved)
    berth.serve("hot")
    berth.serve("a")
    assert berth.log[3:] == ["stop a", "start a"]
    assert len([one for one in berth.profiles if one[1] == THINKS]) == 1  # not asked again


def test_requests_that_wait_or_run_when_it_changes(berth: Host) -> None:
    running = berth.ask("cold")
    berth.settle()
    first, second = berth.ask("hot"), berth.ask("a")
    engine_is(berth, NO_PROFILES)
    berth.wait(29)
    assert berth.placed == [running]
    assert berth.state().loads[0].in_flight == 1  # it goes on, with its own settings
    berth.finish(running)
    berth.settle()
    # `a` has the load that is in memory, and `hot`, which came before, one of its own.
    assert first in berth.placed and second not in berth.placed
    berth.finish(first)
    berth.settle()
    assert second in berth.placed
    assert berth.refused == {}


def test_a_request_that_is_moved_keeps_its_hold(berth: Host) -> None:
    running = berth.ask("cold")
    berth.settle()
    berth.wait(100)
    waiting = berth.ask("hot")
    berth.wait(50)
    engine_is(berth, NO_PROFILES)
    berth.wait(69)
    assert waiting not in berth.refused
    berth.wait(1)
    assert isinstance(berth.refused[waiting], HoldExpired)
    assert running in berth.placed


def test_a_model_that_was_asked_for_by_hand_is_still_loaded() -> None:
    berth = attached(named_so("cold", *COLD), pooled("a"), pooled("b", 6), pool_gb=8)
    running = berth.ask("b")
    berth.settle()
    berth.command("cold")
    engine_is(berth, NO_PROFILES)
    berth.finish(running)
    berth.settle()
    [load] = [one for one in berth.state().loads if one.alias == "a"]
    assert (load.names, load.phase) == (["cold"], Phase.LOADED)
    engine_is(berth, EngineStatus())
    berth.serve("b")
    berth.settle()
    assert [one.alias for one in berth.state().loads] == ["b"]  # and only once


def test_a_reload_by_hand_is_not_lost() -> None:
    berth = attached(named_so("cold", *COLD), named_so("hot", *HOT))
    running = berth.ask("cold")
    berth.settle()
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    engine_is(berth, NO_PROFILES)
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.state().loads[0].names == ["cold"]


def test_a_request_that_is_moved_is_still_the_last_one() -> None:
    berth = attached(named_so("cold", *COLD), pooled("a"))
    running = berth.ask("a")
    berth.settle()
    moved = berth.ask("cold")
    engine_is(berth, NO_PROFILES)
    berth.finish(running)
    berth.settle()
    assert moved in berth.placed
    assert berth.state().loads[0].last_request_at == NOON


def test_a_load_for_a_request_whose_name_was_edited_is_as_big_as_the_shared_one() -> None:
    others = [pooled("a", 5, memory_gb=9), pooled("b", 6)]
    berth = attached(named_so("cold", *COLD), *others, pool_gb=10)
    berth.ask("b")
    berth.settle()
    berth.ask("cold")
    berth.rename(named_so("cold", ("temperature", 0.3)), *others)
    engine_is(berth, NO_PROFILES)
    [load] = [one for one in berth.state().loads if one.alias == "a"]
    assert (load.names, load.size) == ([], 9 * GB)


# --- What the engine can do changes, and nothing else ---


def flip(berth: Host, times: int = 3) -> None:
    """It can have no profiles, and then it can, and so on. Without them in the end."""
    for number in range(2 * times + 1):
        engine_is(berth, EngineStatus() if number % 2 else NO_PROFILES)
        berth.settle()


def test_it_loads_and_unloads_nothing_by_itself() -> None:
    """A resident model stays, also while it has the settings of no name, until those are needed."""
    names = [named_so("cold", *COLD, resident=True), pooled("a"), pooled("b", 3), pooled("c", 3)]
    berth = attached(*names, pool_gb=8)
    berth.settle()
    flip(berth)
    berth.serve("b")
    berth.serve("c")
    berth.wait(200)
    assert berth.log == ["start a", "start b", "stop b", "start c"]
    [load] = [one for one in berth.state().loads if one.alias == "a"]
    assert (load.names, load.resident) == ([], True)

    berth.serve("cold")
    assert berth.log[4:] == ["stop a", "start a"]
    assert berth.load("a").names == ["cold"]
    flip(berth)
    berth.serve("cold")
    berth.wait(5000)
    berth.settle()
    assert berth.log[6:] == ["stop c"]
    assert [one.resident for one in berth.state().loads] == [True]


def test_the_longest_idle_time_goes_on() -> None:
    names = [named_so("cold", *COLD, idle_unload_s=300), pooled("a", idle_unload_s=20)]
    berth = attached(*names)
    berth.serve("a")
    berth.wait(100)
    engine_is(berth, NO_PROFILES)
    berth.settle()
    assert berth.log == ["start a"]
    berth.wait(200)
    assert berth.log == ["start a", "stop a"]


def test_a_request_that_runs_in_a_resident_model_ends_before_that_is_replaced() -> None:
    berth = attached(named_so("cold", *COLD, resident=True), pooled("a"))
    berth.settle()
    running = berth.ask("a")
    engine_is(berth, NO_PROFILES)
    waiting = berth.ask("cold")
    berth.wait(40)
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]
    assert waiting in berth.placed


def test_a_resident_model_does_not_make_way_any_more_when_its_settings_are_right_again() -> None:
    berth = attached(named_so("cold", *COLD, resident=True), pooled("a"))
    berth.settle()
    running = berth.ask("a")
    engine_is(berth, NO_PROFILES)
    waiting = berth.ask("cold")
    berth.wait(40)  # it is drained by now
    engine_is(berth, EngineStatus())
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a"]
    assert waiting in berth.placed


def test_a_resident_model_that_was_unloaded_by_hand_stays_so() -> None:
    berth = attached(named_so("cold", *COLD, resident=True), pooled("a"))
    berth.settle()
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    flip(berth)
    assert berth.log == ["start a", "stop a"]
    berth.serve("cold")
    assert berth.log[2:] == ["start a"]


def test_a_resident_load_that_failed_is_not_tried_again() -> None:
    berth = attached(named_so("cold", *COLD, resident=True), pooled("a"))
    berth.loads.failed(berth.starting.pop(), "it broke")
    berth.decide()
    flip(berth)
    assert berth.log == ["start a"]
    assert berth.state().failed == {"cold": "it broke"}


def test_a_resident_model_that_still_waits_is_loaded_as_it_was_going_to_be() -> None:
    names = [pooled("b", 6), named_so("cold", *COLD), pooled("a")]
    berth = attached(*names, pool_gb=8)
    running = berth.ask("b")
    berth.settle()
    berth.rename(names[0], named_so("cold", *COLD, resident=True), names[2])
    assert berth.phases()["a"] is Phase.WAITING
    flip(berth)
    berth.finish(running)
    berth.settle()
    assert berth.load("a").names == ["cold"]


# --- A resident name, and others of its model ---


def test_settings_of_a_resident_name_that_are_refused_leave_the_model_to_the_others() -> None:
    names = [named_so("thinks", *THINKS, resident=True), pooled("a"), named_so("cold", *COLD)]
    berth = attached(*names)
    berth.refuses = {"enable-thinking"}
    berth.settle()
    refused = berth.ask("thinks")
    assert isinstance(berth.refused[refused], Rejected)
    [reason] = berth.state().rejected["thinks"]
    assert str(berth.refused[refused]) == reason
    assert "differ from those of a/cold, which is resident" in reason
    assert "cannot give single requests this chat-template-kwargs, enable-thinking" in reason
    berth.serve("a")
    berth.serve("cold")
    berth.wait(5000)
    assert berth.log == ["start a"]
    assert berth.state().loads[0].resident

    berth.refuses = set()
    engine_is(berth, EngineStatus())
    berth.serve("thinks")
    assert berth.log == ["start a"]


def test_when_the_settings_of_all_names_are_refused_the_resident_one_is_served() -> None:
    berth = attached(named_so("cold", *COLD, resident=True), named_so("hot", *HOT))
    berth.refuses = {"temperature"}
    berth.settle()
    for name in ("cold", "hot"):
        assert isinstance(berth.refused[berth.ask(name)], Rejected)
    assert berth.log == ["start a"]
    berth.serve("cold")
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.state().rejected.keys() == {"hot"}


def test_a_request_goes_by_what_it_was_given_and_not_by_its_name_now() -> None:
    resident = pooled("a", 5, resident=True)
    berth = attached(resident, pooled("work", 2, alias="b"), pooled("big", 3), pool_gb=8)
    berth.settle()
    engine_is(berth, NO_PROFILES)
    running = berth.ask("big")
    berth.settle()
    waits_for_b = berth.ask("work")
    berth.rename(resident, named_so("work", *COLD), pooled("big", 3))
    assert "work" in berth.state().rejected  # for new ones
    berth.finish(running)
    berth.settle()
    assert waits_for_b in berth.placed


def test_a_request_that_can_never_have_a_load_is_told_so_at_once() -> None:
    """Its name stands for another model by now, and is served."""
    resident = pooled("a", 5, resident=True)
    berth = attached(resident, named_so("work", *COLD), pooled("b", 2), pool_gb=8)
    berth.settle()
    berth.ask("a")
    waiting = berth.ask("work")
    berth.rename(resident, pooled("work", 2, alias="b"), pooled("b", 2))
    engine_is(berth, NO_PROFILES)
    assert "which is resident" in str(berth.refused[waiting])
    berth.serve("work")
    assert berth.state().rejected == {}


@pytest.mark.parametrize("resident", ["cold", "a"])
def test_a_resident_name_keeps_the_others_out_only_without_profiles(resident: str) -> None:
    names = [
        pooled("a", 6, resident=resident == "a"),
        named_so("cold", *COLD, resident=resident == "cold"),
    ]
    other = "a" if resident == "cold" else "cold"
    berth = attached(*names)
    berth.settle()
    berth.serve(other)
    assert berth.log == ["start a"]
    running, waiting = berth.ask(resident), berth.ask(other)
    engine_is(berth, NO_PROFILES)
    berth.finish(running)
    berth.settle()
    if waiting in berth.placed:
        berth.finish(waiting)
    else:
        assert isinstance(berth.refused[waiting], Rejected)
    berth.settle()
    berth.serve(resident)
    [reason] = berth.state().rejected[other]
    assert f"differ from those of {resident}, which is resident" in reason
    assert "cannot give each request settings of its own now" in reason
    with pytest.raises(Rejected):
        berth.ask(other)
    berth.rename(*names)  # an edit of something else
    assert other in berth.state().rejected

    engine_is(berth, EngineStatus())
    assert berth.state().rejected == {}
    berth.serve(other)
    berth.wait(5000)
    assert [one.resident for one in berth.state().loads] == [True]


def test_loads_of_their_own_take_as_much_as_the_one_they_shared() -> None:
    """The names' sizes were checked together, so nothing can turn out not to fit now."""
    names = [named_so("cold", *COLD, resident=True), pooled("a", 9, memory_gb=9)]
    berth = attached(*names, pooled("r", 1, resident=True), pool_gb=10)
    berth.settle()
    assert berth.load("a").size == 9 * GB
    engine_is(berth, NO_PROFILES)
    berth.settle()
    assert [one.size for one in berth.state().loads if one.alias == "a"] == [9 * GB]


@pytest.mark.parametrize("seed", range(30))
def test_random_events(seed: int) -> None:
    """Names of one model come, change and go, while the engine can have profiles, or cannot, or
    refuses some. `Host` checks the settings of each request, and here everybody has an answer."""
    chance = random.Random(seed)

    def options() -> tuple[tuple[str, Any], ...]:
        some: dict[str, Any] = {}
        if chance.random() < 0.6:
            some["temperature"] = chance.choice([0, 1, True])
        if chance.random() < 0.3:
            some["top-k"] = chance.choice([1, 5])
        if chance.random() < 0.2:
            some["turboquant-kv-enabled"] = True
        return tuple(sorted(some.items()))

    def names() -> list[Resolved]:
        given = [options() for _ in range(4)]
        # `resolve` lets nobody have a load beside the resident one of the same model.
        same_load = len({"turboquant-kv-enabled" in dict(some) for some in given}) == 1
        marked = chance.randrange(4) if same_load and chance.random() < 0.5 else None
        kept = {"keep_loaded": "when_possible"} if seed % 2 else {}
        some = [
            named_so(f"n{number}", *one, parallel=number + 1, resident=number == marked)
            if number == marked or chance.random() < 0.5
            else named_so(f"n{number}", *one, parallel=number + 1, **kept)
            for number, one in enumerate(given)
        ]
        b = pooled("b", b_gb, **kept)
        return [*some, b, pooled("q", 1, resident=True), model("x", 2, **kept)]

    b_gb = chance.choice([2, 5])  # so it may not fit beside the other
    berth = Host(*names(), config=host(20, pool_gb=8, drain_after_s=chance.choice([0, 30])))
    berth.answers_profiles = False
    unanswered: list[int] = []
    seen = 0

    def is_away() -> bool:
        return berth.status.away is not None

    def check(stopped: list[Load]) -> None:
        for load in stopped:
            assert not load.in_flight
            assert not load.resident or load.stands_in
        in_memory = [
            one
            for one in berth.state().loads
            if one.alias == "a" and one.phase not in NOT_IN_MEMORY
        ]
        assert len(in_memory) <= 1

    for _ in range(500):
        stopped = list(berth.stopping)
        unanswered += range(seen, len(berth.profiles))
        seen = len(berth.profiles)
        berth.now += chance.choice([0, 0, 1, 10])
        what = chance.random()
        running = [one for one in berth.placed if one in one.load.in_flight]
        if what < 0.35:
            with contextlib.suppress(Rejected):
                berth.ask(chance.choice(["n0", "n1", "n2", "n3", "n3", "b", "x"]))
        elif what < 0.55 and running:
            berth.finish(chance.choice(running))
        elif what < 0.65 and berth.starting:
            berth.loads.ready(berth.starting.pop(0), berth.now)
            berth.decide()
        elif what < 0.75 and berth.stopping and not is_away():
            berth.loads.stopped(berth.stopping.pop(0))
            berth.decide()
        elif what < 0.88 and unanswered and not is_away():
            berth.keep(unanswered.pop(chance.randrange(len(unanswered))))
        elif what < 0.93:
            berth.refuses = set(chance.choice([(), (), ("top-k",), ("temperature",)]))
            engine_is(berth, chance.choice([EngineStatus(), NO_PROFILES, AWAY, NO_LIST]))
        elif what < 0.95:
            berth.rename(*names())
        else:
            berth.now += chance.choice([1, 5, 31])
            berth.decide()
        check([one for one in berth.stopping if one not in stopped])

    berth.refuses, berth.answers_profiles = set(), True
    engine_is(berth, EngineStatus())
    for number in range(len(berth.profiles)):
        berth.loads.profile_answered(*berth.profiles[number])
    berth.decide()

    def finish_all() -> None:
        for _ in range(100):
            berth.settle()
            berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
            berth.wait(5)

    finish_all()
    without_room = berth.state().rejected.keys()  # beside a resident one
    assert without_room <= {"b"}
    late = [
        berth.ask(name) for name in ("n0", "n1", "n2", "n3", "b", "x") if name not in without_room
    ]
    finish_all()
    assert all(one in berth.placed for one in late)
    berth.wait(2000)
    berth.settle()
    berth.wait(100)
    berth.settle()
    assert all(one.keep_loaded != "no" for one in berth.state().loads)
    assert "q" in berth.phases()
    quiet = list(berth.log)
    berth.wait(5000)
    berth.settle()
    assert berth.log == quiet
