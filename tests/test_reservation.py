"""Reserving the host for one program: the decisions alone, then carried out, then over HTTP."""

import asyncio
import json
import logging
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import Files
from fake_engine import FakeEngine
from scheduling import FakeLauncher, catalog_host, listed, model, on_fake_clock
from serving import run_async
from test_events import said
from test_front_door import CHAT, OPERATOR, USER, Answer, Door, door, echo, stream
from test_load_runner import ask, running
from test_loads import AWAY, NOON, Host, attached, engine_is, pooled
from test_stopping_requests import engine_that_sends

from berth.instance import EngineStatus
from berth.load_runner import ShuttingDown
from berth.loads import (
    NOT_IN_MEMORY,
    AlreadyReserved,
    HostReserved,
    NoReservation,
    OtherWork,
    Phase,
    Rejected,
    Request,
    UnknownName,
)
from berth.reservation import LONGEST_S, Reservation

ID = "id-of-the-test"
RESERVATION = "/api/v1/reservation"


def reserve(berth: Host, seconds: float = 60) -> None:
    berth.loads.reserve(ID, "a test", seconds, berth.now, NOON)
    berth.decide()


def renew(berth: Host, seconds: float) -> None:
    berth.loads.renew_reservation(ID, seconds, berth.now, NOON)
    berth.decide()


def end(berth: Host, reservation_id: str | None = ID) -> None:
    berth.loads.end_reservation(reservation_id, berth.now)
    berth.decide()


def ask_with(berth: Host, name: str, reservation_id: str | None = ID) -> Request:
    request = berth.loads.arrive(name, berth.now, NOON, reservation_id=reservation_id)
    berth.decide()
    return request


def unload(berth: Host, alias: str) -> None:
    berth.loads.unload(berth.load(alias).id)
    berth.decide()


# --- Which requests are taken ---


def test_only_requests_that_name_the_reservation_are_taken() -> None:
    berth = Host(model("a", parallel=2))
    berth.serve("a")
    reserve(berth)
    for given in (None, "", "id-of-another", ID + "x", ID.upper(), "\udcff\udcfe"):
        with pytest.raises(HostReserved, match="reserved for a test"):
            ask_with(berth, "a", given)
    assert berth.load("a").queued == 0
    assert ask_with(berth, "a") in berth.placed
    end(berth)
    assert berth.ask("a") in berth.placed


def test_the_refusal_says_when_the_reservation_ends() -> None:
    berth = Host(model("a"))
    reserve(berth, 60)
    berth.wait(12.5)
    with pytest.raises(HostReserved) as refused:
        berth.ask("a")
    assert refused.value.retry_after_s == 48
    berth.wait(47.4)
    with pytest.raises(HostReserved) as refused:
        berth.ask("a")
    assert refused.value.retry_after_s == 1


def test_requests_that_run_or_wait_already_go_on() -> None:
    berth = Host(model("a", 4), model("b", 4))
    berth.serve("a")
    running, queued = berth.ask("a"), berth.ask("a")
    held = berth.ask("b")  # its model is still loading
    reserve(berth)
    berth.settle()
    berth.finish(running)
    assert berth.placed[1:] == [running, held, queued]
    assert berth.refused == {}


def test_a_request_that_waits_when_its_reservation_ends_goes_on() -> None:
    berth = Host(model("a"))
    reserve(berth, 5)
    request = ask_with(berth, "a")
    berth.wait(10)
    assert berth.state().reservation is None
    berth.settle()
    assert berth.placed == [request]


def test_a_name_that_can_never_be_served_says_so_also_then() -> None:
    berth = Host(model("a"), model("large", 11), rejected={"broken": ["its file is gone"]})
    reserve(berth)
    with pytest.raises(UnknownName):
        berth.ask("nothing")
    with pytest.raises(Rejected, match="its file is gone"):
        berth.ask("broken")
    large = berth.ask("large")
    assert isinstance(berth.refused[large], Rejected)


