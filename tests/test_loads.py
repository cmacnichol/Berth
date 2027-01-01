"""The decisions alone: no tasks, no engine, and the time is a number."""

import random
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

import pytest
from conftest import Files
from scheduling import GB, MODELS, an_omlx, at_paths, host, model, named

from berth.host_config import HostConfig
from berth.instance import EngineStatus, profile_key
from berth.loads import (
    NOT_IN_MEMORY,
    CannotLoadNow,
    Drop,
    Forward,
    HoldExpired,
    KeepProfile,
    Load,
    LoadFailed,
    Loads,
    Look,
    Measure,
    NotPossible,
    Phase,
    Prepare,
    Refuse,
    Rejected,
    Request,
    RequestState,
    Short,
    Start,
    State,
    Stop,
    UnknownName,
)
from berth.memory import HostMemory
from berth.profile import GivenOptions, exactly
from berth.resolve import Resolved

NOON = datetime(2026, 12, 22, 12, tzinfo=UTC)


class Host:
    """Loads with a clock. Instances start and stop when the test says so."""

    def __init__(
        self,
        *models: Resolved,
        config: HostConfig | None = None,
        rejected: dict[str, list[str]] | None = None,
    ) -> None:
        ids = count(1)
        self.loads = Loads(config or host(), new_id=lambda: str(next(ids)))
        self.now = 0.0
        self.log: list[str] = []
        """What was decided: `start a`, `stop a`, by the alias of the load."""
        self.preparing: dict[str, Load] = {}
        self.starting: list[Load] = []
        self.stopping: list[Load] = []
        self.placed: list[Request] = []
        self.hands_over = True
        """Whether a request with a place goes to its engine. Its client can have left by then."""
        self.refused: dict[Request, Exception] = {}
        self.unknown: set[str] = set()
        """Aliases that a multi-model engine finds only once it has nothing in memory."""
        self.not_there: set[str] = set()
        """Aliases that it has looked for in vain."""
        self.answers_looks = True
        self.looks: list[Load] = []
        self.memory_gb: float | None = None
        """What the host has. None: the system does not say."""
        self.others_gb = 0.0
        """What other programs take."""
        self.late_gb = 0.0
        """What is free by now, and what the system does not count as free yet."""
        self.takes_gb: dict[str, float] = {}
        """What a load really takes once loaded, by alias. Its size when it is not in here."""
        self.says_what_loads_take = True
        self.answers_measure = True
        self.measuring = 0
        self.measured = 0
        self.short: list[str] = []
        self.status = EngineStatus()
        """Of the multi-model engine, as the test has said last."""
        self.may_be_over = False
        """More can be reserved than there is, because the budget was lowered."""
        self.answers_profiles = True
        self.profiles: list[tuple[Load, GivenOptions]] = []
        """What it was asked to keep. The name it gives is the place in this list."""
        self.refuses: set[str] = set()
        """Options that it can keep no profile with."""
        self.names: dict[Request, str | None] = {}
        """The profile that each request was forwarded under."""
        self.rename(*models, rejected=rejected)

    def rename(self, *models: Resolved, rejected: dict[str, list[str]] | None = None) -> None:
        self.loads.set_names(named(*models), rejected or {}, self.now)
        self.decide()

    def decide(self) -> None:
        looks: list[Load] = []
        asked = len(self.profiles)
        for action in self.loads.decide(self.now, self.time_of_day()):
            match action:
                case Look(load, new_files):
                    self.log += [f"new files of {load.given.alias}"] if new_files else []
                    looks.append(load)
                case Prepare(load):
                    self.log.append(f"prepare {load.given.alias}")
                    self.preparing[load.given.alias] = load
                case Drop(load):
                    self.log.append(f"drop {load.given.alias}")
                    del self.preparing[load.given.alias]
                case Start(load):
                    assert load.given.has_files
                    self.log.append(f"start {load.given.alias}")
                    self.starting.append(load)
                case Stop(load):
                    self.log.append(f"stop {load.given.alias}")
                    self.stopping.append(load)
                case KeepProfile(load, settings):
                    self.profiles.append((load, settings))
                case Forward(request, load, profile):
                    assert request.load is load
                    self.placed.append(request)
                    self.names[request] = profile
                    gets = dict(load.given.profile.options)
                    if profile is not None:
                        settings = self.profiles[int(profile)][1]
                        key = profile_key(load.given.alias, settings)
                        assert self.status.profiles[key] == profile
                        gets |= settings
                    wants = request.given.profile.options
                    assert exactly(tuple(sorted(gets.items()))) == exactly(wants)
                    if self.hands_over and request.measurement is None:
                        self.loads.handed_over(request)
                case Refuse(request, error):
                    self.refused[request] = error
                case Measure():
                    assert self.measuring == 0, "one at a time"
                    self.measuring = 1
                case Short(load, reason):
                    self.short.append(f"{load.given.alias}: {reason}")
        state = self.state()
        for room in (*state.rooms, *state.maxima):
            assert room.used <= room.capacity or self.may_be_over
        assert state.failed_at.keys() == state.failed.keys()
        for one in state.loads:
            assert len(one.running_requests) == one.in_flight
            waits = one.queued and self.loads.find(one.id).asked_for  # type: ignore[union-attr]
            busy = one.in_flight or waits or one.draining
            idle = one.reported is Phase.LOADED and not busy
            assert (one.unloads_in_s is not None) == (idle and one.keep_loaded == "no")
        self.looks += looks
        for load in looks if self.answers_looks else []:
            alias = load.given.alias
            failure = "it is not there" if alias in self.not_there else None
            self.loads.looked(load, load.given, needs_empty=alias in self.unknown, failure=failure)
            self.decide()
        for number in range(asked, len(self.profiles)) if self.answers_profiles else ():
            self.keep(number)
        if self.measuring and self.answers_measure:
            self.measure()

    def keep(self, number: int) -> None:
        """The engine has the profile that it was asked for, or says that it can have none."""
        load, settings = self.profiles[number]
        name = None if self.refuses & {option for option, _ in settings} else str(number)
        key = profile_key(load.given.alias, settings)
        self.engine_is(replace(self.status, profiles={**self.status.profiles, key: name}))
        self.loads.profile_answered(load, settings)
        self.decide()

    def engine_is(self, status: EngineStatus, *lost: Load) -> None:
        self.status = status
        self.loads.engine_is("omlx", status, lost, self.now)
        self.decide()

    def measure(self) -> None:
        """Answers `Measure`: loaded models have all they take, and those that load nothing yet."""
        self.measuring, self.measured = 0, self.measured + 1
        has: dict[str, int] = {}
        engines: dict[str, int] = {}
        for load in self.state().loads:
            if load.phase not in NOT_IN_MEMORY:
                takes = round(self.takes_gb.get(load.alias, load.size / GB) * GB)
                has[load.id] = 0 if load.phase is Phase.LOADING else takes
                if load.engine != "llama":
                    engines[load.engine] = engines.get(load.engine, 0) + has[load.id]
        total = None if self.memory_gb is None else round(self.memory_gb * GB)
        free = None if total is None else total - round(self.others_gb * GB) - sum(has.values())
        if free is not None:
            free -= round(self.late_gb * GB)
        said = (has, engines) if self.says_what_loads_take else ({}, {})
        self.loads.measured(HostMemory(total, free, *said), self.now)
        self.decide()

    def wait(self, seconds: float) -> None:
        """Let time pass, deciding whenever something is due."""
        end = self.now + seconds
        while (at := self.loads.next_time()) is not None and at <= end:
            self.now = max(self.now, at)
            self.decide()
        self.now = end
        self.decide()

    def time_of_day(self) -> datetime:
        return NOON + timedelta(seconds=self.now)

    def ask(self, name: str) -> Request:
        request = self.loads.arrive(name, self.now, NOON)
        self.decide()
        return request

    def command(self, name: str) -> bool:
        """The user has it loaded, without a request. Whether that begins a new load."""
        _, is_new = self.loads.load(name, self.now)
        self.decide()
        return is_new

    def cancel(self, alias: str) -> None:
        self.loads.cancel(self.load(alias).id)
        self.decide()

    def is_prepared(self, alias: str) -> None:
        """The catalog has the files of this alias ready."""
        load = self.preparing.pop(alias)
        self.loads.prepared(load, at_paths(load.given), self.now)
        self.decide()

    def finish(self, *requests: Request, dropped: bool = False) -> None:
        for request in requests:
            self.loads.leave(request, self.now, engine_may_work_on=dropped)
            self.decide()

    def settle(self) -> None:
        """Every start and stop asked for succeeds at once."""
        while self.starting or self.stopping:
            if self.stopping:
                self.loads.stopped(self.stopping.pop(0))
            else:
                self.loads.ready(self.starting.pop(0), self.now)
            self.decide()

    def serve(self, name: str) -> None:
        """One request from start to end, a second long, so that last use differs."""
        request = self.ask(name)
        self.settle()
        assert request in self.placed
        self.now += 1
        self.finish(request)

    def serve_prepared(self, name: str, *, finish: bool = True) -> Request:
        """The same with the catalog source. The name has to be the alias."""
        request = self.ask(name)
        self.is_prepared(name)
        self.settle()
        assert request in self.placed
        self.now += 1
        if finish:
            self.finish(request)
        return request

    def counts(self) -> dict[str, int]:
        """The requests of each artifact, by its revision, which has the alias in it here."""
        counts = self.state().requests
        assert all(revision.startswith(f"{alias}@") for alias, revision in counts)
        return {revision: count for (_, revision), count in counts.items()}

    def state(self) -> State:
        return self.loads.state(self.now)

    def phases(self) -> dict[str, str]:
        return {load.alias: load.phase for load in self.state().loads}

    def load(self, alias: str) -> Any:
        [load] = [load for load in self.state().loads if load.alias == alias]
        return load


# --- Shared and distinct loads ---


def test_names_that_agree_share_one_load_and_one_start() -> None:
    berth = Host(model("a"), model("work", alias="a", idle_unload_s=60, memory_gb=7))
    first, second = berth.ask("a"), berth.ask("work")
    assert berth.log == ["start a"]
    berth.settle()
    assert berth.placed == [first]
    berth.finish(first)
    assert berth.placed == [first, second]
    load = berth.load("a")
    assert load.names == ["a", "work"]
    assert (load.size, load.size_stated) == (7 * GB, True)


@pytest.mark.parametrize(
    "setting",
    [
        {"context_length": 8192},
        {"parallel": 2},
        {"gpu_layers": 10},
        {"options": (("threads", 4),)},
        {"task": "embeddings"},
        {"draft": "d"},
    ],
)
def test_another_load_setting_is_another_load_with_its_own_memory(setting: dict[str, Any]) -> None:
    berth = Host(model("a", 4), model("work", 4, alias="a", **setting))
    berth.ask("a")
    berth.ask("work")
    assert berth.log == ["start a", "start a"]
    assert berth.state().rooms[0].used == 8 * GB


def test_a_shared_load_keeps_the_longest_idle_time() -> None:
    berth = Host(model("a", idle_unload_s=60), model("work", alias="a", idle_unload_s=300))
    berth.serve("a")
    berth.wait(299)
    assert berth.log == ["start a"]
    berth.wait(1)
    assert berth.log == ["start a", "stop a"]


def test_a_shared_load_is_resident_when_one_name_is() -> None:
    berth = Host(model("a", idle_unload_s=60), model("work", alias="a", resident=True))
    berth.settle()
    berth.wait(10_000)
    assert berth.log == ["start a"]


def test_a_changed_workload_affects_new_requests_only() -> None:
    berth = Host(model("work", 4, alias="a"), model("b", 4))
    running, queued = berth.ask("work"), berth.ask("work")
    berth.settle()
    berth.rename(model("work", 4, alias="b"), model("b", 4))
    assert berth.load("a").names == []
    new = berth.ask("work")
    berth.settle()
    berth.finish(running)
    assert [request.load.given.alias for request in berth.placed] == ["a", "b", "a"]
    assert berth.placed == [running, new, queued]
    berth.finish(queued)
    berth.wait(900)
    berth.settle()
    assert "a" not in berth.phases()


def test_a_request_queued_before_its_workload_changed_still_gets_its_load() -> None:
    berth = Host(model("work", alias="a"), model("b"))
    busy = berth.ask("b")
    berth.settle()
    queued = berth.ask("work")
    berth.rename(model("work", alias="b"), model("b"))
    berth.finish(busy)
    berth.settle()
    assert queued.load is not None
    assert queued.load.given.alias == "a"


# --- Revisions ---


def test_an_alias_that_moves_keeps_its_load_until_that_is_unloaded() -> None:
    berth = Host(model("a", 3, revision="r1", draft="d"))
    berth.serve("a")
    berth.rename(model("a", 5, revision="r2", draft="d"))
    berth.serve("a")
    assert berth.log == ["start a"]
    load = berth.load("a")
    assert load.revisions == {"model": "a@r1", "draft": "d@r1"}
    assert load.size == 3 * GB

    berth.loads.unload(load.id)
    berth.decide()
    berth.serve("a")
    moved = berth.load("a")
    assert moved.revisions == {"model": "a@r2", "draft": "d@r2"}
    assert moved.size == 5 * GB
    assert moved.id != load.id


