"""The host config: the YAML file installed with the host. See docs/configuration.md.

Reading it opens this one file and nothing else.
"""

import ipaddress
import re
from collections.abc import Callable, Container, Hashable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self, get_args
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    PlainSerializer,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from berth import basalt, crispasr, llama_server, mlx_serve, omlx_options, splash
from berth.problems import ConfigError, Problem, from_validation
from berth.profile import (
    ALL_SETTINGS,
    MEDIA_TASKS,
    OLD_KEEP_LOADED,
    PROMPT_CACHES,
    TEXT_TASKS,
    ContextLimits,
    EffectiveProfile,
    EngineSetting,
    GivenOptions,
    Option,
    Options,
    PromptCache,
    Strict,
    Task,
    exactly,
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

    def __str__(self) -> str:
        return f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"


@dataclass(frozen=True)
class PortRange:
    first: int
    last: int

    def __contains__(self, port: int) -> bool:
        return self.first <= port <= self.last

    def __str__(self) -> str:
        return f"{self.first}-{self.last}"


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


def _any_address(value: Any) -> Address:
    return value if isinstance(value, Address) else _address(value)


def _loopback_address(value: Any) -> Address:
    address = _any_address(value)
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
    if isinstance(value, ipaddress.IPv4Network | ipaddress.IPv6Network):
        return value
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


def _engine_options(
    support: SupportProfile,
    problem_of: Callable[[str, Option], str | None],
    options: dict[str, Option] | None,
) -> dict[str, Option] | None:
    for name, value in (options or {}).items():
        if problem := problem_of(name, value):
            raise ValueError(f"{name} {problem}")
    for first, second in support.clashes(options or {}):
        raise ValueError(f"{first} and {second} exclude each other; give one")
    return options


OneModelType = Literal["llama-server", "mlx-serve", "basalt", "splash", "crispasr"]
_READ_PROGRAM: dict[OneModelType, Callable[[str], tuple[str, ...]]] = {
    "llama-server": llama_server.read_program,
    "mlx-serve": mlx_serve.read_program,
    "basalt": basalt.read_program,
    "splash": splash.read_program,
    "crispasr": crispasr.read_program,
}


def _program_of(engine_type: OneModelType) -> BeforeValidator:
    """A tuple, which no YAML or JSON gives, is one that was read already. It is empty for an
    engine whose program the host config does not have."""

    def read(value: Any) -> tuple[str, ...]:
        return value if isinstance(value, tuple) else _READ_PROGRAM[engine_type](_text(value))

    return BeforeValidator(read)


def _llama_server_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    return _engine_options(llama_server.PROFILE, llama_server.PROFILE.problem, options)


def _mlx_serve_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    return _engine_options(mlx_serve.PROFILE, mlx_serve.PROFILE.problem, options)


def _basalt_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    return _engine_options(basalt.PROFILE, basalt.option_problem, options)


def _crispasr_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    return _engine_options(crispasr.PROFILE, crispasr.option_problem, options)


def _splash_options(options: dict[str, Option] | None) -> dict[str, Option] | None:
    return _engine_options(splash.PROFILE, splash.PROFILE.problem, options)


def _prompt_cache(value: Any) -> Any:
    """YAML reads a bare off as false."""
    return "off" if value is False else value


def _mlx_serve_tasks(value: Any) -> tuple[Task, ...]:
    text = (["chat", "embeddings"], ["embeddings", "chat"], ["chat"], ["embeddings"])
    if value not in (*text, *([task] for task in MEDIA_TASKS)):
        raise ValueError(
            "must be chat, embeddings or both, or [images], [video], [speech] or [transcription]. "
            "Each of these four needs an engine of its own, with other settings, and mlx-serve has "
            "no rerank"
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
    inference_file: AbsolutePath | None = None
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


class ModelList(Strict):
    """What `/v1/models` leaves out. A name that is not in it is served all the same."""

    hide_without_workload: bool = False
    """Only workloads are listed: no alias, also not that of a model that a workload uses."""
    hide_unservable: bool = False
    """Names that are not `ready` are not listed."""


class Models(Strict):
    source: Literal["local", "catalog"] = "local"
    folders: list[AbsolutePath] = []
    default_engine: dict[ModelFormat, EngineName] = {}


def provider_url(value: Any) -> str:
    """An address of the sign-in provider. Berth relies on TLS to know who answers, so plain http is
    for the same host only."""
    text = _text(value)
    try:
        url = urlsplit(text)
        host, _ = url.hostname or "", url.port
        if host != "localhost" and url.scheme == "http":
            is_safe = ipaddress.ip_address(host).is_loopback
        else:
            is_safe = url.scheme in ("http", "https") and bool(host)
    except ValueError:
        is_safe = False
    if not is_safe or "@" in url.netloc or any(mark in text for mark in "# \t\r\n"):
        raise ValueError("must be an https URL, such as https://login.example.lan/realms/home")
    return text


def _issuer(value: Any) -> str:
    text = provider_url(value)
    if "?" in text:
        raise ValueError("must be an https URL without a question mark")
    return text


def _with_openid(scopes: list[str]) -> list[str]:
    if "openid" not in scopes:
        raise ValueError("must have openid")
    return scopes


class OpenIdConnect(Strict):
    """How people sign in to the web UI with a provider. The client's secret is in keys.json."""

    issuer: Annotated[str, BeforeValidator(_issuer)]
    client_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    allowed_group: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    groups_claim: Annotated[str, StringConstraints(min_length=1, max_length=200)] = "groups"
    scopes: Annotated[
        list[Annotated[str, StringConstraints(pattern=r"^[!#-\[\]-~]{1,100}$")]],
        AfterValidator(_with_openid),
    ] = ["openid", "profile"]


class HostOpenIdConnect(OpenIdConnect):
    """The same in the host config, where the secret can come from a file."""

    client_secret_file: AbsolutePath | None = None


class CatalogSettings(Strict):
    url: Annotated[str, BeforeValidator(_loopback_origin)] | None = None
    inventory_poll_s: Seconds = 30


class Catalog(CatalogSettings):
    token_file: AbsolutePath | None = None
    inventory_cache: AbsolutePath | None = None
    """Where an earlier Berth kept the inventory. It is read once, while there is none in the data
    folder."""


ListenAddress = Annotated[Address, BeforeValidator(_any_address), PlainSerializer(str)]
PublicUrl = Annotated[str, BeforeValidator(_origin)]
Network = Annotated[
    ipaddress.IPv4Network | ipaddress.IPv6Network, BeforeValidator(_network), PlainSerializer(str)
]
KeepDays = Annotated[int, Field(ge=0, le=36_500)]
FIRST_LISTEN = Address("127.0.0.1", 8080)
"""Where a new Berth listens: only this computer can reach it, until it is set up."""
HooksAddress = Annotated[Address, BeforeValidator(_loopback_address), PlainSerializer(str)]


class ContextLength(Strict):
    default: Annotated[int, Field(ge=1)]
    max: Annotated[int, Field(ge=1)] | None = None
    """The longest that Berth chooses by itself. A length that somebody set may be above it."""

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.max is not None and self.default > self.max:
            raise ValueError(f"default {self.default} is above max {self.max}")
        return self


def _engine_settings(value: Any) -> Any:
    """With `keep_loaded` in place of its old name, once."""
    if not isinstance(value, list) or OLD_KEEP_LOADED not in value:
        return value
    names = ["keep_loaded" if name == OLD_KEEP_LOADED else name for name in value]
    first = names.index("keep_loaded")
    return [name for at, name in enumerate(names) if name != "keep_loaded" or at == first]


class _EngineBase(Strict):
    formats: Annotated[list[ModelFormat], Field(min_length=1)]
    overhead_factor: Annotated[float, Field(ge=1)]
    overhead_gb: Annotated[float, Field(ge=0)] = 0
    settings: Annotated[list[EngineSetting], BeforeValidator(_engine_settings)]
    # Each engine type also has `tasks`, what Berth can use the engine for: a fixed list, or a
    # setting.

    kind: ClassVar[str]
    support: ClassVar[SupportProfile | None] = None
    """The options that can be set for this engine type. None for one that has no support profile
    yet: it takes any option but those on its blocked list."""
    blocked_options_from: ClassVar[MadeFrom]
    known_settings: ClassVar[tuple[EngineSetting, ...]]
    known_formats: ClassVar[tuple[ModelFormat, ...]] = ("gguf", "mlx")
    parallel_is_load_setting: ClassVar[bool] = False
    """Whether the engine is given the parallel requests when it loads a model. Otherwise only Berth
    applies the limit, and names that differ in it share one load."""
    headers_not_passed_on: ClassVar[frozenset[str]] = frozenset()
    """Headers of a client's request, in lower case, that this engine does not get, beside those
    that no engine gets."""
    reads_from_disk: ClassVar[bool] = False
    """It can read parts of a model from the disk while it runs, so a load may reserve less than
    the size of its files."""
    paths_not_served: ClassVar[frozenset[str]] = frozenset()
    """Endpoints of Berth's that this engine does not have."""

    context_grows: ClassVar[bool] = False
    """It takes memory for the context of a request while it reads that, so Berth reserves for it
    before the request goes there. Otherwise it takes all of it when it loads the model, or has been
    given a limit for everything."""

    chooses_context: ClassVar[bool] = False
    """A name without a context length gets the one that is supported. Otherwise it gets the
    engine's default."""

    sizes_context: ClassVar[bool] = False
    """It takes the memory for the whole context of a chat model when it loads it, so the load gets
    a length by what is free then, and is loaded again when a request needs a longer one."""

    context_in_load: ClassVar[bool] = False
    """The context has to fit in what the load reserves, which is a limit that the engine is given.
    Otherwise it can take what the memory budget leaves."""

    picks_context: ClassVar[bool] = False
    """Without a context length, the engine takes the longest that fits when it loads the model, up
    to what the model was made for. It knows that better than the catalog's numbers say."""

    default_drafting: ClassVar[bool] = False
    """The setting `drafting` of a profile that does not give it."""

    @property
    def default_prompt_cache(self) -> PromptCache | None:
        """The setting `prompt_cache` of a profile that does not give it. None for an engine type
        without the setting."""
        return None

    def finishes_unseen(self, task: Task) -> bool:
        """Whether the engine goes on with a request for this task when its client has left, and
        does not count it among those it is working on. Then only its answer says that it is done.
        """
        return False

    def is_left_at_once(self, task: Task) -> bool:
        """Whether the place of a request for this task is free as soon as its client has left, also
        before any output: the engine does not count it, and mostly stops by itself."""
        return False

    def cache_bytes(self, profile: EffectiveProfile) -> int:
        """Memory that the options of the engine and of the profile let it take for a cache, on
        top of the model. 0 where Berth does not know of one: `overhead_gb` has to cover that."""
        return 0

    def context_bytes(self, profile: EffectiveProfile, per_token: int) -> int:
        """What the engine takes for the context when it loads the model, at `per_token` bytes for
        a token with 16-bit values."""
        return 0

    def bytes_per_token(self, profile: EffectiveProfile, per_token: int) -> int:
        """What one more token of context for each request takes, with all requests in parallel.
        `per_token` is as for `context_bytes`."""
        return per_token * profile.parallel

    def reads_on_demand(self, profile: EffectiveProfile, version: str | None) -> bool:
        """Whether this version surely reads a table that the catalog gives as `on_demand_bytes`
        from the file when it needs it."""
        return False

    def option_problem(self, name: str, value: Option) -> str | None:
        """Why a profile may not give the engine this one of its own options, or None."""
        raise NotImplementedError

    def profile_problems(self, profile: EffectiveProfile) -> list[str]:
        """Why this engine type cannot be given the profile, beyond what its settings say."""
        return []

    def draft_format(self, model_format: ModelFormat) -> ModelFormat:
        """What a draft for a model of this format is: a file for `gguf`, a folder for `mlx`."""
        return model_format

    def needs_codec(self, profile: EffectiveProfile, names: Iterable[str]) -> bool:
        """Whether the model is known to be of no use on this engine without its codec. `names` are
        what the model goes by."""
        return False

    def explain(self, reasons: list[str]) -> list[str]:
        """The reasons why this engine cannot serve a name, with what helps to understand them."""
        return reasons

    def load_options(self, profile: EffectiveProfile) -> Hashable:
        """The engine options of a load as they tell it from another one, so that names which only
        write them differently share it."""
        given = dict(profile.options)
        return exactly(self.support.canonical(given) if self.support else profile.options)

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

    ports: Annotated[PortRange, BeforeValidator(_port_range), PlainSerializer(str)]
    context_length: ContextLength
    start_timeout_s: Seconds = 300

    kind: ClassVar[str] = "one-model"
    program_setting: ClassVar[str] = "program"
    """The setting that names the program."""
    model_name: ClassVar[str | None] = None
    """The name the engine answers to in a request. None: the alias of the load."""

    @property
    def program_path(self) -> str:
        """The program Berth starts. Empty when the host config has none by the name that the
        engine gives."""
        return self.program[0] if self.program else ""

    @property
    def started_with(self) -> Hashable:
        """What else than its options an engine instance is started with. A load that has another is
        another load."""
        return self.program

    @property
    def listen_host(self) -> str:
        """The loopback address an engine instance listens on."""
        raise NotImplementedError

    @property
    def context(self) -> ContextLimits | None:
        return ContextLimits(self.context_length.default, self.context_length.max)

    def load_options(self, profile: EffectiveProfile) -> Hashable:
        options = exactly(self.support.load_options(self.options, dict(profile.options)))
        return options, self.started_with

    def stop_timeout_s(self, profile: EffectiveProfile) -> float | None:
        """How long an instance may take to stop before it is killed, when it needs longer than
        other engines do."""
        return None

    def private_words(self, profile: EffectiveProfile) -> list[str]:
        """What of the settings must not be in the log, where the engine may have written it."""
        return []

    def failure_note(self, output: str) -> str:
        """What to add to the reason when the engine ends by itself before it is ready. `output` is
        what it wrote; none of it is to be repeated."""
        return ""

    def gave_up(self, output: str) -> str:
        """The reason when the engine says, while it starts, that it goes on without the model and
        so will not be ready. Else nothing. `output` is what it wrote; none of it is to be
        repeated."""
        return ""


class LlamaServerEngine(OneModelEngine):
    type: Literal["llama-server"]
    program: Annotated[tuple[str, ...], _program_of("llama-server")]
    options: Annotated[Options, AfterValidator(_llama_server_options)] = None
    """Options of `llama-server` for every load of this engine, from its support profile. An engine
    profile's come over them."""

    support: ClassVar = llama_server.PROFILE
    blocked_options_from: ClassVar = llama_server.PROFILE.made_from
    known_settings: ClassVar = tuple(name for name in ALL_SETTINGS if name != "prompt_cache")
    tasks: ClassVar[tuple[Task, ...]] = TEXT_TASKS
    parallel_is_load_setting: ClassVar[bool] = True
    sizes_context: ClassVar[bool] = True

    @model_validator(mode="before")
    @classmethod
    def _no_template(cls, data: Any) -> Any:
        if isinstance(data, dict) and "command" in data:
            raise ValueError(
                "command is no setting of llama-server any more: give program, the path of the "
                "program, and in options what else the command set. See docs/configuration.md"
            )
        return data

    @property
    def listen_host(self) -> str:
        return llama_server.LISTEN_HOST

    def cache_bytes(self, profile: EffectiveProfile) -> int:
        return llama_server.prompt_cache_bytes(profile, self.options)

    def context_bytes(self, profile: EffectiveProfile, per_token: int) -> int:
        return llama_server.context_bytes(profile, self.options, per_token)

    def bytes_per_token(self, profile: EffectiveProfile, per_token: int) -> int:
        return self.context_bytes(replace(profile, context_length=1), per_token)

    def reads_on_demand(self, profile: EffectiveProfile, version: str | None) -> bool:
        options = llama_server.PROFILE.merge(self.options, dict(profile.options))
        return llama_server.reads_on_demand(options, version)

    def option_problem(self, name: str, value: Option) -> str | None:
        return llama_server.PROFILE.problem(name, value)


class MlxServeEngine(OneModelEngine):
    """Berth runs one process per model, not the one that serves a folder of them."""

    type: Literal["mlx-serve"]
    known_formats: ClassVar = ("mlx",)
    formats: Annotated[list[Literal["mlx"]], Field(min_length=1)]
    program: Annotated[tuple[str, ...], _program_of("mlx-serve")]
    options: Annotated[Options, AfterValidator(_mlx_serve_options)] = None
    """Options of `mlx-serve` for every load of this engine, from its support profile. An engine
    profile's come over them."""
    context_length: ContextLength | None = None
    """One for images, video or sound has none, and any other needs it."""
    tasks: Annotated[tuple[Task, ...], BeforeValidator(_mlx_serve_tasks)] = ("chat", "embeddings")
    context_grows: ClassVar[bool] = True
    chooses_context: ClassVar[bool] = True

    support: ClassVar = mlx_serve.PROFILE
    blocked_options_from: ClassVar = mlx_serve.PROFILE.made_from
    known_settings: ClassVar = tuple(
        name for name in ALL_SETTINGS if name not in ("gpu_layers", "prompt_cache")
    )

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
    def context(self) -> ContextLimits | None:
        return super().context if self.context_length is not None else None

    @property
    def listen_host(self) -> str:
        return mlx_serve.LISTEN_HOST

    def finishes_unseen(self, task: Task) -> bool:
        return task == "embeddings"

    def is_left_at_once(self, task: Task) -> bool:
        return task in MEDIA_TASKS and task != "transcription"  # which it counts

    def option_problem(self, name: str, value: Option) -> str | None:
        return mlx_serve.PROFILE.problem(name, value)


class BasaltEngine(OneModelEngine):
    """Basalt, for chat with MLX models. It has no setting for a context length."""

    type: Literal["basalt"]
    known_formats: ClassVar = ("mlx",)
    formats: Annotated[list[Literal["mlx"]], Field(min_length=1)]
    program: Annotated[tuple[str, ...], _program_of("basalt")]
    options: Annotated[Options, AfterValidator(_basalt_options)] = None
    """Options of `basalt serve` for every load of this engine, from its support profile. An engine
    profile's come over them. The limit of the prompt cache has to be among them."""
    context_length: ContextLength | None = None
    """Not a setting of this engine type: here only to be refused with the reason."""

    support: ClassVar = basalt.PROFILE
    blocked_options_from: ClassVar = basalt.PROFILE.made_from
    known_settings: ClassVar = tuple(
        name
        for name in ALL_SETTINGS
        if name not in ("context_length", "drafting", "gpu_layers", "prompt_cache")
    )
    tasks: ClassVar[tuple[Task, ...]] = ("chat",)
    context_grows: ClassVar[bool] = True
    parallel_is_load_setting: ClassVar[bool] = True
    """Basalt is started with room for so many, so its own queue is never used."""
    headers_not_passed_on: ClassVar = frozenset({"origin"})
    """It refuses a request with an `Origin` that is not its own address."""
    paths_not_served: ClassVar = frozenset({"/v1/completions"})

    @model_validator(mode="after")
    def _no_context_length(self) -> Self:
        if self.context_length is not None:
            raise ValueError(
                "context_length: Basalt has no setting for a context length, so leave it out"
            )
        return self

    @model_validator(mode="after")
    def _cache_is_limited(self) -> Self:
        if basalt.CACHE not in (self.options or {}):
            raise ValueError(
                f"options: must give {basalt.CACHE}, the MiB that the prompt cache of one engine "
                "instance may take, or 0 for none: Berth counts it for each load, and without it "
                "Basalt takes half of what the GPU may use beside the model"
            )
        return self

    @property
    def context(self) -> ContextLimits | None:
        return None

    @property
    def listen_host(self) -> str:
        return basalt.LISTEN_HOST

    def cache_bytes(self, profile: EffectiveProfile) -> int:
        return basalt.prompt_cache_bytes(self.options, profile)

    def option_problem(self, name: str, value: Option) -> str | None:
        return basalt.option_problem(name, value)

    def gave_up(self, output: str) -> str:
        return basalt.gave_up(output)


class CrispasrEngine(OneModelEngine):
    """CrispASR, for speech and transcription with GGUF models. The model decides which of them it
    can do."""

    type: Literal["crispasr"]
    known_formats: ClassVar = ("gguf",)
    formats: Annotated[list[Literal["gguf"]], Field(min_length=1)]
    program: Annotated[tuple[str, ...], _program_of("crispasr")]
    options: Annotated[Options, AfterValidator(_crispasr_options)] = None
    """Options of CrispASR for every load of this engine, from its support profile. An engine
    profile's come over them."""
    context_length: ContextLength | None = None
    """Not a setting of this engine type: here only to be refused with the reason."""

    support: ClassVar = crispasr.PROFILE
    blocked_options_from: ClassVar = crispasr.PROFILE.made_from
    known_settings: ClassVar = ("task", "idle_unload_s", "keep_loaded", "memory_gb", "options")
    tasks: ClassVar[tuple[Task, ...]] = ("speech", "transcription")

    @property
    def context(self) -> ContextLimits | None:
        return None

    @property
    def listen_host(self) -> str:
        return crispasr.LISTEN_HOST

    def finishes_unseen(self, task: Task) -> bool:
        return task == "speech"  # it says only whether it transcribes

    def needs_codec(self, profile: EffectiveProfile, names: Iterable[str]) -> bool:
        options = self.support.merge(self.options, dict(profile.options))
        backend = options.get("backend", False)
        return profile.task == "speech" and crispasr.needs_codec(backend, names)

    def private_words(self, profile: EffectiveProfile) -> list[str]:
        voice = self.support.merge(self.options, dict(profile.options)).get("voice")
        return [voice] if isinstance(voice, str) else []

    def failure_note(self, output: str) -> str:
        return crispasr.failure_note(output)

    def option_problem(self, name: str, value: Option) -> str | None:
        return crispasr.option_problem(name, value)


class SplashEngine(OneModelEngine):
    """Berth runs one process per model, for chat, and always with a draft."""

    type: Literal["splash"]
    program: Annotated[tuple[str, ...], _program_of("splash")]
    options: Annotated[Options, AfterValidator(_splash_options)] = None
    """Options of Splash for every load of this engine, from its support profile."""
    overhead_gb: Annotated[float, Field(ge=0)] = 2
    """What the server takes beside `--max-memory`, which is the rest of what a load reserves."""
    prompt_cache: Annotated[PromptCache, BeforeValidator(_prompt_cache)] = "persistent"
    """What is kept of prompts on disk. A profile may only lower it."""
    prompt_cache_gb: Annotated[float, Field(ge=0.001)] = splash.PROMPT_CACHE_GB
    """The most one instance keeps there."""
    prompt_cache_daily_writes_gb: Annotated[float, Field(ge=0.001)] | None = None
    """The most one instance writes there a day. Left out, there is no limit."""

    support: ClassVar = splash.PROFILE
    blocked_options_from: ClassVar = splash.PROFILE.made_from
    known_settings: ClassVar = tuple(name for name in ALL_SETTINGS if name != "gpu_layers")
    tasks: ClassVar[tuple[Task, ...]] = ("chat",)
    parallel_is_load_setting: ClassVar[bool] = True
    model_name: ClassVar[str | None] = splash.MODEL_NAME
    default_drafting: ClassVar[bool] = True
    reads_from_disk: ClassVar[bool] = True
    chooses_context: ClassVar[bool] = True
    context_in_load: ClassVar[bool] = True
    picks_context: ClassVar[bool] = True

    @field_validator("settings")
    @classmethod
    def _drafting_is_allowed(cls, settings: list[str]) -> list[str]:
        """Listed or not: every name here drafts, and its draft is written into a saved entry."""
        return settings if "drafting" in settings else [*settings, "drafting"]

    @model_validator(mode="after")
    def _context_exists(self) -> Self:
        given = self.context_length
        if max(given.default, given.max or 0) > splash.MAX_CONTEXT:
            raise ValueError(f"context_length: Splash takes at most {splash.MAX_CONTEXT} tokens")
        return self

    @property
    def context(self) -> ContextLimits | None:
        given = self.context_length
        # A maximum that is the most that Splash takes at all limits nothing.
        return ContextLimits(given.default, None if given.max == splash.MAX_CONTEXT else given.max)

    @property
    def default_prompt_cache(self) -> PromptCache:
        return self.prompt_cache

    @property
    def started_with(self) -> Hashable:
        return self.program, self.prompt_cache_gb, self.prompt_cache_daily_writes_gb

    def stop_timeout_s(self, profile: EffectiveProfile) -> float | None:
        kept = profile.prompt_cache == "persistent"
        return splash.PERSISTENT_STOP_TIMEOUT_S if kept else None

    def failure_note(self, output: str) -> str:
        return splash.failure_note(output)

    def explain(self, reasons: list[str]) -> list[str]:
        """What it runs, beside a reason that has to do with the draft."""
        if any("draft" in reason for reason in reasons):
            return [*reasons, splash.NOTES]
        return reasons

    @property
    def listen_host(self) -> str:
        return splash.LISTEN_HOST

    def option_problem(self, name: str, value: Option) -> str | None:
        return splash.PROFILE.problem(name, value)

    def profile_problems(self, profile: EffectiveProfile) -> list[str]:
        problems = []
        if not profile.drafting:
            problems.append("drafting is off, and Splash always drafts; turn drafting on")
        asked = profile.prompt_cache or self.prompt_cache
        if PROMPT_CACHES.index(asked) > PROMPT_CACHES.index(self.prompt_cache):
            problems.append(
                f"prompt_cache is {asked}, and the engine's is {self.prompt_cache}: a profile may "
                "only lower it"
            )
        if (profile.context_length or 0) > splash.MAX_CONTEXT:
            problems.append(
                f"context_length is {profile.context_length}, and Splash takes at most "
                f"{splash.MAX_CONTEXT}"
            )
        if profile.parallel > splash.MAX_PARALLEL:
            problems.append(
                f"parallel is {profile.parallel}, and Splash takes at most {splash.MAX_PARALLEL}"
            )
        return problems

    def draft_format(self, model_format: ModelFormat) -> ModelFormat:
        """A folder, also for a GGUF model."""
        return "mlx"


class StoredOmlx(_EngineBase):
    """A multi-model engine: the service manager keeps its one instance running. Its key is not
    among the settings that Berth keeps: `berth.key_store` has it."""

    type: Literal["omlx"]
    endpoint: Annotated[str, BeforeValidator(_loopback_origin)]
    memory_pool_gb: Gigabytes | None = None
    """The part of the budget kept for this engine, whether or not it is full."""
    memory_max_gb: Gigabytes | None = None
    """In place of a pool: the most it may take of the budget it shares with the other engines."""
    start_timeout_s: Seconds = 300

    kind: ClassVar[str] = "multi-model"
    support: ClassVar = omlx_options.PROFILE
    blocked_options_from: ClassVar = omlx_options.PROFILE.made_from
    known_settings: ClassVar = tuple(
        name
        for name in ALL_SETTINGS
        if name not in ("context_length", "gpu_layers", "prompt_cache")
    )
    tasks: ClassVar[tuple[Task, ...]] = (*TEXT_TASKS, "speech", "transcription")
    context_grows: ClassVar[bool] = True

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


class OmlxEngine(StoredOmlx):
    admin_key_file: AbsolutePath | None = None
    admin_key_env: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = (
        None
    )
    """The name of an environment variable that holds the key, never the key itself."""

    @model_validator(mode="after")
    def _one_key(self) -> Self:
        if self.admin_key_file is not None and self.admin_key_env is not None:
            raise ValueError("give admin_key_file or admin_key_env, not both")
        return self


LogLevel = Literal["info", "debug"]

Engine = Annotated[
    LlamaServerEngine | MlxServeEngine | BasaltEngine | SplashEngine | CrispasrEngine | OmlxEngine,
    Field(discriminator="type"),
]


# An engine as Berth keeps it: with the name of a program in the host config, in place of the
# program. Whoever has the admin key can so start no other one.


class StoredLlamaServer(LlamaServerEngine):
    program: EngineName


class StoredMlxServe(MlxServeEngine):
    program: EngineName


class StoredBasalt(BasaltEngine):
    program: EngineName


class StoredCrispasr(CrispasrEngine):
    program: EngineName


class StoredSplash(SplashEngine):
    program: EngineName


StoredEngine = Annotated[
    StoredLlamaServer | StoredMlxServe | StoredBasalt | StoredSplash | StoredCrispasr | StoredOmlx,
    Field(discriminator="type"),
]
STORED_ENGINES: dict[str, type[_EngineBase]] = {
    "llama-server": StoredLlamaServer,
    "mlx-serve": StoredMlxServe,
    "omlx": StoredOmlx,
    "basalt": StoredBasalt,
    "splash": StoredSplash,
    "crispasr": StoredCrispasr,
}
"""By type."""


class Program(Strict):
    """A program on this host that engines may be started with, by a name."""

    type: OneModelType
    program: str

    @property
    def words(self) -> tuple[str, ...]:
        return _READ_PROGRAM[self.type](self.program)

    @model_validator(mode="after")
    def _can_be_read(self) -> Self:
        try:
            _ = self.words
        except ValueError as problem:
            raise ValueError(f"program {problem}") from None
        return self


class HostConfig(Strict):
    listen: ListenAddress = FIRST_LISTEN
    public_url: PublicUrl | None = None
    openid_connect: HostOpenIdConnect | None = None
    """Only what this file has. It is not taken over, and counts before the one that Berth keeps."""
    trusted_proxies: list[Network] = []
    hooks_listen: HooksAddress | None = None
    keys: Keys
    hold_s: Seconds = 120
    drain_after_s: Annotated[float, Field(ge=0)] = 30
    memory: Memory
    data_dir: AbsolutePath
    usage_keep_days: KeepDays = 400
    ui: bool = True
    log_level: LogLevel = "info"
    model_list: ModelList = ModelList()
    models: Models
    catalog: Catalog = Catalog()
    programs: dict[EngineName, Program] = {}
    """With those of the `engines` in this file, by the engine's name: `with_programs`."""
    custom_options_file: AbsolutePath | None = None
    engines: dict[EngineName, Engine] = {}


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
    return checked_config(with_programs(read_yaml(path)), path.name)


def read_yaml(path: Path) -> dict[str, Any]:
    """The host config's data, of which only the form is checked."""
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
    return data


def with_programs(data: dict[str, Any]) -> dict[str, Any]:
    """The host config's data, with the program of each engine there among its `programs`. So a
    host config from before Berth kept the engines goes on giving their programs. One that cannot
    be used is left out: while the engines there count, their own check says it."""
    engines, given = data.get("engines"), data.get("programs", {})
    if not isinstance(engines, dict) or not isinstance(given, dict):
        return data
    found = {}
    for name, engine in engines.items():
        if not isinstance(engine, dict) or engine.get("type") not in get_args(OneModelType):
            continue
        one = {"type": engine["type"], "program": engine.get("program")}
        try:
            _PROGRAMS.validate_python({name: one})
        except ValidationError:
            continue
        found[name] = one
    return {**data, "programs": {**found, **given}} if found else data


_PROGRAMS = TypeAdapter(dict[EngineName, Program])


def checked_config(data: dict[str, Any], file: str, kept: Container[str] = ()) -> HostConfig:
    """Raises ConfigError with every problem found. The settings in `kept` are not from this file,
    and whether they go with the others is not looked at: `conflicts` and `budget_conflicts`."""
    try:
        config = HostConfig.model_validate(data)
    except ValidationError as error:
        raise ConfigError(from_validation(file, error)) from None
    problems = [
        Problem(f"{file}: {where}", reason)
        for where, reason in conflicts(config)
        if where.partition(".")[0] not in kept
    ]
    if "engines" not in kept and not config.engines:
        problems.append(Problem(f"{file}: engines", "is required, with one engine or more"))
    if "engines" not in kept:
        # Berth keeps the name, and would then start the other one.
        problems += [
            Problem(f"{file}: programs.{name}", "is another program than that of engine " + name)
            for name, engine in config.engines.items()
            if isinstance(engine, OneModelEngine)
            and (given := config.programs.get(name)) is not None
            and (given.type != engine.type or given.words != engine.program)
        ]
    if "memory" not in kept:
        problems += [Problem(f"{file}: {where}", why) for where, why in budget_conflicts(config)]
    if problems:
        raise ConfigError(problems)
    return config


def conflicts(config: HostConfig) -> list[tuple[str, str]]:
    """Settings that are each fine and do not go together."""
    found = []
    if config.models.source == "local" and not config.models.folders:
        found.append(("models.folders", "is required with source: local"))
    if config.models.source == "catalog":
        needed = {
            "catalog.url": config.catalog.url,
            "hooks_listen": config.hooks_listen,
        }
        found += [
            (where, "is required with source: catalog")
            for where, value in needed.items()
            if value is None
        ]

    for model_format, name in config.models.default_engine.items():
        where = f"models.default_engine.{model_format}"
        engine = config.engines.get(name)
        if engine is None:
            found.append((where, f"there is no engine {name} in engines"))
        elif model_format not in engine.formats:
            found.append((where, f"engine {name} does not serve {model_format}"))
    for name, engine in config.engines.items():
        if isinstance(engine, MlxServeEngine | CrispasrEngine):
            found += [(f"engines.{name}.{at}", why) for at, why in _task_conflicts(engine)]
    return found + _port_conflicts(config)


def budget_conflicts(config: HostConfig) -> list[tuple[str, str]]:
    """What the engines are promised of the memory budget and it does not have."""
    found = []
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
    return found


_NOT_FOR: dict[Task, tuple[EngineSetting, ...]] = {
    "embeddings": ("drafting",),
    "images": ("context_length", "parallel", "drafting"),
    "video": ("context_length", "parallel", "drafting"),
    "speech": ("context_length", "parallel", "drafting"),
    "transcription": ("context_length", "parallel", "drafting"),
}
"""Settings that would do nothing on an engine for this task alone."""


def _task_conflicts(engine: MlxServeEngine | CrispasrEngine) -> list[tuple[str, str]]:
    """What the engine has and its task does not, or the other way round."""
    found = []
    # One for chat and embeddings is as one for chat.
    task = "chat" if "chat" in engine.tasks else engine.tasks[0]
    if task != "chat" and "task" not in engine.settings:
        found.append(("settings", f"must contain task: without it nothing can ask for {task}"))
    if task not in MEDIA_TASKS and engine.context_length is None:
        found.append(("context_length", f"is required for an engine for {task}"))
    if task in MEDIA_TASKS and engine.context_length is not None:
        found.append(("context_length", f"is not for an engine for {task}, which has no context"))
    if useless := [name for name in engine.settings if name in _NOT_FOR.get(task, ())]:
        found.append(("settings", f"an engine for {task} has no {' and no '.join(useless)}"))
    return found


def _port_conflicts(config: HostConfig) -> list[tuple[str, str]]:
    taken = [("listen", PortRange(config.listen.port, config.listen.port))]
    for name, engine in config.engines.items():
        if isinstance(engine, OmlxEngine):
            taken.append((f"engines.{name}.endpoint", _url_ports(engine.endpoint)))
        else:
            taken.append((f"engines.{name}.ports", engine.ports))
    # Last, so that these are what is wrong: they can be changed while Berth runs.
    if config.hooks_listen is not None:
        taken.append(
            ("hooks_listen", PortRange(config.hooks_listen.port, config.hooks_listen.port))
        )
    if config.catalog.url is not None:
        taken.append(("catalog.url", _url_ports(config.catalog.url)))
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
