"""Engine profiles: the fixed list of settings, and which value applies to a name.

Pure: nothing here reads a file or starts anything.
"""

import re
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Task = Literal["chat", "embeddings", "rerank", "images", "video", "speech", "transcription"]

PromptCache = Literal["off", "session", "persistent"]
"""What an engine keeps of prompts on disk, from the least to the most: nothing, what it needs while
the model is loaded, or also after it has stopped."""

PROMPT_CACHES: tuple[PromptCache, ...] = get_args(PromptCache)

KeepLoaded = Literal["no", "when_possible", "always"]
"""Whether a model stays loaded without requests, from the weakest to the strongest: not for long,
unless its memory is needed, or whatever happens. A model with `always` is resident."""

_KEEP_LOADED: tuple[KeepLoaded, ...] = get_args(KeepLoaded)


def strongest(values: Iterable[KeepLoaded]) -> KeepLoaded:
    """What holds for a load that names with these values share."""
    return max(values, key=_KEEP_LOADED.index, default="no")


def weaker(one: KeepLoaded, other: KeepLoaded) -> KeepLoaded:
    return min(one, other, key=_KEEP_LOADED.index)


OLD_KEEP_LOADED = "resident"
"""What `keep_loaded` was called until 1.0.0rc3, when it was only true or false. It is still read,
and never written."""

EngineSetting = Literal[
    "task",
    "context_length",
    "parallel",
    "drafting",
    "gpu_layers",
    "idle_unload_s",
    "keep_loaded",
    "memory_gb",
    "prompt_cache",
    "options",
]
"""What an engine's `settings` list may name. `drafting` also allows `draft`."""

# Starts with a letter or digit so that it can never read as a command option, and has no
# comma because `llama-server --alias` splits its value at commas.
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$", max_length=128)]

ALL_TASKS: tuple[Task, ...] = get_args(Task)
TEXT_TASKS: tuple[Task, ...] = ("chat", "embeddings", "rerank")
MEDIA_TASKS: tuple[Task, ...] = ("images", "video", "speech", "transcription")
"""These have no context and no tokens that Berth counts, and one request at a time."""
ALL_SETTINGS: tuple[EngineSetting, ...] = get_args(EngineSetting)

MAX_PARALLEL = 256  # llama.cpp's LLAMA_MAX_SEQ

DEFAULT_TASK: Task = "chat"
DEFAULT_PARALLEL = 1
DEFAULT_IDLE_UNLOAD_S = 900


class Strict(BaseModel):
    """No unknown settings, no conversion between types, no infinite numbers."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


def _gpu_layers(value: Any) -> int | Literal["all"] | None:
    if value is None or value == "all":
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise ValueError('must be a whole number, 0 or more, or "all"')


GpuLayers = Annotated[Any, BeforeValidator(_gpu_layers)]


def _keep_loaded(value: Any) -> Any:
    """YAML reads an unquoted `no` as false. It has no such reading for the other two."""
    if value is False:
        return "no"
    if value is True:
        raise ValueError(f"true is not one of its values: {_either(_KEEP_LOADED)}")
    return value


def _either(values: Sequence[str]) -> str:
    return f"give {', '.join(values[:-1])} or {values[-1]}"


def with_keep_loaded(profile: Any) -> Any:
    """A profile as it is written, with `keep_loaded` in place of the old `resident`."""
    if not isinstance(profile, Mapping) or OLD_KEEP_LOADED not in profile:
        return profile
    rest = {name: value for name, value in profile.items() if name != OLD_KEEP_LOADED}
    old = profile[OLD_KEEP_LOADED]
    if old is None:
        return rest
    if not isinstance(old, bool):
        raise ValueError(f"{OLD_KEEP_LOADED} must be true or false. Use keep_loaded in its place")
    if rest.get("keep_loaded") is not None:
        raise ValueError(
            f"{OLD_KEEP_LOADED} and keep_loaded are the same setting: give only keep_loaded"
        )
    return {**rest, "keep_loaded": "always" if old else "no"}


_OPTION_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_LIKE_AN_OPTION = re.compile(r"-(?![0-9.])")
_MAX_OPTION_VALUE = 8192
_MAX_NUMBER = 1e18

Option = str | int | float | bool
GivenOptions = tuple[tuple[str, Option], ...]
"""By name, each with its value as it was given."""


def exactly(options: GivenOptions) -> Hashable:
    """For comparing options: to Python `1 == True`."""
    return tuple((name, type(value), value) for name, value in options)


def _options(value: Any) -> dict[str, Option] | None:
    """What holds for every engine. Which options an engine takes is up to its type.

    A value may not look like an option: after an option that takes no value the engine would read
    it as one, so `{"mlock": "--tools"}` would get past a check of the names. No message repeats a
    value."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("must be a group of options, each with its value")
    for name, given in value.items():
        if not isinstance(name, str) or not _OPTION_NAME.fullmatch(name):
            raise ValueError(
                "a name must be that of a long option, without the -- before it and with - for _, "
                "such as cache-ram"
            )
        if isinstance(given, str):
            if len(given) > _MAX_OPTION_VALUE or "\0" in given:
                raise ValueError(f"{name}: must be text of up to {_MAX_OPTION_VALUE} characters")
            if _LIKE_AN_OPTION.match(given):
                raise ValueError(f"{name}: may not start with -, unless it is a number")
        elif not isinstance(given, int | float) or not abs(given) < _MAX_NUMBER:
            raise ValueError(f"{name}: must be text, a number, true or false")
    return value or None


Options = Annotated[Any, BeforeValidator(_options)]


