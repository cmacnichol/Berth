"""Memory counted by what loads use: estimates, measurements, and the room that growth takes."""

import random
from dataclasses import replace
from typing import Any

import pytest
from scheduling import GB, host, model
from test_loads import NOON, Host

from berth.host_config import HostConfig
from berth.instance import EngineStatus
from berth.loads import HoldExpired, Request
from berth.memory import SharedLoad, Size, load_size, loads_that_never_fit, sizes_to_reserve
from berth.resolve import Resolved
from berth.use import TokensPerByte, Use

MB = GB // 1000


# --- One process ---


def test_use_is_what_was_measured_and_what_is_still_expected() -> None:
    use = Use()
    assert use.size(10) == 10
    use.measured(8)
    assert use.size(10) == 10  # never less than the least
    assert use.size(10, more=5) == 13
    use.expect("one", 5, files=7)
    assert use.size(10) == 13
    use.measured(11)  # some of it has come
    assert use.size(10) == 13
    use.measured(14)  # and more than was expected
    assert use.size(10) == 14
    use.has_come("one")
    use.measured(9)
    assert use.size(10) == 10


def test_before_anything_was_measured_the_files_are_there() -> None:
    use = Use()
    use.expect("one", 5, files=7)
    assert use.size(10) == 12


def test_requests_one_after_the_other_that_overlap_do_not_add_up() -> None:
    use = Use()
    use.measured(10)
    use.expect(0, 5, files=10)
    for number in range(1, 50):
        use.expect(number, 5, files=10)
        use.measured(20)
        use.has_come(number - 1)
        assert use.size(10) <= 25


def test_tokens_are_estimated_by_the_requests_before() -> None:
    tokens = TokensPerByte()
    assert tokens.tokens("a", 4000, None) == 1000
    tokens.saw("a", 10_000, 4000)
    tokens.saw("a", 1_000_000, 300)  # an image
    tokens.saw("a", 50, 49)  # mostly the template
    assert tokens.tokens("a", 10_000, None) == 4000
    assert tokens.tokens("a", 10_000, 3000) == 3000
    assert tokens.tokens("b", 4000, None) == 1000


# --- The fixed part ---


def test_the_context_at_the_load_is_not_counted_twice() -> None:
    plain = load_size(10 * GB, 1.2, 1, None)
    assert load_size(10 * GB, 1.2, 1, None, 0, 2 * GB).size == plain.size
    more = load_size(10 * GB, 1.2, 1, None, 0, 5 * GB)
    assert (more.size, more.context, more.least) == (16 * GB, 3 * GB, 13 * GB)
    assert load_size(10 * GB, 1.2, 1, 12, 0, 5 * GB).size == 12 * GB


def shared(size: int, context: int = 0, resident: bool = False) -> SharedLoad:
    load = SharedLoad()
    load.add("a", Size(size + context, False, context), "always" if resident else "no")
    return load


def test_an_estimated_context_refuses_nothing() -> None:
    loads = {"big": shared(6, 50), "small": shared(6, 1), "r": shared(3, 2, resident=True)}
    assert loads_that_never_fit(loads, 10) == {}
    assert sizes_to_reserve(loads, 20) == {"big": 15, "small": 7, "r": 5}
    # The resident ones have to fit together, so theirs is not counted when they do not.
    loads["q"] = shared(6, 9, resident=True)
    assert sizes_to_reserve(loads, 10) == {"big": 6, "small": 6, "r": 3, "q": 6}


@pytest.mark.parametrize(
    ("options", "halves"), [({}, 2), ({"cache-type-k": "f32"}, 3), ({"cache-type-v": "q4_0"}, 2)]
)
def test_llama_server_takes_the_context_of_all_its_slots(
    options: dict[str, Any], halves: int
) -> None:
    profile = model("a", context_length=8192, parallel=2, options=tuple(options.items())).profile
    given = config().engines["llama"].context_bytes(profile, 1000)
    assert given == 8192 * 2 * 1000 * halves // 2


# --- Loads ---