def test_registered_models_have_no_revision() -> None:
    berth = Host(model("a"))
    berth.serve("a")
    assert berth.load("a").revisions == {}


# --- How many requests each artifact has had ---


def test_a_request_counts_for_every_artifact_of_its_load() -> None:
    coder = replace(
        model("a", revision="r1", draft="d"),
        needed_files={"mmproj": MODELS / "eyes.gguf"},
        dependencies={"mmproj": "eyes"},
        revisions={"model": "a@r1", "mmproj": "eyes@r7", "draft": "d@r2"},
    )
    berth = Host(coder)
    assert berth.counts() == {}
    berth.serve("a")
    assert berth.state().requests == {
        ("a", "a@r1"): 1,
        ("eyes", "eyes@r7"): 1,
        ("d", "d@r2"): 1,
    }
    berth.serve("a")
    assert berth.counts() == {"a@r1": 2, "eyes@r7": 2, "d@r2": 2}


def test_an_artifact_that_a_load_has_twice_counts_once() -> None:
    """A draft that is bundled with its model has the model's alias and revision."""
    berth = Host(model("a", revision="r1", draft="a"))
    berth.serve("a")
    assert berth.counts() == {"a@r1": 1}


def test_a_request_without_a_place_is_not_counted() -> None:
    berth = Host(
        model("a", revision="r1"), model("big", 11, revision="r1"), rejected={"bad": ["it is"]}
    )
    for name, error in {"nobody": UnknownName, "bad": Rejected}.items():
        with pytest.raises(error):
            berth.ask(name)
    assert isinstance(berth.refused[berth.ask("big")], Rejected)
    failed = berth.ask("a")
    berth.loads.failed(berth.starting.pop(), "it did not start")
    berth.decide()
    assert isinstance(berth.refused[failed], LoadFailed)
    assert berth.counts() == {}

    running, left, expired = berth.ask("a"), berth.ask("a"), berth.ask("a")
    berth.settle()
    berth.finish(left)
    berth.wait(120)
    assert isinstance(berth.refused[expired], HoldExpired)
    berth.finish(running)
    assert berth.placed == [running]
    assert berth.counts() == {"a@r1": 1}


def test_a_place_alone_is_not_counted() -> None:
    berth = Host(model("a", revision="r1"))
    berth.hands_over = False
    berth.serve("a")
    assert berth.counts() == {}


def test_the_counts_outlive_the_load() -> None:
    berth = Host(model("a", revision="r1"), model("b", revision="r1"))
    berth.serve("a")
    berth.serve("b")  # which evicts it
    assert berth.log[-2:] == ["stop a", "start b"]
    assert berth.counts() == {"a@r1": 1, "b@r1": 1}
    berth.loads.reload(berth.load("b").id)
    berth.decide()
    berth.settle()
    assert berth.log[-2:] == ["stop b", "start b"]
    assert berth.counts() == {"a@r1": 1, "b@r1": 1}
    berth.serve("b")
    berth.wait(900)
    berth.settle()
    assert berth.phases() == {}
    assert berth.counts() == {"a@r1": 1, "b@r1": 2}


def test_the_counts_outlive_the_workload() -> None:
    berth = Host(model("work", 4, alias="a", revision="r1"))
    berth.serve("work")
    berth.rename(model("work", 4, alias="b", revision="r1"))
    berth.serve("work")
    assert berth.counts() == {"a@r1": 1, "b@r1": 1}
    berth.rename()
    berth.wait(900)
    berth.settle()
    assert berth.phases() == {}
    assert berth.counts() == {"a@r1": 1, "b@r1": 1}


def test_an_older_load_counts_for_the_older_revision() -> None:
    berth = Host(model("a", revision="r1", draft="d"))
    berth.serve("a")
    berth.rename(model("a", revision="r2", draft="d"))
    berth.serve("a")
    assert berth.counts() == {"a@r1": 2, "d@r1": 2}
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.serve("a")
    assert berth.counts() == {"a@r1": 2, "d@r1": 2, "a@r2": 1, "d@r2": 1}


def test_two_loads_of_one_revision_share_a_count() -> None:
    berth = Host(
        model("a", 4, revision="r1"),
        model("wide", 4, alias="a", revision="r1", context_length=8192),
    )
    berth.serve("a")
    berth.serve("wide")
    assert berth.phases() == {"a": "loaded"} and len(berth.state().loads) == 2
    assert berth.counts() == {"a@r1": 2}


def test_registered_models_are_not_counted() -> None:
    berth = Host(model("a", draft="d"))
    berth.serve("a")
    assert berth.counts() == {}


# --- Admission ---


def test_loads_that_start_together_do_not_overspend() -> None:
    berth = Host(model("a", 4), model("b", 4), model("c", 4))
    for name in "abc":
        berth.ask(name)
    assert berth.log == ["start a", "start b"]
    assert berth.phases() == {"a": "loading", "b": "loading", "c": "waiting"}


def test_memory_stays_reserved_until_the_instance_is_gone() -> None:
    berth = Host(model("a"), model("b"))
    berth.serve("a")
    berth.ask("b")
    assert berth.log == ["start a", "stop a"]
    assert berth.phases() == {"a": "unloading", "b": "waiting"}
    berth.settle()
    assert berth.log[2:] == ["start b"]


def test_a_later_load_does_not_take_room_that_was_made_for_an_earlier_one() -> None:
    berth = Host(model("a", 6), model("b", 8), model("c", 3))
    berth.serve("a")
    berth.ask("b")  # evicts a
    berth.ask("c")  # would fit beside a, but not beside b
    assert berth.log == ["start a", "stop a"]
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_a_small_load_may_pass_one_that_waits_for_a_busy_model() -> None:
    berth = Host(model("a", 6), model("b", 8), model("c", 3))
    berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.ask("c")
    assert berth.log == ["start a", "start c"]


def test_a_load_that_can_never_fit_is_refused_with_the_reason() -> None:
    berth = Host(model("big", 11), model("a", 6))
    berth.serve("a")
    request = berth.ask("big")
    assert isinstance(berth.refused[request], Rejected)
    reason = "needs 11 GB and the resident models leave 10 GB of 10 GB"
    assert str(berth.refused[request]) == reason
    assert berth.state().rejected == {"big": [reason]}
    assert berth.log == ["start a"]  # nothing was unloaded for it


def test_only_what_the_resident_models_leave_counts() -> None:
    berth = Host(model("r", 5, resident=True), model("a", 6), model("b", 5))
    assert isinstance(berth.refused[berth.ask("a")], Rejected)
    assert berth.ask("b") not in berth.refused


def test_a_new_resident_mark_refuses_requests_that_can_no_longer_fit() -> None:
    berth = Host(model("a", 6), model("b", 6))
    busy = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.rename(model("a", 6, resident=True), model("b", 6))
    assert isinstance(berth.refused[waiting], Rejected)
    assert busy not in berth.refused


def test_resident_models_that_do_not_fit_together_change_nothing() -> None:
    berth = Host(model("a"))
    with pytest.raises(ValueError, match="resident models need 12 GB"):
        berth.loads.set_names(
            named(model("b", resident=True), model("c", resident=True)), {}, berth.now
        )
    assert berth.ask("a") not in berth.refused


def test_unknown_and_rejected_names() -> None:
    berth = Host(model("a"), rejected={"broken": ["one reason", "another"]})
    with pytest.raises(UnknownName):
        berth.ask("nobody")
    with pytest.raises(Rejected, match="one reason; another"):
        berth.ask("broken")
    assert berth.state().rejected == {"broken": ["one reason", "another"]}


def test_an_engine_pool_is_reserved_and_its_models_compete_only_with_each_other() -> None:
    config = host(budget_gb=10, pool_gb=4)
    pooled = {"engine": "omlx", "context_length": None}
    berth = Host(
        model("a", 6),
        model("m", 3, **pooled),
        model("n", 3, **pooled),
        model("b", 7),
        config=config,
    )
    assert isinstance(berth.refused[berth.ask("b")], Rejected)  # 4 of the 10 GB are the pool's
    berth.serve("m")
    berth.serve("a")
    berth.serve("n")
    assert berth.log == ["start m", "start a", "stop m", "start n"]
    assert {room.engine: room.capacity for room in berth.state().rooms} == {
        None: 6 * GB,
        "omlx": 4 * GB,
    }


def test_one_model_engines_share_what_the_pools_leave() -> None:
    llama = host().engines["llama"].model_dump(mode="json", exclude={"program", "ports"})
    program = " ".join(host().engines["llama"].program)
    engines = {
        "llama": llama | {"program": program, "ports": "9100-9119"},
        "second": llama | {"program": program, "ports": "9200-9219"},
    }
    berth = Host(
        model("a", 4),
        model("b", 4, engine="second"),
        model("c", 6, engine="second"),
        config=host(budget_gb=10, engines=engines),
    )
    berth.serve("a")
    berth.serve("b")
    assert berth.log == ["start a", "start b"]  # both are loaded
    berth.serve("c")  # only the one used longest ago has to go, whichever engine has it
    assert berth.log[2:] == ["stop a", "start c"]


# --- A multi-model engine ---


def pooled(name: str, gb: float = 3, **settings: Any) -> Resolved:
    return model(name, gb, engine="omlx", context_length=None, **settings)


def attached(*models: Resolved, pool_gb: float = 8) -> Host:
    return Host(*models, config=host(budget_gb=10, pool_gb=pool_gb))


def engine_is(berth: Host, status: EngineStatus, *lost: str) -> None:
    gone = [berth.loads.find(berth.load(alias).id) for alias in lost]
    berth.engine_is(status, *(load for load in gone if load))


AWAY = EngineStatus(away="engine omlx does not answer")
NO_LIST = EngineStatus(blocked="engine omlx cannot list its models")
BLOCKED = EngineStatus(blocked="engine omlx has a model in memory that Berth did not load")


def test_one_model_with_other_load_settings_replaces_the_idle_load_though_both_would_fit() -> None:
    berth = attached(pooled("a"), pooled("embed", alias="a", task="embeddings"), pooled("b", 2))
    berth.serve("b")
    berth.serve("a")
    berth.ask("embed")
    assert berth.log == ["start b", "start a", "stop a"]  # not started beside it
    berth.settle()
    assert berth.log[3:] == ["start a"]
    assert len(berth.placed) == 3


def test_two_aliases_of_the_same_files_are_one_model_to_the_engine() -> None:
    first = pooled("a")
    berth = attached(first, replace(pooled("other"), real_model=first.model))
    berth.serve("a")
    berth.serve("other")
    assert berth.log == ["start a", "stop a", "start other"]


def test_a_parallel_limit_is_not_a_load_setting_there() -> None:
    berth = attached(pooled("a"), pooled("work", alias="a", parallel=4))
    berth.serve("a")
    berth.serve("work")
    assert berth.log == ["start a"]


def test_a_busy_load_of_the_same_model_is_drained_after_30_seconds() -> None:
    berth = attached(pooled("a"), pooled("embed", alias="a", task="embeddings"))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("embed")
    berth.wait(29)
    later = berth.ask("a")
    berth.wait(1)
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]
    assert waiting in berth.placed
    assert later not in berth.placed
    berth.finish(waiting)  # and back again, now that the other one is idle
    berth.settle()
    assert later in berth.placed


def test_a_resident_load_of_the_same_model_is_never_replaced() -> None:
    berth = attached(pooled("a", resident=True), pooled("embed", alias="a", task="embeddings"))
    berth.settle()
    waiting = berth.ask("embed")
    berth.wait(130)
    assert berth.log == ["start a"]
    assert "in use with other load settings" in str(berth.refused[waiting])


def test_replacing_a_model_that_needs_more_room_unloads_nothing_in_vain() -> None:
    berth = attached(
        pooled("a", 3),
        pooled("embed", 6, alias="a", task="embeddings", memory_gb=6),
        pooled("b", 3),
        pooled("r", 2, resident=True),
    )
    berth.settle()
    running = berth.ask("b")
    berth.settle()
    berth.serve("a")
    berth.ask("embed")
    assert berth.log == ["start r", "start b", "start a"]  # `a` alone would not be enough
    berth.finish(running)
    assert sorted(berth.log[3:]) == ["stop a", "stop b"]
    berth.settle()
    assert berth.log[5:] == ["start a"]


def test_the_engine_is_asked_before_anything_is_unloaded_for_a_load() -> None:
    berth = attached(pooled("a", 6), pooled("b", 6))
    berth.serve("a")
    berth.answers_looks = False
    waiting = berth.ask("b")
    assert berth.log == ["start a"]
    assert berth.loads.waits_in("omlx")
    engine_is(berth, NO_LIST)
    [asked] = berth.looks[-1:]
    berth.loads.looked(asked, asked.given)
    berth.decide()
    berth.wait(60)
    assert berth.log == ["start a"]
    berth.answers_looks = True
    engine_is(berth, EngineStatus())
    assert len(berth.looks) == 3  # `a`, and `b` twice: it could not say the first time
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed
    assert not berth.loads.waits_in("omlx")


