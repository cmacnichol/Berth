"""`keep_loaded`: how it is written, with its old name `resident`, and what the scheduler does with
`when_possible`. `always` is a resident model, whose tests are in test_loads.py."""

import json
import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import Files
from fake_engine import FakeEngine
from pydantic import ValidationError
from scheduling import GB, catalog_host, host, listed, model
from serving import run_async
from test_front_door import door, echo
from test_loads import Host
from test_management import Manager

from berth.entries import Entries
from berth.host_config import HostConfig
from berth.instance import EngineStatus
from berth.loads import NotPossible, Phase, Preparation
from berth.profile import EngineProfile
from berth.workloads_file import WorkloadsFile, version_of, written


def soft(name: str, gb: float = 6, **settings: Any) -> Any:
    return model(name, gb, keep_loaded="when_possible", **settings)


def test_it_still_comes_back_when_its_names_need_loads_of_their_own() -> None:
    """An oMLX that can give no request settings of its own any more splits the load they shared."""
    warm = soft("warm", alias="a", engine="omlx", options=(("temperature", 0.5),))
    plain = model("plain", alias="a", engine="omlx")
    berth = Host(plain, warm, model("big", 6, engine="omlx"), config=host(20, pool_gb=10))
    berth.engine_is(EngineStatus())
    berth.settle()
    request = berth.ask("big")
    berth.settle()
    assert berth.phases() == {"big": "loaded"}
    berth.engine_is(EngineStatus(no_profiles=True))
    berth.finish(request)
    berth.loads.unload(berth.load("big").id)
    berth.decide()
    berth.settle()
    berth.wait(60)
    berth.settle()
    assert berth.phases() == {"a": "loaded"}


def not_loaded(berth: Host) -> dict[str, str]:
    return {one.alias: one.reason for one in berth.state().not_loaded}


def started(*models: Any, config: HostConfig | None = None) -> Host:
    berth = Host(*models, config=config)
    berth.settle()
    return berth


def events(berth: Host) -> list[str]:
    return [event.text for event in berth.state().events]


# --- How it is written ---


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("keep_loaded: no", "no"),
        ("keep_loaded: false", "no"),
        ("keep_loaded: 'no'", "no"),
        ("keep_loaded: when_possible", "when_possible"),
        ("keep_loaded: always", "always"),
        ("resident: true", "always"),
        ("resident: yes", "always"),
        ("resident: false", "no"),
        ("resident: no", "no"),
        ("resident: null", None),
        ("keep_loaded: null", None),
        ("{}", None),
    ],
)
def test_the_values_as_yaml_reads_them(text: str, value: str | None) -> None:
    profile = EngineProfile.model_validate(yaml.safe_load(text))
    assert profile.keep_loaded == value
    expected = {} if value is None else {"keep_loaded": value}
    assert profile.model_dump(exclude_none=True) == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("keep_loaded: yes", "give no, when_possible or always"),
        ("keep_loaded: true", "give no, when_possible or always"),
        ("keep_loaded: sometimes", "'no', 'when_possible' or 'always'"),
        ("keep_loaded: 0", "'no', 'when_possible' or 'always'"),
        ("resident: always", "resident must be true or false"),
        ("resident: 1", "resident must be true or false"),
        ("{resident: true, keep_loaded: always}", "are the same setting"),
        ("{resident: false, keep_loaded: no}", "are the same setting"),
    ],
)
def test_what_is_refused(text: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        EngineProfile.model_validate(yaml.safe_load(text))


@pytest.mark.parametrize("value", ["no", "when_possible", "always"])
@pytest.mark.parametrize("default", ["no", "when_possible", "always"])
def test_a_workload_overrides_its_model_default(files: Files, default: str, value: str) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"keep_loaded": default}}
    files.store["workloads"]["coding"]["profile"] = {"keep_loaded": value}
    names = files.check().names
    assert names["coding"].profile.keep_loaded == value
    assert names["coder"].profile.keep_loaded == default


