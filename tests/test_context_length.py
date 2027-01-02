"""The context length that Berth chooses, what it says about one that somebody set, and that the
memory of a token, which is only estimated, refuses nothing."""

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any

import pytest
import test_catalog_serving
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from serving import run_async
from test_catalog_serving import again, edit, entries, start
from test_front_door import OPERATOR, echo

from berth.problems import ConfigError
from berth.resolve import ContextSupport, Resolved

SETTINGS = ["task", "context_length", "parallel", "keep_loaded", "memory_gb", "options"]
# The pool of oMLX leaves 6 MB of the budget, and the files of `small` take 0.5 MB.
ROOM = 5_500_000
AT_LOAD = {"picked_at_load": False, "sized_at_load": False}


def serve(
    files: Files, catalog: FakeCatalog, kind: str = "mlx-serve", **engine: Any
) -> dict[str, Any]:
    """`small` on an engine of this kind, for the workload `chat`."""
    files.host["engines"]["quick"] = made = {
        "type": kind,
        "program": kind,
        "ports": "9300-9309",
        "formats": ["mlx"],
        "overhead_factor": 1.2,
        "overhead_gb": 0,
        "settings": list(SETTINGS),
        "context_length": {"default": 4096},
        **engine,
    }
    files.store["model_defaults"]["small"] = {"engine": "quick"}
    small = catalog.artifacts["small"]
    small.context_length, small.context_bytes_per_token = 32768, 100
    return made


def resolved(files: Files, catalog: FakeCatalog, name: str = "chat", **profile: Any) -> Resolved:
    files.store["workloads"]["chat"]["profile"] = profile
    files.cache_inventory(catalog)
    checked = files.check()
    assert name in checked.names, reasons(checked)
    return checked.names[name]


def known(one: Resolved) -> ContextSupport:
    assert one.context is not None
    return one.context


# --- Nobody has set one ---


def test_the_models_own_length(files: Files, catalog: FakeCatalog) -> None:
    serve(files, catalog)
    chat = resolved(files, catalog)
    assert chat.profile.context_length == chat.longest_context == 32768
    assert known(chat) == ContextSupport(32768, "model", 32768, "supported")


def test_the_longest_that_fits_in_the_budget(files: Files, catalog: FakeCatalog) -> None:
    serve(files, catalog)
    catalog.artifacts["small"].context_length = 1_000_000
    chat = resolved(files, catalog)
    assert chat.profile.context_length == ROOM // 100 // 1024 * 1024 == 54272
    assert (known(chat).bound, known(chat).warnings) == ("memory", ())
    assert resolved(files, catalog, parallel=4).profile.context_length == 13312
    files.host["engines"]["quick"]["overhead_gb"] = 0.002
    assert resolved(files, catalog).profile.context_length == 34816


def test_a_draft_takes_memory_for_the_context_too(files: Files, catalog: FakeCatalog) -> None:
    serve(files, catalog)["settings"].append("drafting")
    catalog.artifacts["small"].context_length = 1_000_000
    catalog.put(
        "helper",
        "small-mlx",
        listed=False,
        format="mlx",
        bytes=500_000,
        engines=["mlx-serve"],
        context_bytes_per_token=100,
    )
    catalog.artifacts["small"].drafts = ["helper"]
    assert resolved(files, catalog, drafting=True).profile.context_length == 24576


def test_what_else_is_loaded_does_not_matter(files: Files, catalog: FakeCatalog) -> None:
    """Not even a resident model."""
    serve(files, catalog)
    catalog.artifacts["small"].context_length = 1_000_000
    alone = resolved(files, catalog)
    files.store["model_defaults"]["coder"] = {"profile": {"keep_loaded": "always"}}
    assert resolved(files, catalog).profile.context_length == alone.profile.context_length


def test_the_engines_maximum_bounds_it(files: Files, catalog: FakeCatalog) -> None:
    serve(files, catalog, context_length={"default": 4096, "max": 8192})
    chat = resolved(files, catalog)
    assert chat.profile.context_length == 8192
    assert known(chat).bound == "engine"


def test_it_can_be_below_the_engines_default_but_not_senselessly_short(
    files: Files, catalog: FakeCatalog
) -> None:
    serve(files, catalog)
    small = catalog.artifacts["small"]
    small.context_bytes_per_token = 2_000
    assert known(resolved(files, catalog)).supported == 2048
    small.context_bytes_per_token = 3_000
    chat = resolved(files, catalog)
    assert chat.profile.context_length == 4096
    assert known(chat) == ContextSupport(None, None, 32768, "engine")
    small.context_length = 512  # it is the shorter one, whatever the memory has room for
    assert resolved(files, catalog).profile.context_length == 512


