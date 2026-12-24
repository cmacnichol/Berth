import pytest
from conftest import Files

from berth import __version__
from berth.cli import main
from berth.resolve import Checked

pytestmark = pytest.mark.usefixtures("restored_logging")


def test_version_flag_prints_the_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["--version"])
    assert stop.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_arguments_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "docs/plan.md" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["check", "serve"])
def test_config_is_required(command: str) -> None:
    with pytest.raises(SystemExit) as stop:
        main([command])
    assert stop.value.code == 2


@pytest.mark.usefixtures("no_child")
def test_check_lists_what_each_name_gets(files: Files, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "--config", str(files.write())]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines() == [
        "chat: small, omlx, chat, parallel 1, 0.0006 GB estimated",
        "coder: coder, llama, chat, context 4096, parallel 1, 0.0015 GB estimated",
        "coding: coder, llama, chat, context 4096, parallel 1, 0.0015 GB estimated",
        "small: small, omlx, chat, parallel 1, 0.0006 GB estimated",
        "4 names can be served",
    ]

    files.host["engines"]["llama"]["overhead_gb"] = 0.002
    assert main(["check", "--config", str(files.write())]) == 0
    assert "coding: coder, llama, chat, context 4096, parallel 1, 0.0035 GB estimated" in (
        capsys.readouterr().out.splitlines()
    )


@pytest.mark.usefixtures("no_child")
@pytest.mark.parametrize("command", ["check", "serve"])
def test_both_commands_report_the_same_problems(
    files: Files,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    monkeypatch.setattr("berth.cli.serve", lambda checked, file: None)
    files.store["workloads"]["coding"]["engine"] = "gone"
    assert main([command, "--config", str(files.write())]) == (1 if command == "check" else 0)
    problem = "error: workloads.json: workloads.coding: there is no engine gone in the host config"
    assert problem in capsys.readouterr().err

    files.host["hold_s"] = 0
    assert main([command, "--config", str(files.write())]) == 1
    output = capsys.readouterr()
    assert output.err == "error: berth.yml: hold_s: input should be greater than 0\n"
    assert output.out == ""


@pytest.mark.usefixtures("no_child")
def test_keys_and_commands_are_never_printed(
    files: Files, capsys: pytest.CaptureFixture[str]
) -> None:
    files.store["workloads"]["coding"]["alias"] = "gone"
    main(["check", "--config", str(files.write())])
    output = capsys.readouterr()
    assert "very-secret-key" not in output.out + output.err
    assert "fake engine" not in output.out + output.err


def test_serve_goes_on_without_the_names_that_cannot_be_served(
    files: Files, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    served: list[Checked] = []
    monkeypatch.setattr("berth.cli.serve", lambda checked, file: served.append(checked))
    files.store["workloads"]["broken"] = {"alias": "gone"}
    assert main(["serve", "--config", str(files.write())]) == 0
    [checked] = served
    assert sorted(checked.names) == ["chat", "coder", "coding", "small"]
    assert sorted(checked.rejected) == ["broken"]
    errors = capsys.readouterr().err
    assert "workloads.broken: there is no registered model" in errors
    assert "omlx" not in errors