def test_an_old_engine_list_allows_it(files: Files) -> None:
    """`resident` is in the lists of the test config, as 1.0.0rc3 wrote them."""
    settings = files.host["engines"]["llama"]["settings"]
    assert "resident" in settings
    files.store["workloads"]["coding"]["profile"] = {"keep_loaded": "when_possible"}
    checked = files.check()
    assert "coding" in checked.names
    allowed = checked.config.engines["llama"].settings
    assert "keep_loaded" in allowed and "resident" not in allowed
    settings.append("keep_loaded")
    assert files.check().config.engines["llama"].settings == allowed
    settings[:] = [name for name in settings if name not in ("resident", "keep_loaded")]
    [reason] = files.check().rejected["coding"]
    assert "does not allow the setting keep_loaded" in reason


def test_entries_of_rc3_are_read_and_written_with_the_new_name() -> None:
    old = WorkloadsFile.model_validate(
        {
            "version": 1,
            "model_defaults": {"m": {"profile": {"resident": True}}},
            "workloads": {"w": {"alias": "m", "profile": {"resident": False}}},
        }
    )
    new = written(old)
    assert new["model_defaults"]["m"]["profile"] == {"keep_loaded": "always"}
    assert new["workloads"]["w"]["profile"] == {"keep_loaded": "no"}
    again = WorkloadsFile.model_validate(new)
    assert version_of(again) == version_of(old)


# --- The start, and idle ---


def test_it_is_loaded_at_the_start_and_stays() -> None:
    berth = started(soft("a", idle_unload_s=60), model("b", 4, idle_unload_s=60))
    assert berth.log == ["start a"]
    berth.serve("b")
    berth.wait(100_000)
    berth.settle()
    assert berth.log == ["start a", "start b", "stop b"]
    [load] = berth.state().loads
    assert (load.keep_loaded, load.resident, load.unloads_in_s) == ("when_possible", False, None)


def test_the_resident_ones_go_first_and_the_rest_waits_for_room() -> None:
    berth = started(soft("a", 6), soft("b", 5), model("r", 4, resident=True))
    assert berth.log == ["start r", "start a"]
    assert "needs 5 GB, and 0 GB of the memory budget" in not_loaded(berth)["b"]
    berth.wait(10_000)
    assert berth.log == ["start r", "start a"]


def test_the_room_of_a_resident_model_that_the_catalog_prepares_is_not_taken() -> None:
    berth = Host(
        listed("a", 6, keep_loaded="when_possible"),
        listed("r", 6, resident=True),
        config=catalog_host(),
    )
    assert berth.log == ["prepare r"]
    berth.wait(1000)
    berth.is_prepared("r")
    berth.settle()
    assert berth.log == ["prepare r", "start r"]


def test_a_new_mark_loads_it_at_once_when_there_is_room() -> None:
    berth = started(model("a"), model("b"))
    berth.rename(soft("a"), model("b"))
    assert berth.log == ["start a"]
    berth.settle()
    berth.rename(soft("a"), soft("b"))
    berth.wait(1000)
    assert berth.log == ["start a"]
    berth.rename(model("a", idle_unload_s=2000), soft("b"))
    berth.wait(2000)
    berth.settle()
    assert berth.log == ["start a", "stop a"]
    berth.wait(30)
    assert berth.log == ["start a", "stop a", "start b"]


def test_it_takes_nothing_from_other_names_for_good() -> None:
    berth = started(soft("a", 9), model("b", 9))
    assert not berth.state().rejected
    berth.serve("b")
    assert berth.log == ["start a", "stop a", "start b"]


# --- Making room ---


def test_an_unmarked_idle_model_goes_first_though_it_was_used_later() -> None:
    berth = started(soft("a", 4), model("b", 4), model("c", 4), model("d", 8))
    berth.serve("a")
    berth.serve("b")
    berth.serve("c")
    assert berth.log[-2:] == ["stop b", "start c"]
    berth.serve("d")
    assert sorted(berth.log[-3:-1]) == ["stop a", "stop c"]
    assert any(
        text == "a is unloaded: its room is needed for d. It is loaded again once there is room"
        for text in events(berth)
    )


def test_of_two_marked_ones_the_least_recently_used_goes() -> None:
    berth = started(soft("a", 4), soft("b", 4), model("c", 4))
    berth.serve("b")
    berth.serve("a")
    berth.serve("c")
    assert berth.log[-2:] == ["stop b", "start c"]