def test_requests_are_refused_while_the_engine_can_load_nothing_for_long() -> None:
    """Only those for what is not loaded. A resident load waits without a request."""
    names = pooled("a", 4), pooled("b", 4)
    berth = attached(*names)
    berth.answers_looks = False
    berth.rename(*names, pooled("r", 2, resident=True))
    waiting = berth.ask("b")
    engine_is(berth, replace(NO_LIST, refuses=True))
    assert isinstance(berth.refused[waiting], CannotLoadNow)
    assert "cannot list its models" in str(berth.refused[waiting])
    assert berth.phases() == {"r": "waiting"}
    later = berth.ask("a")
    assert isinstance(berth.refused[later], CannotLoadNow)

    berth.answers_looks = True
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.phases() == {"r": "loaded"}
    berth.serve("a")
    engine_is(berth, replace(NO_LIST, refuses=True))
    assert berth.ask("a") in berth.placed
    assert berth.log == ["start r", "start a"]


def test_a_later_answer_about_a_resident_load_does_not_cost_it_its_turn() -> None:
    berth = attached(pooled("b", 2))
    berth.answers_looks = False
    berth.rename(pooled("r", 6, resident=True), pooled("b", 2))
    berth.ask("b")
    resident, other = sorted(berth.looks, key=lambda load: load.given.alias, reverse=True)
    berth.loads.looked(other, other.given)
    berth.decide()
    assert berth.log == []
    berth.loads.looked(resident, resident.given)
    berth.decide()
    assert berth.log == ["start r", "start b"]


def test_an_answer_about_files_that_were_edited_since_is_asked_for_again() -> None:
    berth = attached(pooled("a"))
    berth.answers_looks = False
    berth.ask("a")
    [load] = berth.looks
    given = load.given
    berth.rename(replace(pooled("a"), model=MODELS / "new", real_model=MODELS / "new"))
    berth.loads.looked(load, given)
    berth.decide()
    assert berth.log == []
    berth.loads.looked(load, load.given)
    berth.decide()
    assert berth.log == ["start a"]


def test_a_drain_goes_on_when_another_load_becomes_ready() -> None:
    berth = attached(pooled("a", 5), pooled("b", 5), pooled("c", 2))
    running = berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(20)
    berth.ask("c")
    berth.wait(10)
    held = berth.ask("a")
    berth.settle()  # `c`
    assert held not in berth.placed
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "start c", "stop a", "start b"]


def test_a_reload_is_refused_while_the_engine_can_load_nothing() -> None:
    berth = attached(pooled("a"))
    berth.serve("a")
    engine_is(berth, NO_LIST)
    with pytest.raises(NotPossible, match="cannot list its models"):
        berth.loads.reload(berth.load("a").id)
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    assert berth.log == ["start a", "stop a"]


def test_nothing_starts_or_is_forwarded_while_the_engine_is_away() -> None:
    berth = attached(pooled("a", idle_unload_s=60), pooled("b", 6), model("g", 2))
    berth.serve("a")
    engine_is(berth, AWAY)
    loaded, other = berth.ask("a"), berth.ask("b")
    berth.serve("g")  # the other engine does not notice
    berth.wait(130)
    assert berth.log == ["start a", "start g"]
    assert str(berth.refused[loaded]) == str(berth.refused[other]) == AWAY.away
    assert isinstance(berth.refused[loaded], HoldExpired)


def test_a_model_that_is_still_there_goes_on_when_the_engine_is_back() -> None:
    berth = attached(pooled("a"))
    berth.serve("a")
    engine_is(berth, AWAY)
    waiting = berth.ask("a")
    engine_is(berth, EngineStatus())
    assert waiting in berth.placed
    assert berth.log == ["start a"]


def test_only_what_was_loaded_is_reported_as_unknown_while_the_engine_is_away() -> None:
    berth = attached(pooled("a", 1), pooled("b", 1), pooled("c", 1), model("g", 1))
    for name in "abg":
        berth.serve(name)
    berth.loads.unload(berth.load("b").id)
    berth.ask("c")

    def seen() -> dict[str, tuple[str, str]]:
        return {load.alias: (load.phase, load.reported) for load in berth.state().loads}

    before = seen()
    assert before == {
        "a": ("loaded", "loaded"),
        "b": ("unloading", "unloading"),
        "c": ("loading", "loading"),
        "g": ("loaded", "loaded"),
    }
    engine_is(berth, AWAY)
    assert seen() == before | {"a": ("loaded", "unknown")}
    engine_is(berth, EngineStatus())
    assert seen() == before


def test_nobody_can_say_when_an_idle_load_is_unloaded_while_its_engine_is_away() -> None:
    berth = attached(pooled("a", idle_unload_s=60))
    berth.serve("a")
    engine_is(berth, AWAY)
    berth.wait(50)
    assert berth.load("a").unloads_in_s is None
    engine_is(berth, EngineStatus())
    assert berth.load("a").unloads_in_s == 10


def test_an_engine_that_was_started_again_loads_for_those_waiting_and_its_residents() -> None:
    berth = attached(pooled("a"), pooled("b", 1), pooled("r", 1, resident=True))
    berth.settle()
    berth.serve("a")
    berth.serve("b")
    engine_is(berth, AWAY)
    waiting = berth.ask("a")
    engine_is(berth, EngineStatus(), "a", "b", "r")
    berth.settle()
    assert waiting in berth.placed
    assert sorted(berth.log[-2:]) == ["start a", "start r"]
    assert berth.log.count("start b") == 1  # nobody asked for it


def test_a_resident_model_waits_for_an_engine_that_has_not_answered_yet() -> None:
    loads = attached()
    engine_is(loads, AWAY)
    loads.rename(pooled("r", resident=True))
    loads.wait(1000)
    assert loads.log == []
    engine_is(loads, EngineStatus())
    assert loads.log == ["start r"]


def test_a_model_that_something_else_unloads_is_forgotten_and_not_loaded_at_once() -> None:
    berth = attached(pooled("a", resident=True))
    berth.settle()
    running, queued = berth.ask("a"), berth.ask("a")
    berth.wait(3)
    engine_is(berth, EngineStatus(), "a")
    berth.finish(running)
    berth.settle()
    assert berth.state().failed_at == {"a": NOON + timedelta(seconds=3)}
    assert isinstance(berth.refused[queued], LoadFailed)
    assert berth.log == ["start a", "stop a"]
    berth.serve("a")
    assert berth.log == ["start a", "stop a", "start a"]


def test_a_model_berth_did_not_load_keeps_new_loads_out_and_nothing_is_evicted() -> None:
    berth = attached(pooled("a", 5), pooled("b", 5))
    berth.serve("a")
    engine_is(berth, BLOCKED)
    waiting = berth.ask("b")
    berth.wait(60)
    berth.serve("a")  # what is loaded goes on answering
    assert berth.log == ["start a"]
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed


def test_an_unload_by_hand_waits_until_the_engine_is_back() -> None:
    berth = attached(pooled("a"))
    berth.serve("a")
    engine_is(berth, AWAY)
    berth.loads.unload(berth.load("a").id)
    berth.wait(10)
    assert berth.log == ["start a"]
    engine_is(berth, EngineStatus())
    assert berth.log == ["start a", "stop a"]


# --- Eviction ---


def test_the_least_recently_used_idle_load_is_evicted_first() -> None:
    berth = Host(model("a", 3), model("b", 3), model("c", 3), model("d", 3))
    for name in "abca":
        berth.serve(name)
    berth.ask("d")
    assert berth.log[3:] == ["stop b"]


def test_a_load_whose_room_does_not_help_is_not_evicted() -> None:
    berth = Host(model("small", 1), model("large", 8), model("d", 8))
    berth.serve("small")
    berth.serve("large")
    berth.ask("d")
    assert berth.log[2:] == ["stop large"]


def test_busy_and_resident_loads_are_not_evicted() -> None:
    berth = Host(model("r", 2, resident=True), model("a", 4), model("b", 4), model("c", 4))
    berth.settle()
    busy = berth.ask("a")
    berth.settle()
    berth.serve("b")
    berth.ask("c")
    berth.settle()
    assert berth.log == ["start r", "start a", "start b", "stop b", "start c"]
    assert berth.load("a").in_flight == 1
    berth.finish(busy)


def test_nothing_is_evicted_when_it_would_not_be_enough() -> None:
    berth = Host(model("busy", 5), model("idle", 4), model("c", 6))
    berth.ask("busy")
    berth.settle()
    berth.serve("idle")
    waiting = berth.ask("c")
    berth.wait(29)
    berth.finish(waiting)  # its client gives up
    berth.wait(100)
    assert berth.log == ["start busy", "start idle"]


def test_an_idle_load_is_unloaded_after_its_own_time() -> None:
    berth = Host(model("a", 3), model("b", 3, idle_unload_s=60))
    berth.serve("a")
    berth.serve("b")
    berth.wait(60)
    assert berth.log == ["start a", "start b", "stop b"]
    berth.wait(838)
    assert berth.log[3:] == []
    berth.wait(1)
    assert berth.log[3:] == ["stop a"]


def test_state_says_when_an_idle_load_is_unloaded() -> None:
    berth = Host(model("a", idle_unload_s=60))
    first = berth.ask("a")
    assert berth.load("a").unloads_in_s is None  # it is loading
    berth.settle()
    berth.wait(500)
    assert berth.load("a").unloads_in_s is None  # it is busy
    berth.finish(first)
    assert berth.load("a").unloads_in_s == 60
    berth.wait(45)
    assert berth.load("a").unloads_in_s == 15
    berth.serve("a")
    assert berth.load("a").unloads_in_s == 60
    berth.wait(59.5)
    assert berth.load("a").unloads_in_s == 0.5
    berth.wait(0.5)
    assert berth.log == ["start a", "stop a"]
    assert berth.load("a").unloads_in_s is None


def test_the_time_to_the_idle_unload_follows_an_edit() -> None:
    berth = Host(model("a", idle_unload_s=600))
    berth.serve("a")
    berth.wait(100)
    berth.rename(model("a", idle_unload_s=300))
    assert berth.load("a").unloads_in_s == 200  # its last use is still the request
    berth.rename(model("a", idle_unload_s=1000))
    assert berth.load("a").unloads_in_s == 900
    berth.rename(model("a", idle_unload_s=300))
    berth.wait(199)
    assert berth.log == ["start a"]
    berth.wait(1)
    assert berth.log == ["start a", "stop a"]


def test_names_that_share_a_load_have_the_time_of_the_longest() -> None:
    short, long = model("a", idle_unload_s=60), model("work", alias="a", idle_unload_s=300)
    berth = Host(short, long)
    berth.serve("a")
    berth.wait(50)
    assert berth.load("a").unloads_in_s == 250
    berth.rename(short)
    assert berth.load("a").unloads_in_s == 10
    berth.rename(short, replace(long, profile=replace(long.profile, keep_loaded="always")))
    assert berth.load("a").unloads_in_s is None
    berth.rename(short, long)
    assert berth.load("a").unloads_in_s == 250
    berth.rename(long)
    berth.wait(250)
    assert berth.log == ["start a", "stop a"]


def test_a_long_answer_is_not_idle() -> None:
    berth = Host(model("a", idle_unload_s=60))
    request = berth.ask("a")
    berth.settle()
    berth.wait(1000)
    berth.finish(request)
    berth.wait(59)
    assert berth.log == ["start a"]
    berth.wait(1)
    assert berth.log == ["start a", "stop a"]


# --- Draining for room ---


def test_a_busy_model_is_drained_after_30_seconds() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(29)
    assert berth.load("a").draining is None
    berth.wait(1)
    assert berth.load("a").draining == "room"
    late = berth.ask("a")
    assert late not in berth.placed  # new requests queue
    assert berth.log == ["start a"]  # the running one finishes
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert berth.placed == [running, waiting]


def test_two_busy_models_take_turns() -> None:
    """Steady traffic to both: each new turn starts 30 s after the other began to wait."""
    berth = Host(model("a"), model("b"))
    requests = {name: [berth.ask(name) for _ in range(2)] for name in "ab"}
    berth.settle()
    turns = []
    for _ in range(200):
        berth.wait(1)
        for name in "ab":
            for request in list(requests[name]):
                if request in berth.placed or request in berth.refused:
                    berth.finish(request)
                    requests[name].remove(request)
                    requests[name].append(berth.ask(name))
        berth.settle()
        loaded = "".join(berth.phases()[name] == "loaded" and name or "" for name in "ab")
        if not turns or turns[-1][0] != loaded:
            turns.append((loaded, berth.now))
    assert [name for name, _ in turns] == list("abababa")
    gaps = [later[1] - earlier[1] for earlier, later in zip(turns, turns[1:], strict=False)]
    assert gaps == [29, 30, 30, 30, 30, 30]  # the first turn is seen only after a second
    assert not berth.refused