@pytest.mark.parametrize(
    ("length", "per_token"),
    [(None, 100), (32768, None), (0, 100), (32768, 0), (10**30, 100), (32768, 10**12), ("x", "y")],
)
def test_with_a_number_missing_or_senseless_the_engines_default_is_used(
    files: Files, catalog: FakeCatalog, length: object, per_token: object
) -> None:
    serve(files, catalog)
    small = catalog.artifacts["small"]
    small.context_length, small.context_bytes_per_token = length, per_token
    chat = resolved(files, catalog)
    assert chat.profile.context_length == 4096
    assert (known(chat).supported, known(chat).bound, known(chat).set_by) == (None, None, "engine")


def test_a_registered_model_has_the_engines_default(files: Files) -> None:
    coding = files.check().names["coding"]
    assert coding.profile.context_length == 4096
    assert known(coding) == ContextSupport()
    assert files.check().names["chat"].context is None  # oMLX has no such setting


def on_llama_server(files: Files, catalog: FakeCatalog, **profile: Any) -> Resolved:
    files.host["engines"]["llama"]["context_length"] = {"default": 4096}
    files.store["workloads"]["coding"]["profile"] = profile
    return resolved(files, catalog, "coding")


def test_on_llama_server_the_length_of_a_chat_model_is_the_most(
    files: Files, catalog: FakeCatalog
) -> None:
    """What a load gets is chosen when it is started. Until then room for the default counts."""
    coder = catalog.artifacts["coder"]
    coder.context_length, coder.context_bytes_per_token = 1_000_000, 100
    plain = ContextSupport(49152, "memory", 1_000_000, "supported", sized_at_load=True)
    coding = on_llama_server(files, catalog)
    assert (coding.profile.context_length, known(coding)) == (49152, plain)
    assert coding.sizing is not None
    assert (coding.sizing.first, coding.sizing.most, coding.sizing.each) == (4096, 49152, 100)
    assert coding.size.size == coding.sizing.size(4096)

    coding = on_llama_server(files, catalog, context_length=2048, parallel=2)
    assert coding.sizing is not None
    assert (coding.sizing.first, coding.sizing.most, coding.sizing.each) == (2048, 2048, 200)
    coding = on_llama_server(files, catalog, context_length=60_000)
    assert coding.profile.context_length == 60_000
    assert "gets what fits when it is loaded" in known(coding).warnings[0]
    coding = on_llama_server(files, catalog, options={"cache-type-k": "f32"})
    assert coding.profile.context_length == 32768
    coding = on_llama_server(files, catalog, options={"cache-type-k": "q8_0"})
    assert coding.profile.context_length == 49152  # as 16 bits: too high and not too low


def test_with_a_stated_size_llama_server_gets_what_fits_in_it(
    files: Files, catalog: FakeCatalog
) -> None:
    coder = catalog.artifacts["coder"]
    coder.context_length, coder.context_bytes_per_token = 1_000_000, 100
    files_mb = on_llama_server(files, catalog).size.files / 1e6
    coding = on_llama_server(files, catalog, memory_gb=(files_mb + 2) / 1000)
    assert (coding.profile.context_length, coding.sizing) == (19456, None)
    coding = on_llama_server(files, catalog, memory_gb=(files_mb + 0.1) / 1000)
    assert (coding.profile.context_length, known(coding).set_by) == (4096, "engine")


@pytest.mark.parametrize("task", ["embeddings", "rerank"])
def test_llama_server_keeps_its_default_for_other_tasks(
    files: Files, catalog: FakeCatalog, task: str
) -> None:
    coder = catalog.artifacts["coder"]
    coder.context_length, coder.context_bytes_per_token = 1_000_000, 100
    coding = on_llama_server(files, catalog, task=task)
    assert (coding.profile.context_length, coding.sizing) == (4096, None)
    assert known(coding) == ContextSupport(49152, "memory", 1_000_000, "engine")


def test_llama_server_keeps_its_default_without_the_numbers(
    files: Files, catalog: FakeCatalog
) -> None:
    coding = on_llama_server(files, catalog)
    assert (coding.profile.context_length, coding.sizing) == (4096, None)


def serve_with_splash(files: Files, catalog: FakeCatalog, **engine: Any) -> None:
    serve(files, catalog, "splash", **engine)
    small = catalog.artifacts["small"]
    small.context_length, small.context_bytes_per_token = 1_000_000, 10
    small.engines, small.drafts = ["splash"], ["helper"]
    catalog.put(
        "helper", "small-mlx", listed=False, format="mlx", bytes=500_000, engines=["splash"]
    )


