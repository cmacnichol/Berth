import json
import plistlib
import re
from pathlib import Path

import pytest
from conftest import Files
from fake_catalog import FakeCatalog

from berth import omlx_options
from berth.host_config import Engine, HostConfig, read_host_config, read_yaml
from berth.llama_server import PROFILE as LLAMA_SERVER
from berth.memory import load_size
from berth.problems import ConfigError
from berth.processes import GIVEN_BACK_S, MACOS_STOP_TIMEOUT_S
from berth.resolve import check
from berth.serve import CUT_OFF_S, FINISH_S
from berth.settings import not_set_up
from berth.units import gb_to_bytes
from berth.workloads_file import Workload, WorkloadsFile

REPOSITORY = Path(__file__).parent.parent
EXAMPLE = REPOSITORY / "config" / "berth.first-start.example.yml"


def errors(files: Files) -> str:
    with pytest.raises(ConfigError) as stop:
        read_host_config(files.write())
    return str(stop.value)


def set_at(tree: dict, where: str, value: object) -> None:
    *parents, last = where.split(".")
    for key in parents:
        tree = tree[key]
    if value is None:
        del tree[last]
    else:
        tree[last] = value


def test_defaults(files: Files) -> None:
    config = read_host_config(files.write())
    assert (config.hold_s, config.drain_after_s, config.ui) == (120, 30, True)
    assert (config.log_level, config.usage_keep_days) == ("info", 400)
    assert (config.public_url, config.trusted_proxies, config.hooks_listen) == (None, [], None)
    assert config.engines["llama"].start_timeout_s == 300
    assert config.engines["llama"].kind == "one-model"
    assert config.engines["omlx"].kind == "multi-model"
    assert [engine.overhead_gb for engine in config.engines.values()] == [0, 0]


def test_all_client_facing_settings(files: Files) -> None:
    files.host |= {
        "listen": "[::]:8080",
        "public_url": "https://berth.example.lan/",
        "trusted_proxies": ["192.0.2.30", "192.0.2.128/25"],
        "hooks_listen": "127.0.0.1:8767",
        "hold_s": 90.5,
        "drain_after_s": 0,
        "ui": False,
        "log_level": "debug",
        "usage_keep_days": 0,
    }
    config = read_host_config(files.write())
    assert (config.listen.host, config.listen.port) == ("::", 8080)
    assert config.public_url == "https://berth.example.lan"
    assert [str(network) for network in config.trusted_proxies] == [
        "192.0.2.30/32",
        "192.0.2.128/25",
    ]
    assert (config.hold_s, config.drain_after_s, config.ui) == (90.5, 0, False)
    assert (config.log_level, config.usage_keep_days) == ("debug", 0)