def test_a_new_load_first_answers_all_that_queued_for_it() -> None:
    berth = Host(model("a"), model("b"))
    busy = berth.ask("a")
    berth.settle()
    queued = [berth.ask("b") for _ in range(3)]
    berth.wait(30)
    berth.finish(busy)
    berth.settle()
    berth.ask("a")
    berth.wait(35)  # a has waited long enough, b still has the three to answer
    late = berth.ask("b")
    seen = []
    for request in queued:
        seen.append(berth.load("b").draining)
        berth.finish(request)
    assert seen == [None, None, "room"]  # it may drain while it answers the last of them
    assert set(queued) <= set(berth.placed)
    assert late not in berth.placed
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b", "stop b", "start a"]


def test_a_drain_is_taken_back_when_nobody_waits_for_it() -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(30)
    queued = berth.ask("a")
    berth.finish(waiting)
    assert berth.load("a").draining is None
    berth.finish(running)
    assert queued in berth.placed
    assert berth.log == ["start a"]


def test_a_resident_model_is_never_drained_for_room() -> None:
    config = host(hold_s=1000)
    berth = Host(model("r", 4, resident=True), model("a", 4), model("b", 6), config=config)
    berth.settle()
    berth.ask("r")
    berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(500)
    assert berth.load("r").draining is None
    assert berth.load("a").draining == "room"


def test_one_model_that_makes_room_is_drained_before_two_that_do() -> None:
    berth = Host(model("a", 2), model("b", 2), model("c", 6), model("d", 5))
    for name in "abc":
        berth.ask(name)
        berth.settle()
        berth.now += 1
    berth.ask("d")
    berth.wait(30)
    assert [berth.load(name).draining for name in "abc"] == [None, None, "room"]


def test_an_idle_model_is_kept_until_the_drained_one_is_done() -> None:
    berth = Host(model("idle", 4), model("busy", 6), model("c", 9))
    berth.serve("idle")
    running = berth.ask("busy")
    berth.settle()
    berth.ask("c")
    berth.wait(30)
    assert berth.log == ["start idle", "start busy"]
    berth.finish(running)
    berth.settle()
    assert berth.log[2:] == ["stop busy", "stop idle", "start c"]


def test_room_that_is_being_drained_is_kept_for_the_one_that_waited() -> None:
    berth = Host(model("a", 6), model("b", 8), model("c", 3))
    running = berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(30)
    berth.ask("c")  # fits beside a, but b has a claim now
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_no_model_is_drained_when_that_takes_as_long_as_the_hold() -> None:
    berth = Host(model("a"), model("b"), config=host(drain_after_s=120, hold_s=120))
    berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(500)
    assert isinstance(berth.refused[waiting], HoldExpired)
    assert berth.load("a").draining is None


# --- Resident models ---


def test_resident_models_load_at_start_without_a_request() -> None:
    berth = Host(model("r", 3, resident=True), model("s", 3, resident=True), model("a", 3))
    assert berth.log == ["start r", "start s"]
    berth.settle()
    assert berth.phases() == {"r": "loaded", "s": "loaded"}


def test_a_new_resident_mark_loads_the_model_and_goes_first() -> None:
    berth = Host(model("a"), model("b", 4), model("c", 4))
    busy = berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.settle()
    berth.ask("c")
    berth.rename(model("a"), model("b", 4), model("c", 4), model("r", 6, resident=True))
    berth.wait(30)
    berth.finish(busy)
    berth.settle()
    assert berth.log == ["start a", "start b", "stop a", "start r"]


@pytest.mark.parametrize(
    ("make", "config"),
    [(model, host(budget_gb=8)), (pooled, host(budget_gb=10, pool_gb=8))],
    ids=["llama-server", "omlx"],
)
def test_a_drain_for_room_ends_when_the_model_becomes_resident(
    make: Callable[..., Resolved], config: HostConfig
) -> None:
    berth = Host(make("a", 5, parallel=2), make("b", 5), config=config)
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(30)
    queued = berth.ask("a")
    assert berth.load("a").draining == "room"
    assert queued not in berth.placed
    berth.rename(make("a", 5, parallel=2, resident=True), make("b", 5))
    assert isinstance(berth.refused[waiting], Rejected)  # it can never fit now
    assert berth.load("a").draining is None
    assert queued in berth.placed
    berth.finish(running, queued)
    berth.wait(2000)
    assert berth.log == ["start a"]
    assert berth.phases() == {"a": "loaded"}


@pytest.mark.parametrize("measuring", [False, True])
def test_another_model_makes_room_when_the_drained_one_becomes_resident(measuring: bool) -> None:
    """Also when nothing is decided about room, because the host's memory is being measured."""
    berth = on(50, model("a", 4), model("c", 4), model("b", 5), budget_gb=10)
    busy = {}
    for name in "ac":
        busy[name] = berth.ask(name)
        berth.settle()
        berth.now += 1
    waiting = berth.ask("b")
    berth.wait(30)
    assert [berth.load(name).draining for name in "ac"] == ["room", None]
    if measuring:
        berth.answers_measure = False
        berth.wait(2)
    berth.rename(model("a", 4, resident=True), model("c", 4), model("b", 5))
    berth.finish(busy["a"])
    if measuring:
        berth.answers_measure = True
        berth.measure()
    assert [berth.load(name).draining for name in "ac"] == [None, "room"]
    berth.finish(busy["c"])
    berth.settle()
    assert berth.log == ["start a", "start c", "stop c", "start b"]
    assert waiting in berth.placed


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_resident_mark_does_not_take_back_an_unload_by_hand(cancelled: bool) -> None:
    berth = Host(model("a"), model("b"))
    running = berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(30)  # it is drained for b before the user asks for that too
    berth.loads.unload(berth.load("a").id)
    berth.rename(model("a", resident=True), model("b"))
    assert berth.load("a").draining == "unload"
    if cancelled:
        berth.cancel("a")
        assert berth.load("a").draining is None
    berth.finish(running)
    berth.settle()
    berth.wait(2000)
    assert berth.log == (["start a"] if cancelled else ["start a", "stop a"])


def test_a_model_that_becomes_resident_stays_though_its_engine_should_be_emptied() -> None:
    berth = attached(pooled("a"), pooled("new"))
    berth.unknown = {"new"}
    running = berth.ask("a")
    berth.settle()
    new = berth.ask("new")
    berth.wait(30)
    assert berth.load("a").draining == "room"
    berth.rename(pooled("a", resident=True), pooled("new"))
    assert "a resident model stays there" in str(berth.refused[new])
    berth.finish(running)
    berth.wait(2000)
    assert berth.log == ["start a"]


def test_a_model_that_becomes_resident_stays_though_it_is_needed_with_other_settings() -> None:
    berth = attached(pooled("a"), pooled("embed", alias="a", task="embeddings"))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("embed")
    berth.wait(30)
    assert [load.draining for load in berth.state().loads] == ["room", None]
    berth.rename(pooled("a", resident=True), rejected={"embed": ["a is resident"]})
    berth.finish(running)
    berth.wait(2000)
    assert berth.log == ["start a"]
    assert "in use with other load settings" in str(berth.refused[waiting])


def test_a_failed_resident_load_is_shown_and_tried_again_on_the_next_request() -> None:
    berth = Host(model("r", resident=True))
    berth.loads.failed(berth.starting.pop(), "bad file")
    berth.decide()
    berth.wait(1000)
    assert berth.log == ["start r"]
    assert berth.state().failed == {"r": "bad file"}
    assert berth.state().failed_at == {"r": NOON}
    berth.serve("r")
    assert berth.log == ["start r", "start r"]
    assert berth.state().failed == berth.state().failed_at == {}


def test_a_failure_has_its_own_time_for_every_name_until_a_load_works() -> None:
    berth = Host(model("a"), model("work", alias="a"), model("b"))
    berth.wait(10)
    berth.ask("a")
    berth.wait(5)
    berth.loads.failed(berth.starting.pop(), "bad file")
    berth.decide()
    first = NOON + timedelta(seconds=15)
    assert berth.state().failed_at == {"a": first, "work": first}
    berth.wait(100)
    berth.ask("work")
    assert berth.state().failed_at == {"a": first, "work": first}  # until this one has ended
    berth.wait(5)
    berth.loads.failed(berth.starting.pop(), "bad file")  # the same again is another failure
    berth.decide()
    second = NOON + timedelta(seconds=120)
    assert berth.state().failed_at == {"a": second, "work": second}
    berth.serve("a")
    assert berth.state().failed == berth.state().failed_at == {}


# --- Unload and reload by hand ---


@pytest.mark.parametrize("resident", [False, True])
def test_unloading_a_busy_model_drains_it(resident: bool) -> None:
    berth = Host(model("a", resident=resident))
    running = berth.ask("a")
    berth.settle()
    queued = berth.ask("a")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    assert berth.load("a").draining == "unload"
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]  # the queued request loads it again
    assert berth.placed == [running, queued]


def test_an_unloaded_resident_model_stays_away_until_a_request() -> None:
    berth = Host(model("r", resident=True))
    berth.settle()
    berth.loads.unload(berth.load("r").id)
    berth.decide()
    berth.settle()
    berth.wait(1000)
    assert berth.phases() == {}
    berth.serve("r")
    assert berth.log == ["start r", "stop r", "start r"]


@pytest.mark.parametrize("resident", [False, True])
def test_reloading_takes_the_current_revision_without_a_request(resident: bool) -> None:
    berth = Host(model("a", revision="r1", resident=resident))
    running = berth.ask("a")
    berth.settle()
    berth.rename(model("a", revision="r2", resident=resident))
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    assert berth.load("a").draining == "reload"
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]
    assert berth.load("a").revisions == {"model": "a@r2"}


def test_a_reload_waits_until_the_old_instance_is_gone() -> None:
    berth = Host(model("a", 3))  # there is room for both
    berth.serve("a")
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    berth.wait(10)
    assert berth.log == ["start a", "stop a"]
    berth.settle()
    assert berth.log == ["start a", "stop a", "start a"]


def test_a_waiting_unload_can_be_cancelled() -> None:
    berth = Host(model("a"))
    running = berth.ask("a")
    berth.settle()
    queued = berth.ask("a")
    load_id = berth.load("a").id
    berth.loads.unload(load_id)
    berth.decide()
    berth.loads.cancel(load_id)
    berth.decide()
    berth.finish(running)
    assert queued in berth.placed
    assert berth.log == ["start a"]
    with pytest.raises(NotPossible):
        berth.loads.cancel(load_id)


def test_only_a_loaded_model_can_be_unloaded() -> None:
    berth = Host(model("a"))
    with pytest.raises(NotPossible):
        berth.loads.unload("nothing")
    berth.ask("a")
    with pytest.raises(NotPossible, match="not ready"):
        berth.loads.unload(berth.load("a").id)


# --- Queue, hold, failures ---


def test_requests_queue_in_order_up_to_the_parallel_limit() -> None:
    berth = Host(model("a", parallel=2))
    requests = [berth.ask("a") for _ in range(5)]
    berth.settle()
    assert berth.placed == requests[:2]
    assert (berth.load("a").in_flight, berth.load("a").queued) == (2, 3)
    berth.finish(requests[1])
    berth.finish(requests[3])  # its client leaves the queue
    berth.finish(requests[0])
    assert berth.placed == [requests[0], requests[1], requests[2], requests[4]]


def test_the_hold_covers_a_load_and_the_load_goes_on() -> None:
    berth = Host(model("a"))
    request = berth.ask("a")
    berth.wait(119)
    assert request not in berth.refused
    berth.wait(1)
    assert isinstance(berth.refused[request], HoldExpired)
    assert "still loading" in str(berth.refused[request])
    assert berth.phases() == {"a": "loading"}
    berth.settle()
    assert berth.ask("a") in berth.placed


def test_the_hold_covers_the_queue_and_room() -> None:
    berth = Host(model("a"), model("b"), config=host(hold_s=20))
    running = berth.ask("a")
    berth.settle()
    queued, short = berth.ask("a"), berth.ask("b")
    berth.wait(20)
    assert "loaded" in str(berth.refused[queued])
    assert "room" in str(berth.refused[short])
    assert running not in berth.refused  # an answer in progress has no limit
    assert berth.phases() == {"a": "loaded"}


def test_a_failed_start_refuses_those_waiting_and_the_next_request_tries_again() -> None:
    berth = Host(model("a"))
    requests = [berth.ask("a"), berth.ask("a")]
    berth.loads.failed(berth.starting.pop(), "bad file")
    berth.decide()
    assert all(isinstance(berth.refused[request], LoadFailed) for request in requests)
    assert berth.state().rooms[0].used == 0
    berth.serve("a")