def test_a_loaded_model_that_would_not_fit_again_is_kept_for_the_holder_too() -> None:
    """It is served as long as it is in memory, so the reservation holds for it as for any other."""
    berth = Host(model("a", 5), model("r", 6))
    berth.serve("a")
    reserve(berth)
    berth.rename(model("a", 5), model("r", 6, resident=True))
    assert "a" in berth.state().rejected
    with pytest.raises(HostReserved):
        berth.ask("a")
    with pytest.raises(HostReserved):
        berth.loads.check("a", berth.now)
    with pytest.raises(HostReserved):
        berth.loads.arrive("a", berth.now, NOON, measurement=OtherWork())
    assert ask_with(berth, "a") in berth.placed


# --- How long it lasts ---


def test_what_is_left_is_rounded_up_and_never_more_than_was_asked_for() -> None:
    chance = random.Random(0)
    for _ in range(1000):
        now = chance.uniform(1_000, 4_000)
        made = Reservation.begin(ID, "a test", 40, now, NOON)
        assert made.seconds_left(now) == 40
        renewed = made.renewed(LONGEST_S, now, NOON)
        for later, left in ((0, 600), (0.001, 600), (1, 599), (599.999, 1), (600, 0), (601, 0)):
            assert renewed.seconds_left(now + later) == left


def test_it_ends_by_itself_and_can_be_renewed_until_then() -> None:
    berth = Host(model("a"))
    reserve(berth, 60)
    berth.wait(59)
    renew(berth, 60)
    berth.wait(59)
    assert berth.state().reservation is not None
    renew(berth, 5)  # shorter than what was left
    assert berth.loads.next_time() == berth.now + 5
    berth.wait(5)
    assert berth.state().reservation is None
    with pytest.raises(NoReservation):
        renew(berth, 60)
    with pytest.raises(NoReservation):
        end(berth)
    berth.serve("a")


def test_it_is_over_at_its_time_also_when_nothing_was_decided_since() -> None:
    """So a renewal that succeeds proves that there was no gap."""
    for late in (
        lambda berth: berth.loads.arrive("a", berth.now, NOON),
        lambda berth: berth.loads.reserve("other", "another", 60, berth.now, NOON),
    ):
        berth = Host(model("a"))
        reserve(berth, 60)
        berth.now += 60
        late(berth)
    for too_late in (
        lambda berth: berth.loads.renew_reservation(ID, 60, berth.now, NOON),
        lambda berth: berth.loads.end_reservation(ID, berth.now),
        lambda berth: berth.loads.end_reservation(None, berth.now),
    ):
        berth = Host(model("a"))
        reserve(berth, 60)
        berth.now += 60
        with pytest.raises(NoReservation):
            too_late(berth)


def test_there_is_one_at_a_time_and_only_its_id_or_the_user_ends_it() -> None:
    berth = Host(model("a"))
    reserve(berth, 60)
    with pytest.raises(AlreadyReserved, match="reserved for a test already") as refused:
        berth.loads.reserve("other", "another", 60, berth.now, NOON)
    assert refused.value.reservation.until_at == NOON + timedelta(seconds=60)
    with pytest.raises(NoReservation):
        end(berth, "other")
    with pytest.raises(NoReservation):
        berth.loads.renew_reservation("other", 60, berth.now, NOON)
    end(berth, None)
    berth.loads.reserve("other", "another", 60, berth.now, NOON)
    with pytest.raises(NoReservation):
        end(berth)
    assert berth.state().reservation.holder == "another"


# --- What Berth loads meanwhile ---


@pytest.mark.parametrize("ends", ["by its holder", "by the user", "by itself"])
def test_a_resident_model_that_is_unloaded_meanwhile_comes_back_afterwards(ends: str) -> None:
    berth = Host(model("r", 4, resident=True), model("a", 8))
    berth.settle()
    berth.now = 500
    reserve(berth, 60)
    unload(berth, "r")
    berth.settle()
    berth.wait(30)
    assert berth.log == ["start r", "stop r"]
    if ends == "by itself":
        berth.wait(30)
    else:
        end(berth, ID if ends == "by its holder" else None)
    assert berth.log[2:] == ["start r"]


def test_the_events_say_what_became_of_the_loads_and_nothing_of_the_reservation() -> None:
    berth = Host(model("r", 4, resident=True))
    berth.settle()
    before = said(berth)
    reserve(berth)
    with pytest.raises(HostReserved):
        berth.ask("r")
    assert said(berth) == before
    unload(berth, "r")
    assert said(berth)[-1] == "r is unloaded: by hand"
    berth.settle()
    end(berth)
    assert said(berth)[-1] == "r is loading on llama"


