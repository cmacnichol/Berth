"""A large per-layer embedding table that `llama-server` reads from the file when it needs it: when
its bytes are left out of a load's reserved memory. The catalog is a fake."""

import json
import sys
from contextlib import AsyncExitStack
from typing import Any

import pytest
import yaml
from conftest import FAKE_PROGRAM, Files
from fake_catalog import FakeCatalog
from serving import run_async
from test_catalog_serving import again, start
from test_front_door import OPERATOR, Door
from test_management import Manager

from berth.inventory import read_inventory
from berth.llama_server import reads_on_demand
from berth.resolve import Checked, resolve_file

NEW = "b13368-7b923e60a"


# --- When it is sure ---


@pytest.mark.parametrize(
    ("version", "sure"),
    [
        *((NEW, True), ("b11669-620d2225c", True), ("b11668-abcdef0", False)),
        *((None, False), ("1.2.0", False), ("b1-1a064ab", False), ("b99999", False)),
    ],
)
def test_it_takes_a_build_that_is_new_enough(version: str | None, sure: bool) -> None:
    assert reads_on_demand({}, version, "darwin") is sure


@pytest.mark.parametrize(
    ("options", "on_macos", "elsewhere"),
    [
        ({}, True, False),
        ({"lazy-mode": "auto"}, True, False),
        ({"lazy-mode": "on"}, True, True),
        ({"lazy_mode": "on"}, True, True),
        ({"lazy-mode": "off"}, False, False),
        ({"lazy-mode": True}, False, False),
        ({"load-mode": "mmap", "lazy-mode": "on"}, True, True),
        ({"load-mode": "mlock", "lazy-mode": "on"}, True, True),
        ({"load-mode": "mmap+mlock", "lazy-mode": "on"}, False, False),
        ({"load-mode": "none", "lazy-mode": "on"}, True, True),
        ({"load-mode": "dio", "lazy-mode": "on"}, True, True),
        ({"load-mode": "mlock+mmap", "lazy-mode": "on"}, False, False),
        ({"load-mode": True, "lazy-mode": "on"}, False, False),
        ({"no-mmap": True}, False, False),
        ({"spec-draft-override-tensor": "x=CPU"}, False, False),
        ({"device_draft": "none"}, False, False),
        ({"override_tensor": "x=CPU"}, False, False),
        ({"threads": 4}, True, False),
    ],
)
def test_it_goes_by_the_options_and_the_system(
    options: dict[str, Any], on_macos: bool, elsewhere: bool
) -> None:
    assert reads_on_demand(options, NEW, "darwin") is on_macos
    assert reads_on_demand(options, NEW, "linux") is elsewhere
    assert reads_on_demand(options, NEW, "win32") is elsewhere


# --- What the inventory says ---


@pytest.mark.parametrize(
    ("sent", "read"),
    [(600_000, 600_000), (0, None), (-1, None), (1.5, None), ("9", None), (True, None)]
    + [(None, None), ([1], None)],
)
def test_a_wrong_number_counts_as_none(catalog: FakeCatalog, sent: object, read: object) -> None:
    catalog.put("quick", "quick.gguf", listed=False)
    catalog.put("eyes", "eyes.gguf", listed=False)
    coder = catalog.artifacts["coder"]
    coder.drafts, coder.needs = ["quick"], [("mmproj", "eyes")]
    answer = catalog.inventory()
    one = next(model for model in answer["models"] if model["alias"] == "coder")
    parts = [one, one["drafts"][0], one["dependencies"][0]]
    for part in parts:
        part["on_demand_bytes"] = sent
    model = read_inventory(json.dumps(answer).encode()).models["coder"]
    assert model.on_demand_bytes == read
    assert model.drafts[0].on_demand_bytes == model.dependencies[0].on_demand_bytes == read


# --- The size of a load ---


def custom(files: Files, **options: Any) -> None:
    path = files.root / "custom.yml"
    path.write_text(yaml.safe_dump({"engines": {"llama": options}}), encoding="utf-8")
    files.host["custom_options_file"] = str(path)


def with_version(files: Files, catalog: FakeCatalog, version: str | None = NEW) -> Checked:
    files.cache_inventory(catalog)
    before = files.check()
    return resolve_file(
        before.config,
        "berth.yml",
        before.file,
        {},
        before.inventory,
        custom=before.custom,
        versions={"llama": version},
    )


def test_the_table_is_left_out_of_the_size(files: Files, catalog: FakeCatalog) -> None:
    custom(files, **{"lazy-mode": "on"})
    coder = catalog.artifacts["coder"]
    coder.on_demand_bytes = 600_000
    size = with_version(files, catalog).names["coding"].size
    assert (size.size, size.files, size.on_demand) == (400_000 * 1.5, 400_000, 600_000)
    for version in (None, "b11668-abcdef0"):
        size = with_version(files, catalog, version).names["coding"].size
        assert (size.size, size.on_demand) == (1_500_000, 0)
    coder.on_demand_bytes = 1_000_001  # more than the whole
    assert with_version(files, catalog).names["coding"].size.size == 1_500_000
    coder.on_demand_bytes = None
    assert with_version(files, catalog).names["coding"].size.size == 1_500_000