@pytest.mark.parametrize("most", [None, 1_000_000, 1_048_576])
def test_splash_picks_the_length_itself(
    files: Files, catalog: FakeCatalog, most: int | None
) -> None:
    """It knows what it can leave on the disk, so the catalog's numbers say less."""
    serve_with_splash(files, catalog, context_length={"default": 4096, "max": most})
    chat = resolved(files, catalog)
    assert (chat.profile.context_length, chat.longest_context) == (None, 1_000_000)
    assert known(chat) == ContextSupport(None, None, 1_000_000, "load", (), True)
    chat = resolved(files, catalog, context_length=8192)
    assert chat.profile.context_length == 8192
    assert known(chat) == ContextSupport(None, None, 1_000_000, "profile", (), True)
    catalog.artifacts["small"].context_length = None
    chat = resolved(files, catalog)
    assert chat.profile.context_length == (4096 if most == 1_000_000 else None)


def test_with_a_maximum_splash_gets_what_the_memory_of_the_load_has_room_for(
    files: Files, catalog: FakeCatalog
) -> None:
    """It takes a length only as it is, and does not start with one that is above its memory."""
    serve_with_splash(files, catalog, context_length={"default": 4096, "max": 500_000})
    assert resolved(files, catalog).profile.context_length == 19456  # 0.2 MB beside the files
    assert resolved(files, catalog, memory_gb=0.003).profile.context_length == 199680
    squeezed = resolved(files, catalog, memory_gb=0.0005)
    assert squeezed.profile.context_length == 4096
    assert known(squeezed) == ContextSupport(None, None, 1_000_000, "engine")
    squeezed = resolved(files, catalog, memory_gb=0.0005, context_length=4096)
    assert known(squeezed).warnings == ()  # it makes its models smaller
    squeezed = resolved(files, catalog, memory_gb=0.0005, context_length=900_000)
    assert "the memory that the load reserves" in known(squeezed).warnings[0]
    tight = resolved(files, catalog, memory_gb=0.003, context_length=300_000)
    assert "the memory that the load reserves" in known(tight).warnings[0]
    files.store["workloads"]["chat"]["profile"] = {"context_length": 1_048_577}
    assert "Splash takes at most 1048576" in reasons(files.check())


# --- Somebody has set one ---


def test_a_length_that_is_set_goes_before_everything(files: Files, catalog: FakeCatalog) -> None:
    serve(files, catalog, context_length={"default": 4096, "max": 8192})
    chat = resolved(files, catalog, context_length=16384)
    assert chat.profile.context_length == 16384
    assert known(chat) == ContextSupport(8192, "engine", 32768, "profile")
    files.store["model_defaults"]["small"]["profile"] = {"context_length": 2048}
    chat = resolved(files, catalog)
    assert (chat.profile.context_length, known(chat).set_by) == (2048, "profile")


def test_a_length_that_seems_too_long_is_served_with_a_warning(
    files: Files, catalog: FakeCatalog
) -> None:
    serve(files, catalog)
    chat = resolved(files, catalog, context_length=60_000)
    assert chat.profile.context_length == 60_000
    own, fits = known(chat).warnings
    assert "60,000 tokens are more than the 32,768 that the model was made for" in own
    assert "by the catalog's numbers 54,272 do" in fits
    catalog.artifacts["small"].context_bytes_per_token = None
    assert len(known(resolved(files, catalog, context_length=60_000)).warnings) == 1


def test_a_length_that_no_engine_can_be_given(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"context_length": 2**31}
    assert "context_length 2147483648 (workload coding) is above" in reasons(files.check())


def test_an_engines_default_is_not_above_its_maximum(files: Files) -> None:
    files.host["engines"]["llama"]["context_length"] = {"default": 4096}
    assert files.check().config.engines["llama"].context is not None
    files.host["engines"]["llama"]["context_length"]["max"] = 2048
    with pytest.raises(ConfigError, match="default 4096 is above max 2048"):
        files.check()


# --- The management API ---