@pytest.mark.parametrize(
    ("where", "value", "expected"),
    [
        ("listen", "berth.example.lan:8080", "listen: must be an IP address and a port"),
        ("listen", "127.0.0.1:70000", "listen: must be an IP address and a port"),
        ("listen", 8080, "listen: must be text"),
        ("log_level", "verbose", "log_level: input should be 'info' or 'debug'"),
        ("usage_keep_days", -1, "usage_keep_days: input should be greater than or equal to 0"),
        ("usage_keep_days", 36_501, "usage_keep_days: input should be less than or equal to 36500"),
        ("usage_keep_days", 1.5, "usage_keep_days: input should be a valid integer"),
        ("hooks_listen", "192.0.2.20:8767", "hooks_listen: must be a loopback address"),
        ("hooks_listen", "127.0.0.1:8080", "hooks_listen: uses a port that listen also uses"),
        ("public_url", "berth.example.lan", "public_url: must be an http or https URL"),
        ("public_url", "https://berth.example.lan/ui", "public_url: must be an http"),
        ("trusted_proxies", ["proxy"], "trusted_proxies[0]: must be an IP address or a network"),
        ("hold_s", "2 minutes", "hold_s: input should be a valid number"),
        ("hold_s", True, "hold_s: input should be a valid number"),
        ("hold_s", 0, "hold_s: input should be greater than 0"),
        ("hold_s", float("inf"), "hold_s: input should be a finite number"),
        ("drain_after_s", -1, "drain_after_s: input should be greater than or equal to 0"),
        ("memory.budget_gb", 0, "memory.budget_gb: input should be greater than 0"),
        ("memory.keep_free_gb", -1, "memory.keep_free_gb: input should be greater than or equal"),
        ("memory.budget_gb", 0.003, "memory.budget_gb: the engines' memory pools add up to"),
        ("data_dir", "data", "data_dir: must be an absolute path"),
        ("holds", 5, "holds: is not a known setting"),
        ("models.source", "other", "models.source: input should be 'local' or 'catalog'"),
        ("models.folders", [], "models.folders: is required with source: local"),
        ("models.default_engine.gguf", "gone", "gguf: there is no engine gone in engines"),
        ("models.default_engine.gguf", "omlx", "gguf: engine omlx does not serve gguf"),
        ("models.default_engine", {"onnx": "llama"}, "default_engine.onnx: input should be 'gguf'"),
        ("engines", {}, "engines: is required, with one engine or more"),
        ("engines.llama.type", None, "engines.llama: type is required"),
        (
            "engines.llama.type",
            "lm-studio",
            "engines.llama: type must be llama-server, mlx-serve, omlx, basalt, splash or crispasr",
        ),
        ("engines.llama.ports", "9119-9100", "engines.llama.ports: must be a range of ports"),
        ("engines.llama.ports", "8000-8100", "engines.llama.ports: uses a port that listen"),
        ("engines.llama.overhead_factor", 0.9, "overhead_factor: input should be greater than"),
        ("engines.llama.overhead_factor", None, "engines.llama.overhead_factor: is required"),
        ("engines.llama.overhead_gb", -0.1, "overhead_gb: input should be greater than or equal"),
        ("engines.omlx.overhead_gb", -1, "engines.omlx.overhead_gb: input should be greater than"),
        ("engines.omlx.overhead_gb", "1.2 GB", "overhead_gb: input should be a valid number"),
        ("engines.omlx.overhead_gb", float("inf"), "overhead_gb: input should be a finite number"),
        ("engines.omlx.overhead_gb", float("nan"), "overhead_gb: input should be a finite number"),
        ("engines.llama.formats", ["exe"], "engines.llama.formats[0]: input should be 'gguf'"),
        ("engines.llama.settings", ["args"], "engines.llama.settings[0]: input should be"),
        ("engines.llama.context_length", None, "engines.llama.context_length: is required"),
        ("engines.llama.context_length.default", 99999, "default 99999 is above max 32768"),
        ("engines.llama.start_timeout_s", 0, "start_timeout_s: input should be greater than 0"),
        ("engines.llama.memory_pool_gb", 1, "memory_pool_gb: is not a known setting"),
        ("engines.omlx.endpoint", "http://192.0.2.9:8001", "endpoint: must be on a loopback"),
        ("engines.omlx.command", "omlx serve", "engines.omlx.command: is not a known setting"),
        ("engines.omlx.settings", ["gpu_layers"], "this engine type has no gpu_layers"),
        ("engines.omlx.admin_key_env", "OMLX_KEY", "admin_key_file or admin_key_env, not both"),
        ("engines.omlx.start_timeout_s", 0, "start_timeout_s: input should be greater than 0"),
    ],
)
def test_refused(files: Files, where: str, value: object, expected: str) -> None:
    set_at(files.host, where, value)
    assert expected in errors(files)


def test_every_problem_is_reported_at_once(files: Files) -> None:
    files.host |= {"hold_s": 0, "data_dir": "data"}
    assert len(errors(files).splitlines()) == 2


def test_catalog_source_needs_its_settings(files: Files) -> None:
    files.host["models"] = {"source": "catalog"}
    message = errors(files)
    assert "catalog.url: is required" in message
    assert "hooks_listen: is required" in message
    assert "token" not in message  # it can be set on the Keys page


def test_catalog_source_parses(files: Files, catalog: FakeCatalog) -> None:
    del files.host["catalog"]["inventory_poll_s"]
    config = read_host_config(files.write())
    assert config.catalog is not None
    assert config.catalog.inventory_poll_s == 30