def test_a_busy_one_is_drained_after_the_usual_time_and_its_answer_ends() -> None:
    berth = started(soft("a"), model("b"))
    running = berth.ask("a")
    berth.ask("b")
    berth.wait(29)
    assert not berth.load("a").draining
    berth.wait(2)
    assert berth.load("a").draining == "room"
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_an_unmarked_busy_model_is_drained_first() -> None:
    berth = started(soft("a", 5), model("b", 5), model("c", 5))
    berth.ask("a")
    berth.settle()
    berth.now += 1
    berth.ask("b")
    berth.settle()
    berth.ask("c")
    berth.wait(31)
    assert (berth.load("a").draining, berth.load("b").draining) == (None, "room")


def test_it_goes_last_when_the_budget_is_lowered() -> None:
    berth = started(soft("a", 4), model("b", 4))
    berth.serve("b")
    berth.may_be_over = True
    names = {"a": soft("a", 4), "b": model("b", 4)}
    berth.loads.set_names(names, {}, berth.now, host(5))
    berth.decide()
    assert berth.log[-1] == "stop b"


# --- Coming back ---


def test_it_comes_back_once_its_room_has_been_free_for_a_while() -> None:
    berth = started(soft("a"), model("b", idle_unload_s=100))
    berth.serve("b")
    assert "needs 6 GB, and 4 GB of the memory budget is free" in not_loaded(berth)["a"]
    berth.wait(100)
    berth.settle()
    gone = berth.now
    assert "once that has been so for 30 s" in not_loaded(berth)["a"]
    berth.wait(29)
    assert berth.log[-1] == "stop b"
    berth.wait(1)
    assert berth.log[-1] == "start a"
    assert berth.now == gone + 30
    berth.settle()
    assert not berth.state().not_loaded
    assert "a is loading on llama, to be kept loaded when possible" in events(berth)


def test_room_that_is_taken_again_starts_the_wait_anew() -> None:
    berth = started(soft("a"), model("b", idle_unload_s=100))
    berth.serve("b")
    berth.wait(100)
    berth.settle()
    berth.wait(20)
    berth.serve("b")
    berth.wait(100)
    berth.settle()
    berth.wait(29)
    assert berth.log.count("start a") == 1
    berth.wait(1)
    assert berth.log.count("start a") == 2


def test_two_that_do_not_fit_together_never_take_turns() -> None:
    berth = started(soft("a"), soft("b"))
    berth.wait(100_000)
    assert berth.log == ["start a"]
    berth.serve("b")
    berth.wait(100_000)
    assert berth.log == ["start a", "stop a", "start b"]
    assert list(not_loaded(berth)) == ["a"]


def test_a_request_for_it_loads_it_at_once_and_may_unload_others() -> None:
    berth = started(soft("a"), model("b"))
    berth.serve("b")
    berth.serve("a")
    assert berth.log == ["start a", "stop a", "start b", "stop b", "start a"]


def test_a_request_that_leaves_before_there_is_room_takes_nothing_with_it() -> None:
    berth = started(soft("a"), model("b", idle_unload_s=100))
    berth.serve("b")
    busy = berth.ask("b")
    waits = berth.ask("a")
    berth.finish(waits)
    assert berth.phases() == {"b": Phase.LOADED}
    berth.finish(busy)
    berth.wait(100)
    berth.settle()
    berth.wait(30)
    assert berth.log[-1] == "start a"


def test_it_does_not_take_the_room_of_what_waits() -> None:
    """`c` needs all there is, and `b` is busy for long. Nothing of it is free for `a`."""
    berth = started(soft("a", 4), model("b", 4), model("c", 10))
    berth.serve("b")
    busy = berth.ask("b")
    berth.ask("c")
    berth.wait(31)
    berth.settle()
    berth.wait(20)
    assert berth.log.count("start a") == 1
    berth.finish(busy)
    berth.settle()
    assert berth.log[-1] == "start c"


