"""The settings that Berth keeps itself: the file, what a bad one does at a start, and edits."""

import json
import logging
from typing import Any

import pytest
from conftest import Files, reasons
from fake_engine import FakeEngine
from serving import run_async
from test_front_door import door, echo
from test_management import Manager, code

from berth import settings
from berth.cli import main
from berth.host_config import ModelList
from berth.problems import ConfigError
from berth.settings import Settings

GOOD: dict[str, Any] = {
    "version": 1,
    "memory": {"budget_gb": 0.01, "keep_free_gb": None},
    "hold_s": 60,
    "drain_after_s": 10,
    "log_level": "info",
}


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
    with pytest.raises(ConfigError, match="memory: is required"):
        files.check()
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


# --- While Berth runs ---


@pytest.fixture
def quiet(restored_logging: None) -> None:
    """A changed log level does not reach the other tests."""


async def shown(berth: Any) -> Any:
    answer = await Manager(berth).call("GET", "settings")
    assert answer.status == 200
    return answer.data


async def save(berth: Any, body: Any, version: str | None = None, more: str = "") -> Any:
    version = version or (await shown(berth))["version"]
    return await Manager(berth).call("PUT", f"settings?version={version}{more}", body)


@run_async
async def test_an_edit_counts_at_once_and_after_a_restart(files: Files, quiet: None) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        before = await shown(berth)
        memory = {"budget_gb": 0.02, "keep_free_gb": 0.001}
        new = {"memory": memory, "hold_s": 5, "drain_after_s": 1, "log_level": "debug"}
        new["model_list"] = {"hide_without_workload": True, "hide_unservable": False}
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
        ({"memory": {"budget_gb": 0.01}, "listen": "0.0.0.0:80"}, 400, "listen"),
        ({}, 400, "memory: is required"),
        ({"memory": {"budget_gb": 0.003}}, 422, "memory pools add up to"),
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
        assert code(await Manager(berth).call("PUT", "settings", {"memory": {"budget_gb": 1}})) == (
            400,
            "version_required",
        )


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
async def test_settings_need_the_admin_key(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        for method, path in (("GET", ""), ("PUT", "?version=x"), ("GET", "/export")):
            answer = await berth.call(method, f"/api/v1/settings{path}", b"{}")
            assert answer.status == 401


def test_the_defaults_are_those_of_the_host_config(files: Files) -> None:
    config = files.check().config
    assert settings.of(config) == Settings(memory=config.memory)