@pytest.mark.parametrize(
    "url", ["http://192.0.2.9:8770", "http://catalog.example.lan", "http://127.0.0.1:8770/v1"]
)
def test_the_catalog_is_on_this_host(files: Files, catalog: FakeCatalog, url: str) -> None:
    files.host["catalog"]["url"] = url
    assert "catalog.url: must be" in errors(files)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"program": ""}, "program: is empty"),
        ({"program": "llama-server --host 0.0.0.0"}, "program: must be the program alone"),
        ({"program": '"fake engine.py'}, "program: has a quote that is not closed"),
        ({"options": {"api-key": "hunter2"}}, "options: api-key is not allowed: secrets"),
        ({"options": {"host": "0.0.0.0"}}, "options: host is not allowed"),
        ({"options": {"cache-ram": -1}}, "options: cache-ram must be a whole number, 0 or more"),
        ({"options": {"threds": 4}}, "options: threds is not an option that Berth offers"),
        ({"command": "llama-server --api-key hunter2"}, "command is no setting of llama-server"),
    ],
)
def test_a_llama_server_engine(files: Files, changes: dict, expected: str) -> None:
    files.host["engines"]["llama"].update(changes)
    message = errors(files)
    assert "engines.llama" in message
    assert expected in message
    assert "hunter2" not in message
    assert "fake engine" not in message


@pytest.mark.parametrize(
    "where",
    [
        "keys.inference_file",
        "keys.admin_file",
        "engines.omlx.admin_key_file",
        "engines.omlx.admin_key_env",
        "engines.omlx.endpoint",
        "public_url",
    ],
)
@pytest.mark.parametrize("secret", ["sk-hunter2", "http://user:hunter2@127.0.0.1:1", "/hunter2"])
def test_a_key_in_the_wrong_place_is_not_repeated(files: Files, where: str, secret: str) -> None:
    set_at(files.host, where, secret)
    with pytest.raises(ConfigError) as stop:
        check(files.write())
    assert where in str(stop.value)
    assert "hunter2" not in str(stop.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("keys: [hunter2\nlisten: x", r"berth.yml: is not valid YAML at line \d+, column \d+"),
        ("keys: !hunter2 x", "is not valid YAML at line 1"),
        ("hold_s: 1\nhold_s: 2\n", "the same setting is given twice at line 2, column 1"),
        ("- hunter2", "must be a group of named settings"),
        ("", "must be a group of named settings"),
        ("a: 2026-99-99", "is not valid YAML"),
    ],
)
def test_unreadable_yaml(tmp_path: Path, text: str, expected: str) -> None:
    path = tmp_path / "berth.yml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as stop:
        read_host_config(path)
    assert re.search(expected, str(stop.value))
    assert "hunter2" not in str(stop.value)


def test_missing_and_binary_files(tmp_path: Path) -> None:
    path = tmp_path / "berth.yml"
    with pytest.raises(ConfigError, match="cannot be read"):
        read_host_config(path)
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigError, match="not UTF-8"):
        read_host_config(path)


@pytest.fixture
def example(tmp_path: Path) -> HostConfig:
    return read_example(EXAMPLE, tmp_path)


def read_example(file: Path, tmp_path: Path) -> HostConfig:
    # Its paths are those of the inference host; Windows does not call them absolute.
    text = file.read_text(encoding="utf-8")
    text = re.sub(r": (/[^\s#]+)", lambda found: f": {tmp_path.as_posix()}{found[1]}", text)
    text = text.replace("- /opt/models", f"- {tmp_path.as_posix()}/opt/models")
    path = tmp_path / "berth.yml"
    path.write_text(text, encoding="utf-8")
    return read_host_config(path)


def test_the_example_config_is_valid(example: HostConfig) -> None:
    assert list(example.engines) == ["omlx", "llama-server"]
    llama = example.engines["llama-server"]
    assert llama.program[0].endswith("/usr/local/bin/llama-server")
    assert llama.options == {"cache-ram": 4096}
    assert llama.settings == list(llama.known_settings)


def commented_engine(name: str, tmp_path: Path) -> Engine:
    """One of the engines that are comments in the example, as if its lines were not."""
    text = EXAMPLE.read_text(encoding="utf-8")
    block = text.partition(f"  # {name}:\n")[2].partition("\n\n")[0]
    lines = [f"{name}:", *(line.removeprefix("  # ") for line in block.splitlines())]
    whole = tmp_path / "whole.yml"
    whole.write_text(text + "".join(f"  {line}\n" for line in lines), encoding="utf-8")
    engine = read_example(whole, tmp_path).engines[name]
    return engine