def test_an_unload_by_hand_at_any_other_time_lasts_as_before() -> None:
    berth = Host(model("r", 4, resident=True), model("b", 4, resident=True))
    berth.settle()
    unload(berth, "r")
    busy = berth.ask("b")
    unload(berth, "b")  # asked before, and carried out during the reservation
    berth.settle()
    reserve(berth)
    berth.finish(busy)
    berth.settle()
    end(berth)
    berth.wait(1000)
    assert berth.phases() == {}


def test_an_unload_that_still_waits_at_the_end_is_taken_back_for_a_resident_model() -> None:
    """It would be loaded again as soon as it was gone."""
    berth = Host(model("r", 4, resident=True), model("a", 4))
    berth.settle()
    berth.serve("a")
    first, second = berth.ask("r"), berth.ask("a")
    reserve(berth)
    unload(berth, "r")
    unload(berth, "a")
    assert berth.load("r").draining == berth.load("a").draining == "unload"
    end(berth)
    assert berth.load("r").draining is None
    berth.finish(first, second)
    berth.settle()
    assert berth.phases() == {"r": "loaded"}


def test_an_unload_after_a_reservation_is_not_taken_for_one_during_it() -> None:
    berth = Host(model("r", 4, resident=True))
    berth.settle()
    busy = berth.ask("r")
    reserve(berth)
    unload(berth, "r")
    end(berth)
    unload(berth, "r")
    berth.finish(busy)
    berth.settle()
    berth.wait(1000)
    assert berth.phases() == {}


def test_a_reload_loads_again_only_afterwards() -> None:
    berth = Host(model("a", 4))
    berth.serve("a")
    reserve(berth)
    berth.loads.reload(berth.load("a").id)
    berth.decide()
    berth.settle()
    assert berth.log == ["start a", "stop a"]
    end(berth)
    assert berth.log[2:] == ["start a"]


def test_a_load_for_a_mark_that_has_not_started_is_dropped_and_asked_for_again() -> None:
    berth = Host(listed("r", resident=True), listed("a"), config=catalog_host())
    assert berth.log == ["prepare r"]
    reserve(berth)
    assert berth.log == ["prepare r", "drop r"]
    assert berth.phases() == {}
    berth.wait(60)
    assert berth.log[2:] == ["prepare r"]


def test_a_load_that_has_started_already_goes_on() -> None:
    berth = Host(model("r", 4, resident=True))
    reserve(berth)
    berth.settle()
    assert berth.phases() == {"r": "loaded"}


def test_a_mark_that_is_set_or_goes_meanwhile() -> None:
    berth = Host(model("a", 2), model("r", 2, resident=True))
    berth.settle()
    reserve(berth)
    unload(berth, "r")
    berth.settle()
    berth.rename(model("a", 2, resident=True), model("r", 2))
    assert berth.phases() == {}
    end(berth)
    assert berth.phases() == {"a": "loading"}


def test_a_resident_model_that_its_engine_has_lost_waits_too() -> None:
    berth = attached(pooled("r", resident=True))
    berth.settle()
    reserve(berth)
    engine_is(berth, AWAY)
    engine_is(berth, EngineStatus(), "r")
    berth.settle()
    berth.wait(30)
    assert berth.phases() == {}
    end(berth)
    assert berth.phases() == {"r": "loading"}


def test_commands_and_requests_with_the_id_load_meanwhile() -> None:
    berth = Host(model("a", 4), model("b", 4), model("r", 2, resident=True))
    berth.settle()
    reserve(berth)
    unload(berth, "r")
    berth.settle()
    assert berth.command("a")
    request = ask_with(berth, "b")
    assert ask_with(berth, "r") not in berth.placed
    berth.settle()
    assert berth.phases() == {"a": "loaded", "b": "loaded", "r": "loaded"}
    assert request in berth.placed
    loaded = len(berth.log)
    end(berth)
    assert len(berth.log) == loaded  # the resident model is there already


