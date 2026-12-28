"""The host config: the YAML file installed with the host. See docs/configuration.md.

Reading it opens this one file and nothing else.
"""

import ipaddress
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from berth import llama_server, mlx_serve, omlx_options
from berth.command_template import split_command
from berth.problems import ConfigError, Problem, from_validation
from berth.profile import (
    ALL_SETTINGS,
    TEXT_TASKS,
    ContextLimits,
    EffectiveProfile,
    EngineSetting,
    GivenOptions,
    Option,
    Options,
    Strict,
    Task,
)
from berth.support import SupportProfile
from berth.units import gb_to_bytes
from berth.versions import MadeFrom

ModelFormat = Literal["gguf", "mlx"]

# --- Values. Messages leave the value out: it may be a key pasted in the wrong place. ---


@dataclass(frozen=True)
class Address:
    host: str
    port: int

    @property
    def loopback(self) -> bool:
        return ipaddress.ip_address(self.host).is_loopback


@dataclass(frozen=True)
class PortRange:
    first: int
    last: int

    def __contains__(self, port: int) -> bool:
        return self.first <= port <= self.last


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("must be text")
    return value


def _port(text: str) -> int | None:
    return int(text) if re.fullmatch(r"[0-9]{1,5}", text) and 1 <= int(text) <= 65535 else None


def _address(value: Any) -> Address:
    host, _, port_text = _text(value).rpartition(":")
    port = _port(port_text)
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        port = None
    if port is None:
        raise ValueError('must be an IP address and a port, such as 192.0.2.20:8080 or "[::1]:80"')
    return Address(host, port)


def _loopback_address(value: Any) -> Address:
    address = _address(value)
    if not address.loopback:
        raise ValueError("must be a loopback address, such as 127.0.0.1:8767")
    return address


def _port_range(value: Any) -> PortRange:
    first_text, _, last_text = _text(value).partition("-")
    first, last = _port(first_text.strip()), _port(last_text.strip())
    if first is None or last is None or first > last:
        raise ValueError("must be a range of ports, such as 9100-9119")
    return PortRange(first, last)


def _absolute_path(value: Any) -> Path:
    path = Path(_text(value))
    if not path.is_absolute() or "\0" in value:
        raise ValueError("must be an absolute path")
    return path


def _network(value: Any) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    try:
        return ipaddress.ip_network(_text(value))
    except ValueError:
        raise ValueError(
            "must be an IP address or a network, such as 192.0.2.30 or 192.0.2.0/24"
        ) from None


def _origin(value: Any) -> str:
    """A URL of a server only: scheme, host and port."""
    text = _text(value)
    problem = ValueError(
        "must be an http or https URL with a host and nothing after it, "
        "such as https://berth.example.lan"
    )
    try:
        url = urlsplit(text)
        _ = url.port  # raises ValueError when it is not a number in range
    except ValueError:
        raise problem from None
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or "@" in url.netloc
        or url.path not in ("", "/")
        or any(mark in text for mark in "?# \t\r\n")
    ):
        raise problem
    return text.rstrip("/")


def _loopback_origin(value: Any) -> str:
    origin = _origin(value)
    host = urlsplit(origin).hostname
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError("must be on a loopback address, such as http://127.0.0.1:8001")
    return origin


def _command(check: Callable[[Sequence[str]], None]) -> BeforeValidator:
    """A command template that passes the checks of its engine type."""

    def read(value: Any) -> tuple[str, ...]:
        command = split_command(_text(value))
        check(command)
        return command

    return BeforeValidator(read)


def _mlx_serve_program(value: Any) -> tuple[str, ...]:
    return mlx_serve.read_program(_text(value))


def _mlx_serve_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    for name, value in (options or {}).items():
        if problem := mlx_serve.PROFILE.problem(name, value):
            raise ValueError(f"{name} {problem}")
    return options


def _mlx_serve_tasks(value: Any) -> tuple[Task, ...]:
    text = (["chat", "embeddings"], ["embeddings", "chat"], ["chat"], ["embeddings"])
    if value not in (*text, ["images"]):
        raise ValueError(
            "must be chat, embeddings or both, or [images]. Images need an engine of their own, "
            "with other settings, and mlx-serve has no rerank"
        )
    return tuple(value)