@run_async
async def test_the_entries_and_a_form_say_what_is_supported(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    async with stack:
        serve(files, catalog)
        berth = await start(stack, files, catalog)
        served = (await entries(berth))["workloads"]["chat"]["served"]
        supported = {"supported": 32768, "bound": "model", "model": 32768}
        assert served["context_length"] == 32768
        says = supported | {"set_by": "supported", "warnings": []} | AT_LOAD
        assert served["context"] == says
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        assert {one["id"]: one["max_model_len"] for one in listed}["chat"] == 32768

        async def ask(body: Any) -> Any:
            data = json.dumps(body).encode()
            return await berth.call("POST", "/api/v1/context-length", data, headers=OPERATOR)

        before = await entries(berth)
        answer = await ask({"alias": "small", "workload": "new"})
        assert answer.data == {
            "engine": "quick",
            "context_length": 32768,
            "context": says,
            "reasons": [],
        }
        answer = await ask(
            {"alias": "small", "workload": "new", "profile": {"context_length": 40_000}}
        )
        assert answer.data["context_length"] == 40_000
        assert answer.data["context"]["supported"] == 32768
        assert len(answer.data["context"]["warnings"]) == 1
        answer = await ask({"alias": "small", "engine": "omlx"})  # as the model default
        assert (answer.data["engine"], answer.data["context"]) == ("omlx", None)
        answer = await ask({"alias": "gone", "workload": "new"})
        assert answer.status == 200 and "no model with the alias gone" in answer.data["reasons"][0]
        for wrong in ({}, {"alias": "small", "profile": {"context_length": 0}}, []):
            assert (await ask(wrong)).status == 400
        assert await entries(berth) == before

        saved = await edit(
            berth, "PUT", "workloads/new", {"alias": "small", "profile": {"context_length": 40_000}}
        )
        assert saved.status == 200
        assert len(saved.data["workloads"]["new"]["served"]["context"]["warnings"]) == 1


@pytest.mark.parametrize("keep_loaded", ["no", "always"])
@run_async
async def test_another_number_cuts_off_no_running_request(
    files: Files,
    catalog: FakeCatalog,
    stack: AsyncExitStack,
    monkeypatch: pytest.MonkeyPatch,
    keep_loaded: str,
) -> None:
    async with stack:
        serve(files, catalog)
        files.store["workloads"]["chat"]["profile"] = {"keep_loaded": keep_loaded}
        may_answer = asyncio.Event()

        async def slowly(*given: Any) -> None:
            await may_answer.wait()
            await echo(*given)

        monkeypatch.setattr(test_catalog_serving, "echo", slowly)
        berth = await start(stack, files, catalog)
        running = asyncio.create_task(berth.chat("chat"))
        async with asyncio.timeout(5):
            while not any(one["in_flight"] for one in (await berth.state())["loads"]):
                await asyncio.sleep(0.01)
        catalog.artifacts["small"].context_length = 16384
        await again(berth)
        served = (await entries(berth))["workloads"]["chat"]["served"]
        assert served["context_length"] == 16384
        # The new load of a model that is always kept is made at once, beside the old one.
        busy = [one for one in (await berth.state())["loads"] if one["in_flight"]]
        assert [(one["context_length"], one["in_flight"]) for one in busy] == [(32768, 1)]
        may_answer.set()
        assert (await running).status == 200
        assert (await berth.chat("chat")).status == 200
        lengths = [one.load.profile.context_length for one in berth.launcher.instances]
        assert lengths == [32768, 16384]


@run_async
async def test_a_prompt_that_was_longer_than_estimated_is_answered_the_next_time(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`llama-server` says how many tokens a prompt has that it refuses. Berth goes by that, and
    loads the model again with a context that is long enough."""
    async with stack:
        serve(files, catalog)
        files.store["workloads"]["chat"]["profile"] = {"memory_gb": 0.003}
        coder = catalog.artifacts["coder"]
        coder.context_length, coder.context_bytes_per_token = 1_000_000, 100
        files.host["engines"]["llama"]["context_length"] = {"default": 4096}
        berth: Any = None

        def context() -> int:
            return berth.launcher.instances[-1].load.profile.context_length

        async def refuses(engine: Any, writer: asyncio.StreamWriter) -> None:
            tokens, longest = len(engine.received[-1].body), context()
            if tokens < longest or berth.launcher.instances[-1].load.alias != "coder":
                return await echo(engine, writer)
            what = {
                "code": 400,
                "type": "exceed_context_size_error",
                "message": "the request exceeds the available context size",
                "n_prompt_tokens": tokens,
                "n_ctx": longest,
            }
            body = json.dumps({"error": what}).encode()
            head = b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
            writer.write(head + b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
            return await writer.drain()

        monkeypatch.setattr(test_catalog_serving, "echo", refuses)
        berth = await start(stack, files, catalog)
        assert (await berth.chat("chat")).status == 200
        assert (await berth.chat("coding")).status == 200
        short = context()
        assert 8192 < short < 30_000
        [load] = [one for one in (await berth.state())["loads"] if one["alias"] == "coder"]
        assert (load["context_now"], load["context_length"]) == (short, 49152)
        listed = (await berth.call("GET", "/v1/models")).data["data"]
        assert {one["id"]: one["max_model_len"] for one in listed}["coding"] == 49152

        long = json.dumps({"model": "coding", "messages": "x" * short}).encode()
        path = "/v1/chat/completions"
        assert (await berth.call("POST", path, long)).status == 400
        assert context() == short
        assert (await berth.call("POST", path, long)).status == 200
        assert context() > short
