"""The last events: what comes into the list, what counts as the same again, and what never gets in.

The scheduler is tested alone, as in tests/test_loads.py, and then as the operator sees it."""

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any

import pytest
from conftest import Files, has_number
from fake_catalog import TOKEN, FakeCatalog
from fake_engine import FakeEngine
from fake_omlx import FakeOmlx
from scheduling import FakeLauncher, catalog_host, host, listed, model, on_fake_clock
from serving import run_async
from test_catalog_serving import start, until_listed
from test_front_door import OPERATOR, STATE, Door, door, echo
from test_launcher import Host as EngineHost
from test_launcher import host as engine_host  # noqa: F401
from test_load_runner import running
from test_loads import NOON, Host
from test_omlx import both, omlx, quick  # noqa: F401

from berth.events import MOST, Event, Events, called
from berth.instance import EngineError, EngineStatus
from berth.load_runner import LoadRunner
from berth.loads import LoadFailed

AWAY = "engine omlx does not answer"


def said(berth: Host) -> list[str]:
    """The oldest first, as it happened."""
    return [event.text for event in reversed(berth.state().events)]


def new(berth: Host, before: list[str]) -> list[str]:
    return [text for text in said(berth) if text not in before]


# --- The list ---


def events(*texts: str) -> list[Event]:
    """What the list has when these happened, a second apart, on one engine."""
    found = Events()
    for second, text in enumerate(texts):
        found.happened(text, "llama")
        found.at(NOON + timedelta(seconds=second))
    return found.newest_first()


def test_the_newest_is_first_and_has_its_time() -> None:
    assert [(one.text, one.at, one.times) for one in events("one", "two")] == [
        ("two", NOON + timedelta(seconds=1), 1),
        ("one", NOON, 1),
    ]


def test_the_list_ends_at_its_limit_and_loses_the_oldest() -> None:
    found = events(*(f"event {chr(97 + n // 26)}{chr(97 + n % 26)}" for n in range(MOST + 7)))
    assert len(found) == MOST == 50
    assert found[-1].text == "event ah"


def test_the_same_again_counts_up_in_one_line_whatever_was_between() -> None:
    """An engine that keeps failing alternates between two events."""
    last, first = events("other", *["begins", "fails"] * 40)[:2]
    assert [(last.text, last.times), (first.text, first.times)] == [("fails", 40), ("begins", 40)]
    assert (last.since, last.at) == (NOON + timedelta(seconds=2), NOON + timedelta(seconds=80))
    assert len(events("other", *["begins", "fails"] * 40)) == 3


def test_what_has_left_the_list_begins_at_one_again() -> None:
    others = [f"other {'x' * n}" for n in range(MOST)]
    [again, *_] = events("one", "one", *others, "one")
    assert (again.text, again.times, again.since) == ("one", 1, again.at)


def test_the_same_words_about_another_engine_or_load_are_another_event() -> None:
    found = Events()
    found.happened("it is so", "llama", ["work"], "a")
    found.happened("it is so", "llama", ["work"], "b")
    found.happened("it is so", "omlx", ["work"], "a")
    found.at(NOON)
    assert [one.times for one in found.newest_first()] == [1, 1, 1]


def test_what_is_the_same_can_be_said_apart_from_the_words() -> None:
    found = Events()
    for seconds in (3, 4):
        found.happened(f"it took {seconds} s", "llama", same="it took")
    found.at(NOON)
    [one] = found.newest_first()
    assert (one.text, one.times) == ("it took 4 s", 2)


# --- What a load is called ---


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ([], "a"),
        (["a"], "a"),
        (["a", "work"], "work"),  # a user knows the workload
        (["a", "work", "review"], "work (also review)"),
        (["work", "review", "docs"], "work (also review and docs)"),
        (["work", "review", "docs", "x", "y"], "work (also review, docs and 2 more)"),
    ],
)
def test_a_load_is_called_by_its_workloads_before_its_alias(
    names: list[str], expected: str
) -> None:
    assert called(names, "a") == expected


# --- What happened to a load ---