def test_the_engine_for_images_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("mlx-serve-images", tmp_path)
    assert engine.tasks == ("images",)
    assert engine.settings == ["task", "idle_unload_s", "resident", "memory_gb", "options"]
    assert engine.options == {"no-w8a8": True, "log-level": "warn"}


def test_the_engine_for_video_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("mlx-serve-video", tmp_path)
    assert engine.tasks == ("video",)
    assert engine.settings == ["task", "idle_unload_s", "resident", "memory_gb", "options"]


def test_the_engine_for_speech_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("mlx-serve-speech", tmp_path)
    assert engine.tasks == ("speech",)
    assert engine.settings == ["task", "idle_unload_s", "resident", "memory_gb", "options"]


@pytest.mark.parametrize(
    ("name", "files_gb", "measured_gb"),
    [("mlx-serve-speech", 0.36, 12.3), ("mlx-serve-transcription", 1.01, 8.04)],
)
def test_the_example_covers_what_speech_and_transcription_took(
    name: str, files_gb: float, measured_gb: float, tmp_path: Path
) -> None:
    """The sizes are in docs/design.md, "Speech and transcription with a real `mlx-serve`"."""
    engine = commented_engine(name, tmp_path)
    size = load_size(gb_to_bytes(files_gb), engine.overhead_factor, engine.overhead_gb, None).size
    assert size >= gb_to_bytes(measured_gb)


def test_the_mlx_serve_engine_in_the_example_is_valid_too(tmp_path: Path) -> None:
    engine = commented_engine("mlx-serve", tmp_path)
    assert engine.settings == list(engine.known_settings)
    # The one load that was measured: docs/design.md, "What `mlx-serve` does".
    size = load_size(gb_to_bytes(1.2), engine.overhead_factor, engine.overhead_gb, None).size
    assert size >= gb_to_bytes(4.9)


@pytest.mark.parametrize(
    ("files_gb", "measured_gb"), [(28.0, 28.7), (20.5, 21.3), (60.4, 60.8), (1.21, 2.38)]
)
def test_the_example_covers_what_was_measured_on_omlx(
    example: HostConfig, files_gb: float, measured_gb: float
) -> None:
    """The sizes are in docs/design.md, "What oMLX does"."""
    omlx = example.engines["omlx"]
    estimate = load_size(gb_to_bytes(files_gb), omlx.overhead_factor, omlx.overhead_gb, None)
    assert estimate.size >= gb_to_bytes(measured_gb)


def test_the_example_adds_nothing_where_nothing_was_measured(example: HostConfig) -> None:
    assert "overhead_gb" not in example.engines["llama-server"].model_fields_set


def test_the_example_service_gives_berth_time_to_stop() -> None:
    example = REPOSITORY / "config" / "berth.launchd.example.plist"
    service = plistlib.loads(example.read_bytes())
    longest = MACOS_STOP_TIMEOUT_S + GIVEN_BACK_S
    assert service["ExitTimeOut"] > FINISH_S + 2 * CUT_OFF_S + longest
    assert service["ProgramArguments"][1:3] == ["serve", "--config"]


def test_the_documented_workloads_file_is_valid(tmp_path: Path) -> None:
    text = (REPOSITORY / "docs" / "configuration.md").read_text(encoding="utf-8")
    example, with_options, on_omlx = re.findall(r"```json\n(.*?)```", text, re.DOTALL)
    file = WorkloadsFile.model_validate(json.loads(example.replace("/opt", tmp_path.as_posix())))
    assert file.workloads["coding-default"].alias in file.models
    options = Workload.model_validate(json.loads(with_options)).profile.options
    assert options and all(
        LLAMA_SERVER.problem(name, value) is None for name, value in options.items()
    )
    options = Workload.model_validate(json.loads(on_omlx)).profile.options
    assert options and not any(omlx_options.option_problem(*one) for one in options.items())


def test_the_short_example_is_a_new_berth() -> None:
    short = read_yaml(REPOSITORY / "config" / "berth.example.yml")
    assert set(short) == {"data_dir", "keys", "programs"}
    assert not_set_up(short) is not None