def test_an_engine_that_ends_is_forgotten_and_not_restarted() -> None:
    berth = Host(model("r", resident=True))
    berth.settle()
    running, queued = berth.ask("r"), berth.ask("r")
    [load] = [request.load for request in berth.placed]
    assert load is not None
    berth.wait(7)
    berth.loads.exited(load, "the engine stopped", berth.now)
    berth.decide()
    berth.settle()
    berth.wait(1000)
    assert berth.state().failed_at == {"r": NOON + timedelta(seconds=7)}
    assert isinstance(berth.refused[queued], LoadFailed)
    berth.finish(running)
    assert berth.log == ["start r", "stop r"]
    berth.serve("r")


# --- Dropped requests ---


def test_a_dropped_request_keeps_its_place_until_the_engine_is_done() -> None:
    berth = Host(model("a", idle_unload_s=60), model("b"))
    dropped = berth.ask("a")
    berth.settle()
    queued = berth.ask("a")
    berth.finish(dropped, dropped=True)
    berth.ask("b")
    load = dropped.load
    assert load is not None
    berth.wait(10)
    berth.loads.engine_reports(load, 1, berth.now, berth.now)
    berth.decide()
    assert queued not in berth.placed
    assert berth.load("a").in_flight == 1
    assert berth.log == ["start a"]  # not evicted for b either
    berth.loads.engine_reports(load, 0, berth.now, berth.now)
    berth.decide()
    assert queued in berth.placed


def test_a_request_whose_client_has_left_is_marked_until_its_place_is_free() -> None:
    berth = Host(model("a", parallel=3))
    asked = [berth.ask("a") for _ in range(3)]
    berth.settle()

    def left() -> list[bool]:
        return [one.client_left for one in berth.load("a").running_requests]

    assert left() == [False] * 3
    berth.finish(asked[0], dropped=True)
    assert left() == [True, False, False]
    berth.loads.client_left(asked[1])  # an engine that says only by its answer that it is done
    assert left() == [True, True, False]
    berth.wait(10)
    berth.loads.engine_reports(berth.placed[0].load, 0, berth.now, berth.now)
    berth.decide()
    assert left() == [True, False]  # the engine was not asked about this one
    berth.finish(asked[1])
    assert left() == [False]


def test_a_request_is_stopped_once_and_only_while_somebody_waits_for_it() -> None:
    """What passes its answer on gives the place back, so the place is not free before that."""
    berth = Host(model("a", parallel=3))
    asked = [berth.loads.arrive("a", berth.now, NOON, f"id-{n}") for n in range(4)]
    berth.decide()
    berth.settle()
    queued = asked[3]
    berth.finish(asked[1], dropped=True)

    def marks() -> list[tuple[str, bool, bool]]:
        running = berth.load("a").running_requests
        return [(one.id, one.client_left, one.stopped) for one in running]

    before = marks()
    for request_id, why in (
        ("id-1", "its client has left already"),
        ("id-3", "not running"),  # it waits in the queue
        ("id-9", "not running"),
    ):
        with pytest.raises(NotPossible, match=why):
            berth.loads.stop_request(request_id)
    assert marks() == before

    assert berth.loads.stop_request("id-0") is asked[0]
    berth.decide()
    assert marks() == [("id-0", False, True), ("id-1", True, False), ("id-2", False, False)]
    for _ in range(2):
        with pytest.raises(NotPossible, match="stopped already"):
            berth.loads.stop_request("id-0")
        berth.finish(asked[0], dropped=True)  # its engine is not known to be done with it
    assert marks()[0] == ("id-0", True, True)
    assert queued not in berth.placed
    berth.finish(asked[0])
    assert queued in berth.placed
    with pytest.raises(NotPossible, match="not running"):
        berth.loads.stop_request("id-0")


def with_a_dropped_request() -> tuple[Host, Load, Request, Request]:
    """One place of two is a dropped request's, the other is still being answered."""
    berth = Host(model("a", parallel=2), model("b"))
    dropped, answered = berth.ask("a"), berth.ask("a")
    berth.settle()
    berth.finish(dropped, dropped=True)
    berth.wait(10)
    assert dropped.load is not None
    return berth, dropped.load, dropped, answered


def test_a_dropped_request_stays_in_flight_while_the_engine_may_mean_it() -> None:
    """The engine may be done with an answer that its slow client is still reading."""
    berth, load, dropped, answered = with_a_dropped_request()
    berth.loads.engine_reports(load, 1, berth.now, berth.now)
    berth.decide()
    berth.finish(answered)
    berth.ask("b")
    assert load.in_flight == [dropped]
    assert berth.log == ["start a"]  # not evicted
    berth.loads.engine_reports(load, 0, berth.now, berth.now)
    berth.decide()
    assert berth.log == ["start a", "stop a"]


def test_a_place_the_engine_has_free_is_used_while_a_dropped_request_is_unclear() -> None:
    berth, load, _, answered = with_a_dropped_request()
    queued = [berth.ask("a") for _ in range(3)]
    berth.loads.engine_reports(load, 2, berth.now, berth.now)
    berth.decide()
    assert queued[0] not in berth.placed
    berth.loads.engine_reports(load, 1, berth.now, berth.now)
    berth.decide()
    assert queued[0] in berth.placed
    # Whether the engine's one was this answer or the dropped request is not known.
    berth.finish(answered)
    assert queued[1] not in berth.placed
    berth.loads.engine_reports(load, 1, berth.now, berth.now)
    berth.decide()
    assert queued[1] not in berth.placed  # the one just forwarded may not have arrived yet
    berth.wait(2)
    berth.loads.engine_reports(load, 1, berth.now, berth.now)
    berth.decide()
    assert queued[1] in berth.placed
    assert queued[2] not in berth.placed


def test_a_request_dropped_before_the_engine_has_it_is_not_freed_early() -> None:
    berth = Host(model("a"))
    dropped = berth.ask("a")
    berth.settle()
    berth.finish(dropped, dropped=True)
    load = dropped.load
    assert load is not None
    berth.loads.engine_reports(load, 0, berth.now, berth.now)
    assert dropped in load.in_flight


# --- State ---


def test_state_lists_the_requests_in_flight_with_their_times() -> None:
    berth = Host(model("a", parallel=2), model("work", alias="a", parallel=2))
    first = berth.loads.arrive("work", berth.now, NOON, "id-1", "POST /v1/completions")
    berth.decide()
    berth.wait(5)
    assert berth.load("a").running_requests == []  # it waits, and only its number is shown
    berth.settle()
    berth.wait(3)
    second = berth.loads.arrive("a", berth.now, NOON, "id-2", "POST /v1/chat/completions")
    berth.loads.arrive("a", berth.now, NOON, "id-3", "POST /v1/chat/completions")
    berth.decide()
    berth.wait(2)
    berth.loads.output_came(second, berth.now)
    berth.wait(1)
    state = berth.load("a")
    assert (state.in_flight, state.queued) == (2, 1)
    assert state.running_requests == [
        RequestState(
            "id-1",
            "work",
            "POST /v1/completions",
            6,
            None,
            client_left=False,
            stopped=False,
            measurement=False,
        ),
        RequestState(
            "id-2",
            "a",
            "POST /v1/chat/completions",
            3,
            1,
            client_left=False,
            stopped=False,
            measurement=False,
        ),
    ]
    berth.loads.output_came(second, berth.now)
    berth.wait(0.5)
    assert berth.load("a").running_requests[1].last_output_s == 0.5
    berth.finish(first)
    assert [one.id for one in berth.load("a").running_requests] == ["id-2", "id-3"]


def test_state_tells_waiting_loading_and_loaded_apart() -> None:
    berth = Host(model("a", 6), model("b", 4), model("c", 5))
    berth.ask("a")
    berth.settle()
    berth.ask("a")
    berth.ask("b")
    berth.ask("c")
    seen = {load.alias: (load.phase, load.in_flight, load.queued) for load in berth.state().loads}
    assert seen == {
        "a": (Phase.LOADED, 1, 1),
        "b": (Phase.LOADING, 0, 1),
        "c": (Phase.WAITING, 0, 1),
    }
    assert berth.load("a").last_request_at == NOON
    assert berth.state().rooms[0].used == 10 * GB


def test_the_checked_files_can_be_scheduled(files: Files) -> None:
    files.store["workloads"]["broken"] = {"alias": "nothing"}
    files.store["workloads"]["huge"] = {"alias": "coder", "profile": {"memory_gb": 1}}
    files.store["models"]["huge-model"] = files.store["models"]["coder"]
    files.store["workloads"]["huge"]["alias"] = "huge-model"
    checked = files.check()
    berth = Host(*checked.names.values(), config=checked.config, rejected=checked.rejected)
    berth.serve("coding")
    berth.serve("coder")
    berth.serve("chat")
    assert berth.log == ["start coder", "start small"]
    assert set(berth.state().rejected) == {"broken", "huge", "huge-model"}


@pytest.mark.parametrize(("overhead_gb", "both"), [(0.0015, True), (0.0016, False)])
def test_overhead_gb_counts_when_room_is_made(files: Files, overhead_gb: float, both: bool) -> None:
    files.host["engines"]["llama"]["overhead_gb"] = overhead_gb
    files.store["models"]["other"] = files.store["models"]["coder"]
    checked = files.check()
    berth = Host(*checked.names.values(), config=checked.config)
    berth.serve("coder")
    berth.serve("other")  # 0.003 GB each fill the 0.006 GB beside the pool
    assert berth.log == ["start coder", *([] if both else ["stop coder"]), "start other"]


# --- A multi-model engine that shares the budget ---

OTHERS = replace(BLOCKED, may_have_others=True)
NOT_SEEN = EngineStatus(away="engine omlx has not answered yet", may_have_others=True)


def sharing(*models: Resolved, budget_gb: float = 20, max_gb: float = 12, **config: Any) -> Host:
    return Host(*models, config=host(budget_gb=budget_gb, max_gb=max_gb, **config))


def test_a_budget_that_is_shared_has_room_for_any_mix_of_models() -> None:
    models = (model("a", 15), pooled("m", 8), model("b", 12))
    apart = Host(*models, config=host(budget_gb=20, pool_gb=8))
    assert isinstance(apart.refused[apart.ask("a")], Rejected)
    berth = sharing(*models, max_gb=8)
    berth.serve("a")
    berth.settle()
    berth.serve("m")
    berth.serve("b")
    assert berth.log == ["start a", "stop a", "start m", "start b"]
    state = berth.state()
    assert [(room.engine, room.capacity, room.used) for room in state.rooms] == [
        (None, 20 * GB, 20 * GB)
    ]
    [most] = state.maxima
    assert (most.engine, most.capacity, most.used) == ("omlx", 8 * GB, 8 * GB)
    assert not most.counts_in_full


def test_an_engine_gets_no_more_than_its_maximum_of_a_shared_budget() -> None:
    berth = sharing(model("a", 2), pooled("m", 7), pooled("n", 6), pooled("x", 13))
    berth.serve("a")
    berth.serve("m")
    berth.serve("n")  # 5 GB is left in the budget, and 5 of the 12 for this engine
    assert berth.log == ["start a", "start m", "stop m", "start n"]
    refused = berth.refused[berth.ask("x")]
    assert isinstance(refused, Rejected)
    assert str(refused) == (
        "needs 13 GB and the resident models leave 12 GB of 12 GB, the memory_max_gb of engine omlx"
    )


def test_the_least_recently_used_goes_whichever_engine_has_it() -> None:
    models = (model("a", 8), pooled("m", 8), model("b", 8), pooled("n", 4))
    berth = sharing(*models)
    berth.serve("m")
    berth.serve("a")
    berth.serve("b")
    assert berth.log == ["start m", "start a", "stop m", "start b"]
    berth.serve("a")
    berth.serve("m")
    assert berth.log[4:] == ["stop b", "start m"]
    berth.serve("n")
    assert berth.log[6:] == ["start n"]


def test_a_model_that_makes_room_in_both_limits_goes_alone() -> None:
    berth = sharing(model("a", 8), pooled("m", 10), pooled("n", 9))
    berth.serve("a")
    berth.serve("m")
    berth.serve("n")  # `a` was used longer ago, and is no help with the maximum
    assert berth.log == ["start a", "start m", "stop m", "start n"]


@pytest.mark.parametrize("omlx_has_it", [True, False])
@pytest.mark.parametrize("why", ["resident", "in flight"])
def test_resident_and_busy_models_of_the_other_engine_stay(omlx_has_it: bool, why: str) -> None:
    there, here = (pooled, model) if omlx_has_it else (model, pooled)
    berth = sharing(
        there("keep", 9, resident=why == "resident"),
        there("idle", 2),
        here("new", 11),
        drain_after_s=200,
    )
    berth.settle()
    if why == "in flight":
        berth.ask("keep")
        berth.settle()
    berth.serve("idle")
    berth.serve("new")
    assert berth.log == ["start keep", "start idle", "stop idle", "start new"]
    berth.wait(100)
    assert berth.phases() == {"keep": "loaded", "new": "loaded"}