def test_a_load_from_start_to_idle() -> None:
    berth = Host(model("work", alias="a", idle_unload_s=60))
    request = berth.ask("work")
    berth.now += 12.34
    berth.settle()
    berth.finish(request)
    berth.wait(60)
    assert said(berth) == [
        "work is loading on llama",
        "work is loaded after 12.3 s",
        "work is unloaded: idle for 60 s",
    ]
    last = berth.state().events[0]
    assert (last.names, last.alias, last.engine) == (("work",), "a", "llama")
    assert last.at == NOON + timedelta(seconds=72.34)


def test_an_evicted_model_names_the_load_that_needed_its_room() -> None:
    berth = Host(model("writer", alias="a"), model("coding", alias="b"), model("b"))
    berth.serve("writer")
    berth.ask("coding")
    berth.wait(1)  # its instance has not ended yet
    assert "writer is unloaded: its room is needed for coding" in said(berth)
    assert not [text for text in said(berth) if "waits" in text]  # it goes at once


def test_a_drained_model_names_the_load_that_needed_its_room() -> None:
    berth = Host(model("writer", alias="a"), model("coding", alias="b"))
    running = berth.ask("writer")
    berth.settle()
    berth.ask("coding")
    berth.wait(40)
    assert "coding waits for room in memory" in said(berth)
    berth.finish(running)
    assert said(berth)[-1] == "writer is unloaded: its room is needed for coding"


def test_a_drained_model_names_the_load_that_needs_it_by_then() -> None:
    """The one it was drained for at first has been given up, and another one has waited too."""
    berth = Host(model("a"), model("b"), model("c"))
    running = berth.ask("a")
    berth.settle()
    given_up = berth.ask("b")
    berth.wait(1)
    berth.ask("c")
    berth.wait(40)
    berth.finish(given_up)
    berth.finish(running)
    assert "a is unloaded: its room is needed for c" in said(berth)


def test_a_model_that_goes_for_the_memory_of_the_host_names_the_load_too() -> None:
    config = host(budget_gb=100, keep_free_gb=2)
    berth = Host(model("writer", alias="a"), model("coding", alias="b"), config=config)
    berth.memory_gb = 10
    berth.serve("writer")
    berth.ask("coding")
    waits = "coding waits: the host has too little free memory: the model needs 6 GB, and "
    assert said(berth)[-1].startswith(waits)
    berth.wait(40)
    why = "the host has too little free memory for coding"
    assert f"writer is unloaded: {why}" in said(berth)


def test_a_wait_whose_numbers_change_is_told_once_for_each_load_and_counted() -> None:
    config = host(budget_gb=100, keep_free_gb=2, drain_after_s=120)
    berth = Host(model("coding"), config=config)
    berth.memory_gb = 10
    for others_gb in (6.1, 6.2, 6.3):
        berth.others_gb = others_gb
        berth.ask("coding")
        for more in (0.01, 0.02, 0.03):
            berth.others_gb = others_gb + more
            berth.wait(10)
        berth.wait(120)  # the hold ends, and the next request makes a new load
    [one] = berth.state().events
    assert one.times == 3
    assert "and 1.7 GB is free for it" in one.text


@pytest.fixture
def one_model_twice() -> Host:
    models = [
        model("chat", 2, engine="omlx"),
        model("plain", 2, alias="chat", engine="omlx", options=(("mtp-enabled", True),)),
    ]
    return Host(*models, config=host(pool_gb=9))


def test_a_model_that_goes_for_other_load_settings_says_so(one_model_twice: Host) -> None:
    """There is room for both, so its room is not the reason."""
    one_model_twice.serve("chat")
    one_model_twice.ask("plain")
    assert said(one_model_twice)[-1] == (
        "chat is unloaded: its engine holds a model once, and plain needs it with other load "
        "settings"
    )


def test_a_model_that_goes_for_an_empty_engine_says_so() -> None:
    models = [model(name, 2, engine="omlx", revision="r") for name in ("chat", "new")]
    berth = Host(*models, config=host(pool_gb=9))
    berth.unknown = {"new"}
    berth.serve("chat")
    berth.ask("new")
    why = "its engine has to be empty before it can look for new"
    assert said(berth)[-1] == f"chat is unloaded: {why}"