def test_it_is_not_loaded_while_the_host_is_reserved() -> None:
    berth = started(soft("a", 6), model("b", 6, idle_unload_s=10))
    berth.serve("b")
    berth.loads.reserve("mine", "a test", 500, berth.now, berth.time_of_day())
    berth.wait(400)
    berth.settle()
    berth.wait(50)
    assert berth.log[-1] == "stop b"
    assert not_loaded(berth) == {"a": "the host is reserved"}
    berth.wait(100)
    assert berth.log[-1] == "start a"


# --- Free memory of the host ---


def on(memory_gb: float, *models: Any, others_gb: float = 0) -> Host:
    """A host that is to keep 2 GB free and has room in its budget for all."""
    berth = Host(config=host(20, keep_free_gb=2))
    berth.memory_gb, berth.others_gb = memory_gb, others_gb
    berth.rename(*models)
    return berth


def test_it_comes_back_only_into_free_memory_and_unloads_nothing_for_it() -> None:
    berth = on(14, soft("a", 6), model("b", 4), others_gb=8)
    berth.ask("b")
    berth.settle()
    assert "start a" not in berth.log
    berth.wait(5000)
    assert "start a" not in berth.log
    assert "of the host's memory is free" in not_loaded(berth)["a"]
    berth.others_gb = 0
    berth.wait(45)
    assert berth.log[-1] == "start a"


def test_free_memory_that_comes_and_goes_loads_nothing() -> None:
    """What macOS says is free can be too low for a while, and right again in between."""
    berth = on(20, soft("a", 6), model("b", 14))
    berth.settle()
    request = berth.ask("b")
    berth.wait(31)
    berth.settle()
    berth.finish(request)
    assert berth.log == ["start a", "stop a", "start b"]
    berth.loads.unload(berth.load("b").id)
    berth.decide()
    berth.settle()
    for _ in range(10):
        berth.others_gb = 15
        berth.wait(12)
        berth.others_gb = 0
        berth.wait(20)
    assert berth.log[-1] == "stop b"
    berth.wait(30)
    assert berth.log[-1] == "start a"


def test_a_dip_after_it_came_back_does_not_unload_it() -> None:
    berth = on(20, soft("a", 6))
    berth.settle()
    berth.others_gb = 15
    berth.wait(25)
    berth.others_gb = 0
    berth.wait(1000)
    assert berth.log == ["start a"]


def test_the_host_is_asked_seldom_while_only_a_kept_model_waits() -> None:
    berth = on(5, soft("a", 6))
    before = berth.measured
    berth.wait(100)
    assert berth.measured - before <= 11
    # Without room in the budget nothing is asked at all.
    berth = Host(soft("a", 6), model("r", 6, resident=True), config=host(10, keep_free_gb=2))
    berth.settle()
    berth.wait(1)  # the use of what is loaded
    before = berth.measured
    berth.wait(1000)
    assert berth.measured == before


def test_an_unmarked_model_goes_first_for_free_memory_too() -> None:
    berth = on(12, soft("a", 4), model("b", 4), model("c", 4))
    berth.settle()
    berth.serve("b")
    berth.serve("a")
    berth.ask("c")
    berth.wait(31)
    berth.settle()
    assert berth.log[-2:] == ["stop b", "start c"]


# --- By hand, failures and the catalog ---


def test_an_unload_by_hand_lasts_until_the_next_request() -> None:
    berth = started(soft("a"), model("b"))
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    berth.wait(10_000)
    assert berth.log == ["start a", "stop a"]
    assert not_loaded(berth) == {
        "a": "it was unloaded by hand, and the next request loads it again"
    }
    berth.serve("a")
    berth.serve("b")
    berth.loads.unload(berth.load("b").id)
    berth.decide()
    berth.settle()
    berth.wait(30)
    assert berth.log[-1] == "start a"


def test_one_that_cannot_be_loaded_is_not_tried_again_and_again() -> None:
    berth = Host(soft("a"))
    berth.loads.failed(berth.starting.pop(), "it is broken")
    berth.decide()
    berth.wait(10_000)
    assert berth.log == ["start a"]
    assert "the next request tries again" in not_loaded(berth)["a"]
    berth.ask("a")
    assert berth.log == ["start a", "start a"]