def grows(name: str, gb: float = 4, per_token: int | None = MB, **more: Any) -> Resolved:
    """On an engine that takes memory for a context when a request comes. A token takes 1 MB."""
    longest = more.pop("longest", None)
    one = model(name, gb, **{"engine": "mlx", "context_length": None} | more)
    return replace(one, context_bytes_per_token=per_token, longest_context=longest)


def config(budget: float = 20, **more: Any) -> HostConfig:
    made = host(budget, **more)
    mlx = {
        "type": "basalt",
        "program": "basalt",
        "options": {"prompt-cache-mb": 0},
        "ports": "9200-9219",
        "formats": ["mlx"],
        "overhead_factor": 1,
        "settings": [],
    }
    data = made.model_dump(mode="json", exclude_none=True)["engines"]
    llama = {
        "type": "llama-server",
        "program": "llama-server",
        "options": {"cache-ram": 0},
        "ports": "9100-9119",
        "formats": ["gguf"],
        "overhead_factor": 1,
        "settings": [],
        "context_length": {"default": 4096, "max": 32768},
    }
    engines = {"llama": llama, "mlx": mlx}
    if "omlx" in data:
        engines["omlx"] = data["omlx"]
    return host(budget, **more, engines=engines)


def ask(berth: Host, name: str, tokens: int = 0) -> Request:
    """A request with a body of so many tokens, at 4 bytes for one."""
    request = berth.loads.arrive(name, berth.now, NOON, size=4 * tokens)
    berth.decide()
    return request


def reserved(berth: Host, alias: str) -> float:
    return berth.load(alias).size / GB


def last_event(berth: Host) -> str:
    return berth.state().events[0].text


def loaded(*models: Resolved, **more: Any) -> Host:
    """All of them loaded and idle, the first used the longest ago."""
    berth = Host(*models, config=config(**more))
    for one in models:
        berth.serve(one.name)
    berth.wait(2)
    return berth


def test_the_context_is_reserved_before_the_request_is_forwarded() -> None:
    berth = loaded(grows("a"))
    request = ask(berth, "a", tokens=3000)
    assert request in berth.placed
    assert reserved(berth, "a") == 7
    assert berth.load("a").context_size == 3 * GB
    berth.finish(request)
    assert reserved(berth, "a") == 4


def test_the_estimate_is_never_above_the_context_length() -> None:
    berth = loaded(grows("a", longest=1000))
    ask(berth, "a", tokens=3000)
    assert reserved(berth, "a") == 5


def test_the_estimate_goes_by_the_tokens_of_earlier_requests() -> None:
    berth = loaded(grows("a"))
    request = ask(berth, "a", tokens=3000)
    berth.loads.had_tokens(request, 6000)
    berth.finish(request)
    ask(berth, "a", tokens=3000)
    assert reserved(berth, "a") == 10


@pytest.mark.parametrize("per_token", [None, MB])
def test_growth_is_measured_and_falls_again(per_token: int | None) -> None:
    berth = loaded(grows("a", per_token=per_token))
    request = ask(berth, "a", tokens=1)
    berth.takes_gb["a"] = 15
    berth.wait(1)
    assert reserved(berth, "a") == 15
    berth.finish(request)
    berth.wait(1)
    assert reserved(berth, "a") == 15  # the engine keeps it
    berth.takes_gb["a"] = 5
    berth.wait(10)
    assert reserved(berth, "a") == 5


def test_a_measurement_corrects_an_estimate_once_there_is_output() -> None:
    berth = loaded(grows("a"))
    berth.takes_gb["a"] = 4
    request = ask(berth, "a", tokens=6000)
    berth.wait(5)
    assert reserved(berth, "a") == 10  # the prompt may still be read
    berth.loads.output_came(request, berth.now)
    berth.wait(1)
    assert reserved(berth, "a") == 4


def test_a_single_model_can_take_the_whole_budget() -> None:
    berth = loaded(grows("a"))
    assert ask(berth, "a", tokens=16_000) in berth.placed
    assert reserved(berth, "a") == 20