@pytest.mark.parametrize("omlx_has_it", [True, False])
def test_a_busy_model_of_the_other_engine_is_drained(omlx_has_it: bool) -> None:
    there, here = (pooled, model) if omlx_has_it else (model, pooled)
    berth = sharing(there("a", 11), here("b", 10))
    running = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    berth.wait(29)
    assert berth.load("a").draining is None
    berth.wait(1)
    assert berth.load("a").draining == "room"
    queued = berth.ask("a")
    assert berth.log == ["start a"]
    berth.finish(running)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed
    assert queued not in berth.placed  # it takes its turn after 30 s of its own


def test_other_engines_go_on_in_the_room_that_is_left_while_one_is_away() -> None:
    berth = sharing(pooled("m", 8), model("a", 6), model("b", 6), model("c", 6))
    berth.serve("m")
    engine_is(berth, AWAY)
    berth.serve("a")
    berth.serve("b")
    berth.serve("c")  # not `m`, though it was used the longest ago
    assert berth.log == ["start m", "start a", "start b", "stop a", "start c"]
    assert berth.state().rooms[0].used == 20 * GB  # what it had loaded still counts
    assert berth.load("m").reported == "unknown"


def test_nothing_is_unloaded_for_a_load_that_needs_the_room_of_an_engine_that_is_away() -> None:
    berth = sharing(pooled("m", 8), model("a", 6), model("big", 15), model("s", 5))
    berth.serve("m")
    berth.serve("a")
    busy = berth.ask("a")
    engine_is(berth, AWAY)
    waiting = berth.ask("big")
    berth.wait(60)
    assert berth.log == ["start m", "start a"]
    assert berth.load("a").draining is None
    assert berth.load("big").waits_for == (
        "the model is waiting for room that it cannot have now: engine omlx does not answer"
    )
    berth.serve("s")  # it keeps no turn: nobody knows when it can start
    assert berth.log == ["start m", "start a", "start s"]
    berth.finish(busy)
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.log[3:] == ["stop m", "stop a", "start big"]
    assert waiting in berth.placed


def test_a_drain_is_taken_back_when_an_engine_goes_away_that_has_to_give_room_too() -> None:
    berth = sharing(pooled("m", 8), model("a", 6), model("big", 18))
    berth.ask("m")
    berth.ask("a")
    berth.settle()
    berth.ask("big")
    berth.wait(30)
    assert [berth.load(alias).draining for alias in "ma"] == ["room", "room"]
    engine_is(berth, AWAY)
    assert [berth.load(alias).draining for alias in "ma"] == [None, None]
    berth.finish(*berth.placed)
    berth.settle()
    assert berth.log == ["start m", "start a"]
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.log[2:] == ["stop m", "stop a", "start big"]


def test_room_that_comes_only_once_an_engine_is_back_is_kept_for_nobody() -> None:
    berth = sharing(pooled("m", 8), model("big", 15), model("s", 10))
    berth.serve("m")
    berth.ask("big")
    assert berth.log == ["start m", "stop m"]
    engine_is(berth, AWAY)  # before the model was gone
    berth.ask("s")
    assert berth.log == ["start m", "stop m", "start s"]


@pytest.mark.parametrize("status", [OTHERS, NOT_SEEN])
def test_the_whole_maximum_counts_while_the_engine_may_have_models_of_others(
    status: EngineStatus,
) -> None:
    berth = sharing(pooled("m", 4), model("a", 8), model("b", 9), model("c", 5))
    berth.serve("m")
    engine_is(berth, status)
    berth.ask("b")
    berth.serve("a")  # the 8 GB beside the maximum of 12
    berth.wait(40)
    assert berth.log == ["start m", "start a"]  # nothing more is unloaded for `b`: it is no use
    assert (status.away or status.blocked) in berth.load("b").waits_for
    [most] = berth.state().maxima
    assert (most.used, most.counts_in_full) == (4 * GB, True)
    berth.serve("c")  # in the room of `a`, because unloading `m` gives none
    assert berth.log == ["start m", "start a", "stop a", "start c"]
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.log[4:] == ["start b"]


def test_an_engine_that_cannot_list_its_models_still_gives_room_to_others() -> None:
    berth = sharing(pooled("m", 8), pooled("n", 2), model("a", 15))
    berth.serve("m")
    engine_is(berth, replace(NO_LIST, refuses=True))
    assert isinstance(berth.refused[berth.ask("n")], CannotLoadNow)
    berth.serve("a")
    assert berth.log == ["start m", "stop m", "start a"]


def test_only_its_own_engine_is_emptied_for_a_new_model_of_a_shared_budget() -> None:
    berth = sharing(model("a", 5), pooled("m", 4), pooled("new", 4), pooled("n", 1), model("b", 3))
    berth.unknown = {"new"}
    berth.serve("a")
    busy = berth.ask("m")
    berth.settle()
    berth.ask("new")
    berth.wait(30)
    berth.ask("n")  # behind the new one, which keeps its turn
    berth.serve("b")  # on another engine
    assert berth.log == ["start a", "start m", "start b"]
    berth.unknown = set()
    berth.finish(busy)
    berth.settle()
    assert berth.log[3:] == ["stop m", "start new", "start n"]


def test_a_resident_model_elsewhere_does_not_keep_an_engine_from_being_emptied() -> None:
    berth = sharing(model("r", 5, resident=True), pooled("m", 4), pooled("new", 4))
    berth.unknown = {"new"}
    berth.serve("m")
    berth.settle()
    new = berth.ask("new")
    berth.unknown = set()
    berth.settle()
    assert new not in berth.refused
    assert berth.log == ["start r", "start m", "stop m", "start new"]


def test_other_load_settings_replace_only_their_own_model_in_a_shared_budget() -> None:
    berth = sharing(model("a", 5), pooled("m", 4), pooled("embed", 4, alias="m", task="embeddings"))
    berth.serve("a")
    berth.serve("m")
    berth.serve("embed")
    assert berth.log == ["start a", "start m", "stop m", "start m"]


def test_a_load_keeps_its_turn_from_other_engines_while_its_own_is_asked() -> None:
    berth = sharing(model("a", 12), pooled("m", 10), model("s", 6), model("t", 2))
    berth.serve("a")
    berth.answers_looks = False
    berth.ask("m")
    berth.ask("s")  # 8 GB is free, and `m` was here first
    berth.ask("t")
    assert berth.log == ["start a"]
    [asked] = berth.looks
    berth.loads.looked(asked, asked.given)
    berth.decide()
    berth.settle()
    # The others get what it leaves, which is free already.
    assert berth.log == ["start a", "stop a", "start s", "start t", "start m"]


def test_a_small_load_of_another_engine_starts_while_an_engine_is_asked() -> None:
    berth = sharing(pooled("m", 10), model("s", 6))
    berth.answers_looks = False
    berth.ask("m")
    berth.ask("s")
    assert berth.log == ["start s"]


def test_resident_models_have_to_fit_the_shared_budget_and_the_maximum() -> None:
    with pytest.raises(ValueError, match="need 21 GB together and there is 20 GB"):
        sharing(pooled("m", 10, resident=True), model("a", 11, resident=True))
    with pytest.raises(ValueError, match="need 13 GB together and there is 12 GB"):
        sharing(pooled("m", 7, resident=True), pooled("n", 6, resident=True))
    berth = sharing(pooled("m", 7, resident=True), model("a", 14), pooled("n", 6))
    assert isinstance(berth.refused[berth.ask("a")], Rejected)  # 13 GB is left for it
    assert isinstance(berth.refused[berth.ask("n")], Rejected)  # 5 GB of the maximum
    berth.rename(pooled("m", 7), model("a", 14), pooled("n", 6))
    berth.serve("a")
    berth.serve("n")
    assert berth.log[-1] == "start n"


def test_a_resident_model_loads_first_once_its_engine_is_back() -> None:
    berth = Host(config=host(budget_gb=20, max_gb=12))
    engine_is(berth, AWAY)
    berth.rename(pooled("r", 8, resident=True), model("a", 6), model("b", 6), model("c", 6))
    berth.serve("a")
    berth.serve("b")
    berth.serve("c")
    assert berth.log == ["start a", "start b", "start c"]
    engine_is(berth, EngineStatus())
    berth.settle()
    assert berth.log[3:] == ["stop a", "start r"]


def test_two_engines_share_the_budget_each_up_to_its_own_maximum() -> None:
    llama = {
        name: one.model_dump(mode="json", exclude={"program", "ports"})
        | {"program": " ".join(one.program), "ports": "9100-9119"}
        for name, one in host().engines.items()
    }
    engines = llama | {
        "omlx": an_omlx(8001, memory_max_gb=12),
        "second": an_omlx(8002, memory_max_gb=8),
        "own": an_omlx(8003, memory_pool_gb=5),
    }
    berth = Host(
        pooled("m", 12),
        pooled("n", 12),
        model("s", 8, engine="second"),
        model("t", 8, engine="second"),
        model("p", 5, engine="own"),
        model("a", 10),
        config=host(budget_gb=25, engines=engines),
    )
    assert [(room.engine, room.capacity) for room in berth.state().rooms] == [
        (None, 20 * GB),
        ("own", 5 * GB),
    ]
    for name in ("p", "m", "s", "t"):
        berth.serve(name)
    assert berth.log == ["start p", "start m", "start s", "stop s", "start t"]
    berth.loads.engine_is("second", AWAY, (), berth.now)
    berth.serve("a")  # only `omlx` can be asked for room, and the pool gives none
    berth.serve("n")
    assert berth.log[5:] == ["stop m", "start a", "stop a", "start n"]


def test_the_budget_that_is_shared_and_free_memory_count_together() -> None:
    berth = on(22, pooled("m", 8), model("a", 6), model("b", 10), budget_gb=20, max_gb=12)
    berth.takes_gb["m"] = 11  # with its caches
    berth.serve("m")
    berth.serve("a")
    berth.ask("b")  # the budget needs 4 GB more, which `m` has: that gives the host enough too
    berth.settle()
    assert berth.log == ["start m", "start a", "stop m", "start b"]
    assert berth.short == []


def test_an_engine_with_models_of_others_can_still_free_memory_of_the_host() -> None:
    berth = on(16, pooled("m", 4), model("a", 8), budget_gb=20, max_gb=12)
    berth.serve("m")
    engine_is(berth, OTHERS)
    berth.others_gb = 4
    berth.ask("a")
    berth.wait(29)
    assert berth.log == ["start m"]
    berth.wait(1)
    berth.settle()
    assert berth.log == ["start m", "stop m", "start a"]


@pytest.mark.parametrize("seed", range(30))
def test_random_events_in_a_shared_budget(seed: int) -> None:
    """Two engines that share the budget, one of which goes away and has models of others. Checks
    each decision, and that in the end everybody has an answer."""
    chance = random.Random(seed)
    kept = {"keep_loaded": "when_possible"} if seed % 2 else {}
    models = [
        model("a", 7, **kept),
        model("b", 5, parallel=2),
        model("c", 12, idle_unload_s=60),
        model("r", 1, resident=True),
        pooled("m", 6),
        pooled("e", 6, alias="m", task="embeddings"),
        pooled("n", 4, parallel=2, **kept),
        pooled("new", 5, **kept),
        pooled("q", 1, resident=True),
    ]
    keep_free = chance.choice([None, 1, 1])
    berth = sharing(*models, keep_free_gb=keep_free, drain_after_s=chance.choice([0, 30]))
    berth.memory_gb = chance.choice([22, 26])
    berth.unknown = {"new"}
    status = EngineStatus()

    def check(started: list[Load], stopped: list[Load]) -> None:
        in_memory = [one for one in berth.state().loads if one.phase not in NOT_IN_MEMORY]
        stays = [one for one in in_memory if one.phase is not Phase.UNLOADING]
        if status.may_have_others and any(one.given.engine == "llama" for one in started):
            assert sum(one.size for one in in_memory if one.engine == "llama") <= 8 * GB
        for load in stopped:
            assert not load.in_flight
            assert not load.resident
            assert status.away is None or load.given.engine == "llama"
            if load.unloaded_for.startswith("its room is needed for "):
                alias = load.unloaded_for.removeprefix("its room is needed for ")
                [need, *_] = [one.size.size for one in models if one.alias == alias]
                shut = status.away is not None or status.may_have_others
                assert load.given.engine == "llama" or not status.may_have_others
                left = [one for one in in_memory if one in stays or (shut and one.engine == "omlx")]
                has_it = any(one.alias == alias for one in stays)  # it has started since
                assert has_it or sum(one.size for one in left) + need <= 20 * GB, "in vain"

    def check_free_memory() -> None:
        """A load waits for free memory only while there really is too little, beside what is in
        memory and what those take that keep their turn."""
        berth.wait(2)  # measured now, and decided by that
        berth.decide()
        loads = berth.state().loads
        stays = [one for one in loads if one.phase in (Phase.LOADING, Phase.LOADED)]
        waits = {one.id: one for one in loads if one.phase is Phase.WAITING}
        short = [one for one in waits.values() if "too little free memory" in one.waits_for]
        budget = 20 * GB - sum(one.size for one in stays if not one.draining)
        turns = [
            one
            for one in waits.values()
            if one not in short and "cannot have now" not in one.waits_for
            # One that has waited long enough keeps its turn, whatever has to go for it.
            if one.size <= budget or berth.loads.find(one.id).group.overdue
        ]
        free = (berth.memory_gb - keep_free) * GB - sum(one.size for one in [*stays, *turns])
        assert all(one.size > free for one in short), "held back in vain"

    for _ in range(400):
        started, stopped = list(berth.starting), list(berth.stopping)
        berth.now += chance.choice([0, 0, 1, 10])
        what = chance.random()
        running = [one for one in berth.placed if one in one.load.in_flight]
        gone = [one for one in stopped if one.given.engine == "llama" or status.away is None]
        if what < 0.35:
            berth.ask(chance.choice(models).name)
        elif what < 0.6 and running:
            berth.finish(chance.choice(running))
        elif what < 0.75 and started:
            berth.loads.ready(berth.starting.pop(0), berth.now)
            berth.decide()
        elif what < 0.9 and gone:
            berth.stopping.remove(gone[0])
            berth.loads.stopped(gone[0])
            berth.decide()
        elif what < 0.95:
            status = chance.choice([EngineStatus(), EngineStatus(), AWAY, OTHERS, NO_LIST])
            engine_is(berth, status)
        else:
            berth.now += chance.choice([1, 5, 31])
            berth.decide()
        check(
            [one for one in berth.starting if one not in started],
            [one for one in berth.stopping if one not in stopped],
        )
        if keep_free is not None and chance.random() < 0.2:
            check_free_memory()

    engine_is(berth, EngineStatus())
    for _ in range(100):
        berth.settle()
        berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        berth.wait(5)
    late = [berth.ask(one.name) for one in models]  # everybody still gets a turn
    for _ in range(100):
        berth.settle()
        berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        berth.wait(5)
    assert all(one in berth.placed or one in berth.refused for one in late)
    assert not [one for one in late if isinstance(berth.refused.get(one), HoldExpired)]
    berth.wait(2000)
    berth.settle()
    there = [one.alias for one in berth.state().loads if one.keep_loaded != "when_possible"]
    assert sorted(there) == ["q", "r"]


