"""The custom options file: engine options that no support profile has, which only somebody with
access to the host can give."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import Files
from fake_engine import FakeEngine
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import door, echo
from test_management import Manager
from test_omlx import (
    both,
    omlx,  # noqa: F401  a fixture
    quick,  # noqa: F401  a fixture
)

from berth import custom_options
from berth.cli import main
from berth.host_config import LlamaServerEngine, read_yaml
from berth.llama_server import build_command
from berth.problems import ConfigError


def custom(files: Files, **sections: Any) -> None:
    path = files.root / "custom.yml"
    path.write_text(yaml.safe_dump(sections), encoding="utf-8")
    files.host["custom_options_file"] = str(path)


def command(files: Files, name: str) -> list[str]:
    checked = files.check()
    served, engine = checked.names[name], checked.config.engines["llama"]
    assert isinstance(engine, LlamaServerEngine)
    return build_command(
        engine.program,
        port=9100,
        alias="coder",
        model=served.model,
        projector=None,
        draft=None,
        profile=served.profile,
        engine_options=engine.options,
    )


def value(arguments: list[str], option: str) -> str:
    """Of the last one, which is the one that counts."""
    return arguments[len(arguments) - arguments[::-1].index(option)]


def test_they_win_over_what_the_ui_sets_the_workload_most(files: Files) -> None:
    files.host["engines"]["llama"]["options"] |= {"threads": 1, "temp": 1}
    files.store["model_defaults"]["coder"] = {"profile": {"options": {"threads": 2, "top-k": 5}}}
    files.store["workloads"]["coding"]["profile"] = {"options": {"threads": 3}}
    custom(
        files,
        engines={"llama": {"threads": 4, "new-flag": True, "temp": False}},
        models={"coder": {"threads": 5}},
        workloads={"coding": {"threads": 6}},
    )
    coder, coding = command(files, "coder"), command(files, "coding")
    assert (value(coder, "--threads"), value(coding, "--threads")) == ("5", "6")
    assert value(coding, "--top-k") == "5"
    assert "--new-flag" in coding
    assert "--temp" not in coding  # false leaves one out
    names = files.check().names
    engine = files.check().config.engines["llama"]
    assert names["coder"].load_key(engine) != names["coding"].load_key(engine)


def test_nothing_is_refused_not_even_what_berth_sets(files: Files) -> None:
    custom(files, engines={"llama": {"port": 1, "host": "0.0.0.0", "tools": "all"}})
    arguments = command(files, "coding")
    assert value(arguments, "--port") == "1"
    assert value(arguments, "--host") == "0.0.0.0"


@pytest.mark.parametrize("cache", [-1, "lots", True, 1.5, False])
def test_any_size_of_the_prompt_cache(files: Files, cache: Any) -> None:
    """It is counted as far as it is a number of MiB."""
    custom(files, engines={"llama": {"cache-ram": cache}})
    checked = files.check()
    assert "coding" in checked.names or "GB" in str(checked.problems)
    if "coding" in checked.names:
        command(files, "coding")


def test_one_takes_the_place_of_its_opposite(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"options": {"cpu-moe": True}}
    custom(files, models={"coder": {"n-cpu-moe": 3}})
    arguments = command(files, "coding")
    assert value(arguments, "--n-cpu-moe") == "3"
    assert "--cpu-moe" not in arguments


@pytest.mark.parametrize(
    ("sections", "expected"),
    [
        ({"engine": {}}, "engine"),
        ({"engines": {"llama": {"--threads": 1}}}, "engines.llama"),
        ({"engines": {"llama": {"threads": [1]}}}, "must be text, a number, true or false"),
        ({"engines": {"llama": {"threads": float("nan")}}}, "must be a number that ends"),
        ({"workloads": {"coding": "SECRET"}}, "workloads.coding"),
    ],
)
def test_a_mistake_stops_the_start(files: Files, sections: Any, expected: str) -> None:
    custom(files, **sections)
    with pytest.raises(ConfigError) as error:
        files.check()
    assert expected in str(error.value)
    assert str(error.value).startswith("custom.yml")
    assert "SECRET" not in str(error.value)


def test_a_file_that_is_not_there_stops_the_start(files: Files) -> None:
    files.host["custom_options_file"] = str(files.root / "gone.yml")
    with pytest.raises(ConfigError, match=r"gone\.yml"):
        files.check()


def test_berth_check_lists_them_without_their_values(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    files.host["engines"]["llama"]["options"]["threads"] = 2
    custom(
        files,
        engines={"llama": {"threads": 7, "api-token": "SECRET"}, "gone": {"x": 1}},
        workloads={"old": {"x": 1}},
    )
    assert main(["check", "--config", str(files.write())]) == 0
    said = "".join(capsys.readouterr())
    assert "coding is given the custom options api-token, threads" in said
    assert "which replace what Berth has for threads" in said
    assert "custom.yml: engines.gone: there is no such name" in said
    assert "custom.yml: workloads.old: there is no such name" in said
    assert "SECRET" not in said


@run_async
async def test_the_api_shows_the_names_and_that_they_are_from_the_host(files: Files) -> None:
    files.store["workloads"]["coding"]["profile"] = {"options": {"threads": 2, "top-k": 5}}
    custom(files, engines={"llama": {"threads": 7, "api-token": "SECRET"}})
    async with door(files, FakeEngine(echo)) as berth:
        manager = Manager(berth)
        entries = await manager.entries()
        served = entries["workloads"]["coding"]["served"]
        assert served["custom_options"] == ["api-token", "threads"]
        assert served["options"] == {"top-k": 5}
        page = (await manager.call("GET", "settings")).data
        assert page["custom_options"]["engines"] == {"llama": ["api-token", "threads"]}
        assert "custom_options" not in page["settings"]
        for path in ("entries", "settings", "state", "host", "export", "settings/export"):
            assert "SECRET" not in json.dumps((await manager.call("GET", path)).data)
        # They stay when an entry changes.
        assert (await manager.edit("PUT", "workloads/new", {"alias": "coder"})).status == 200
        served = (await manager.entries())["workloads"]["new"]["served"]
        assert served["custom_options"] == ["api-token", "threads"]


@run_async
async def test_an_omlx_gets_them_as_settings_of_the_model(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    quick: None,  # noqa: F811
) -> None:
    custom(files, models={"small": {"external-engine": "x"}})
    async with both(files, omlx) as berth:
        assert (await berth.chat("chat")).status == 200
        assert omlx.known["small-mlx"].settings["external_engine"] == "x"


def test_the_example_has_the_form_of_the_file() -> None:
    path = Path(__file__).parents[1] / "config" / "custom-options.example.yml"

    options = custom_options.read(path, read_yaml(path))

    assert options.engines and options.models and options.workloads
    assert "NOT SUPPORTED BY BERTH" in path.read_text(encoding="utf-8")
