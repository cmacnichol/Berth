"""Which engine serves a name: what Berth's entries say, then the catalog's suggestion, then the
host's default. Nothing here is started; what a loaded model does is in test_mlx_serve.py."""

import json
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from test_mlx_serve import add_engine
from test_mlx_serve_images import add_pictures

from berth.inventory import read_cache, write_cache
from berth.resolve import Checked, engines_by_default, with_recorded_draft
from berth.workloads_file import ModelDefault, Workload


@pytest.fixture
def small(files: Files, catalog: FakeCatalog) -> Any:
    """The catalog's MLX model. The host has `omlx`, its default for MLX, and `quick`, which is an
    `mlx-serve`."""
    add_engine(files)
    files.store["model_defaults"].clear()
    return catalog.artifacts["small"]


def chosen(files: Files, catalog: FakeCatalog, name: str = "chat") -> tuple[str, str]:
    files.cache_inventory(catalog)
    served = files.check().names[name]
    assert served.next_engine is None
    return served.engine, served.engine_from


def why_not(files: Files, catalog: FakeCatalog, name: str = "chat") -> list[str]:
    files.cache_inventory(catalog)
    return files.check().rejected[name]


def test_a_suggested_type_comes_before_the_hosts_default(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    assert chosen(files, catalog) == ("omlx", "host")
    small.engines, small.suggested = ["mlx-serve", "omlx"], ["mlx-serve"]
    assert chosen(files, catalog) == ("quick", "catalog")
    assert chosen(files, catalog, "small") == ("quick", "catalog")
    assert chosen(files, catalog, "coding") == ("llama", "host")


def test_what_is_set_in_berth_comes_before_a_suggestion(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    small.engines = small.suggested = ["mlx-serve"]
    files.store["model_defaults"]["small"] = {"engine": "omlx"}
    assert chosen(files, catalog) == ("omlx", "model_default")
    files.store["workloads"]["chat"]["engine"] = "quick"
    assert chosen(files, catalog) == ("quick", "workload")


def test_when_several_engines_match(files: Files, catalog: FakeCatalog, small: Any) -> None:
    files.host["engines"]["quick-too"] = files.host["engines"]["quick"] | {"ports": "9300-9309"}
    small.engines = small.suggested = ["mlx-serve"]
    assert chosen(files, catalog) == ("quick", "catalog")  # the first in the host config
    files.host["models"]["default_engine"]["mlx"] = "quick-too"
    assert chosen(files, catalog) == ("quick-too", "catalog")
    small.suggested = ["mlx-serve", "omlx"]
    assert chosen(files, catalog) == ("quick-too", "catalog")
    files.host["models"]["default_engine"]["mlx"] = "omlx"
    assert chosen(files, catalog) == ("omlx", "catalog")


def test_a_suggestion_needs_no_default_engine(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    del files.host["models"]["default_engine"]["mlx"]
    assert "no default engine for mlx" in why_not(files, catalog)[0]
    small.suggested = ["mlx-serve"]
    assert chosen(files, catalog) == ("quick", "catalog")


def test_a_suggested_engine_has_to_serve_the_format(files: Files, catalog: FakeCatalog) -> None:
    add_engine(files)
    catalog.artifacts["coder"].suggested = ["mlx-serve", "omlx"]
    assert chosen(files, catalog, "coding") == ("llama", "host")


def test_a_suggested_engine_has_to_serve_the_task(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    add_pictures(files)
    del files.store["model_defaults"]["painter"], files.store["workloads"]["draw"]
    small.suggested = ["mlx-serve"]
    files.store["workloads"]["draw"] = {"alias": "small", "profile": {"task": "images"}}
    files.store["workloads"]["search"] = {"alias": "small", "profile": {"task": "embeddings"}}
    assert chosen(files, catalog) == ("quick", "catalog")
    assert chosen(files, catalog, "draw") == ("pictures", "catalog")
    assert chosen(files, catalog, "search") == ("quick", "catalog")
    files.store["workloads"]["search"]["profile"] = {"task": "rerank"}
    assert chosen(files, catalog, "search") == ("omlx", "host")  # no mlx-serve does it

    files.cache_inventory(catalog)
    checked = files.check()
    assert engines_by_default(checked, checked.models["small"]) == {
        "chat": ("quick", "catalog"),
        "images": ("pictures", "catalog"),
        "embeddings": ("quick", "catalog"),
        "rerank": ("omlx", "host"),
        "video": ("omlx", "host"),
        "speech": ("omlx", "host"),
        "transcription": ("omlx", "host"),
    }
    files.store["model_defaults"]["small"] = {"profile": {"task": "images"}}
    assert chosen(files, catalog) == ("pictures", "catalog")


@pytest.mark.parametrize("suggested", [[], None, ["splash", "something new"]])
def test_without_a_suggestion_that_can_run_it_is_the_hosts_default(
    files: Files, catalog: FakeCatalog, small: Any, suggested: list[str] | None
) -> None:
    """The catalog lists an MLX model for oMLX when it knows nothing better."""
    small.suggested = suggested
    files.host["models"]["default_engine"]["mlx"] = "quick"
    for engines in (["omlx"], [], ["mlx-serve"], ["basalt", "omlx"]):
        small.engines = engines
        assert chosen(files, catalog) == ("quick", "host")


def test_a_model_for_types_that_berth_cannot_run(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    small.engines, small.suggested = ["basalt", "lm-studio", "basalt"], ["basalt"]
    assert why_not(files, catalog) == [
        "no engine: the catalog lists it for basalt, lm-studio only, for which the settings have "
        "no engine"
    ]
    checked = files.check()
    assert set(engines_by_default(checked, checked.models["small"]).values()) == {None}
    small.engines = ["a\nb", "", "x" * 100]  # not shown, as it could be anything
    assert "lists it for other engines only" in why_not(files, catalog)[0]
    small.engines = ["splash"]
    [why] = why_not(files, catalog)
    assert why.startswith(
        "no engine: the catalog lists it for splash only, for which the settings have no "
        "engine. Splash runs only"
    )
    files.store["workloads"]["chat"]["engine"] = "omlx"  # the user knows better
    assert chosen(files, catalog) == ("omlx", "workload")


RULED_OUT = [
    ("omlx", "omlx", []),
    ("quick", "mlx-serve", ["omlx"]),
    ("omlx", "omlx", ["mlx-serve"]),
]
"""The host's default for MLX, its type, which the user set to Denied, and what the catalog
still lists. In the last two, another engine of the host is of a listed type."""


@pytest.mark.parametrize(("default", "kind", "listed"), RULED_OUT)
def test_a_default_engine_that_the_user_ruled_out_is_not_used(
    files: Files, catalog: FakeCatalog, small: Any, default: str, kind: str, listed: list[str]
) -> None:
    files.host["models"]["default_engine"]["mlx"] = default
    small.engines = listed
    for ruled_out in (None, [], ["basalt", "something new"]):
        small.ruled_out = ruled_out
        assert chosen(files, catalog) == (default, "host")
    small.ruled_out = ["basalt", kind]
    assert why_not(files, catalog) == [
        f"no engine: the default engine for mlx is {default}, and its type {kind} is set to "
        "Denied for this model in the catalog"
    ]
    checked = files.check()
    assert "small" not in checked.names
    assert set(engines_by_default(checked, checked.models["small"]).values()) == {None}
    assert chosen(files, catalog, "coding") == ("llama", "host")


@pytest.mark.parametrize(("default", "kind", "listed"), RULED_OUT)
def test_an_engine_named_in_berth_is_used_although_it_is_ruled_out(
    files: Files, catalog: FakeCatalog, small: Any, default: str, kind: str, listed: list[str]
) -> None:
    files.host["models"]["default_engine"]["mlx"] = default
    small.engines, small.ruled_out = listed, [kind]
    files.store["model_defaults"]["small"] = {"engine": default}
    assert chosen(files, catalog) == (default, "model_default")
    assert chosen(files, catalog, "small") == (default, "model_default")
    del files.store["model_defaults"]["small"]
    files.store["workloads"]["chat"]["engine"] = default
    assert chosen(files, catalog) == (default, "workload")
    assert "small" not in files.check().names  # by its alias nothing names an engine


def test_a_suggested_engine_is_used_when_the_default_one_is_ruled_out(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    small.engines = small.suggested = ["mlx-serve"]
    small.ruled_out = ["omlx"]
    assert chosen(files, catalog) == ("quick", "catalog")
    checked = files.check()
    assert engines_by_default(checked, checked.models["small"]) == {
        "chat": ("quick", "catalog"),
        "embeddings": ("quick", "catalog"),
        "rerank": None,  # quick does not serve it, and the default engine is ruled out
        "images": None,
        "video": None,
        "speech": None,
        "transcription": None,
    }


def test_what_is_ruled_out_is_the_same_from_the_copy_on_disk(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    files.host["engines"]["omlx"]["settings"].append("drafting")
    files.store["workloads"]["fast"] = {
        "alias": "small",
        "engine": "omlx",
        "profile": {"drafting": True},
    }
    small.ruled_out = ["omlx"]
    for alias, ruled_out in (("bad", ["omlx"]), ("good", None)):
        catalog.put(alias, alias, listed=False, format="mlx", engines=[], ruled_out=ruled_out)
        small.drafts.append(alias)
    files.cache_inventory(catalog)
    before = files.check()
    assert before.inventory is not None
    write_cache(files.cache, before.inventory)
    [_, stored] = json.loads(files.cache.read_text())["models"]
    assert stored["incompatible_engines"] == ["omlx"]
    assert [one["incompatible_engines"] for one in stored["drafts"]] == [["omlx"], []]
    after = files.check()
    assert (after.names, after.rejected) == (before.names, before.rejected)
    assert set(after.rejected) == {"chat", "small"}
    draft = after.names["fast"].draft
    assert draft is not None and draft.alias == "good"


def test_the_choice_is_the_same_from_the_copy_on_disk(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    small.suggested = ["mlx-serve"]
    files.cache_inventory(catalog)
    inventory = read_cache(files.cache)
    assert inventory is not None
    write_cache(files.cache, inventory)
    assert json.loads(files.cache.read_text())["models"][1]["suggested_engines"] == ["mlx-serve"]
    assert files.check().names["chat"].engine == "quick"


def test_registered_models_have_no_suggestion(files: Files) -> None:
    checked = files.check()
    assert checked.names["chat"].engine_from == "host"
    assert engines_by_default(checked, checked.models["small"])["chat"] == ("omlx", "host")
    del files.host["models"]["default_engine"]["mlx"]
    assert "no default engine for mlx" in reasons(files.check())


def test_a_suggested_engine_that_does_not_allow_a_setting_is_not_passed_over(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    small.suggested = ["mlx-serve"]
    files.host["engines"]["quick"]["settings"].remove("parallel")
    files.store["workloads"]["chat"]["profile"] = {"parallel": 2}
    [reason] = why_not(files, catalog)
    assert "quick" in reason and "parallel" in reason


def test_the_only_draft_is_recorded_for_the_engine_that_is_chosen(
    files: Files, catalog: FakeCatalog, small: Any
) -> None:
    files.host["models"]["default_engine"]["mlx"] = "quick"
    files.host["engines"]["omlx"]["settings"].append("drafting")
    for alias, engine in (("for-omlx", "omlx"), ("for-quick", "mlx-serve")):
        catalog.put(alias, alias, listed=False, format="mlx", engines=[engine])
        small.drafts.append(alias)

    def recorded(entry: Any) -> str | None:
        files.cache_inventory(catalog)
        checked: Checked = files.check()
        return with_recorded_draft(checked, "small", entry).profile.draft

    drafting = {"profile": {"drafting": True}}
    for entry in (Workload(alias="small", **drafting), ModelDefault(**drafting)):
        small.suggested = []
        assert recorded(entry) == "for-quick"
        small.suggested = ["omlx"]
        assert recorded(entry) == "for-omlx"
        assert recorded(entry.model_copy(update={"engine": "quick"})) == "for-quick"
    files.store["model_defaults"]["small"] = {"engine": "quick"}
    assert recorded(Workload(alias="small", **drafting)) == "for-quick"

    # One that is ruled out does not count, and none is recorded when no engine can be chosen.
    del files.store["model_defaults"]["small"]
    small.suggested, small.drafts = [], ["for-omlx", "for-quick"]
    for alias in small.drafts:
        catalog.artifacts[alias].engines = []
    for entry in (Workload(alias="small", **drafting), ModelDefault(**drafting)):
        small.ruled_out = catalog.artifacts["for-omlx"].ruled_out = None
        assert recorded(entry) is None  # either may work
        catalog.artifacts["for-omlx"].ruled_out = ["mlx-serve"]
        assert recorded(entry) == "for-quick"
        small.ruled_out = ["mlx-serve"]
        assert recorded(entry) is None
        assert recorded(entry.model_copy(update={"engine": "quick"})) == "for-quick"