def test_a_wait_for_room_counts_from_the_end_of_the_reservation() -> None:
    """Else a resident model that waited through it would have a busy one drained at once."""
    berth = Host(model("a", 8), model("r", 2, resident=True))
    berth.settle()
    berth.rename(model("a", 8), model("r", 2), model("s", 2))
    unload(berth, "r")
    berth.settle()
    reserve(berth, 100)
    busy = ask_with(berth, "a")
    berth.settle()
    berth.command("s")  # keeps the rest
    berth.settle()
    kept = ask_with(berth, "s")
    berth.rename(model("a", 8), model("r", 2, resident=True), model("s", 2))
    berth.wait(100)
    assert berth.load("r").phase == Phase.WAITING
    assert berth.load("a").draining is berth.load("s").draining is None
    berth.wait(30)
    assert "room" in (berth.load("a").draining, berth.load("s").draining)
    berth.finish(busy, kept)


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("source", ["local", "catalog"])
def test_random_reservations(seed: int, source: str) -> None:
    """While one lasts, no load waits that nobody asked for, and no other request is taken. In the
    end every resident model is loaded."""
    chance = random.Random(seed)
    from_catalog = source == "catalog"
    make = listed if from_catalog else model
    models = [make("a", 5), make("b", 4), make("r", 2, resident=True), make("s", 1, resident=True)]
    berth = Host(*models, config=catalog_host() if from_catalog else None)
    until: float | None = None

    def settle_one() -> None:
        if berth.preparing and chance.random() < 0.5:
            berth.is_prepared(chance.choice(list(berth.preparing)))
        elif berth.stopping and chance.random() < 0.5:
            berth.loads.stopped(berth.stopping.pop(0))
        elif berth.starting:
            berth.loads.ready(berth.starting.pop(0), berth.now)
        berth.decide()

    for _ in range(300):
        berth.wait(chance.choice([0, 1, 5, 31]))
        if until is not None and berth.now >= until:
            until = None
        what, name = chance.random(), chance.choice("abrs")
        if what < 0.1 and until is None:
            seconds = chance.choice([1, 40, 300])
            reserve(berth, seconds)
            until = berth.now + seconds
        elif what < 0.15 and until is not None:
            end(berth, chance.choice([None, ID]))
            until = None
        elif what < 0.25:
            if until is None:
                berth.ask(name)
            else:
                with pytest.raises(HostReserved):
                    berth.ask(name)
        elif what < 0.35:
            ask_with(berth, name)
        elif what < 0.4:
            berth.command(name)
        elif what < 0.5:
            if loaded := [one for one in berth.state().loads if one.phase is Phase.LOADED]:
                one = chance.choice(loaded)
                berth.loads.reload(one.id) if chance.random() < 0.3 else berth.loads.unload(one.id)
                berth.decide()
        elif what < 0.7:
            berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        else:
            settle_one()
        state = berth.state()
        assert (state.reservation is not None) == (until is not None)
        for one in state.loads:
            if until is not None and one.phase in NOT_IN_MEMORY:
                assert one.by_command or one.queued
    if until is not None:
        end(berth)

    berth.command("r")  # one that was unloaded by hand at another time stays away until then
    berth.command("s")
    for _ in range(20):
        for alias in list(berth.preparing):
            berth.is_prepared(alias)
        berth.settle()
        berth.finish(*(one for one in berth.placed if one in one.load.in_flight))
        berth.wait(35)
    assert berth.phases().items() >= {"r": "loaded", "s": "loaded"}.items()


# --- Carried out ---


@on_fake_clock
async def test_it_ends_by_its_timer_and_the_resident_model_is_loaded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, "berth")
    launcher = FakeLauncher()
    async with running(launcher, model("r", 4, resident=True), model("a", 4)) as runner:
        await asyncio.sleep(6)
        reservation = runner.reserve("a test", 60)
        [load] = runner.state().loads
        runner.unload(load.id)
        await asyncio.sleep(30)
        assert runner.state().loads == []
        with pytest.raises(HostReserved):
            await ask(runner, "a")
        async with runner.place("a", reservation_id=reservation.id):
            pass
        assert runner.seconds_left(runner.renew_reservation(reservation.id, 40)) == 40
        await asyncio.sleep(39)
        assert [load.alias for load in runner.state().loads] == ["a"]
        await asyncio.sleep(1 + 5 + 0.1)
        assert [load.alias for load in runner.state().loads] == ["a", "r"]
        assert "the reservation for a test ran out" in caplog.text
        await ask(runner, "a")
        assert reservation.id not in caplog.text
        assert reservation.id not in repr(reservation)