def test_a_request_evicts_as_few_idle_models_as_it_needs() -> None:
    berth = loaded(
        grows("old", keep_loaded="when_possible"), model("b", 4), model("c", 4), grows("a")
    )
    request = ask(berth, "a", tokens=7000)
    assert request not in berth.placed
    assert berth.log[4:] == ["stop b"]  # the one that is to be kept goes last
    assert "its room is needed for a request to a" in last_event(berth)
    berth.settle()
    assert request in berth.placed
    assert reserved(berth, "a") == 11


def test_measured_growth_evicts_idle_models_at_once() -> None:
    berth = loaded(model("b", 4), model("c", 4), grows("a", per_token=None))
    ask(berth, "a")
    berth.may_be_over = True  # until it is gone
    berth.takes_gb["a"] = 13
    berth.wait(1)
    assert berth.log[3:] == ["stop b"]
    assert "a takes more memory for its requests, and the memory budget has no more" in last_event(
        berth
    )


def test_neither_a_resident_model_nor_a_busy_one_makes_way() -> None:
    berth = loaded(model("r", 4, resident=True), model("b", 4), grows("a", per_token=None))
    busy, first = ask(berth, "b"), ask(berth, "a")
    berth.may_be_over = True
    berth.takes_gb["a"] = 15
    berth.wait(1)
    assert berth.log[3:] == []
    # No new request starts, whatever it is for, and the running one goes on.
    later = [ask(berth, name) for name in ("r", "b", "a")]
    assert not {*later} & {*berth.placed}
    assert berth.load("a").in_flight == 1
    berth.finish(busy)
    berth.settle()
    berth.finish(first)
    berth.takes_gb["a"] = 4
    berth.wait(3)
    berth.settle()
    berth.finish(*(one for one in later if one in berth.placed))
    berth.settle()
    berth.finish(*later)
    assert {*later} <= {*berth.placed}


def test_an_estimate_above_all_there_is_keeps_nobody_out() -> None:
    berth = loaded(model("r", 4, resident=True), model("b", 4), grows("a"))
    request = ask(berth, "a", tokens=50_000)
    assert berth.log[3:] == ["stop b"]
    berth.settle()
    assert request in berth.placed
    assert reserved(berth, "a") == 16
    # Beside it nothing starts that needs more, until it is done.
    second = ask(berth, "a", tokens=100)
    assert second not in berth.placed
    berth.finish(request)
    assert second in berth.placed


def test_a_busy_model_is_drained_for_a_request_that_has_waited() -> None:
    berth = loaded(model("b", 8), grows("a"))
    busy = ask(berth, "b")
    request = ask(berth, "a", tokens=10_000)
    berth.wait(29)
    assert berth.load("b").draining is None
    berth.wait(1)
    assert berth.load("b").draining == "room"
    berth.finish(busy)
    berth.settle()
    assert request in berth.placed


def test_a_request_that_gets_no_memory_is_told_so() -> None:
    berth = loaded(model("b", 8), grows("a"), drain_after_s=500)
    ask(berth, "b")
    request = ask(berth, "a", tokens=10_000)
    berth.wait(120)
    assert isinstance(berth.refused[request], HoldExpired)
    assert "too little memory for the context" in str(berth.refused[request])


def test_without_a_number_a_request_is_forwarded_at_once() -> None:
    berth = loaded(model("b", 8), grows("a", 8, per_token=None))
    assert ask(berth, "a", tokens=1_000_000) in berth.placed
    assert reserved(berth, "a") == 8


def test_an_estimate_that_fits_into_what_is_reserved_changes_nothing() -> None:
    """A stated size, or the fixed amount of an engine, is the least, and has some context in it."""
    berth = Host(grows("a", 4, memory_gb=9), config=config())
    berth.takes_gb["a"] = 5
    berth.serve("a")
    berth.wait(2)
    ask(berth, "a", tokens=3000)
    assert reserved(berth, "a") == 9


