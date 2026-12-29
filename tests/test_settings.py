"""The settings that Berth keeps itself: the file, what a bad one does at a start, and edits."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from conftest import Files, reasons
from fake_catalog import FakeCatalog
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import door, echo
from test_management import Manager, code

from berth import settings
from berth.cli import main
from berth.entries import Entries
from berth.host_config import ModelList, checked_config, with_programs
from berth.inventory import Inventory
from berth.settings import Settings

GOOD: dict[str, Any] = {
    "version": 1,
    "memory": {"budget_gb": 0.01, "keep_free_gb": None},
    "hold_s": 60,
    "drain_after_s": 10,
    "log_level": "info",
}


SMALL: dict[str, Any] = {"memory": {"budget_gb": 0.01}}
GONE = str(Path(__file__).parent / "no-such-folder")


def keep(files: Files, **changes: Any) -> None:
    text = json.dumps({**GOOD, **changes})
    (files.root / "data" / settings.FILE_NAME).write_text(text, encoding="utf-8")


def kept(files: Files) -> Any:
    return json.loads((files.root / "data" / settings.FILE_NAME).read_text(encoding="utf-8"))


# --- At a start ---


def test_without_the_file_the_host_config_counts(files: Files) -> None:
    files.host["hold_s"] = 90
    checked = files.check()
    assert (checked.config.hold_s, checked.has_settings) == (90, False)
    assert not (files.root / "data" / settings.FILE_NAME).exists()  # checking writes nothing


def test_with_the_file_the_host_config_does_not_count(files: Files) -> None:
    files.host |= {"hold_s": 90, "log_level": "info"}
    files.host["memory"] = {"budget_gb": 0.02}
    files.host["model_list"] = {"hide_unservable": True, "hide_without_workload": False}
    keep(files)
    checked = files.check()
    assert not checked.problems
    assert checked.config.hold_s == 60
    assert checked.config.memory.budget_gb == 0.01
    # Only what differs is worth a word.
    places = [str(one).split(": is not used")[0] for one in checked.not_used]
    assert sorted(places) == [
        "berth.yml: hold_s",
        "berth.yml: memory.budget_gb",
        "berth.yml: model_list.hide_unservable",
    ]


def test_the_host_config_may_leave_them_out_once_they_are_kept(files: Files) -> None:
    del files.host["memory"]
    assert "settings.json: memory.budget_gb: is not set yet" in reasons(files.check())
    keep(files)
    assert not files.check().problems


@pytest.mark.parametrize(
    ("change", "setting", "default"),
    [
        ({"hold_s": 0}, "hold_s", 120),
        ({"drain_after_s": "soon"}, "drain_after_s", 30),
        ({"log_level": "loud"}, "log_level", "info"),
        ({"model_list": {"hide_unservable": "maybe"}}, "model_list", ModelList()),
    ],
)
def test_a_bad_setting_with_a_default(
    files: Files, change: dict[str, Any], setting: str, default: Any
) -> None:
    keep(files, **change)
    checked = files.check()
    assert getattr(checked.config, setting) == default
    assert len(checked.names) == 4
    [problem] = checked.host_problems()
    assert str(problem).startswith(f"settings.json: {setting}")


@pytest.mark.parametrize(
    "change",
    [
        {"memory": {"budget_gb": -1}},
        {"memory": {}},
        {"memory": {"budget_gb": 0.01, "keep_free_gb": -1}},
        {"memory": {"budget_gb": 0.003}},  # less than the pool of oMLX
        {"version": 2},
    ],
)
def test_without_a_budget_berth_starts_and_serves_nothing(
    files: Files, change: dict[str, Any]
) -> None:
    keep(files, **change)
    checked = files.check()
    assert not checked.names
    assert set(checked.rejected) == {"coding", "chat", "coder", "small"}
    assert "nothing can be loaded: settings.json" in reasons(checked)


@pytest.mark.parametrize("text", ["", "{", "[]", '{"version": 1, "version": 1}'])
def test_a_damaged_file(files: Files, text: str) -> None:
    (files.root / "data" / settings.FILE_NAME).write_text(text, encoding="utf-8")
    checked = files.check()
    assert not checked.names
    assert str(checked.host_problems()[0]).startswith("settings.json: ")


def test_resident_models_that_do_not_fit_are_left_out(files: Files) -> None:
    """The others are served, and the page to repair it can be opened."""
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True, "memory_gb": 0.007}}
    keep(files)
    checked = files.check()
    assert set(checked.names) == {"chat", "small"}
    assert "the resident models need" in " ".join(checked.rejected["coder"])


def test_berth_check_names_what_is_no_longer_used(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    files.host["hold_s"] = 90
    keep(files)
    assert main(["check", "--config", str(files.write())]) == 0
    assert "berth.yml: hold_s: is not used any more" in "".join(capsys.readouterr())


# The models and the catalog.


def of_the_host(files: Files) -> dict[str, Any]:
    """The later groups of the settings file, with what the host config has."""
    catalog = files.host.get("catalog", {})
    return {
        "models": files.host["models"],
        "catalog": {name: catalog[name] for name in ("url", "inventory_poll_s") if name in catalog},
        "hooks_listen": files.host.get("hooks_listen"),
        "engines": kept_engines(files),
        "usage_keep_days": files.host.get("usage_keep_days", 400),
        "listen": files.host["listen"],
        "trusted_proxies": files.host.get("trusted_proxies", []),
        "public_url": files.host.get("public_url"),
        "ui": files.host.get("ui", True),
        "openid_connect": files.host.get("openid_connect"),
    }


def kept_engines(files: Files) -> Any:
    """As Berth keeps those of the host config."""
    config = checked_config(with_programs(files.host), "berth.yml")
    return settings.of(config).model_dump(mode="json")["engines"]


def test_a_file_from_before_a_setting_was_kept_takes_it_from_the_host_config(files: Files) -> None:
    keep(files)
    checked = files.check()
    assert not checked.problems
    assert checked.config.models.folders == [files.models]
    assert not checked.has_settings  # so that a start writes them all
    assert checked.not_used == []


def test_the_kept_models_and_catalog_count(files: Files, catalog: FakeCatalog) -> None:
    files.cache_inventory(catalog)
    keep(files, **of_the_host(files))
    url = files.host["catalog"]["url"]
    files.host["catalog"] |= {"url": "http://127.0.0.1:1", "inventory_cache": GONE}
    files.host["models"] = {"source": "local", "folders": [GONE]}
    checked = files.check()
    assert not checked.problems
    assert checked.has_settings
    assert checked.from_catalog
    assert checked.config.catalog.url == url
    assert checked.config.catalog.token_file == files.root / "hook.token"
    said = " ".join(str(one) for one in checked.not_used)
    for name in ("models.source", "models.folders", "catalog.url", "catalog.inventory_cache"):
        assert f"berth.yml: {name}: is not used any more" in said
    assert "token" not in said
    # The host config needs only the token's file.
    files.host["catalog"] = {"token_file": files.host["catalog"]["token_file"]}
    del files.host["models"], files.host["hooks_listen"]
    checked = files.check()
    assert not checked.problems
    assert not checked.not_used


GGUF_ENGINE = "models.default_engine.gguf"


def test_other_spellings_are_no_difference(files: Files, catalog: FakeCatalog) -> None:
    keep(files, **of_the_host(files) | {"models": {"source": "catalog", "folders": [GONE]}})
    files.host["catalog"]["url"] += "/"
    files.host["models"] = {"source": "catalog", "folders": [GONE + "/"]}
    assert not files.check().not_used


@pytest.mark.parametrize(
    ("change", "where", "served"),
    [
        ({"models": {"folders": ["models"]}}, "models.folders[0]", set()),
        ({"models": {}}, "models.folders", set()),
        ({"source": "other"}, "models.source", set()),
        ({"models": []}, "models", set()),
        (
            {"default_engine": {"gguf": "gone", "mlx": "omlx"}},
            "models.default_engine.gguf",
            {"mlx"},
        ),
        (
            {"default_engine": {"gguf": "omlx", "mlx": "omlx"}},
            "models.default_engine.gguf",
            {"mlx"},
        ),
        ({"default_engine": {"onnx": "llama"}}, "models.default_engine.onnx", set()),
        ({"hooks_listen": "127.0.0.1:8080"}, "hooks_listen", {"gguf", "mlx"}),
        ({"hooks_listen": "nonsense"}, "hooks_listen", {"gguf", "mlx"}),
        ({"catalog": {"url": "http://127.0.0.1:9100"}}, "catalog.url", {"gguf", "mlx"}),
        ({"catalog": {"inventory_poll_s": 0}}, "catalog.inventory_poll_s", {"gguf", "mlx"}),
    ],
)
def test_a_bad_one_stops_only_what_depends_on_it(
    files: Files, change: dict[str, Any], where: str, served: set[str]
) -> None:
    now = of_the_host(files)
    if change.keys() & {"default_engine", "source"}:
        change = {"models": now["models"] | change}
    keep(files, **now | change)
    checked = files.check()
    assert [str(one).split(": ")[:2] for one in checked.setting_problems()] == [
        ["settings.json", where]
    ]
    names = {"gguf": {"coding", "coder"}, "mlx": {"chat", "small"}}
    assert set(checked.names) == {name for one in served for name in names[one]}
    assert set(checked.names) | set(checked.rejected) == {"coding", "coder", "chat", "small"}


@pytest.mark.parametrize("setting", ["url", "hooks_listen"])
def test_without_an_address_of_the_catalog_its_last_models_are_served(
    files: Files, catalog: FakeCatalog, setting: str
) -> None:
    files.cache_inventory(catalog)
    now = of_the_host(files)
    (now["catalog"] if setting == "url" else now)[setting] = None
    keep(files, **now)
    checked = files.check()
    [problem] = checked.setting_problems()
    assert "is required with source: catalog" in str(problem)
    assert set(checked.names) == {"coding", "coder", "chat", "small"}


def test_an_inventory_that_was_kept_elsewhere_is_taken_over(
    files: Files, catalog: FakeCatalog
) -> None:
    old = files.root / "old.json"
    old.write_text(json.dumps(catalog.inventory()))
    files.host["catalog"]["inventory_cache"] = str(old)
    checked = files.check()
    assert "coding" in checked.names
    assert not files.cache.exists()  # checking writes nothing
    Entries(checked, lambda *_: None).take_over()
    old.unlink()
    assert files.cache.exists()
    assert "coding" in files.check().names


# --- While Berth runs ---


@pytest.fixture
def quiet(restored_logging: None) -> None:
    """A changed log level does not reach the other tests."""


async def shown(berth: Any) -> Any:
    answer = await Manager(berth).call("GET", "settings")
    assert answer.status == 200
    return answer.data


async def save(berth: Any, body: Any, version: str | None = None, more: str = "") -> Any:
    now = await shown(berth)
    version = version or now["version"]
    if isinstance(body, dict):
        kept = {name: now["settings"][name] for name in ("models", "engines")}
        body = {**kept, **body}
    return await Manager(berth).call("PUT", f"settings?version={version}{more}", body)


@run_async
async def test_an_edit_counts_at_once_and_after_a_restart(files: Files, quiet: None) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        memory = {"budget_gb": 0.02, "keep_free_gb": 0.001}
        new = {"memory": memory, "hold_s": 5, "drain_after_s": 1, "log_level": "debug"}
        new["model_list"] = {"hide_without_workload": True, "hide_unservable": False}
        new["models"] = before["settings"]["models"]
        new["catalog"] = {"url": None, "inventory_poll_s": 5}
        new["hooks_listen"] = "127.0.0.1:8767"
        for name in ("engines", "usage_keep_days", "openid_connect", *settings.ADDRESSES):
            new[name] = before["settings"][name]
        answer = await save(berth, new)
        assert (answer.status, answer.data["settings"]) == (200, new)
        assert answer.data["problems"] == []
        assert answer.data["version"] != before["version"]
        state = await berth.state()
        assert state["settings_version"] == answer.data["version"]
        assert state["memory"][0]["capacity_bytes"] == 16_000_000  # without the pool of oMLX
        assert logging.getLogger("berth").level == logging.DEBUG
    assert kept(files) == {"version": 1, **new}
    after = files.check()
    assert after.config.hold_s == 5
    assert settings.version_of(settings.of(after.config), {}) == answer.data["version"]


@pytest.mark.parametrize(
    ("change", "status", "reason"),
    [
        ({"memory": {"budget_gb": 0}}, 400, "memory.budget_gb"),
        ({"memory": {"budget_gb": 0.01}, "hold_s": 0}, 400, "hold_s"),
        ({"memory": {"budget_gb": 0.01}, "listen": "berth.example.lan:80"}, 400, "listen"),
        ({}, 400, "memory: is required"),
        ({"memory": {"budget_gb": 0.003}}, 422, "memory pools add up to"),
        ({**SMALL, "models": {"folders": []}}, 422, "models.folders: is required"),
        ({**SMALL, "models": {"folders": ["models"]}}, 400, "models.folders[0]"),
        ({**SMALL, "models": {"folders": [GONE]}}, 422, "there is no folder at"),
        ({**SMALL, "models": {"source": "catalog"}}, 422, "there is no token for the catalog"),
        ({**SMALL, "models": {"source": "catalog"}}, 422, "hooks_listen: is required"),
        ({**SMALL, "hooks_listen": "127.0.0.1:9105"}, 422, "engines.llama.ports also uses"),
        ({**SMALL, "hooks_listen": "192.0.2.20:80"}, 400, "must be a loopback address"),
        ({**SMALL, "catalog": {"url": "http://192.0.2.20:80"}}, 400, "catalog.url"),
        ({**SMALL, "catalog": {"token_file": GONE}}, 400, "catalog.token_file"),
    ],
)
@run_async
async def test_settings_that_are_refused(
    files: Files, change: dict[str, Any], status: int, reason: str
) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        answer = await save(berth, change)
        assert answer.status == status
        assert reason in " ".join(answer.data["reasons"])
        assert await shown(berth) == before
    assert not (files.root / "data" / settings.FILE_NAME).exists()


@run_async
async def test_a_budget_the_resident_models_do_not_fit_is_refused(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True, "memory_gb": 0.004}}
    async with door(files, FakeEngine(echo)) as berth:
        answer = await save(berth, {"memory": {"budget_gb": 0.007}}, more="&confirm=true")
        assert code(answer) == (422, "cannot_be_served")
        assert "the resident models need" in answer.data["reasons"][0]


@run_async
async def test_names_that_would_not_fit_any_more_are_asked_about(files: Files) -> None:
    body = {"memory": {"budget_gb": 0.005}}  # 0.001 without the pool, and coder needs 0.0015
    async with door(files, FakeEngine(echo)) as berth:
        answer = await save(berth, body)
        assert code(answer) == (409, "confirm_needed")
        assert set(answer.data["unavailable"]) == {"coding", "coder"}
        assert (await save(berth, body, more="&confirm=true")).status == 200
        assert (await berth.chat()).status == 503


@run_async
async def test_a_stale_edit_gets_the_settings_as_they_are(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        old = (await shown(berth))["version"]
        assert (await save(berth, {"memory": {"budget_gb": 0.02}})).status == 200
        answer = await save(berth, {"memory": {"budget_gb": 0.03}}, old)
        assert code(answer) == (409, "stale_version")
        assert answer.data["settings"] == await shown(berth)
        whole = {"memory": {"budget_gb": 1}, "models": {}, "engines": {}}
        answer = await Manager(berth).call("PUT", "settings", whole)
        assert code(answer) == (400, "version_required")


@run_async
async def test_a_file_that_cannot_be_written(files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("berth.settings.replace_file", fail)
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        assert code(await save(berth, {"memory": {"budget_gb": 0.02}})) == (500, "not_saved")
        assert await shown(berth) == before


@run_async
async def test_an_export_can_be_imported(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        exported = await Manager(berth).call("GET", "settings/export")
        assert "berth-settings.json" in exported.headers["Content-Disposition"]
        assert (await save(berth, {"memory": {"budget_gb": 0.02}})).status == 200
        assert (await save(berth, exported.data)).status == 200
        assert (await shown(berth))["settings"]["memory"]["budget_gb"] == 0.01


@run_async
async def test_bad_settings_are_shown_and_repaired_without_a_restart(files: Files) -> None:
    keep(files, memory={"budget_gb": -1})
    async with door(files, FakeEngine(echo)) as berth:
        page = await shown(berth)
        assert page["settings"]["memory"] is None
        assert "memory.budget_gb" in page["problems"][0]
        assert (await berth.chat()).status == 503
        exported = await Manager(berth).call("GET", "settings/export")
        assert code(exported) == (409, "settings_unusable")
        assert (await save(berth, {"memory": {"budget_gb": 0.01}})).status == 200
        assert (await shown(berth))["problems"] == []
        assert (await berth.chat()).status == 200


@run_async
async def test_left_out_residents_come_back_with_a_larger_budget(files: Files) -> None:
    files.store["model_defaults"]["coder"] = {"profile": {"resident": True, "memory_gb": 0.007}}
    keep(files)
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 503
        assert (await save(berth, {"memory": {"budget_gb": 0.02}})).status == 200
        assert (await berth.chat()).status == 200
        # From here on an edit is held to it again.
        answer = await save(berth, {"memory": {"budget_gb": 0.01}}, more="&confirm=true")
        assert code(answer) == (422, "cannot_be_served")


@run_async
async def test_new_folders_and_a_default_engine_count_at_once(files: Files) -> None:
    files.second_engine("other")
    other = files.root / "other"
    other.mkdir()
    async with door(files, FakeEngine(echo)) as berth:
        assert (await berth.chat()).status == 200
        [load] = (await berth.state())["loads"]
        assert load["engine"] == "llama"
        models = (await shown(berth))["settings"]["models"]
        models["default_engine"]["gguf"] = "other"
        assert (await save(berth, {**SMALL, "models": models})).status == 200
        host = (await Manager(berth).call("GET", "host")).data
        assert host["default_engine"]["gguf"] == "other"
        assert (await berth.chat()).status == 200
        assert "other" in {load["engine"] for load in (await berth.state())["loads"]}

        models["folders"] = [str(other)]
        answer = await save(berth, {**SMALL, "models": models})
        assert code(answer) == (409, "confirm_needed")
        assert set(answer.data["unavailable"]) == {"coding", "coder", "chat", "small"}
        assert (await save(berth, {**SMALL, "models": models}, more="&confirm=true")).status == 200
        assert (await berth.chat()).status == 503
        found = (await Manager(berth).call("GET", "files")).data["contents"]
        assert [one["path"] for one in found] == [str(other)]


@run_async
async def test_a_default_engine_counts_for_a_loaded_model_of_the_catalog(
    files: Files, catalog: FakeCatalog
) -> None:
    files.second_engine("other")
    async with catalog.running():
        files.use_catalog(catalog)
        files.cache_inventory(catalog)
        async with door(files, FakeEngine(echo)) as berth:
            assert (await berth.chat()).status == 200
            now = (await shown(berth))["settings"]
            now["models"]["default_engine"]["gguf"] = "other"
            assert (await save(berth, now)).status == 200
            assert (await berth.chat()).status == 200
            assert "other" in {load["engine"] for load in (await berth.state())["loads"]}


@run_async
async def test_an_inventory_that_waited_for_a_new_address_is_not_used(
    files: Files, catalog: FakeCatalog
) -> None:
    async with catalog.running():
        files.use_catalog(catalog)
        files.cache_inventory(catalog)
        catalog.answers["inventory"] = None  # so that only the edit waits for the lock
        async with door(files, FakeEngine(echo)) as berth:
            assert berth.front is not None
            entries, before = berth.front._entries, files.cache.read_text()
            now = (await shown(berth))["settings"]
            now["catalog"]["url"] = "http://127.0.0.1:1"
            old = Inventory(models={}, generated_at="")
            async with entries._one_at_a_time:
                saving = asyncio.create_task(save(berth, now))
                async with asyncio.timeout(5):
                    while not entries._running:
                        await asyncio.sleep(0.01)
                late = asyncio.create_task(entries.use_inventory(old, catalog.url))
                await asyncio.sleep(0)
            assert (await saving).status == 200
            await late
            assert "coding" in entries.checked.names
            assert files.cache.read_text() == before


@run_async
async def test_the_catalog_as_the_source_needs_its_token_first(
    files: Files, catalog: FakeCatalog
) -> None:
    new = of_the_host(files)
    files.host["models"] = {
        "folders": [str(files.models)],
        "default_engine": files.host["models"]["default_engine"],
    }
    (files.root / "hook.token").write_text("two words")  # which stops no start: it is not needed
    async with door(files, FakeEngine(echo)) as berth:
        answer = await save(berth, {**SMALL, **new})
        assert code(answer) == (422, "cannot_be_served")
        assert answer.data["reasons"] == [
            "there is no token for the catalog: set it on the Keys page first"
        ]
        version = (await Manager(berth).call("GET", "keys")).data["version"]
        body = {"key": "hook-token"}
        assert (
            await Manager(berth).call("PUT", f"keys/catalog?version={version}", body)
        ).status == 200
        answer = await save(berth, {**SMALL, **new})
        assert (answer.status, answer.data["after_restart"]) == (200, ["models.source"])


@run_async
async def test_settings_need_the_admin_key(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for method, path in (("GET", ""), ("PUT", "?version=x"), ("GET", "/export")):
            answer = await berth.call(method, f"/api/v1/settings{path}", b"{}")
            assert answer.status == 401


def test_the_defaults_are_those_of_the_host_config(files: Files) -> None:
    config = files.check().config
    given = settings.of(config)
    assert given == Settings(memory=config.memory, models=config.models, engines=given.engines)
