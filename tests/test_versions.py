"""The versions of Berth and its engines, which are only shown. The engines are fakes."""

import asyncio
import contextlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest
from conftest import Files
from fake_engine import FakeEngine
from fake_omlx import FakeOmlx
from serving import run_async
from test_front_door import OPERATOR, Door, door, echo
from test_launcher import Host, host  # noqa: F401
from test_mlx_serve import add_engine
from test_omlx import berth_with, both, omlx, quick, until_engine  # noqa: F401
from test_web_ui import SCRIPTS, part

from berth import __version__, llama_server, mlx_serve, omlx_options, program_versions
from berth import omlx as omlx_module
from berth.basalt_program import BasaltPrograms
from berth.crispasr_program import CrispasrPrograms
from berth.launcher import OneModelLauncher
from berth.llama_server_program import LlamaServerPrograms
from berth.mlx_serve_program import MlxServePrograms
from berth.splash_program import SplashPrograms
from berth.stopping import Stop
from berth.versions import version_in

LISTS = {
    "llama-server": {"version": None, "commit": "96585a55b", "date": "2026-12-27"},
    "mlx-serve": {"version": None, "commit": "9b6e8e1", "date": "2026-12-27"},
    "omlx": {"version": "0.8.9", "commit": "7053ba8", "date": "2026-12-27"},
}


# --- What counts as a version ---


@pytest.mark.parametrize("said", ["0.8.9", "b13368-0123456789", "26.12.6 (dev)", "v" * 64])
def test_a_short_text_is_a_version(said: str) -> None:
    assert version_in({"version": said, "path": "/private"}, "version") == said
    assert version_in({"version": f" {said}\n"}, "version") == said


@pytest.mark.parametrize(
    "answer",
    [
        *({"version": one} for one in (None, "", "  ", 9, 0.8, True, ["0.8.9"], {"a": "b"})),
        *({"version": one} for one in ("v" * 65, "0.8\n.9", "0.8\x1b[31m", "0.8\u202e9", "\ud800")),
        *({}, {"other": "0.8.9"}, [], ["version"], "version", None, 7),
    ],
)
def test_anything_else_is_none(answer: Any) -> None:
    assert version_in(answer, "version") is None


# What the real programs printed on macOS on 2027-01-01, `llama-server` and mlx-serve's `[mem]` line
# on the error output. The last of `llama-server` is the form without a version of a release.
PRINTED = [
    (
        LlamaServerPrograms,
        "version: 1.2.0 (build 13368, commit 7b923e60a)\nbuilt with AppleClang 21.0.0 for Darwin",
        "b13368-7b923e60a",
    ),
    (LlamaServerPrograms, "version: 1 (1a064ab)\r\nbuilt with cc", "b1-1a064ab"),
    (
        MlxServePrograms,
        "[mem] MLX buffer-pool cap 8192 MB (was 124518 MB)\nmlx-serve 26.12.6 (fast)\nmlx 0.33.0\n"
        "ggml 1.3.0 (0c93da0d7)\nllama.cpp b13435\ngguf 3\n",
        "26.12.6",
    ),
    (BasaltPrograms, "0.24.0\n", "0.24.0"),
    (SplashPrograms, "Splash 1.9.2\n", "1.9.2"),
    (
        CrispasrPrograms,
        "=== build info ===\n  version       : 0.8.61\n  git sha       : 1c8cfaab\n",
        "0.8.61",
    ),
]
ODD = [
    *("", "PRIVATE", "usage: program [--help]\n", "unknown option --version, see 1.2.3\n"),
    *("version: 0.8\x1b[31m.61\n", "Splash \ufffd1\n", "mlx-serve " + "1" * 65),
    *("version: " + "1" * 60 + " (abcdef0)", "  version : PRIVATE\n", "0.24.0 PRIVATE\n"),
]


def type_of(programs: type) -> Any:
    session: Any = None
    return programs(session) if programs is LlamaServerPrograms else programs(session, Path())


@pytest.mark.parametrize(("programs", "output", "version"), PRINTED)
def test_what_each_program_prints(programs: type, output: str, version: str) -> None:
    assert type_of(programs).version_said(output) == version
    for odd in ODD:
        assert type_of(programs).version_said(odd) is None


# --- The program of a one-model engine ---

GOOD = 'print("version: 1.2.0 (build 13368, commit 0123456789)")'
CHILD = "import time; time.sleep(60)"