def test_one_whose_engine_ends_is_not_loaded_again_by_itself() -> None:
    berth = started(soft("a"))
    berth.loads.exited(berth.loads.find(berth.load("a").id), "it is gone", berth.now)  # type: ignore[arg-type]
    berth.decide()
    berth.settle()
    berth.wait(10_000)
    assert berth.log == ["start a", "stop a"]


def test_the_catalog_gets_an_idle_one_released_and_it_waits_for_prepare() -> None:
    berth = Host(listed("a", keep_loaded="when_possible"), config=catalog_host())
    berth.is_prepared("a")
    berth.settle()
    request = berth.ask("a")
    with pytest.raises(NotPossible, match="in flight"):
        berth.loads.release("a", berth.now)
    berth.finish(request)
    assert len(berth.loads.release("a", berth.now)) == 1
    berth.decide()
    berth.settle()
    berth.wait(30)
    assert berth.log == ["prepare a", "start a", "stop a", "prepare a"]
    assert berth.loads.release("a", berth.now) == []  # it has no files yet
    berth.wait(1000)
    assert berth.log[-1] == "prepare a"
    berth.is_prepared("a")
    assert berth.log[-1] == "start a"


def test_one_that_waits_for_room_does_not_keep_the_catalog_from_its_files() -> None:
    berth = Host(
        listed("a", keep_loaded="when_possible"),
        listed("b", keep_loaded="when_possible"),
        config=catalog_host(),
    )
    berth.is_prepared("a")
    berth.settle()
    berth.wait(1000)
    assert list(berth.phases()) == ["a"]
    assert berth.loads.release("b", berth.now) == []


def test_room_that_goes_while_the_catalog_prepares() -> None:
    berth = Host(listed("a", 6, keep_loaded="when_possible"), listed("b", 6), config=catalog_host())
    berth.ask("b")
    assert berth.log == ["prepare a", "prepare b", "drop a"]
    berth.is_prepared("b")
    berth.settle()
    berth.wait(20)
    assert list(berth.phases()) == ["b"]


def test_a_refusal_by_the_catalog_stands_until_a_request() -> None:
    berth = Host(listed("a", keep_loaded="when_possible"), config=catalog_host())
    berth.loads.refused(berth.preparing.pop("a"), "it is retired")
    berth.decide()
    berth.wait(10_000)
    assert berth.log == ["prepare a"]


def test_an_older_revision_makes_way_for_a_load_that_needs_the_newer_files() -> None:
    config = catalog_host(20)
    berth = Host(listed("a", keep_loaded="when_possible"), listed("b", alias="a"), config=config)
    assert berth.log == ["prepare a"]  # one load for both
    berth.is_prepared("a")
    berth.settle()
    berth.rename(
        listed("a", keep_loaded="when_possible", revision="r2"),
        listed("b", alias="a", revision="r2", context_length=8192),
    )
    berth.ask("b")
    waits = Preparation(0, 3 * GB, waits_for_unload=True)
    berth.loads.preparing(berth.preparing["a"], waits)
    berth.decide()
    assert berth.log[-1] == "stop a"


def test_one_unloaded_in_a_reservation_comes_back_after_it() -> None:
    """A program that times models unloads all of them first."""
    berth = started(soft("a"))
    berth.loads.reserve("mine", "a test", 500, berth.now, berth.time_of_day())
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    berth.wait(400)
    assert berth.log == ["start a", "stop a"]
    berth.loads.end_reservation("mine", berth.now)
    berth.decide()
    berth.wait(30)
    assert berth.log[-1] == "start a"


# --- Names that share a load ---


def test_a_shared_load_has_the_strongest_value_also_after_an_edit() -> None:
    plain = model("x", alias="m", idle_unload_s=60)
    berth = started(soft("a", alias="m", idle_unload_s=60), plain)
    assert berth.log == ["start m"]
    berth.wait(1000)
    for value, now in (("always", "always"), ("no", "when_possible")):
        berth.rename(
            soft("a", alias="m", idle_unload_s=60),
            replace(plain, profile=replace(plain.profile, keep_loaded=value)),
        )
        assert berth.load("m").keep_loaded == now
    berth.rename(plain)
    assert berth.load("m").keep_loaded == "no"
    berth.settle()
    assert berth.log == ["start m", "stop m"]
    berth.wait(1000)
    assert berth.log == ["start m", "stop m"]