AbsolutePath = Annotated[Path, BeforeValidator(_absolute_path)]
Seconds = Annotated[float, Field(gt=0)]
Gigabytes = Annotated[float, Field(gt=0)]
EngineName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=64)
]

# --- Sections ---


class Keys(Strict):
    inference_file: AbsolutePath
    admin_file: AbsolutePath

    @model_validator(mode="after")
    def _separate(self) -> Self:
        if self.inference_file == self.admin_file:
            raise ValueError("inference_file and admin_file must be two different files")
        return self


class Memory(Strict):
    budget_gb: Gigabytes
    keep_free_gb: Annotated[float, Field(ge=0)] | None = None
    """How much of the host's memory no load may take, whoever uses the rest. Left out, Berth goes
    by the budget alone."""


class Models(Strict):
    source: Literal["local", "catalog"] = "local"
    folders: list[AbsolutePath] = []
    default_engine: dict[ModelFormat, EngineName] = {}


class Catalog(Strict):
    url: Annotated[str, BeforeValidator(_loopback_origin)]
    token_file: AbsolutePath
    inventory_poll_s: Seconds = 30
    inventory_cache: AbsolutePath


class ContextLength(Strict):
    default: Annotated[int, Field(ge=1)]
    max: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.default > self.max:
            raise ValueError(f"default {self.default} is above max {self.max}")
        return self


class _EngineBase(Strict):
    formats: Annotated[list[ModelFormat], Field(min_length=1)]
    overhead_factor: Annotated[float, Field(ge=1)]
    overhead_gb: Annotated[float, Field(ge=0)] = 0
    settings: list[EngineSetting]
    # Each engine type also has `tasks`, what Berth can use the engine for: a fixed list, or a
    # setting.

    kind: ClassVar[str]
    support: ClassVar[SupportProfile | None] = None
    """The options that can be set for this engine type. None for one that has no support profile
    yet: it takes any option but those on its blocked list."""
    blocked_options_from: ClassVar[MadeFrom]
    known_settings: ClassVar[tuple[EngineSetting, ...]]
    parallel_is_load_setting: ClassVar[bool] = False
    """Whether the engine is given the parallel requests when it loads a model. Otherwise only Berth
    applies the limit, and names that differ in it share one load."""
    false_is_a_value: ClassVar[bool] = False
    """Whether an option that is false is given to the engine. On a command line it is left out."""

    def finishes_unseen(self, task: Task) -> bool:
        """Whether the engine goes on with a request for this task when its client has left, and
        does not count it among those it is working on. Then only its answer says that it is done.
        """
        return False

    def cache_bytes(self, profile: EffectiveProfile) -> int:
        """Memory that `command` and the profile let the engine take for a cache, on top of the
        model. 0 where Berth does not know of one: `overhead_gb` has to cover that."""
        return 0

    def option_problem(self, name: str, value: Option) -> str | None:
        """Why a profile may not give the engine this one of its own options, or None."""
        raise NotImplementedError

    def request_options(self, profile: EffectiveProfile) -> GivenOptions:
        """The options of this profile that the engine can be given for single requests to a loaded
        model, so that names which differ only in them share its load."""
        return ()

    @model_validator(mode="after")
    def _settings_exist(self) -> Self:
        unknown = [name for name in self.settings if name not in self.known_settings]
        if unknown:
            raise ValueError(f"settings: this engine type has no {', '.join(unknown)}")
        return self


class OneModelEngine(_EngineBase):
    """What every one-model engine has: Berth starts one engine instance per load."""

    ports: Annotated[PortRange, BeforeValidator(_port_range)]
    context_length: ContextLength
    start_timeout_s: Seconds = 300

    kind: ClassVar[str] = "one-model"
    program_setting: ClassVar[str] = "command"
    """The setting that names the program."""

    @property
    def program_path(self) -> str:
        """The program Berth starts."""
        raise NotImplementedError

    @property
    def listen_host(self) -> str:
        """The loopback address an engine instance listens on."""
        raise NotImplementedError

    @property
    def context(self) -> ContextLimits | None:
        return ContextLimits(self.context_length.default, self.context_length.max)