def test_without_the_option_it_goes_by_the_system(files: Files, catalog: FakeCatalog) -> None:
    catalog.artifacts["coder"].on_demand_bytes = 600_000
    expected = 600_000 if sys.platform == "darwin" else 1_500_000
    assert with_version(files, catalog).names["coding"].size.size == expected
    files.host["engines"]["llama"]["options"] = {"cache-ram": 0, "load-mode": "mmap+mlock"}
    custom(files, **{"lazy-mode": "on"})
    assert with_version(files, catalog).names["coding"].size.size == 1_500_000


def test_a_draft_and_the_lowest_memory_gb(files: Files, catalog: FakeCatalog) -> None:
    custom(files, **{"lazy-mode": "on"})
    catalog.put("quick", "quick.gguf", listed=False, bytes=500_000)
    coder = catalog.artifacts["coder"]
    coder.drafts = ["quick"]
    coder.on_demand_bytes, catalog.artifacts["quick"].on_demand_bytes = 600_000, 300_000
    profile = files.store["workloads"]["coding"]["profile"] = {"drafting": True}
    assert with_version(files, catalog).names["coding"].size.size == 600_000 * 1.5
    profile["memory_gb"] = 0.0006
    size = with_version(files, catalog).names["coding"].size
    assert (size.size, size.stated) == (600_000, True)
    profile["memory_gb"] = 0.0005
    [why] = with_version(files, catalog).rejected["coding"]
    assert "below the size of the files, 0.0006 GB without the 0.0009 GB" in why
    profile["memory_gb"] = 0.0006
    [why] = with_version(files, catalog, None).rejected["coding"]
    assert "0.0015 GB. 0.0009 GB of them are a table that llama-server can read" in why


def test_a_table_in_a_file_of_its_own(files: Files, catalog: FakeCatalog) -> None:
    custom(files, **{"lazy-mode": "on"})
    catalog.artifacts["coder"].table = ("table.gguf", 2_000_000)
    catalog.artifacts["coder"].table_on_demand = 1_900_000
    assert with_version(files, catalog).names["coding"].size.size == 1_100_000 * 1.5


# --- While Berth runs ---


@run_async
async def test_a_version_that_berth_hears_of_changes_the_size(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    custom(files, **{"lazy-mode": "on"})
    catalog.artifacts["coder"].on_demand_bytes = 600_000
    async with stack:
        berth = await start(stack, files, catalog)
        entries = berth.front._entries

        async def shown() -> tuple[int, int]:
            page = (await berth.call("GET", "/api/v1/entries", headers=OPERATOR)).data
            assert page["models"]["coder"]["on_demand_bytes"] == 600_000
            served = page["workloads"]["coding"]["served"]
            return served["size_bytes"], served["on_demand_bytes"]

        async def hears(version: str | None) -> None:
            entries.use_versions({"llama": version})
            for task in list(entries._running):
                await task

        assert await shown() == (1_500_000, 0)
        await hears(NEW)
        assert await shown() == (600_000, 600_000)
        await again(berth)
        assert await shown() == (600_000, 600_000)
        assert (await berth.chat("coding")).status == 200
        [load] = (await berth.state())["loads"]
        assert load["size_bytes"] == 600_000
        await hears(None)
        assert await shown() == (1_500_000, 0)


async def hears(berth: Door, version: str | None) -> None:
    entries = berth.front._entries
    entries.use_versions({"llama": version})
    for task in list(entries._running):
        await task


@run_async
async def test_an_edit_that_changes_the_program_does_not_go_by_the_old_version(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    custom(files, **{"lazy-mode": "on"})
    catalog.artifacts["coder"].on_demand_bytes = 600_000
    program = {"type": "llama-server", "program": f"{FAKE_PROGRAM} old"}
    files.host["programs"] = {"other-llama": program}
    async with stack:
        berth = await start(stack, files, catalog)
        entries, manager = berth.front._entries, Manager(berth)
        await hears(berth, NEW)
        for name, expected in (("other-llama", 1_500_000), (None, 1_500_000)):
            page = (await manager.call("GET", "settings")).data
            new = page["settings"]
            if name is not None:
                new["engines"]["llama"]["program"] = name
            path = f"settings?version={page['version']}&confirm=true"
            assert (await manager.call("PUT", path, new)).status == 200
            assert entries.checked.names["coding"].size.size == expected
            if name is not None:
                # The launcher tells it again, also when the other program has the same version.
                await hears(berth, None)
        await hears(berth, NEW)
        assert entries.checked.names["coding"].size.size == 600_000


@run_async
async def test_residents_that_fit_only_without_the_table_and_a_version_that_is_gone_for_a_while(
    files: Files, catalog: FakeCatalog, stack: AsyncExitStack
) -> None:
    custom(files, **{"lazy-mode": "on"})
    catalog.artifacts["coder"].on_demand_bytes = 600_000
    files.host["memory"]["budget_gb"] = 0.005  # 0.001 beside the pool
    async with stack:
        berth = await start(stack, files, catalog)
        entries, manager = berth.front._entries, Manager(berth)
        await hears(berth, NEW)
        resident = {"alias": "coder", "profile": {"resident": True}}
        assert (await manager.edit("PUT", "workloads/coding", resident)).status == 200
        await hears(berth, None)
        assert entries.trouble
        assert (await berth.chat("coding")).status == 200  # as before
        await hears(berth, NEW)
        assert not entries.trouble