def test_growth_goes_by_the_free_memory_of_the_host() -> None:
    berth = Host(model("b", 4), grows("a"), config=config(100, keep_free_gb=2))
    berth.memory_gb = 20
    berth.serve("b")
    berth.serve("a")
    berth.wait(3)
    request = ask(berth, "a", tokens=12_000)
    assert berth.log[2:] == ["stop b"]
    berth.settle()
    berth.wait(3)
    assert request in berth.placed
    assert reserved(berth, "a") == 16


def test_measured_growth_evicts_for_the_free_memory_of_the_host() -> None:
    berth = Host(
        model("c", 4),
        model("b", 4),
        grows("a", per_token=None),
        config=config(100, keep_free_gb=2),
    )
    berth.memory_gb = 20
    for name in "cba":
        berth.serve(name)
    berth.wait(3)
    ask(berth, "a")
    berth.takes_gb["a"] = 11
    berth.wait(1)
    assert berth.log[3:] == ["stop c"]
    assert "the host has too little free memory" in last_event(berth)
    berth.settle()
    berth.wait(10)
    assert berth.log[3:] == ["stop c"]


def test_memory_that_others_take_evicts_nothing() -> None:
    berth = Host(model("b", 4), grows("a"), config=config(100, keep_free_gb=2))
    berth.memory_gb = 20
    berth.serve("b")
    berth.serve("a")
    berth.others_gb = 15
    ask(berth, "a")
    berth.wait(20)
    assert "stop b" not in berth.log


# --- Speech and transcription ---


def sound(name: str, files: float = 1, peak: float = 12, **more: Any) -> Resolved:
    one = model(name, files, task="speech", context_length=None, engine="mlx", **more)
    return replace(one, size=Size(round(peak * GB), False, 0, round(files * GB)))


def test_the_peak_of_speech_counts_only_while_there_is_a_request() -> None:
    berth = Host(sound("s"), model("b", 10), config=config())
    berth.takes_gb["s"] = 2
    first = ask(berth, "s")
    berth.settle()
    assert reserved(berth, "s") == 12
    berth.finish(first)
    berth.wait(1)
    assert reserved(berth, "s") == 2
    berth.serve("b")  # which the peak evicts nothing for
    assert berth.log == ["start s", "start b"]
    request = ask(berth, "s")
    assert request not in berth.placed
    assert berth.log[2:] == ["stop b"]
    berth.settle()
    assert request in berth.placed
    assert reserved(berth, "s") == 12
    berth.finish(request)
    assert reserved(berth, "s") == 2


# --- oMLX ---


def omlx(budget: float = 30, **more: Any) -> Host:
    berth = Host(
        grows("x", engine="omlx"),
        grows("y", engine="omlx"),
        model("b", 10),
        config=config(budget, **more),
    )
    berth.engine_is(EngineStatus())
    for name in "xyb":
        berth.serve(name)
    berth.wait(5)
    return berth


def test_growth_in_a_pool_evicts_only_what_is_in_it() -> None:
    berth = omlx(pool_gb=10)
    request = ask(berth, "y", tokens=5000)
    assert berth.log[3:] == ["stop x"]
    berth.settle()
    assert request in berth.placed
    assert reserved(berth, "y") == 9
    berth.takes_gb["y"] = 25  # the engine keeps to its pool by itself
    berth.wait(5)
    assert reserved(berth, "y") == 10
    assert berth.log[3:] == ["stop x"]


def test_growth_up_to_a_maximum_evicts_models_of_other_engines() -> None:
    berth = omlx(20, max_gb=14)
    request = ask(berth, "y", tokens=5000)
    assert berth.log[3:] == ["stop b"] or berth.log[3:] == ["stop x"]
    berth.settle()
    assert request in berth.placed


def test_what_has_left_an_engine_is_not_taken_for_growth() -> None:
    berth = omlx(pool_gb=10)
    berth.loads.unload(berth.load("x").id)
    berth.decide()
    berth.settle()
    for _ in range(5):
        assert reserved(berth, "y") == 4
        berth.wait(1)