def test_each_other_reason_to_unload_is_its_own() -> None:
    berth = Host(model("work", alias="a"))
    berth.serve("work")
    berth.loads.unload(berth.load("a").id)
    berth.decide()
    berth.settle()
    berth.serve("work")
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    berth.settle()
    berth.loads.release("a", berth.now)
    berth.decide()
    berth.settle()
    assert [text for text in said(berth) if "unloaded" in text] == [
        "work is unloaded: by hand",
        "work is unloaded: by hand, to load it again",
        "work is unloaded: the catalog asked for it",
    ]


def test_a_load_whose_names_are_gone_is_called_by_its_alias() -> None:
    """After an edit the old load answers what it was given, and goes when it is idle."""
    berth = Host(model("work", 2, alias="a"))
    berth.serve("work")
    berth.rename(model("work", 2, alias="b"))
    berth.wait(900)
    assert said(berth)[-1] == "a is unloaded: idle for 900 s"
    assert berth.state().events[0].names == ()


def test_a_load_that_fails_again_and_again_takes_two_lines() -> None:
    berth = Host(model("work", alias="a"))
    for _ in range(30):
        berth.ask("work")
        berth.loads.failed(berth.starting.pop(), "the engine could not load it")
        berth.decide()
        berth.now += 1
    failed, loading = berth.state().events
    assert failed.text == "work could not be loaded: the engine could not load it"
    assert loading.text == "work is loading on llama"
    assert (failed.times, loading.times) == (30, 30)
    assert (failed.since, failed.at) == (NOON, NOON + timedelta(seconds=29))


def test_an_engine_that_ends_is_one_event_with_its_reason() -> None:
    berth = Host(model("work", alias="a"))
    berth.serve("work")
    [load] = [request.load for request in berth.placed]
    assert load is not None
    before = said(berth)
    berth.loads.exited(load, "the engine ended with exit code 7", berth.now)
    berth.decide()
    assert new(berth, before) == ["work is unloaded: the engine ended with exit code 7"]


def test_requests_are_no_events() -> None:
    berth = Host(model("a", parallel=2))
    berth.serve("a")
    before = said(berth)
    for _ in range(100):
        berth.serve("a")
    with pytest.raises(Exception, match="there is no workload"):
        berth.ask("PRIVATE")
    assert said(berth) == before


# --- What happened to an engine ---


def with_omlx(**status: Any) -> Host:
    berth = Host(model("chat", 2, engine="omlx"), config=host(pool_gb=9))
    berth.loads.engine_is("omlx", EngineStatus(**status), (), berth.now, at_start=True)
    berth.decide()
    return berth


def engine_is(berth: Host, *lost: Any, **status: Any) -> None:
    berth.loads.engine_is("omlx", EngineStatus(**status), lost, berth.now)
    berth.decide()


def test_an_engine_that_goes_away_and_comes_back() -> None:
    berth = with_omlx()
    berth.serve("chat")
    [load] = [request.load for request in berth.placed]
    before = said(berth)
    engine_is(berth, away=AWAY)
    engine_is(berth, load)
    assert new(berth, before) == [
        AWAY,
        "engine omlx answers again",
        "chat is unloaded: its engine was away and has it no longer",
    ]
    away = berth.state().events[2]
    assert (away.names, away.alias, away.engine) == ((), None, "omlx")


def test_an_engine_that_comes_and_goes_does_not_fill_the_list() -> None:
    berth = with_omlx()
    berth.serve("chat")
    before = len(berth.state().events)
    for _ in range(200):
        engine_is(berth, away=AWAY)
        engine_is(berth, blocked="engine omlx has a model in memory that Berth did not load")
        engine_is(berth)
    events = berth.state().events
    assert len(events) == before + 3
    assert events[0].text == "engine omlx can load models again"
    assert [one.times for one in events[:3]] == [200] * 3


def test_other_news_of_an_engine_is_no_event() -> None:
    berth = with_omlx()
    engine_is(berth, problems=("its own idle timeout is on",))
    engine_is(berth, may_have_others=True)
    assert said(berth) == []