class AProgram:
    """One that Berth asks for its version: a Python script that a test writes and changes."""

    def __init__(self, files: Files) -> None:
        self.file = files.root / "program.py"
        self.asked_file = files.root / "asked.txt"
        self.processes = files.root / "processes.txt"
        self.says(GOOD)

    @property
    def command(self) -> str:
        return f'"{sys.executable}" "{self.file}"'

    def says(self, code: str) -> None:
        new = self.file.with_suffix(".new")
        new.write_text(
            "import json, os, subprocess, sys, time\n"
            f"with open({str(self.asked_file)!r}, 'a') as file:\n"
            "    print(json.dumps([sys.argv[1:], os.getcwd(), dict(os.environ)]), file=file)\n"
            f"def note(pid):\n"
            f"    with open({str(self.processes)!r}, 'a') as file:\n"
            "        print(pid, file=file)\n"
            f"note(os.getpid())\n{code}\n",
            encoding="utf-8",
        )
        new.replace(self.file)

    def asked(self) -> list[Any]:
        if not self.asked_file.exists():
            return []
        return [json.loads(line) for line in self.asked_file.read_text().splitlines()]

    def running(self) -> list[int]:
        found = []
        for pid in map(int, self.processes.read_text().split()):
            with contextlib.suppress(psutil.Error):
                if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                    found.append(pid)
        return found

    async def until_gone(self) -> None:
        async with asyncio.timeout(5):
            while self.running():
                await asyncio.sleep(0.02)


@pytest.fixture
def program(host: Host) -> AProgram:  # noqa: F811
    one = AProgram(host.files)
    host.engine["program"] = one.command
    return one


async def until_versions(launcher: OneModelLauncher, expected: dict[str, str | None]) -> None:
    async with asyncio.timeout(15):
        while launcher.versions() != expected:
            await asyncio.sleep(0.01)


async def asked(launcher: OneModelLauncher) -> None:
    async with asyncio.timeout(5):
        while launcher._asking:
            await asyncio.sleep(0.01)