@on_fake_clock
async def test_none_begins_while_berth_stops() -> None:
    async with running(FakeLauncher(), model("a")) as runner:
        runner.refuse_waiting()
        with pytest.raises(ShuttingDown):
            runner.reserve("a test", 60)


# --- Over HTTP ---


async def reserving(
    berth: Door, seconds: Any = 60, holder: Any = "ModelKnots", headers: dict[str, str] = OPERATOR
) -> Answer:
    body = json.dumps({"for": holder, "seconds": seconds}).encode()
    return await berth.call("POST", RESERVATION, body, headers)


async def chat(berth: Door, reservation_id: str, name: str = "coding") -> Answer:
    headers = USER | {"X-Berth-Reservation": reservation_id}
    return await berth.call("POST", CHAT, json.dumps({"model": name}).encode(), headers)


@run_async
async def test_from_the_reservation_to_its_end(
    files: Files, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    engine = FakeEngine(echo)
    async with door(files, engine) as berth:
        assert (await berth.state())["reservation"] is None
        before = datetime.now(UTC).replace(microsecond=0)
        made = await reserving(berth)
        assert made.status == 201
        reservation_id = made.data.pop("id")
        assert len(reservation_id) == 32
        assert made.data == {
            "for": "ModelKnots",
            "until": made.data["until"],
            "seconds_left": 60,
        }
        until = datetime.fromisoformat(made.data["until"])
        assert timedelta(0) <= until - before - timedelta(seconds=60) <= timedelta(seconds=5)

        refused = await berth.chat()
        assert refused.error == (503, "host_reserved")
        assert refused.message == (
            "The host is reserved for ModelKnots, and no other requests are taken meanwhile."
        )
        assert 50 < int(refused.headers["Retry-After"]) <= 60
        assert (await chat(berth, "another")).error == (503, "host_reserved")
        assert engine.received == []
        assert (await berth.models())["coding"]["ready"] is True

        assert (await chat(berth, reservation_id)).status == 200
        [received] = engine.received
        assert "x-berth-reservation" not in received.headers
        assert reservation_id not in str(received)

        state = await berth.state()
        assert state["reservation"] | {"seconds_left": 60} == made.data
        assert 50 < state["reservation"]["seconds_left"] <= 60
        assert reservation_id not in json.dumps(state)

        second = await reserving(berth, holder="another")
        assert second.data["error"]["code"] == "host_reserved"
        assert second.status == 409
        assert second.data["reservation"]["for"] == "ModelKnots"
        assert reservation_id not in json.dumps(second.data)

        renewed = await berth.call(
            "POST", f"{RESERVATION}/{reservation_id}", b'{"seconds": 600}', OPERATOR
        )
        assert (renewed.status, renewed.data["seconds_left"]) == (200, 600)
        assert "id" not in renewed.data
        assert (await berth.state())["reservation"]["seconds_left"] > 590

        ended = await berth.call("DELETE", f"{RESERVATION}/{reservation_id}", b"", OPERATOR)
        assert (ended.status, ended.data["for"]) == (200, "ModelKnots")
        assert (await berth.state())["reservation"] is None
        assert (await berth.chat()).status == 200
        assert (await chat(berth, reservation_id)).status == 200  # its header means nothing now
        assert "x-berth-reservation" not in engine.received[-1].headers
    assert reservation_id not in caplog.text
    assert "the host is reserved for ModelKnots, for 60 s" in caplog.text
    assert "the reservation for ModelKnots was ended by its holder" in caplog.text


@run_async
async def test_the_user_ends_one_without_its_id(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        path = f"{RESERVATION}/{(await reserving(berth)).data['id']}"
        ended = await berth.call("DELETE", RESERVATION, b"", OPERATOR)
        assert (ended.status, ended.data["for"]) == (200, "ModelKnots")
        for method, where, body in (
            ("DELETE", RESERVATION, b""),
            ("DELETE", path, b""),
            ("POST", path, b'{"seconds": 60}'),
        ):
            answer = await berth.call(method, where, body, OPERATOR)
            assert answer.error == (404, "reservation_not_found")
        assert (await reserving(berth, holder="another")).status == 201
        assert (await berth.call("DELETE", path, b"", OPERATOR)).status == 404
        assert (await berth.state())["reservation"]["for"] == "another"


@run_async
async def test_an_answer_that_has_begun_ends_as_usual(files: Files) -> None:
    engine = FakeEngine(stream)
    async with door(files, engine) as berth:
        body = json.dumps({"model": "coding", "stream": True}).encode()
        url = f"http://127.0.0.1:{berth.port}{CHAT}"
        async with berth.session.post(url, data=body, headers=USER) as answer:
            await answer.content.readuntil(b"\n\n")
            assert (await reserving(berth)).status == 201
            engine.go_on.set()
            assert (await answer.read()).endswith(b"data: 2\n\n")


@run_async
async def test_a_request_of_the_reservation_is_stopped_like_any_other(files: Files) -> None:
    engine = engine_that_sends()  # so its client can still get an error
    async with door(files, engine) as berth:
        reservation_id = (await reserving(berth)).data["id"]
        asking = asyncio.create_task(chat(berth, reservation_id))
        async with asyncio.timeout(10):
            while not engine.received:
                await asyncio.sleep(0.01)
        [one] = (await berth.state())["loads"][0]["running_requests"]
        assert (one["name"], one["endpoint"]) == ("coding", f"POST {CHAT}")
        assert reservation_id not in json.dumps(one)
        stopped = await berth.call("POST", f"/api/v1/requests/{one['id']}/stop", b"", OPERATOR)
        assert stopped.status == 202
        assert (await asking).error == (400, "request_stopped")
        assert (await berth.state())["reservation"]["for"] == "ModelKnots"
        assert (await berth.chat()).error == (503, "host_reserved")
        engine.go_on.set()


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{}",
        b'{"for": "x"}',
        b'{"seconds": 60}',
        b'{"for": "", "seconds": 60}',
        b'{"for": " x", "seconds": 60}',
        b'{"for": "x\\ny", "seconds": 60}',
        b'{"for": "x\\u202ey", "seconds": 60}',
        b'{"for": "%s", "seconds": 60}' % (b"x" * 81),
        b'{"for": 5, "seconds": 60}',
        b'{"for": "x", "seconds": 0}',
        b'{"for": "x", "seconds": 601}',
        b'{"for": "x", "seconds": 1.5}',
        b'{"for": "x", "seconds": "60"}',
        b'{"holder": "x", "seconds": 60}',
        b'{"for": "x", "seconds": 60, "id": "mine"}',
    ],
)
@run_async
async def test_a_wrong_body(files: Files, body: bytes) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        answer = await berth.call("POST", RESERVATION, body, OPERATOR)
        assert (answer.status, answer.data["error"]["code"]) == (400, "invalid_body")
        assert answer.data["reasons"]
        assert (await berth.state())["reservation"] is None


@run_async
async def test_a_wrong_renewal_changes_nothing(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        path = f"{RESERVATION}/{(await reserving(berth, 600)).data['id']}"
        for body in (b"", b'{"seconds": 0}', b'{"seconds": 601}', b'{"for": "x", "seconds": 6}'):
            answer = await berth.call("POST", path, body, OPERATOR)
            assert (answer.status, answer.data["error"]["code"]) == (400, "invalid_body")
        assert (await berth.state())["reservation"]["seconds_left"] > 590


@run_async
async def test_only_the_operator_reserves_and_ends(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for headers in (USER, {}):
            assert (await reserving(berth, headers=headers)).status == 401
        path = f"{RESERVATION}/{(await reserving(berth)).data['id']}"
        for headers in (USER, {}):
            for method, where in (
                ("DELETE", RESERVATION),
                ("DELETE", path),
                ("POST", path),
            ):
                answer = await berth.call(method, where, b'{"seconds": 1}', headers)
                assert answer.status == 401
        assert (await berth.state())["reservation"]["seconds_left"] > 50