# --- All together ---


def on_omlx(*names: str, **more: Any) -> Host:
    berth = Host(*(grows(name, engine="omlx") for name in names), config=config(40, **more))
    berth.may_be_over = True
    berth.engine_is(EngineStatus())
    return berth


def test_a_model_that_starts_does_not_hide_what_a_request_is_expected_to_take() -> None:
    berth = on_omlx("x", "y", "z", pool_gb=13)
    berth.serve("x")
    berth.wait(5)
    ask(berth, "x", tokens=5000)
    ask(berth, "y")
    waits = ask(berth, "z")
    berth.settle()
    assert berth.phases() == {"x": "loaded", "y": "loaded", "z": "waiting"}
    assert reserved(berth, "x") + reserved(berth, "y") == 13
    assert waits not in berth.placed


def test_all_models_of_an_engine_count_right_after_one_has_left_it() -> None:
    berth = on_omlx("x", "y", "z", pool_gb=20)
    for name in "xyz":
        berth.serve(name)
    berth.wait(5)
    berth.loads.unload(berth.load("z").id)
    berth.decide()
    berth.settle()
    ask(berth, "y", tokens=8000)
    assert (reserved(berth, "x"), reserved(berth, "y")) == (4, 12)


def test_a_model_that_an_engine_has_lost_leaves_nothing_reserved() -> None:
    berth = on_omlx("x", "y", pool_gb=20)
    berth.serve("x")
    request = ask(berth, "y", tokens=8000)
    berth.settle()
    lost = berth.loads.find(berth.load("y").id)
    assert lost is not None
    berth.engine_is(EngineStatus(), lost)
    berth.settle()
    berth.finish(request)
    berth.wait(5)
    assert reserved(berth, "x") == 4


def test_a_later_request_does_not_keep_out_one_that_has_to_be_alone() -> None:
    """Its estimate is above the whole pool, and the other model is never without a request."""
    berth = on_omlx("x", "y", pool_gb=12)
    berth.rename(grows("x", engine="omlx", per_token=None, parallel=2), grows("y", engine="omlx"))
    berth.serve("x")
    berth.serve("y")
    berth.wait(5)
    running = ask(berth, "x")
    large = ask(berth, "y", tokens=50_000)
    berth.wait(1)
    later = ask(berth, "x")
    assert large not in berth.placed and later not in berth.placed
    berth.finish(running)
    berth.settle()
    assert large in berth.placed


def test_the_peak_of_idle_speech_does_not_come_back_when_another_model_leaves() -> None:
    sounds = [replace(sound(name, 1, 8), engine="omlx") for name in ("s1", "s2")]
    chat = grows("x", engine="omlx", idle_unload_s=30)
    berth = Host(*sounds, chat, config=config(40, pool_gb=14))
    berth.may_be_over = True
    berth.engine_is(EngineStatus())
    berth.takes_gb.update(s1=1, s2=1)
    for name in ("s1", "s2", "x"):
        berth.serve(name)
        berth.settle()
        berth.wait(4)
    berth.wait(40)
    berth.settle()
    assert berth.phases() == {"s1": "loaded", "s2": "loaded"}


def test_the_model_used_last_stays_beside_an_idle_one_for_speech() -> None:
    berth = loaded(model("r", 4, resident=True), sound("s", 1, 12), grows("g", 5, per_token=None))
    berth.takes_gb["s"] = 2
    berth.wait(2)
    berth.serve("g")
    request = ask(berth, "g")
    berth.takes_gb["g"] = 15.5
    berth.finish(request)
    berth.wait(2)
    berth.settle()
    assert berth.phases() == {"r": "loaded", "g": "loaded"}


def test_what_is_unloaded_by_hand_makes_no_other_model_go() -> None:
    berth = on_omlx("x", "y", "z", pool_gb=12)
    for name in "yxz":
        berth.serve(name)
    berth.wait(5)
    ask(berth, "x")
    berth.loads.unload(berth.load("x").id)
    berth.decide()
    berth.takes_gb["x"] = 5
    berth.wait(2)
    assert berth.stopping == []