class LlamaServerEngine(OneModelEngine):
    type: Literal["llama-server"]
    command: Annotated[tuple[str, ...], _command(llama_server.check_command)]
    """The program and its arguments, with placeholders. `llama-server` has no support profile
    yet."""

    blocked_options_from: ClassVar = llama_server.BLOCKED_FROM
    known_settings: ClassVar = ALL_SETTINGS
    tasks: ClassVar[tuple[Task, ...]] = TEXT_TASKS
    parallel_is_load_setting: ClassVar[bool] = True

    @property
    def program_path(self) -> str:
        return self.command[0]

    @property
    def listen_host(self) -> str:
        return llama_server.listen_host(self.command)

    def cache_bytes(self, profile: EffectiveProfile) -> int:
        return llama_server.prompt_cache_bytes(self.command, profile)

    def option_problem(self, name: str, value: Option) -> str | None:
        return llama_server.option_problem(name, value)


class MlxServeEngine(OneModelEngine):
    """Berth runs one process per model, not the one that serves a folder of them."""

    type: Literal["mlx-serve"]
    formats: Annotated[list[Literal["mlx"]], Field(min_length=1)]
    program: Annotated[tuple[str, ...], BeforeValidator(_mlx_serve_program)]
    options: Annotated[Options, AfterValidator(_mlx_serve_options)] = None
    """Options of `mlx-serve` for every load of this engine, from its support profile. An engine
    profile's come over them."""
    context_length: ContextLength | None = None
    """One for images has none, and any other needs it."""
    tasks: Annotated[tuple[Task, ...], BeforeValidator(_mlx_serve_tasks)] = ("chat", "embeddings")

    support: ClassVar = mlx_serve.PROFILE
    blocked_options_from: ClassVar = mlx_serve.PROFILE.made_from
    known_settings: ClassVar = tuple(name for name in ALL_SETTINGS if name != "gpu_layers")
    program_setting: ClassVar[str] = "program"
    false_is_a_value: ClassVar[bool] = True
    """So that a profile can leave out an option that the engine has in the host config."""

    @model_validator(mode="before")
    @classmethod
    def _no_template(cls, data: Any) -> Any:
        if isinstance(data, dict) and "command" in data:
            raise ValueError(
                "command is no setting of mlx-serve any more: give program, the path of the "
                "program, and in options what else the command set. See docs/configuration.md"
            )
        return data

    @property
    def program_path(self) -> str:
        return self.program[0]

    @property
    def context(self) -> ContextLimits | None:
        return super().context if self.context_length is not None else None

    @property
    def listen_host(self) -> str:
        return mlx_serve.LISTEN_HOST

    def finishes_unseen(self, task: Task) -> bool:
        return task == "embeddings"

    def option_problem(self, name: str, value: Option) -> str | None:
        return mlx_serve.PROFILE.problem(name, value)


class OmlxEngine(_EngineBase):
    """A multi-model engine: the service manager keeps its one instance running."""

    type: Literal["omlx"]
    endpoint: Annotated[str, BeforeValidator(_loopback_origin)]
    admin_key_file: AbsolutePath | None = None
    admin_key_env: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = (
        None
    )
    """The name of an environment variable that holds the key, never the key itself."""
    memory_pool_gb: Gigabytes | None = None
    """The part of the budget kept for this engine, whether or not it is full."""
    memory_max_gb: Gigabytes | None = None
    """In place of a pool: the most it may take of the budget it shares with the other engines."""
    start_timeout_s: Seconds = 300

    kind: ClassVar[str] = "multi-model"
    blocked_options_from: ClassVar = omlx_options.BLOCKED_FROM
    known_settings: ClassVar = tuple(
        name for name in ALL_SETTINGS if name not in ("context_length", "gpu_layers")
    )
    tasks: ClassVar[tuple[Task, ...]] = TEXT_TASKS
    false_is_a_value: ClassVar[bool] = True

    @model_validator(mode="after")
    def _one_key(self) -> Self:
        if self.admin_key_file is not None and self.admin_key_env is not None:
            raise ValueError("give admin_key_file or admin_key_env, not both")
        return self

    @model_validator(mode="after")
    def _pool_or_maximum(self) -> Self:
        if self.memory_pool_gb is None and self.memory_max_gb is None:
            raise ValueError(
                "give memory_pool_gb, the part of the budget kept for this engine, or "
                "memory_max_gb, the most it may take of the budget it shares with the others"
            )
        if self.memory_pool_gb is not None and self.memory_max_gb is not None:
            raise ValueError(
                "give memory_pool_gb or memory_max_gb, not both: the engine has a part of the "
                "budget to itself, or it shares the budget"
            )
        return self

    def option_problem(self, name: str, value: Option) -> str | None:
        return omlx_options.option_problem(name, value)

    def request_options(self, profile: EffectiveProfile) -> GivenOptions:
        """None with a draft: some of them make oMLX load the model again without it."""
        if profile.task != "chat" or profile.drafting:
            return ()
        return tuple(one for one in profile.options if omlx_options.for_a_request(*one))

    @property
    def context(self) -> ContextLimits | None:
        return None


