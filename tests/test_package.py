"""What is in the built package, and that the service examples suit how Berth stops.

Built as `uv build` does it, the wheel from the source package, but with the hatchling that is
installed here, so nothing is downloaded. That the package runs once it is installed was tried by
hand: docs/plan.md.
"""

import configparser
import plistlib
import tarfile
import tomllib
import zipfile
from contextlib import chdir
from pathlib import Path

import pytest
from hatchling import build

from berth import __version__
from berth.processes import OTHER_STOP_TIMEOUT_S
from berth.serve import CUT_OFF_S, OTHER_FINISH_S
from berth.splash import PERSISTENT_STOP_TIMEOUT_S
from berth.stopping import MACOS_WHOLE_S
from berth.web_ui import pages

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "config"
EXAMPLES = {
    "berth.example.yml",
    "berth.first-start.example.yml",
    "berth.launchd.example.plist",
    "berth.systemd.example.service",
    "berth-videos.example.yml",
}


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The source package, unpacked."""
    folder = tmp_path_factory.mktemp("source")
    with chdir(ROOT):
        packed = folder / build.build_sdist(str(folder))
    with tarfile.open(packed) as archive:
        archive.extractall(folder, filter="data")
    return folder / packed.name.removesuffix(".tar.gz")


def files_in(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_the_version_is_the_same_everywhere() -> None:
    """The package has it from pyproject.toml. Berth says the one in `berth.__version__`."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    locked = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    assert project["version"] == __version__
    assert [one["version"] for one in locked if one["name"] == "berth"] == [__version__]


def test_the_wheel_has_every_file_of_berth_and_no_other(source: Path, tmp_path: Path) -> None:
    with chdir(source):
        wheel = tmp_path / build.build_wheel(str(tmp_path))
    assert wheel.name.endswith("-py3-none-any.whl")  # one for every system
    with zipfile.ZipFile(wheel) as archive:
        names = {name for name in archive.namelist() if ".dist-info/" not in name}
    assert names == {f"berth/{name}" for name in files_in(ROOT / "src" / "berth")}
    assert {f"berth/{path.lstrip('/')}" for path in pages() if path != "/"} < names


def test_the_source_package_has_only_what_it_should(source: Path) -> None:
    """A checkout can hold real values and other worktrees, which hatchling would take along."""
    assert {path.name for path in source.iterdir()} == {
        *("src", "tests", "docs", "config"),
        *("pyproject.toml", "uv.lock", "README.md", "CHANGELOG.md", "SECURITY.md"),
        *("LICENSE", "PKG-INFO", ".gitignore"),
    }
    assert files_in(source / "config") == EXAMPLES


def test_service_managers_give_berth_the_time_it_needs() -> None:
    """The examples have to allow more than Berth can take, with something to spare."""
    before = OTHER_FINISH_S + 4 * CUT_OFF_S  # Berth cuts off, then aiohttp
    needed = before + max(OTHER_STOP_TIMEOUT_S, PERSISTENT_STOP_TIMEOUT_S)
    unit = configparser.ConfigParser(interpolation=None)
    unit.read(CONFIG / "berth.systemd.example.service", encoding="utf-8")
    assert int(unit["Service"]["TimeoutStopSec"]) > needed + 5
    assert unit["Service"]["KillMode"] == "mixed"  # else systemd stops the engines beside Berth
    assert unit["Service"]["LimitCORE"] == "1"  # with 0, Ubuntu still keeps a dump with the keys
    launchd = plistlib.loads((CONFIG / "berth.launchd.example.plist").read_bytes())
    # launchd gives 60 s at most, so a higher number there would prove nothing.
    assert min(launchd["ExitTimeOut"], 60) > MACOS_WHOLE_S + 5
