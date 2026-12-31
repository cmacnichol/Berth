"""The recent requests and the rate of a load: `berth.history`, and both over HTTP."""

import asyncio
from typing import Any

import pytest
from conftest import Files
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import (  # noqa: F401
    OPERATOR,
    USER,
    Door,
    door,
    quick_questions,
)
from test_usage_counts import COUNTS, DONE, TOKEN, USAGE, events, read_all, whole

from berth.answer_facts import Tokens
from berth.history import History, Page
from berth.profile import MEDIA_TASKS
from berth.usage import BadQuestion, Ended

pytestmark = pytest.mark.usefixtures("quick_questions")


def ended(**other: Any) -> Ended:
    given: dict[str, Any] = {
        "client": "unnamed",
        "requested_model": "coding",
        "alias": "coder",
        "revision": "",
        "engine": "llama",
        "task": "chat",
        "outcome": "answered",
        "total_s": 3.0,
        "wait_s": 0.5,
        "time_to_first_token_s": 0.5,
        "tokens": Tokens(100, 60, 21),
    }
    return Ended(**given | other)


def add(history: History, load_id: str | None = "a", output_s: float | None = 2.0, **other: Any):
    history.add(
        ended(**other),
        request_id="1",
        ended_at="2026-12-31T12:00:00Z",
        load_id=load_id,
        output_s=output_s,
    )


def test_the_limit_order_and_pages() -> None:
    history = History()
    assert history.page(Page()) == ([], None)
    for _ in range(1005):
        add(history)
    records, older = history.page(Page(1000))
    assert [one.seq for one in records] == list(range(1005, 5, -1))
    assert older is None
    records, older = history.page(Page())
    assert (len(records), records[0].seq, older) == (100, 1005, 906)
    records, older = history.page(Page(3, 9))
    assert ([one.seq for one in records], older) == ([8, 7, 6], None)
    records, older = history.page(Page(2, 9))
    assert ([one.seq for one in records], older) == ([8, 7], 7)
    assert history.page(Page(before=6)) == ([], None)


@pytest.mark.parametrize(
    "other",
    [{"wait_s": None}, *({"task": task} for task in MEDIA_TASKS), {"tokens": None}],
    ids=["no engine got it", *MEDIA_TASKS, "not said"],
)
def test_unknown_counts_are_not_0(other: dict[str, Any]) -> None:
    history = History()
    add(history, **other)
    [record], _ = history.page(Page())
    assert (record.input_tokens, record.cached_tokens, record.output_tokens) == (None,) * 3
    assert record.output_tokens_per_s is None and history.rate("a") is None


def test_the_rate_of_a_load() -> None:
    history = History()
    add(history)
    assert history.rate("a") == 10
    for none in (
        {"output_s": None},
        {"output_s": 0.0},
        {"outcome": "failed"},
        {"outcome": "left"},
        {"task": "embeddings"},
        {"tokens": Tokens(5, 0, 1)},
    ):
        add(history, **none)
        assert history.page(Page(1))[0][0].output_tokens_per_s is None, none
        assert history.rate("a") == 10, none  # the last that had one
    add(history, output_s=4.0)
    assert history.rate("a") == 5
    for number in range(1000):
        add(history, load_id=str(number))
    assert history.rate("a") is None and history.rate("999") == 10


@pytest.mark.parametrize(
    ("given", "name"),
    [
        ({"limit": ["0"]}, "'limit'"),
        ({"limit": ["1001"]}, "'limit'"),
        ({"limit": ["ten"]}, "'limit'"),
        ({"limit": [""]}, "'limit'"),
        ({"limit": ["1", "2"]}, "'limit'"),
        ({"before": ["0"]}, "'before'"),
        ({"before": ["-1"]}, "'before'"),
        ({"before": ["1.5"]}, "'before'"),
        ({"before": ["9" * 5000]}, "'before'"),
        ({"since": ["1"]}, "'since'"),
    ],
)
def test_parameters_that_cannot_be_used(given: dict[str, list[str]], name: str) -> None:
    with pytest.raises(BadQuestion, match=name):
        Page.read(given)


