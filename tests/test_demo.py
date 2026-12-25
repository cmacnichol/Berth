"""The data of the demo (`demo_berth.py`) is as docs/demo.md says. Nothing is started here."""

import json
from pathlib import Path

import demo_berth as demo
import pytest

from berth.resolve import Checked, check, memory_limits

PAGE = (Path(__file__).parent.parent / "docs" / "demo.md").read_text(encoding="utf-8")


@pytest.fixture(params=["local", "catalog"])
def checked(request: pytest.FixtureRequest, tmp_path: Path) -> Checked:
    demo.make_models(tmp_path)
    from_catalog = request.param == "catalog"
    config = demo.write_berths_files(tmp_path, demo.PORT, from_catalog)
    if from_catalog:
        inventory = demo.new_catalog(tmp_path, demo.PORT).inventory()
        (tmp_path / "data" / "inventory.json").write_text(json.dumps(inventory), encoding="utf-8")
    return check(config)


def test_all_workloads_but_three_can_be_served(checked: Checked) -> None:
    assert set(demo.WORKLOADS) - set(checked.names) == {"too-large", "moved", "old-chat"}
    assert not checked.host_problems()


def test_what_the_demo_asks_for_fits_in_memory_together(checked: Checked) -> None:
    """Else one evicts another, and the State page does not show them all."""
    asked = {"search-embeddings", *demo.ONCE, *demo.BUSY} - {"damaged"}
    for limit in memory_limits(checked.config):
        sizes = {}
        for load in (checked.names[name] for name in asked):
            if load.engine in limit.engines:
                sizes[load.load_key(checked.config.engines[load.engine])] = load.size.size
        assert 0 < sum(sizes.values()) <= limit.capacity


def test_the_page_names_every_workload_and_model() -> None:
    assert [name for name in (*demo.WORKLOADS, *demo.MODELS) if f"`{name}`" not in PAGE] == []
    assert f"`{demo.ADMIN_KEY}`" in PAGE
    assert f"http://127.0.0.1:{demo.PORT}" in PAGE