def test_an_engine_that_berth_has_just_begun_to_ask_has_not_gone_away() -> None:
    berth = with_omlx(away="engine omlx has not answered yet")
    engine_is(berth)
    assert said(berth) == []

    berth = with_omlx(away="engine omlx has not answered yet")
    engine_is(berth, away=AWAY)
    engine_is(berth)
    assert said(berth) == [AWAY, "engine omlx answers again"]


HARD = "engine omlx is so short of memory that it can abort requests"
NOT_YET = "engine omlx has not answered yet"


def test_each_change_to_hard_counts_up_on_one_line() -> None:
    berth = with_omlx()
    engine_is(berth, memory_pressure="hard")
    engine_is(berth, memory_pressure="hard", problems=("its own idle timeout is on",))
    assert said(berth) == [HARD]
    assert berth.state().events[0].times == 1
    engine_is(berth, memory_pressure="soft")
    engine_is(berth, memory_pressure="hard")
    assert said(berth) == [HARD]
    one = berth.state().events[0]
    assert (one.times, one.names, one.alias, one.engine) == (2, (), None, "omlx")


def test_soft_and_ok_are_no_events() -> None:
    berth = with_omlx()
    engine_is(berth, memory_pressure="soft")
    engine_is(berth)
    assert said(berth) == []
    engine_is(berth, memory_pressure="hard")
    engine_is(berth, memory_pressure="soft")
    engine_is(berth)
    assert said(berth) == [HARD]
    assert berth.state().events[0].times == 1


def test_a_level_at_the_first_answer_is_no_event() -> None:
    berth = with_omlx(memory_pressure="hard")  # already in what is known when watching begins
    engine_is(berth, memory_pressure="hard")
    assert said(berth) == []

    berth = with_omlx(away=NOT_YET)
    engine_is(berth, memory_pressure="hard")
    assert said(berth) == []
    engine_is(berth)
    engine_is(berth, memory_pressure="hard")
    assert said(berth) == [HARD]

    berth = with_omlx(away=NOT_YET)
    engine_is(berth, away=AWAY)  # no answer yet
    engine_is(berth, memory_pressure="hard")
    assert said(berth) == [AWAY, "engine omlx answers again"]


def test_a_hard_after_an_outage_is_an_event() -> None:
    berth = with_omlx()
    engine_is(berth, memory_pressure="hard")
    engine_is(berth, away=AWAY)
    engine_is(berth, memory_pressure="hard")
    [one] = [event for event in berth.state().events if event.text == HARD]
    assert one.times == 2


def test_a_load_that_needs_the_room_of_an_engine_that_is_away_says_why_it_waits() -> None:
    models = [model("chat", 6, engine="omlx"), model("coding", 6)]
    berth = Host(*models, config=host(10, max_gb=8))
    berth.serve("chat")
    engine_is(berth, away=AWAY)
    berth.ask("coding")
    assert said(berth)[-1] == f"coding waits for room in memory: {AWAY}"


# --- What the catalog says ---


def refused(reason: str) -> Event:
    berth = Host(listed("writer", alias="coder-30b"), config=catalog_host())
    berth.ask("writer")
    berth.loads.refused(berth.preparing.pop("coder-30b"), reason)
    berth.decide()
    return berth.state().events[0]


def test_a_refusal_has_the_catalogs_reason() -> None:
    event = refused("the user has not approved it yet, 3.5 GB are missing on the tier")
    assert event.text == (
        "writer is refused by the catalog: the user has not approved it yet, 3.5 GB are missing "
        "on the tier"
    )


def test_refusals_whose_numbers_differ_are_the_same() -> None:
    berth = Host(listed("writer"), config=catalog_host())
    for missing in range(60):
        berth.ask("writer")
        berth.loads.refused(berth.preparing.pop("writer"), f"{missing}.5 GB are missing")
        berth.decide()
    [one] = berth.state().events
    assert (one.text, one.times) == ("writer is refused by the catalog: 59.5 GB are missing", 60)


# --- What an engine says ---


async def shown_after(host: EngineHost, behaves: str, ends: bool = False) -> str:
    """The events once an engine that behaves so could not load the model, or has ended."""
    host.behaves(behaves)
    async with host.launcher() as launcher:
        checked = host.files.check()
        async with LoadRunner(checked.config, checked.names, {}, launcher) as runner:
            with pytest.raises(LoadFailed):
                async with runner.place("coder"):
                    pass
            return "\n".join(event.text for event in runner.state().events)