LogLevel = Literal["info", "debug"]

Engine = Annotated[LlamaServerEngine | MlxServeEngine | OmlxEngine, Field(discriminator="type")]


class HostConfig(Strict):
    listen: Annotated[Address, BeforeValidator(_address)]
    public_url: Annotated[str, BeforeValidator(_origin)] | None = None
    trusted_proxies: list[
        Annotated[ipaddress.IPv4Network | ipaddress.IPv6Network, BeforeValidator(_network)]
    ] = []
    hooks_listen: Annotated[Address, BeforeValidator(_loopback_address)] | None = None
    keys: Keys
    hold_s: Seconds = 120
    drain_after_s: Annotated[float, Field(ge=0)] = 30
    memory: Memory
    data_dir: AbsolutePath
    usage_keep_days: Annotated[int, Field(ge=0, le=36_500)] = 400
    ui: bool = True
    log_level: LogLevel = "info"
    models: Models
    catalog: Catalog | None = None
    engines: Annotated[dict[EngineName, Engine], Field(min_length=1)]


# --- Reading ---


class _Loader(yaml.SafeLoader):
    """Refuses a setting written twice; YAML would keep the last one without a word."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode) and key.tag != "tag:yaml.org,2002:merge":
                if key.value in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, "the same setting is given twice", key.start_mark
                    )
                seen.add(key.value)
        return super().construct_mapping(node, deep)


def read_host_config(path: Path) -> HostConfig:
    """Read and check the host config, or raise ConfigError with every problem found."""
    file = path.name
    try:
        data = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_Loader)
    except OSError as error:
        raise ConfigError([Problem(file, f"cannot be read: {error.strerror}")]) from None
    except UnicodeDecodeError:
        raise ConfigError([Problem(file, "is not UTF-8 text")]) from None
    except yaml.YAMLError as error:
        # The error's own text quotes the line, which may hold a key or a command.
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        what = getattr(error, "problem", None) or "cannot be parsed"
        if "given twice" not in what:
            what = "is not valid YAML"
        raise ConfigError([Problem(file, f"{what}{where}")]) from None
    except (ValueError, RecursionError):  # such as an impossible date
        raise ConfigError([Problem(file, "is not valid YAML")]) from None
    if not isinstance(data, dict):
        raise ConfigError([Problem(file, "must be a group of named settings")])

    try:
        config = HostConfig.model_validate(data)
    except ValidationError as error:
        raise ConfigError(from_validation(file, error)) from None
    problems = [Problem(f"{file}: {where}", reason) for where, reason in _conflicts(config)]
    if problems:
        raise ConfigError(problems)
    return config


def _conflicts(config: HostConfig) -> list[tuple[str, str]]:
    """Settings that are each fine and do not go together."""
    found = []
    if config.models.source == "local" and not config.models.folders:
        found.append(("models.folders", "is required with source: local"))
    if config.models.source == "catalog":
        if config.catalog is None:
            found.append(("catalog", "is required with source: catalog"))
        if config.hooks_listen is None:
            found.append(("hooks_listen", "is required with source: catalog"))

    for model_format, name in config.models.default_engine.items():
        where = f"models.default_engine.{model_format}"
        engine = config.engines.get(name)
        if engine is None:
            found.append((where, f"there is no engine {name} in engines"))
        elif model_format not in engine.formats:
            found.append((where, f"engine {name} does not serve {model_format}"))
    for name, engine in config.engines.items():
        if isinstance(engine, MlxServeEngine):
            found += [(f"engines.{name}.{at}", why) for at, why in _task_conflicts(engine)]

    multi_model = {n: e for n, e in config.engines.items() if isinstance(e, OmlxEngine)}
    pools = sum(engine.memory_pool_gb or 0 for engine in multi_model.values())
    left = config.memory.budget_gb - pools
    for name, engine in multi_model.items():
        most = gb_to_bytes(engine.memory_max_gb or 0)
        if left >= 0 and most > gb_to_bytes(left):
            found.append(
                (
                    f"engines.{name}.memory_max_gb",
                    f"is {engine.memory_max_gb:g} GB, more than the {left:g} GB of the budget that "
                    "the engines without a pool share",
                )
            )
    if pools > config.memory.budget_gb:
        found.append(
            (
                "memory.budget_gb",
                f"the engines' memory pools add up to {pools:g} GB, more than the budget of "
                f"{config.memory.budget_gb:g} GB",
            )
        )
    return found + _file_conflicts(config) + _port_conflicts(config)


_NOT_FOR: dict[Task, tuple[EngineSetting, ...]] = {
    "embeddings": ("drafting",),
    "images": ("context_length", "parallel", "drafting"),
}
"""Settings that would do nothing on an engine for this task alone."""


def _task_conflicts(engine: MlxServeEngine) -> list[tuple[str, str]]:
    """What the engine has and its task does not, or the other way round."""
    found = []
    # One for chat and embeddings is as one for chat.
    task = "chat" if "chat" in engine.tasks else engine.tasks[0]
    if task != "chat" and "task" not in engine.settings:
        found.append(("settings", f"must contain task: without it nothing can ask for {task}"))
    if task != "images" and engine.context_length is None:
        found.append(("context_length", f"is required for an engine for {task}"))
    if task == "images" and engine.context_length is not None:
        found.append(("context_length", "is not for an engine for images, which has no context"))
    if useless := [name for name in engine.settings if name in _NOT_FOR.get(task, ())]:
        found.append(("settings", f"an engine for {task} has no {' and no '.join(useless)}"))
    return found


def _file_conflicts(config: HostConfig) -> list[tuple[str, str]]:
    """Berth writes the inventory cache, so it may not be a file that something else needs."""
    if config.catalog is None:
        return []
    cache = config.catalog.inventory_cache
    taken = [
        config.keys.inference_file,
        config.keys.admin_file,
        config.catalog.token_file,
        # Berth's own files. Their names are fixed in the modules that write them.
        config.data_dir / "workloads.json",
        config.data_dir / "instances.json",
        config.data_dir / "catalog-doubts.json",
        config.data_dir / "omlx-settings.json",
        config.data_dir / "omlx-profiles.json",
        config.data_dir / "usage.sqlite3",
    ]
    taken += [
        engine.admin_key_file
        for engine in config.engines.values()
        if isinstance(engine, OmlxEngine) and engine.admin_key_file is not None
    ]
    if any(os.path.normcase(cache) == os.path.normcase(path) for path in taken):
        return [("catalog.inventory_cache", "must be a file of its own; Berth writes it")]
    return []


def _port_conflicts(config: HostConfig) -> list[tuple[str, str]]:
    taken = [("listen", PortRange(config.listen.port, config.listen.port))]
    if config.hooks_listen is not None:
        taken.append(
            ("hooks_listen", PortRange(config.hooks_listen.port, config.hooks_listen.port))
        )
    if config.catalog is not None:
        taken.append(("catalog.url", _url_ports(config.catalog.url)))
    for name, engine in config.engines.items():
        if isinstance(engine, OmlxEngine):
            taken.append((f"engines.{name}.endpoint", _url_ports(engine.endpoint)))
        else:
            taken.append((f"engines.{name}.ports", engine.ports))
    return [
        (where, f"uses a port that {other} also uses")
        for index, (where, ports) in enumerate(taken)
        for other, other_ports in taken[:index]
        if ports.first <= other_ports.last and other_ports.first <= ports.last
    ]


def _url_ports(url: str) -> PortRange:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return PortRange(port, port)