def test_a_mark_that_becomes_always_has_room_made_for_it() -> None:
    berth = started(soft("a"), model("b"))
    berth.serve("b")
    berth.rename(model("a", resident=True), model("b"))
    berth.settle()
    assert berth.log[-2:] == ["stop b", "start a"]


def test_from_always_it_stays_loaded_and_can_go_then() -> None:
    berth = started(model("a", resident=True), model("b", 4))
    berth.rename(soft("a"), model("b"))
    berth.wait(10_000)
    assert berth.log == ["start a"]
    berth.serve("b")
    assert berth.log[1:] == ["stop a", "start b"]


# --- An engine that holds a model once ---


def pooled(name: str, gb: float = 2, **settings: Any) -> Any:
    return soft(name, gb, engine="omlx", **settings)


def test_two_settings_of_one_model_do_not_take_turns() -> None:
    config = host(20, pool_gb=10)
    berth = started(pooled("a", alias="m"), pooled("b", alias="m", parallel=1, task="embeddings"),
                    config=config)  # fmt: skip
    berth.wait(10_000)
    assert berth.log == ["start m"]
    [other] = berth.state().not_loaded
    assert other.names == ["b"] and "with other load settings" in other.reason
    berth.serve("b")
    berth.wait(10_000)
    assert berth.log == ["start m", "stop m", "start m"]


def test_it_comes_back_after_its_engine_was_away() -> None:
    berth = started(pooled("a"), config=host(20, pool_gb=10))
    there = berth.loads.find(berth.load("a").id)
    berth.engine_is(EngineStatus(away="omlx does not answer"))
    berth.wait(1000)
    berth.engine_is(EngineStatus(), there)  # type: ignore[arg-type]
    berth.settle()
    berth.wait(30)
    assert berth.log == ["start a", "stop a", "start a"]


def test_it_waits_at_the_start_for_an_engine_that_does_not_answer_yet() -> None:
    berth = Host(config=host(20, pool_gb=10))
    berth.engine_is(EngineStatus(away="omlx does not answer"))
    berth.rename(pooled("a"))
    berth.wait(1000)
    assert berth.log == []
    assert not_loaded(berth) == {"a": "omlx does not answer"}
    berth.engine_is(EngineStatus())
    assert berth.log == ["start a"]


def test_a_new_model_that_needs_an_empty_engine_unloads_nothing() -> None:
    berth = Host(config=host(20, pool_gb=10))
    berth.unknown = {"new"}
    berth.rename(pooled("a"), pooled("new"))
    berth.settle()
    berth.wait(10_000)
    assert berth.log == ["start a"]
    assert "once its others are unloaded" in not_loaded(berth)["new"]
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    berth.wait(30)
    assert berth.log == ["start a", "stop a", "start new"]


# --- Anything at all ---