@run_async
async def test_nothing_that_an_engine_prints_gets_in(
    engine_host: EngineHost,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its last output goes to the log, and holds what it was started with."""
    text = await shown_after(engine_host, "fails")
    assert "coder.gguf" in caplog.text
    assert text.splitlines()[0] == "coding could not be loaded: the engine ended with exit code 3"
    for private in ("coder.gguf", str(engine_host.files.root), "127.0.0.1", "--"):
        assert private not in text


@run_async
async def test_nothing_that_omlx_says_gets_in(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
) -> None:
    """Its errors hold paths, and Berth sends it a key."""
    omlx.broken.add("small-mlx")
    async with both(files, omlx) as berth:
        assert (await berth.chat("small")).status == 502
        omlx.silent = True
        await until(berth, lambda texts: AWAY in texts)
        omlx.silent = False
        await until(berth, lambda texts: "engine omlx answers again" in texts)
        events = (await berth.state())["events"]
    assert "chat could not be loaded: the engine could not load it" in texts_of(events)
    shown = json.dumps(events)
    for private in (omlx.key, "127.0.0.1", json.dumps(str(files.root))[1:-1]):
        assert private not in shown
    assert not has_number(shown, omlx.port)
    assert files.root.name not in shown


@on_fake_clock
async def test_an_error_that_berth_did_not_expect_keeps_its_message() -> None:
    launcher = FakeLauncher()
    launcher.start_error = OSError(2, "PRIVATE", "/opt/models/a.gguf")
    async with running(launcher, model("a")) as runner:
        with pytest.raises(LoadFailed):
            async with runner.place("a"):
                pass
        assert runner.state().events[0].text == (
            "a could not be loaded: the engine could not be started"
        )


# --- What the operator gets ---


def texts_of(events: list[dict[str, Any]]) -> list[str]:
    return [event["text"] for event in events]


async def until(berth: Door, true: Callable[[list[str]], bool]) -> None:
    async with asyncio.timeout(10):
        while not true(texts_of((await berth.state())["events"])):
            await asyncio.sleep(0.02)


@run_async
async def test_state_has_the_events_and_an_inference_key_does_not_get_them(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.state())["events"] == []
        await berth.chat()
        [loaded, loading] = (await berth.state())["events"]
        assert loading == {
            "at": loading["at"],
            "times": 1,
            "since": loading["at"],
            "names": ["coder", "coding"],
            "alias": "coder",
            "engine": "llama",
            "text": "coding is loading on llama",
        }
        assert loaded["text"].startswith("coding is loaded after 0.")
        assert loading["at"].endswith("+00:00")

        berth.launcher.start_error = EngineError("it said no")
        await berth.chat("coder")
        refused = await berth.call("GET", STATE)
        assert refused.status == 401
        others = [refused.data, await berth.models(), (await berth.chat("gone")).data]
        assert "is loading on" not in json.dumps(others)
        assert "events" not in json.dumps(others)


@run_async
async def test_a_refusal_of_a_real_question_and_what_the_catalog_reads(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    coder = catalog.artifacts["coder"]
    coder.on_tier = False
    coder.refusal = f"no room at {catalog.file(coder)}, says http://127.0.0.1:8770 with {TOKEN}"
    async with stack:
        berth = await start(stack, files, catalog)
        await until_listed(berth)
        assert (await berth.chat()).status == 503
        [event] = (await berth.state())["events"]
        assert (
            event["text"]
            == "coding is refused by the catalog: no room at .../coder.gguf, says ... with ..."
        )
        hook = {"Authorization": f"Bearer {TOKEN}"}
        read = await berth.call("GET", "/v1/state", headers=hook, port=berth.hooks_port)
        assert read.status == 200 and "events" not in read.data


@run_async
async def test_an_entry_is_small(files: Files) -> None:
    """State is asked for every 2 s."""
    async with door(files, FakeEngine(echo)) as berth:
        await berth.chat()
        for event in (await berth.state())["events"]:
            assert len(json.dumps(event)) < 300
        assert (await berth.call("GET", STATE, headers=OPERATOR)).status == 200