# --- The host's free memory ---


def on(memory_gb: float | None, *models: Resolved, keep: float | None = 2, **config: Any) -> Host:
    """A host with this much memory in all, and a budget that is never what is short."""
    berth = Host(*models, config=host(**{"budget_gb": 50, "keep_free_gb": keep} | config))
    berth.memory_gb = memory_gb
    return berth


def test_without_keep_free_gb_only_the_budget_counts() -> None:
    berth = on(1, model("a", 6), keep=None)
    berth.serve("a")
    assert berth.log == ["start a"]
    assert berth.measured == 1  # what the load uses, which nothing waits for


@pytest.mark.parametrize(("others", "starts"), [(2, True), (2.1, False)])
def test_a_load_starts_only_when_keep_free_gb_stays_free(others: float, starts: bool) -> None:
    berth = on(10, model("a", 6))
    berth.others_gb = others
    berth.ask("a")
    assert berth.log == (["start a"] if starts else [])


def test_a_load_that_is_held_back_says_why_and_starts_once_there_is_memory() -> None:
    berth = on(10, model("a", 6))
    berth.others_gb = 5
    request = berth.ask("a")
    berth.wait(60)
    why = "the host has too little free memory: the model needs 6 GB, and 3 GB is free for it"
    assert berth.load("a").waits_for == why
    assert berth.short == [f"a: {why}"]  # logged once, however often it is measured
    assert 20 <= berth.measured <= 40
    berth.others_gb = 2
    berth.wait(2)
    berth.settle()
    assert request in berth.placed


def test_a_hold_that_ends_says_that_the_host_has_too_little_memory() -> None:
    berth = on(5, model("a", 6))
    request = berth.ask("a")
    berth.wait(120)
    assert isinstance(berth.refused[request], HoldExpired)
    assert "the host has too little free memory" in str(berth.refused[request])
    assert berth.log == []


def test_a_model_that_takes_more_than_its_estimate_counts_as_what_it_takes() -> None:
    berth = on(14, model("a", 4), model("b", 11))
    berth.takes_gb["a"] = 8
    berth.serve("a")
    waiting = berth.ask("b")
    assert "4 GB is free" in berth.load("b").waits_for  # by the estimate it would be 8
    berth.wait(30)  # and it gives back 8, not 4
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed


def test_a_model_that_takes_less_than_its_estimate_keeps_the_rest_of_it() -> None:
    berth = on(14, model("a", 6), model("b", 7))
    berth.takes_gb["a"] = 2
    berth.serve("a")
    berth.ask("b")
    assert berth.log == ["start a"]


def test_loads_that_start_together_do_not_all_count_on_the_same_free_memory() -> None:
    berth = on(14, model("a", 6), model("b", 6), model("c", 6))
    for name in "abc":
        berth.ask(name)
    assert berth.log == ["start a", "start b"]
    berth.wait(10)  # measured again, while neither has taken anything
    assert berth.log == ["start a", "start b"]


def test_a_load_that_started_after_the_measurement_counts_in_full() -> None:
    berth = on(14, model("a", 6), model("b", 7))
    berth.answers_measure = False
    berth.ask("a")
    berth.ask("b")
    berth.measure()
    berth.decide()  # by the same measurement, which has nothing of `a`
    assert (berth.log, berth.measured) == (["start a"], 1)


def test_each_load_that_comes_alone_gets_a_measurement_of_its_own() -> None:
    berth = on(20, model("a", 6), model("b", 6))
    berth.ask("a")
    berth.others_gb = 7
    berth.ask("b")  # at the same moment, and other programs have taken more
    assert berth.log == ["start a"]


def test_loads_start_only_in_what_is_free_now_while_a_model_is_being_unloaded() -> None:
    berth = on(14, model("a", 6), model("b", 4), model("c", 4))
    berth.serve("a")
    berth.loads.unload(berth.load("a").id)
    berth.answers_measure = False
    berth.ask("b")
    berth.ask("c")
    berth.answers_measure = True
    berth.measure()  # 6 GB is free, and 12 once `a` is gone
    assert berth.log == ["start a", "stop a", "start b"]
    assert berth.short == []
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b", "start c"]


def test_a_load_that_nobody_can_measure_counts_in_full_while_it_loads() -> None:
    berth = on(14, model("a", 6), model("b", 7))
    berth.says_what_loads_take = False
    berth.ask("a")
    berth.ask("b")
    assert berth.log == ["start a"]


def test_a_loaded_model_answers_whatever_is_free() -> None:
    berth = on(20, model("a", 6))
    berth.serve("a")
    berth.others_gb = 20
    berth.answers_measure = False
    berth.serve("a")
    assert berth.log == ["start a"]


def test_nothing_is_unloaded_while_the_host_would_still_have_too_little_memory() -> None:
    berth = on(20, model("a", 6), model("b", 8), budget_gb=10)
    berth.serve("a")
    berth.others_gb = 11
    berth.ask("b")
    berth.wait(60)
    assert berth.log == ["start a"]
    assert "7 GB is free" in berth.load("b").waits_for
    berth.others_gb = 10
    berth.wait(2)
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]


def test_nothing_is_drained_while_the_host_would_still_have_too_little_memory() -> None:
    berth = on(20, model("a", 6), model("b", 8), budget_gb=10)
    busy = berth.ask("a")
    berth.settle()
    berth.others_gb = 11
    berth.ask("b")
    berth.wait(40)
    following = berth.ask("a")
    berth.finish(busy)
    assert following in berth.placed  # it goes on taking requests


def test_an_idle_model_is_unloaded_once_a_load_has_waited_for_free_memory() -> None:
    berth = on(14, model("a", 6), model("b", 7))
    berth.serve("a")
    waiting = berth.ask("b")
    berth.wait(29.9)
    assert berth.log == ["start a"]
    berth.wait(0.1)
    assert berth.log == ["start a", "stop a"]
    assert berth.load("a").phase is Phase.UNLOADING
    berth.settle()
    assert berth.log == ["start a", "stop a", "start b"]
    assert waiting in berth.placed


def test_no_idle_model_is_unloaded_for_a_shortage_that_passes() -> None:
    berth = on(14, model("a", 3), model("b", 7))
    berth.serve("a")
    berth.others_gb = 5
    berth.ask("b")
    berth.wait(20)
    berth.others_gb = 0
    berth.wait(20)
    assert berth.log == ["start a", "start b"]


def test_no_idle_model_is_unloaded_when_that_would_not_be_enough() -> None:
    berth = on(20, model("a", 6), model("b", 8))
    berth.serve("a")
    berth.others_gb = 11
    berth.ask("b")
    berth.wait(110)
    assert berth.log == ["start a"]


def test_no_idle_model_is_unloaded_for_free_memory_when_drain_after_s_is_never_reached() -> None:
    berth = on(14, model("a", 6), model("b", 7), drain_after_s=120)
    berth.serve("a")
    berth.ask("b")
    berth.wait(119)
    assert berth.log == ["start a"]


def test_the_least_recently_used_are_unloaded_for_free_memory_and_no_more_than_needed() -> None:
    berth = on(17, model("a", 2), model("b", 6), model("c", 6), model("d", 7))
    for name in "abc":
        berth.serve(name)
    berth.ask("d")  # 1 GB is free: `a` and `b` give enough, and `b` alone does too
    berth.wait(30)
    assert berth.log[3:] == ["stop b"]


def test_busy_and_resident_models_are_not_unloaded_or_drained_for_free_memory() -> None:
    berth = on(17, model("r", 5, resident=True), model("a", 5), model("b", 6))
    berth.settle()
    busy = berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(60)
    following = berth.ask("a")
    berth.finish(busy)
    assert following in berth.placed  # it was not drained
    assert berth.log == ["start r", "start a"]
    berth.finish(following)
    berth.decide()
    assert berth.log == ["start r", "start a", "stop a"]


def test_an_idle_model_of_another_engine_is_unloaded_for_free_memory() -> None:
    berth = on(14, pooled("p", 6), model("g", 7), pool_gb=10)
    berth.serve("p")
    berth.ask("g")
    berth.wait(30)
    berth.settle()
    assert berth.log == ["start p", "stop p", "start g"]


def test_a_model_of_an_engine_that_does_not_answer_is_not_unloaded_for_free_memory() -> None:
    berth = on(14, pooled("p", 6), model("g", 7), pool_gb=10)
    berth.serve("p")
    engine_is(berth, AWAY)
    berth.ask("g")
    berth.wait(60)
    assert berth.log == ["start p"]


def test_memory_that_was_freed_for_a_load_is_not_given_to_a_later_one() -> None:
    berth = on(14, model("g", 6), pooled("p", 8), model("s", 5), pool_gb=10)
    berth.serve("g")
    first = berth.ask("p")
    berth.wait(30)
    later = berth.ask("s")
    berth.settle()  # 12 GB is free now
    assert berth.log == ["start g", "stop g", "start p"]
    assert first in berth.placed
    assert later not in berth.placed
    berth.memory_gb = 15  # 13 GB for models, of which `p` has its 8 and keeps no more
    berth.wait(2)
    assert berth.log == ["start g", "stop g", "start p", "start s"]


def test_a_load_loses_the_memory_that_was_freed_for_it_when_others_have_taken_it() -> None:
    berth = on(14, model("g", 6), pooled("p", 8), model("s", 3), pool_gb=10)
    berth.serve("g")
    berth.ask("p")
    berth.wait(30)
    berth.others_gb = 7  # another program
    berth.settle()
    berth.wait(2)  # until then it may only be counted late
    berth.serve("s")
    assert berth.log == ["start g", "stop g", "start s"]


def freed_late() -> tuple[Host, Request]:
    """`a` is gone for `c`, and the system does not count its memory as free yet."""
    berth = on(32, model("a", 10), model("b", 10), model("c", 15), model("s", 6))
    berth.serve("a")
    berth.serve("b")
    waiting = berth.ask("c")
    berth.wait(30)
    assert berth.log == ["start a", "start b", "stop a"]
    berth.late_gb = 10
    berth.settle()
    return berth, waiting


def test_memory_that_is_counted_as_free_late_costs_no_other_idle_model() -> None:
    berth, waiting = freed_late()
    berth.wait(1.9)
    berth.decide()
    assert berth.log == ["start a", "start b", "stop a"]
    berth.late_gb = 0
    berth.wait(0.1)
    berth.settle()
    assert berth.log == ["start a", "start b", "stop a", "start c"]
    assert waiting in berth.placed


def test_memory_that_is_counted_as_free_late_is_still_kept_for_the_load() -> None:
    berth, _ = freed_late()
    berth.late_gb = 4  # by this, `s` would fit and `c` would not
    berth.loads.measured(HostMemory(32 * GB, 18 * GB - 4 * GB), berth.now)
    berth.ask("s")
    assert berth.log == ["start a", "start b", "stop a"]