@run_async
async def test_a_program_is_asked_once_for_all_its_engines(
    host: Host,  # noqa: F811
    program: AProgram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(program_versions, "LOOK_EVERY_S", 0.05)
    secrets = {"LLAMA_API_KEY": "1", "MY_KEY": "2", "HF_TOKEN": "3", "OMLX_ADMIN": "4"}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SOMETHING_ELSE", "5")
    engines = host.files.host["engines"]
    del engines["omlx"]["admin_key_file"]
    engines["omlx"]["admin_key_env"] = "OMLX_ADMIN"
    engines["second"] = {**host.engine, "ports": "9300-9301"}
    async with host.launcher() as launcher:
        assert launcher.versions() == {}  # nothing has waited for it
        await until_versions(launcher, dict.fromkeys(("llama", "second"), "b13368-0123456789"))
        assert launcher.file.running() == ()
        await asyncio.sleep(0.3)
    [(arguments, folder, environment)] = program.asked()
    assert arguments == ["--version"]
    assert Path(folder) == (host.files.root / "data" / program_versions.FOLDER_NAME).resolve()
    assert not {*secrets} & {*environment} and environment["SOMETHING_ELSE"] == "5"


@run_async
async def test_an_update_is_seen_without_a_load(
    host: Host,  # noqa: F811
    program: AProgram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(program_versions, "LOOK_EVERY_S", 0.05)
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": "b13368-0123456789"})
        program.says('print("version: 1.3.0 (build 14000, commit abcdef)")')
        await until_versions(launcher, {"llama": "b14000-abcdef"})
        program.says("print('PRIVATE')")
        await until_versions(launcher, {"llama": None})
        program.file.unlink()
        await asyncio.sleep(0.2)
        program.says(GOOD)
        await until_versions(launcher, {"llama": "b13368-0123456789"})


@pytest.mark.skipif(sys.platform == "win32", reason="links need a right there")
def test_the_file_behind_a_link_counts(tmp_path: Path) -> None:
    for name in ("1", "2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "engine").write_text("#!/bin/sh\n")
        (tmp_path / name / "engine").chmod(0o700)
    link = tmp_path / "now"  # a folder, as the one of a release can be
    link.symlink_to(tmp_path / "1")
    first = program_versions._command((str(link / "engine"),))
    link.unlink()
    link.symlink_to(tmp_path / "2")
    second = program_versions._command((str(link / "engine"),))
    assert first is not None and second is not None
    assert first.words == second.words == (str(link / "engine"),)
    assert first.files != second.files


@run_async
async def test_another_program_is_asked_at_once(
    host: Host,  # noqa: F811
    program: AProgram,
) -> None:
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": "b13368-0123456789"})
        host.behaves("well")
        host.files.host["engines"]["new"] = {**host.engine, "ports": "9300-9301"}
        launcher.change(host.files.check().config)
        assert launcher.versions() == {}
        await until_versions(launcher, dict.fromkeys(("llama", "new"), "b13368-0123456789"))
    assert len(program.asked()) == 1


@pytest.mark.parametrize(
    "code",
    [
        f"note(subprocess.Popen([sys.executable, '-c', {CHILD!r}]).pid)\n{GOOD}\n{CHILD}",
        "while True: print('PRIVATE ' * 9000, flush=True)",
        f"{GOOD}\nsys.exit(1)",
        "print('PRIVATE', file=sys.stderr)",
        "print(b'\\xff\\x00'.decode('latin-1'))",
    ],
    ids=["hangs", "never stops printing", "fails", "says something else", "odd bytes"],
)
@run_async
async def test_a_program_in_trouble_breaks_nothing(
    host: Host,  # noqa: F811
    program: AProgram,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
) -> None:
    caplog.set_level("DEBUG")
    monkeypatch.setattr(program_versions, "TIMEOUT_S", 2)
    program.says(code)
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": None})
        await program.until_gone()
    assert "PRIVATE" not in caplog.text
    assert not [record for record in caplog.records if record.levelname in ("WARNING", "ERROR")]


@pytest.mark.skipif(sys.platform == "win32", reason="Berth cannot find such a process there")
@run_async
async def test_what_a_program_leaves_running_is_stopped(
    host: Host,  # noqa: F811
    program: AProgram,
) -> None:
    program.says(f"note(subprocess.Popen([sys.executable, '-c', {CHILD!r}]).pid)\n{GOOD}")
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": "b13368-0123456789"})
        await program.until_gone()


@pytest.mark.parametrize("words", ["no-such-program", "'/no/such folder/program'"])
@run_async
async def test_a_program_that_is_not_there(
    host: Host,  # noqa: F811
    words: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    host.engine["program"] = words
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": None})
    assert not caplog.records


@pytest.mark.parametrize("asked_to_stop", [True, False])
@run_async
async def test_a_question_ends_with_berth(
    host: Host,  # noqa: F811
    program: AProgram,
    monkeypatch: pytest.MonkeyPatch,
    asked_to_stop: bool,
) -> None:
    monkeypatch.setattr(program_versions, "TIMEOUT_S", 60)
    program.says(CHILD)
    stop = Stop()
    async with host.launcher(stop) as launcher:
        async with asyncio.timeout(10):
            while not program.processes.exists() or not program.running():
                await asyncio.sleep(0.02)
        before = time.monotonic()
        if asked_to_stop:  # the running answers can still take a while then
            stop.ask()
            await program.until_gone()
    assert not program.running()
    assert time.monotonic() - before < 3
    assert launcher.versions() == {}


# --- A loaded model ---


@run_async
async def test_a_loaded_model_counts_before_the_program(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_BUILD", "b12000-abcdef")  # older than the program is now
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": "b13368-0123456789"})
        instance = host.new(launcher)
        await instance.start()
        await until_versions(launcher, {"llama": "b12000-abcdef"})
        host.engine["program"] = "no-such-program"
        launcher.change(host.files.check().config)
        assert launcher.versions() == {"llama": "b12000-abcdef"}
        await instance.stop()
        await until_versions(launcher, {"llama": None})


@run_async
async def test_when_the_program_does_not_say_it_the_last_load_counts(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FAKE_VERSION", "none")
    good = "b13368-0123456789"
    async with host.launcher() as launcher:
        await until_versions(launcher, {"llama": None})
        for build, known in (
            ("error", None),
            (good, good),
            ("error", good),
            ("b1\nPRIVATE", good),
        ):
            monkeypatch.setenv("FAKE_BUILD", build)
            instance = host.new(launcher)
            await instance.start()
            await asked(launcher)
            assert launcher.versions() == {"llama": known}
            await instance.stop()
            assert launcher.versions() == {"llama": known}
    assert not caplog.records


@run_async
async def test_a_load_and_a_stop_do_not_wait_for_the_answer(
    host: Host,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_BUILD", "late")
    monkeypatch.setenv("FAKE_VERSION", "late")
    before = time.monotonic()
    async with host.launcher() as launcher:
        await host.new(launcher).start()
        assert launcher.versions() == {}
        assert launcher._asking
    assert not launcher._asking
    assert time.monotonic() - before < 10


@run_async
async def test_mlx_serve(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
) -> None:
    add_engine(files)
    async with both(files, omlx) as berth:
        assert await until_version(berth, "quick", "26.12.6") == LISTS["mlx-serve"]
        assert not (await berth.state())["loads"]


# --- oMLX ---


async def version_of(berth: Door, engine: str) -> str | None:
    [one] = [one for one in (await berth.state())["engine_versions"] if one["name"] == engine]
    return one["version"]


async def until_version(berth: Door, engine: str, version: str | None) -> dict[str, Any]:
    async with asyncio.timeout(15):
        while True:
            for one in (await berth.state())["engine_versions"]:
                if one["name"] == engine and one["version"] == version:
                    return one["blocked_options_from"]
            await asyncio.sleep(0.02)


@run_async
async def test_an_update_of_omlx_is_seen(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
) -> None:
    async with omlx.running():
        port = omlx.port
    async with berth_with(files, omlx) as berth:
        await until_engine(berth, answers=False)
        assert await version_of(berth, "omlx") is None
        async with omlx.running():
            assert await until_version(berth, "omlx", "0.8.9") == LISTS["omlx"]
        await until_engine(berth, answers=False)
        assert await version_of(berth, "omlx") == "0.8.9"  # until another one is seen
        omlx.version = "0.9.0"
        async with omlx.running():
            assert omlx.port == port
            await until_version(berth, "omlx", "0.9.0")


@run_async
async def test_an_update_too_quick_to_be_seen_as_away(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    async with both(files, omlx) as berth:
        await until_version(berth, "omlx", "0.8.9")
        omlx.version = "0.9.0"
        await until_version(berth, "omlx", "0.9.0")


@pytest.mark.parametrize(
    "trouble",
    [
        {"version": "x" * 65},
        {"version": None},
        {"version_status": 500},
        {"version_status": 401},
        {"version_status": 404},
        {"version_s": 60},
    ],
)
@run_async
async def test_an_omlx_that_does_not_say_it_is_used_as_before(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: dict[str, Any],
) -> None:
    monkeypatch.setattr(omlx_module, "SETTINGS_EVERY_S", 0.1)
    for name, value in trouble.items():
        setattr(omlx, name, value)
    async with both(files, omlx) as berth:
        before = await until_engine(berth, answers=True)
        started = time.monotonic()
        assert (await berth.chat("chat")).status == 200
        assert time.monotonic() - started < 5
        await asyncio.sleep(0.3)
        assert await until_engine(berth, answers=True) == before
        [*_, one] = (await berth.state())["engine_versions"]
        # With a 401 it counts as away.
        late = "version_s" in trouble or trouble.get("version_status") == 401
        assert (one["version"], one["version_missing"]) == (
            None,
            "asking" if late else "not_said",
        )
    assert "WARNING" not in [record.levelname for record in caplog.records]


# --- The management API and the UI ---


@run_async
async def test_state_has_every_engine(files: Files) -> None:
    async with door(files, FakeEngine(echo)) as berth:
        names = {"llama": "llama-server", "omlx": "omlx"}
        good = "b13368-0123456789"
        for version, missing in ((None, "asking"), (None, "not_said"), (good, None)):
            if missing != "asking":
                berth.launcher.known_versions["llama"] = version
            shown = (await berth.state())["engine_versions"]
            assert shown == [
                {
                    "name": name,
                    "version": version if name == "llama" else None,
                    "version_missing": missing if name == "llama" else "asking",
                    "blocked_options_from": LISTS[kind],
                }
                for name, kind in names.items()
            ]
        host = (await berth.call("GET", "/api/v1/host", headers=OPERATOR)).data  # noqa: F811
        assert host["berth_version"] == __version__


@run_async
async def test_nothing_else_of_the_answer_is_kept(
    files: Files,
    omlx: FakeOmlx,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    add_engine(files)
    async with both(files, omlx) as berth:
        assert (await berth.chat("chat")).status == 200
        await until_version(berth, "quick", "26.12.6")
        await until_version(berth, "omlx", "0.8.9")
        assert "/private" not in json.dumps(await berth.state())
    assert "/private" not in caplog.text


def test_the_lists_say_what_they_were_made_from() -> None:
    for module, kind in (
        (llama_server, "llama-server"),
        (mlx_serve, "mlx-serve"),
        (omlx_options, "omlx"),
    ):
        made = module.PROFILE.made_from
        assert {"version": made.version, "commit": made.commit, "date": made.date} == LISTS[kind]


def test_the_state_page_shows_them() -> None:
    page = part("state.js", "function statePage(", "\n}\n")
    assert "    versions(host.berth_version, state.engine_versions),\n" in page
    shown = part("state.js", "function versions(", "\n}\n")
    assert 'asking: "Not known yet", not_said: "The program did not say"' in shown
    assert "blocked_options_from" not in SCRIPTS["state.js"]
    # Berth may have been updated since the page was opened, and has then ended every session.
    assert 'store.host = await call("GET", "host").catch(' in part(
        "app.js", "const submit = async", "\n  };\n"
    )