class EngineProfile(Strict):
    """Settings as written in a workload or a model default. None means left out."""

    task: Task | None = None
    context_length: Annotated[int, Field(ge=1)] | None = None
    parallel: Annotated[int, Field(ge=1, le=MAX_PARALLEL)] | None = None
    drafting: bool | None = None
    draft: Name | None = None
    gpu_layers: GpuLayers = None
    idle_unload_s: Annotated[int, Field(ge=1)] | None = None
    keep_loaded: Annotated[KeepLoaded, BeforeValidator(_keep_loaded)] | None = None
    """The older `resident` is taken too."""
    memory_gb: Annotated[float, Field(gt=0)] | None = None
    prompt_cache: PromptCache | None = None
    """Only for an engine that keeps a prompt cache on disk, and never more than it has."""
    options: Options = None
    """Options of the engine's own by their long name. On a command line, true gives one that takes
    no value, and false leaves out one that the model default or the engine has."""

    @model_validator(mode="before")
    @classmethod
    def _old_name(cls, data: Any) -> Any:
        return with_keep_loaded(data)


@dataclass(frozen=True)
class EffectiveProfile:
    """Every setting decided. None means the engine is not given the setting."""

    task: Task
    context_length: int | None
    parallel: int
    drafting: bool
    draft: str | None
    """The draft the profile names. Which draft is used is in the resolved model's files."""
    gpu_layers: int | Literal["all"] | None
    idle_unload_s: int
    keep_loaded: KeepLoaded
    memory_gb: float | None
    options: GivenOptions = ()
    prompt_cache: PromptCache | None = None
    """None for an engine without the setting."""

    @property
    def resident(self) -> bool:
        return self.keep_loaded == "always"


MOST_TOKENS = 2**31 - 1


@dataclass(frozen=True)
class ContextLimits:
    default: int
    max: int | None = None
    """Only for lengths that Berth chooses."""


@dataclass(frozen=True)
class Layer:
    """One place a profile can come from, with its name for messages."""

    origin: str
    profile: EngineProfile


def resolve_profile(
    layers: Sequence[Layer],
    *,
    engine: str,
    allowed: Sequence[EngineSetting],
    context: ContextLimits | None,
    tasks: Sequence[Task] = ALL_TASKS,
    option_problem: Callable[[str, Option], str | None] = lambda name, value: None,
    opposites: Sequence[Sequence[str]] = (),
    prompt_cache: PromptCache | None = None,
    drafting: bool = False,
) -> tuple[EffectiveProfile | None, list[str]]:
    """The profile that applies, taking each setting from the first layer that has it, and of
    `options` each option. `option_problem` says why the engine is not given an option. Of a group
    in `opposites`, the first layer that switches one on decides, and no layer may switch on two.
    An option that is false stays, so that it can undo one that the engine has.
    `prompt_cache` and `drafting` are the engine's, which apply when no layer has the setting.
    `prompt_cache` is None for an engine type without one, which takes `off` and nothing else.

    Returns None and the reasons when the engine cannot be given the result.
    """
    values: dict[str, Any] = {}
    origins: dict[str, str] = {}
    for layer in layers:
        for setting in EngineProfile.model_fields:
            value = getattr(layer.profile, setting)
            if value is not None and setting not in values:
                values[setting] = value
                origins[setting] = layer.origin
    # An engine without the setting has nothing to turn off. A model that moved there from Splash
    # may still say so, and a workload has to be able to undo what its model default says.
    if prompt_cache is None and values.get("prompt_cache") == "off":
        del values["prompt_cache"]

    reasons = []
    for setting in values:
        if ("drafting" if setting == "draft" else setting) not in allowed:
            reasons.append(
                f"engine {engine} does not allow the setting {setting} ({origins[setting]})"
            )
    options: dict[str, tuple[Option, str]] = {}
    decided: set[int] = set()  # the groups of opposites
    for layer in layers:
        own = layer.profile.options or {}
        skipped = {name for index in decided for name in opposites[index]}
        for index, group in enumerate(opposites):
            on = [name for name in group if own.get(name, False) is not False]
            if len(on) > 1:
                reasons.append(
                    f"options.{on[0]} and options.{on[1]} ({layer.origin}) exclude each other; "
                    "give one"
                )
            if on:
                decided.add(index)
        for name, value in own.items():
            if name not in skipped or value is False:
                options.setdefault(name, (value, layer.origin))
    given = {name: value for name, (value, _) in options.items()}
    if "options" in allowed:
        for name, value in given.items():
            if (problem := option_problem(name, value)) is not None:
                reasons.append(f"options.{name} ({options[name][1]}): {problem}")
    task = values.get("task", DEFAULT_TASK)
    if task not in tasks:
        origin = origins.get("task", "the default")
        reasons.append(
            f"engine {engine} cannot serve the task {task} ({origin}), only {' and '.join(tasks)}"
        )
    length = values.get("context_length")
    if length is not None and length > MOST_TOKENS:
        reasons.append(
            f"context_length {length} ({origins['context_length']}) is above {MOST_TOKENS}, the "
            "most that an engine can be given"
        )
    if reasons:
        return None, reasons

    if length is None and context is not None:
        length = context.default
    return (
        EffectiveProfile(
            task=task,
            context_length=length,
            parallel=values.get("parallel", DEFAULT_PARALLEL),
            drafting=values.get("drafting", drafting),
            draft=values.get("draft"),
            gpu_layers=values.get("gpu_layers"),
            idle_unload_s=values.get("idle_unload_s", DEFAULT_IDLE_UNLOAD_S),
            keep_loaded=values.get("keep_loaded", "no"),
            memory_gb=values.get("memory_gb"),
            options=tuple(sorted(given.items(), key=lambda one: one[0])),
            prompt_cache=values.get("prompt_cache", prompt_cache),
        ),
        [],
    )