def test_another_idle_model_goes_when_the_memory_does_not_come_back() -> None:
    berth, waiting = freed_late()
    berth.wait(2)
    berth.settle()
    assert berth.log == ["start a", "start b", "stop a", "stop b", "start c"]
    assert waiting in berth.placed


def test_a_shortage_just_after_a_model_is_gone_is_told_only_when_it_lasts() -> None:
    berth = on(14, model("a", 6), model("b", 7))
    berth.serve("a")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.late_gb = 6
    berth.settle()
    berth.ask("b")
    assert "6 GB is free" in berth.load("b").waits_for
    assert berth.short == []
    berth.wait(2)
    assert len(berth.short) == 1


def test_a_load_keeps_no_free_memory_while_its_engine_does_not_answer() -> None:
    berth = on(14, model("g", 6), pooled("p", 8), model("s", 5), pool_gb=10)
    berth.serve("g")
    berth.ask("p")
    berth.wait(30)
    engine_is(berth, AWAY)
    berth.ask("s")
    berth.settle()
    assert berth.log == ["start g", "stop g", "start s"]


def test_two_loads_at_once_have_two_models_unloaded() -> None:
    berth = on(50, model("a", 5), model("b", 5), model("c", 5), model("d", 5), budget_gb=10)
    berth.serve("a")
    berth.serve("b")
    berth.answers_measure = False
    berth.ask("c")
    berth.ask("d")
    berth.measure()
    assert berth.log[2:] == ["stop a", "stop b"]


def test_free_memory_that_is_gone_is_not_kept_for_a_load_once_its_engine_answers() -> None:
    berth = on(14, model("g", 6), pooled("p", 8), model("s", 5), model("t", 1), pool_gb=10)
    berth.serve("g")
    first = berth.ask("p")
    berth.wait(30)
    engine_is(berth, AWAY)
    busy = berth.ask("s")
    berth.settle()
    berth.answers_looks = False
    engine_is(berth, EngineStatus())  # it is asked about `p` again
    berth.ask("t")
    assert berth.log == ["start g", "stop g", "start s", "start t"]
    berth.settle()
    berth.loads.looked(berth.looks[-1], berth.looks[-1].given)
    berth.finish(busy, *berth.loads.find(berth.load("t").id).in_flight)
    berth.wait(30)
    berth.settle()
    assert first in berth.placed


def test_a_load_that_needs_room_of_an_engine_that_is_away_keeps_no_free_memory() -> None:
    models = (pooled("m", 8), model("a", 15), model("b", 10))
    berth = on(30, *models, budget_gb=20, max_gb=12)
    berth.serve("m")
    first = berth.ask("a")
    assert berth.log == ["start m", "stop m"]
    engine_is(berth, AWAY)  # before `m` is gone
    assert "cannot have now" in berth.load("a").waits_for
    berth.finish(berth.ask("b"))
    assert berth.log == ["start m", "stop m", "start b"]
    berth.loads.ready(berth.starting.pop(), berth.now)
    engine_is(berth, EngineStatus())  # and `m` can be unloaded
    berth.settle()
    assert berth.log[3:] == ["stop b", "start a"]
    assert first in berth.placed


def test_a_load_that_a_resident_one_takes_the_room_from_keeps_no_free_memory() -> None:
    models = (model("u", 2), model("v", 4), model("a", 8), model("b", 1))
    berth = on(15, *models, budget_gb=12)
    busy = berth.ask("u")
    berth.serve("v")
    first = berth.ask("a")
    assert berth.log == ["start u", "start v", "stop v"]
    berth.rename(*models, model("r", 3, resident=True))  # goes first, so `a` now needs `u` gone
    berth.settle()
    berth.ask("b")
    assert berth.log[3:] == ["start r", "start b"]
    berth.finish(busy, *[one for one in berth.loads.find(berth.load("b").id).first])
    berth.settle()
    berth.wait(30)
    berth.settle()
    assert first in berth.placed


def test_a_load_behind_another_of_its_engine_keeps_free_memory_only_once_it_has_its_turn() -> None:
    models = (model("v", 6), model("w", 1), pooled("m", 8), model("b", 3))
    berth = on(12, *models, pool_gb=20)
    berth.serve("v")
    berth.ask("m")
    berth.wait(30)
    assert berth.log == ["start v", "stop v"]  # for the host's memory, which is kept for `m`
    berth.answers_looks = False
    berth.rename(*models, pooled("q", 1, resident=True))  # goes first, and is asked about
    berth.ask("w")
    assert berth.log == ["start v", "stop v", "start w"]
    berth.loads.looked(berth.looks[-1], berth.looks[-1].given, needs_empty=False)
    berth.decide()
    assert berth.log[3:] == ["start q"]
    berth.ask("b")  # `m` waits for `v` to be gone, and comes first again
    assert "0 GB is free" in berth.load("b").waits_for
    berth.settle()
    assert berth.log[4:] == ["start m"]


def test_a_load_that_nobody_waits_for_any_more_keeps_no_free_memory() -> None:
    berth = on(14, model("g", 6), pooled("p", 8), model("s", 5), pool_gb=10)
    berth.serve("g")
    leaving = berth.ask("p")
    berth.wait(30)
    berth.finish(leaving)
    berth.ask("s")
    berth.settle()
    assert berth.log == ["start g", "stop g", "start s"]


def test_models_are_unloaded_for_the_budget_and_for_free_memory_together() -> None:
    berth = on(16, model("a", 6), pooled("p", 4), model("b", 8), budget_gb=20, pool_gb=10)
    berth.serve("p")
    berth.serve("a")
    berth.others_gb = 4  # so 2 GB less is free than `b` needs once `a` is gone
    berth.ask("b")
    berth.wait(29)
    assert berth.log == ["start p", "start a"]
    berth.wait(1)
    assert berth.log[2:] == ["stop a", "stop p"]
    berth.settle()
    assert berth.log[4:] == ["start b"]


def test_a_busy_model_is_drained_for_the_budget_before_an_idle_one_goes_for_free_memory() -> None:
    berth = on(16, model("a", 6), pooled("p", 4), model("b", 8), budget_gb=20, pool_gb=10)
    berth.serve("p")
    busy = berth.ask("a")
    berth.settle()
    berth.others_gb = 4
    berth.ask("b")
    berth.wait(40)
    assert berth.load("a").draining == "room"
    assert berth.log == ["start p", "start a"]
    berth.finish(busy)
    berth.settle()
    berth.wait(2)
    berth.settle()
    assert berth.log[2:] == ["stop a", "stop p", "start b"]


def test_a_smaller_load_may_pass_one_that_the_host_has_too_little_memory_for() -> None:
    berth = on(10, model("a", 9), model("b", 3))
    berth.ask("a")
    berth.wait(60)
    berth.serve("b")
    assert berth.log == ["start b"]


def test_a_resident_load_waits_for_free_memory_too() -> None:
    berth = Host(model("r", 6, resident=True), config=host(keep_free_gb=2))
    # The system does not say yet when Berth starts, so this one begins on the budget alone.
    assert berth.log == ["start r"]
    berth = Host(config=host(keep_free_gb=2))
    berth.memory_gb = 7
    berth.rename(model("r", 6, resident=True))
    berth.wait(500)
    assert berth.log == []
    berth.memory_gb = 8
    berth.wait(2)
    assert berth.log == ["start r"]


def test_the_budget_alone_counts_when_the_system_does_not_say_what_is_free() -> None:
    berth = on(None, model("a", 6), model("b", 6), budget_gb=10)
    berth.serve("a")
    berth.serve("b")
    assert berth.log == ["start a", "stop a", "start b"]
    assert berth.short == []


def test_no_load_starts_before_the_measurement_has_an_answer() -> None:
    berth = on(20, model("a", 6), model("b", 6))
    berth.answers_measure = False
    berth.ask("a")
    berth.wait(30)
    berth.ask("b")
    assert (berth.log, berth.measuring) == ([], 1)
    berth.measure()
    assert berth.log == ["start a", "start b"]


def test_memory_is_measured_again_when_a_model_went_while_it_was_measured() -> None:
    berth = on(16, model("a", 6), model("b", 6), model("c", 8))
    berth.serve("a")
    berth.wait(5)
    berth.answers_measure = False
    berth.ask("c")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    before = berth.measured
    berth.measure()
    assert (berth.log, berth.measuring) == (["start a", "stop a"], 1)
    berth.measure()
    assert berth.log == ["start a", "stop a", "start c"]
    assert berth.measured == before + 2


def test_what_a_multi_model_engine_takes_beyond_its_loads_counts() -> None:
    models = (model("p", 4, engine="omlx"), model("g", 6))
    berth = on(16, *models, pool_gb=10)
    berth.takes_gb["p"] = 9
    berth.serve("p")
    berth.ask("g")
    assert berth.log == ["start p"]
    berth.takes_gb["p"] = 8
    berth.wait(2)
    assert berth.log == ["start p", "start g"]


def test_nothing_is_measured_for_an_engine_that_does_not_answer() -> None:
    berth = on(16, model("p", 4, engine="omlx"), pool_gb=10)
    engine_is(berth, AWAY)
    before = berth.measured
    berth.ask("p")
    berth.wait(60)
    assert (berth.log, berth.measured) == ([], before)


# --- Settings that change while Berth runs ---


def change(berth: Host, *models: Resolved, **settings: Any) -> None:
    berth.loads.set_names(named(*models), {}, berth.now, host(**settings))
    berth.decide()


def test_a_lower_budget_evicts_idle_loads_least_recently_used_first() -> None:
    models = [model(name, 3) for name in "abc"]
    berth = Host(*models)
    for name in "abca":
        berth.serve(name)
    berth.may_be_over = True
    change(berth, *models, budget_gb=6)
    assert berth.log[3:] == ["stop b"]
    berth.settle()
    berth.may_be_over = False
    berth.decide()
    assert berth.phases().keys() == {"a", "c"}


def test_a_lower_budget_ends_no_request_and_no_resident_load() -> None:
    models = [model("r", 2, resident=True), model("a", 4), model("b", 4)]
    berth = Host(*models)
    berth.settle()
    busy = berth.ask("a")
    berth.settle()
    berth.may_be_over = True
    change(berth, *models, budget_gb=5)
    assert berth.log == ["start r", "start a"]
    waiting = berth.ask("b")
    assert berth.log == ["start r", "start a"]  # nothing new meanwhile
    berth.finish(busy)
    assert berth.log[2:] == ["stop a"]  # idle now
    berth.settle()
    assert waiting not in berth.placed  # 4 beside the resident 2 is more than 5


def test_a_higher_budget_starts_what_waits() -> None:
    models = [model("a", 6), model("b", 6)]
    berth = Host(*models)
    busy = berth.ask("a")
    berth.settle()
    waiting = berth.ask("b")
    assert berth.log == ["start a"]
    change(berth, *models, budget_gb=12)
    berth.settle()
    assert berth.log == ["start a", "start b"]
    assert {busy, waiting} <= {*berth.placed}


def test_a_changed_hold_is_for_later_requests() -> None:
    models = [model("a", 6), model("b", 6)]
    berth = Host(*models, config=host(hold_s=100, drain_after_s=100))
    berth.ask("a")
    berth.settle()
    first = berth.ask("b")
    change(berth, *models, hold_s=10, drain_after_s=100)
    second = berth.ask("b")
    berth.wait(11)
    assert second in berth.refused
    assert first not in berth.refused


def test_a_changed_drain_counts_for_those_that_wait() -> None:
    models = [model("a", 6), model("b", 6)]
    berth = Host(*models, config=host(hold_s=100, drain_after_s=100))
    berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(20)
    assert not berth.load("a").draining
    change(berth, *models, hold_s=100, drain_after_s=10)
    assert berth.load("a").draining


@pytest.mark.parametrize("drain_after_s", [60, 100])  # later, and never
def test_a_longer_drain_ends_one_that_began(drain_after_s: float) -> None:
    models = [model("a", 6, parallel=2), model("b", 6)]
    berth = Host(*models, config=host(hold_s=100, drain_after_s=10))
    berth.ask("a")
    berth.settle()
    berth.ask("b")
    berth.wait(20)
    assert berth.load("a").draining
    held = berth.ask("a")
    assert held not in berth.placed
    change(berth, *models, hold_s=100, drain_after_s=drain_after_s)
    assert not berth.load("a").draining
    assert held in berth.placed
    berth.wait(45)  # b has waited 65 s
    assert bool(berth.load("a").draining) == (drain_after_s == 60)


def test_settings_the_residents_do_not_fit_change_nothing() -> None:
    models = [model("r", 6, resident=True)]
    berth = Host(*models)
    with pytest.raises(ValueError, match="resident models need 6 GB"):
        change(berth, *models, budget_gb=5)
    assert berth.state().rooms[0].capacity == 10 * GB