@pytest.mark.parametrize("seed", range(40))
def test_random_events_come_to_rest(seed: int) -> None:
    """Whatever happens, no marked model is unloaded for idleness, and once nobody asks for
    anything the models stop coming and going."""
    rng = random.Random(seed)
    from_catalog = seed % 3 == 0
    keep_free = rng.choice([None, 1])
    extra: dict[str, Any] = {"memory": {"budget_gb": 12, "keep_free_gb": keep_free}}
    config = catalog_host(12, **extra) if from_catalog else host(12, max_gb=6, **extra)

    def made(name: str) -> Any:
        keep = rng.choice(["no", "when_possible", "when_possible"])
        gb, idle = rng.choice([2, 3, 5, 7]), rng.choice([20, 200])
        engine = "omlx" if not from_catalog and name in "xy" and gb < 7 else "llama"
        how = listed if from_catalog else model
        return how(name, gb, engine=engine, keep_loaded=keep, idle_unload_s=idle)

    names = list("abcxy")
    berth = Host(*map(made, names), config=config)
    berth.memory_gb = 14
    running = []
    for _ in range(150):
        match rng.randrange(8):
            case 0 | 1 | 2:
                running.append(berth.ask(rng.choice(names)))
            case 3 | 4 if running:
                berth.finish(running.pop(rng.randrange(len(running))))
            case 5:
                berth.wait(rng.choice([1, 15, 40, 300]))
            case 6:
                loaded = [one for one in berth.state().loads if one.phase is Phase.LOADED]
                if loaded and rng.random() < 0.3:
                    berth.loads.unload(rng.choice(loaded).id)
                    berth.decide()
            case 7:
                berth.others_gb = rng.choice([0, 0, 4, 9])
        for alias in list(berth.preparing):
            if rng.random() < 0.7:
                berth.is_prepared(alias)
        if rng.random() < 0.8:
            berth.settle()
    berth.finish(*running)
    berth.others_gb = 0
    for _ in range(20):
        berth.wait(400)
        for alias in list(berth.preparing):
            berth.is_prepared(alias)
        berth.settle()
    quiet = list(berth.log)
    for _ in range(5):
        berth.wait(5_000)
        berth.settle()
    assert berth.log == quiet
    assert all(one.keep_loaded != "no" for one in berth.state().loads)
    marked = [
        one.text
        for one in berth.state().events
        if "idle for" in one.text and "loaded again" in one.text
    ]
    assert not marked
    used = sum(one.size for one in berth.state().loads)
    for one in berth.state().not_loaded:
        if "by hand" in one.reason or one.engine == "omlx":
            continue
        assert used + one.size > 12 * GB or keep_free, one


# --- The files and the management API ---


def test_a_start_rewrites_no_file_of_rc3(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"resident": True}
    data = Path(files.host["data_dir"])
    Entries(files.check(), lambda *_: None).take_over()
    settings = data / "settings.json"
    old = settings.read_text("utf-8").replace('"keep_loaded"', '"resident"')
    assert '"resident"' in old
    settings.write_text(old, encoding="utf-8")
    before = {path.name: path.read_bytes() for path in data.iterdir()}

    checked = files.check()
    Entries(checked, lambda *_: None).take_over()
    assert {path.name: path.read_bytes() for path in data.iterdir()} == before
    assert checked.names["coding"].profile.keep_loaded == "always"
    assert not checked.problems
    assert not [one for one in checked.not_used if "engines" in one.where]


@run_async
async def test_the_management_api(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)

        async def put(**profile: Any) -> Any:
            return await manager.edit(
                "PUT", "workloads/coding", {"alias": "coder", "profile": profile}
            )

        assert (await put(resident=True)).status == 200
        entries = await manager.entries()
        assert entries["workloads"]["coding"]["profile"] == {"keep_loaded": "always"}
        served = entries["workloads"]["coding"]["served"]
        assert (served["resident"], served["keep_loaded"]) == (True, "always")
        both = await put(resident=True, keep_loaded="always")
        assert both.status == 400 and "the same setting" in both.message
        assert (await put(keep_loaded=True)).status == 400

        assert (await put(keep_loaded="when_possible")).status == 200
        [load] = await berth.until_loads_are("loaded")
        assert (load["resident"], load["keep_loaded"]) == (False, "when_possible")
        assert load["unloads_in_s"] is None
        assert (await berth.state())["not_loaded"] == []
        answer = await manager.call("POST", f"loads/{load['id']}/unload", {})
        assert answer.status in (200, 202)
        await berth.until_loads_are()
        [missing] = (await berth.state())["not_loaded"]
        assert (missing["names"], missing["alias"]) == (["coder", "coding"], "coder")
        assert missing["engine"] == "llama" and missing["size_bytes"] == 1_500_000
        assert "unloaded by hand" in missing["reason"]

        exported = (await manager.call("GET", "export")).data
        assert "resident" not in json.dumps(exported)
        exported["workloads"]["coding"]["profile"] = {"resident": True}  # one of 1.0.0rc3
        assert (await manager.edit("POST", "import", exported, confirm=True)).status == 200
        [load] = await berth.until_loads_are("loaded")
        assert load["resident"] is True