def test_nothing_is_asked_for_in_the_past_while_a_request_waits_for_memory() -> None:
    berth = loaded(model("b", 8), grows("a", idle_unload_s=20))
    ask(berth, "b")
    assert ask(berth, "a", tokens=10_000) not in berth.placed
    for _ in range(40):
        berth.wait(1)
        at = berth.loads.next_time()
        assert at is None or at > berth.now


def test_an_estimate_above_all_there_is_is_reserved_with_keep_free_gb() -> None:
    berth = Host(grows("a"), model("d", 10), config=config(20, keep_free_gb=2))
    berth.memory_gb = 100
    berth.serve("a")
    berth.wait(5)
    assert ask(berth, "a", tokens=50_000) in berth.placed
    ask(berth, "d")
    berth.settle()
    assert reserved(berth, "a") == 20
    assert berth.phases()["d"] == "waiting"


def test_requests_that_waited_together_go_by_when_they_came_across_models() -> None:
    berth = loaded(grows("a", parallel=2), grows("b"))
    came = []
    for name in "aba":  # all three before anything is decided
        berth.now += 0.1
        came.append(berth.loads.arrive(name, berth.now, NOON, size=20_000))
    berth.decide()
    assert [request in berth.placed for request in came] == [True, True, False]


def test_a_request_that_needs_no_more_does_not_wait_behind_one_that_does() -> None:
    berth = loaded(model("r", 2, resident=True), model("b", 6), grows("a"))
    ask(berth, "b")
    berth.takes_gb["b"] = 6.5
    berth.wait(1)
    assert ask(berth, "a", tokens=10_000) not in berth.placed
    assert ask(berth, "r") in berth.placed


@pytest.mark.parametrize("seed", range(60))
def test_random_growth_comes_to_rest(seed: int) -> None:
    chance = random.Random(seed)
    keep = chance.choice([None, 2])
    berth = Host(
        model("r", 2, resident=True),
        grows("a", parallel=3),
        grows("b", per_token=None, parallel=2),
        grows("x", engine="omlx", parallel=2),
        grows("y", engine="omlx", keep_loaded="when_possible"),
        sound("s", 1, 9),
        model("l", 5),
        config=config(20, keep_free_gb=keep, max_gb=chance.choice([9, 14])),
    )
    berth.memory_gb = 40
    berth.may_be_over = True  # by what was measured
    berth.engine_is(EngineStatus())
    asked: list[Request] = []
    over = 0
    for _ in range(150):
        match chance.randrange(6):
            case 0 | 1:
                name = chance.choice("rabxysl")
                asked.append(ask(berth, name, chance.choice([0, 100, 3000, 9000, 40_000])))
            case 2:
                running = [one for one in asked if one.load and one in one.load.in_flight]
                if running:
                    berth.finish(chance.choice(running))
            case 3:
                berth.takes_gb[chance.choice("abxysl")] = chance.choice([1, 3, 4, 8, 15])
            case 4:
                if berth.starting and chance.random() < 0.7:
                    berth.loads.ready(berth.starting.pop(0), berth.now)
                    berth.decide()
                elif berth.stopping:
                    berth.loads.stopped(berth.stopping.pop(0))
                    berth.decide()
            case 5:
                berth.wait(chance.choice([0.1, 1, 3, 20]))
        assert all(not load.in_flight for load in berth.stopping)
        assert not any(load.resident for load in berth.stopping)
        over = max(over, *(room.used - room.capacity for room in berth.state().rooms))
    berth.takes_gb.clear()
    for _ in range(400):
        berth.settle()
        for one in asked:
            if one.load is not None and one in one.load.in_flight:
                berth.finish(one)
        berth.wait(1)
    assert all(one in berth.placed or one in berth.refused for one in asked)
    assert not any(load.in_flight or load.queued for load in berth.state().loads)
    assert all(room.used <= room.capacity for room in berth.state().rooms)