# --- Over HTTP ---


async def recent(berth: Door, count: int, query: str = "") -> list[dict[str, Any]]:
    """As a request ends a moment after its client has its answer, this waits for them."""
    async with asyncio.timeout(5):
        while True:
            answer = await berth.call("GET", f"/api/v1/requests{query}", headers=OPERATOR)
            assert answer.status == 200
            if len(answer.data["requests"]) >= count:
                return answer.data["requests"]
            await asyncio.sleep(0.01)


@run_async
async def test_a_request_with_counts_and_the_rate_of_its_load(files: Files) -> None:
    async with door(files, FakeEngine(events(TOKEN, TOKEN, USAGE, DONE, pause_s=0.05))) as berth:
        await read_all(berth)
        [record] = await recent(berth, 1)
        [load] = (await berth.state())["loads"]
    assert list(record) == [
        *("seq", "id", "ended_at", "client", "requested_model", "alias", "revision", "engine"),
        *("task", "outcome", "total_s", "wait_s", "time_to_first_token_s", "input_tokens"),
        *("cached_tokens", "output_tokens", "output_tokens_per_s"),
    ]
    assert (record["seq"], record["client"], record["requested_model"]) == (1, "unnamed", "coding")
    assert (record["alias"], record["revision"], record["engine"]) == ("coder", None, "llama")
    assert (record["task"], record["outcome"]) == ("chat", "answered")
    assert (record["input_tokens"], record["cached_tokens"], record["output_tokens"]) == (
        100,
        0,
        20,
    )
    assert record["ended_at"].endswith("Z") and record["time_to_first_token_s"] is not None
    assert record["output_tokens_per_s"] > 0
    assert load["output_tokens_per_s"] == record["output_tokens_per_s"]


@run_async
async def test_an_answer_without_a_stream_or_counts_has_no_rate(files: Files) -> None:
    async with door(files, FakeEngine(whole(b'{"model":"coder",%b}' % COUNTS))) as berth:
        assert (await berth.chat()).status == 200
        [record] = await recent(berth, 1)
        [load] = (await berth.state())["loads"]
    assert (record["output_tokens"], record["time_to_first_token_s"]) == (20, None)
    assert record["output_tokens_per_s"] is None and load["output_tokens_per_s"] is None


@run_async
async def test_a_stream_without_counts(files: Files) -> None:
    script = events(TOKEN, DONE)
    async with door(files, FakeEngine(script)) as berth:
        await read_all(berth)
        [record] = await recent(berth, 1)
    assert (record["input_tokens"], record["cached_tokens"], record["output_tokens"]) == (None,) * 3


@run_async
async def test_refused_and_failed_without_totals_and_who_may_ask(files: Files) -> None:
    files.host["usage_keep_days"] = 0
    async with door(files, FakeEngine(whole(b"{}", "500 Oops"))) as berth:
        assert (await berth.chat()).status == 500
        await recent(berth, 1)
        assert (await berth.chat(path="/v1/rerank")).status == 400
        refused, failed = await recent(berth, 2)
        assert (refused["outcome"], refused["wait_s"], refused["input_tokens"]) == (
            "refused",
            None,
            None,
        )
        assert (failed["outcome"], failed["output_tokens"]) == ("failed", None)
        page = await berth.call("GET", "/api/v1/requests?limit=1", headers=OPERATOR)
        assert page.headers["Cache-Control"] == "no-store"
        assert (page.data["requests"][0]["seq"], page.data["next"]) == (2, 2)
        older = await berth.call("GET", "/api/v1/requests?limit=1&before=2", headers=OPERATOR)
        assert (older.data["requests"][0]["seq"], older.data["next"]) == (1, None)
        bad = await berth.call("GET", "/api/v1/requests?limit=0", headers=OPERATOR)
        assert bad.status == 400 and "'limit'" in bad.message
        for headers in ({}, USER):
            answer = await berth.call("GET", "/api/v1/requests", headers=headers)
            assert answer.error == (401, "invalid_api_key")
