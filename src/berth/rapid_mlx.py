"""The `rapid-mlx serve` command line, and its support profile: the options that can be set.

Names, values and defaults were read from the source of Rapid-MLX 1.2.4 (raullenchai/Rapid-MLX);
what was seen in a run is in docs/design.md, "What Rapid-MLX does". Pure: nothing here starts a
process.
"""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile, mib
from berth.versions import MadeFrom

LISTEN_HOST = "127.0.0.1"
MODEL_NAME = "berth-model"
"""What the engine is told that its model is called. Without one it is the name it was started with,
which is a path for some models."""
CACHE = "cache-memory-mb"
"""The limit of the prompt cache, which Berth counts for each load. An engine for chat has to give
one."""

NOT_IN_CACHE = (
    "Rapid-MLX makes pictures only with a model in a Hugging Face cache, in "
    "models--<owner>--<name>/snapshots/<commit>"
)
_CACHED = re.compile(r"models--([A-Za-z0-9][\w.-]*?)--([A-Za-z0-9][\w.-]*)", re.ASCII)

# As the last word of a program, each makes it do something else. Berth gives `serve` itself.
_SUBCOMMANDS = ("serve", "chat", "launch", "pull", "bench", "models", "agents", "start", "share")

_KEYS = "secrets do not belong in arguments, and Berth makes a key for each engine instance"
_REQUEST_TEXT = "it would write parts of requests to disk"
_TOOLS = "it lets requests or a model use tools, run code or reach other servers"
_OTHERS = "it would let other programs or computers reach the engine without Berth"
_FILES = "Berth decides which files the engine loads, and counts their memory"
_DRAFTS = "Berth does not set how Rapid-MLX drafts; no-spec-decode turns it off"
_BERTHS = "Berth sets it"
_UNLOADS = "Berth decides when a model is loaded and unloaded"
_OTHER_TASKS = "Berth uses Rapid-MLX for chat and images only"

# The options that can be set, for the engine as a whole and for a model in its engine profile, for
# chat only. An option of `rapid-mlx serve` that is not here cannot be set until it is added, so
# this list and the reasons below have to be looked at again with each version of it.
PROFILE = SupportProfile(
    engine="rapid-mlx",
    made_from=MadeFrom(version="1.2.4", commit="22473c7", date="2026-12-28"),
    options=(
        SupportOption(
            CACHE,
            "whole number",
            "a fifth of the host's memory, so an engine for chat has to give it",
            "MiB that the prompt cache may take, which Berth counts for each load. 0 turns it off",
            minimum=0,
            maximum=2**30,
        ),
        SupportOption(
            "kv-cache-dtype",
            "choice",
            "bf16",
            "How the context is kept in memory. int8 takes half as much and int4 a quarter. Both "
            "are slower with a long context, and some models do not start with them",
            choices=("bf16", "int8", "int4"),
        ),
        SupportOption(
            "max-tokens",
            "whole number",
            "32768",
            "Longest answer of a request that sets none",
            minimum=1,
        ),
        SupportOption(
            "prefill-step-size",
            "whole number",
            "2048, or less for some models",
            "Tokens of a prompt that are read at once. More can be faster and takes more memory",
            minimum=1,
        ),
        SupportOption(
            "timeout",
            "whole number",
            "1800",
            "Seconds until the engine gives up on a request",
            minimum=1,
        ),
        SupportOption(
            "tool-call-parser",
            "choice",
            "by the model",
            "How tool calls are found in what the model writes",
            choices=(
                *("auto", "deepseek", "gemma4", "glm47", "granite", "harmony", "hermes", "kimi"),
                *("llama", "minimax", "mistral", "nemotron", "qwen", "qwen3_coder", "seed_oss"),
            ),
        ),
        SupportOption(
            "reasoning-parser",
            "choice",
            "by the model",
            "How the thinking of the model is told from its answer",
            choices=(
                *("cohere_command4", "deepseek_r1", "deepseek_v4", "gemma4", "glm4", "glm5"),
                *("harmony", "minimax", "muse", "qwen3"),
            ),
        ),
        SupportOption(
            "no-thinking",
            "flag",
            "models that can think do",
            "Do not let the model think before it answers",
        ),
        SupportOption(
            "text-only",
            "flag",
            "a model that reads pictures can be sent some",
            "Leave out the part of the model that reads pictures",
        ),
        SupportOption(
            "vision-max-pixels",
            "whole number",
            "0, what the model says",
            "Largest picture a model reads; larger ones are made smaller. 0 leaves it to the model",
            minimum=0,
            default="0",
        ),
        SupportOption(
            "no-spec-decode",
            "flag",
            "some models draft with a part of their own",
            "Do not draft",
        ),
        SupportOption(
            "default-temperature",
            "number",
            "what the model says",
            "Temperature of a request that sets none",
            minimum=0,
            maximum=2,
        ),
        SupportOption(
            "default-top-p",
            "number",
            "what the model says",
            "top_p of a request that sets none",
            minimum=0,
            maximum=1,
        ),
        SupportOption(
            "default-top-k",
            "whole number",
            "what the model says",
            "top_k of a request that sets none",
            minimum=0,
        ),
    ),
    refused={
        "host": _OTHERS,
        "port": _BERTHS,
        "listen-fd": _BERTHS,
        "served-model-name": _BERTHS,
        "max-request-bytes": _BERTHS,
        "disable-disk-caches": _BERTHS,
        "context-length": "use the setting context_length",
        "max-prompt-tokens": "use the setting context_length",
        **dict.fromkeys(("max-num-seqs", "max-concurrent-requests"), "use the setting parallel"),
        "cache-memory-percent": f"use {CACHE}, which Berth can count",
        **dict.fromkeys(("disable-prefix-cache", "enable-prefix-cache"), f"use {CACHE}"),
        "api-key": _KEYS,
        **dict.fromkeys(("allow-*", "cors-*", "trusted-hosts"), _OTHERS),
        **dict.fromkeys(("prefix-cache-disk*", "kv-disk-*", "log-file"), _REQUEST_TEXT),
        "video-output-dir": _OTHER_TASKS,
        **dict.fromkeys(("mcp*", "cua*", "enable-local-search", "local-search-dir"), _TOOLS),
        **dict.fromkeys(("adapter", "loop*", "disk-stream*", "ssd-offload"), _FILES),
        **dict.fromkeys(("image-weight-precision", "disable-model-downloads"), _FILES),
        **dict.fromkeys(("lazy-load", "idle-unload*", "resident-*"), _UNLOADS),
        **dict.fromkeys(("embedding-*", "rerank-*", "*audio*", "audio-*"), _OTHER_TASKS),
        **dict.fromkeys(("speculative-*", "spec-decode", "force-spec-decode"), _DRAFTS),
        **dict.fromkeys(("enable-dflash", "enable-ddtree", "enable-mtp", "mtp-*"), _DRAFTS),
        **dict.fromkeys(("dflash-*", "draft-model", "suffix-*", "specprefill*"), _DRAFTS),
    },
)


def read_program(text: str) -> tuple[str, ...]:
    """The program, and what goes before `serve` when another program runs it. Raise ValueError for
    anything that could be an option: those are set by name."""
    words = split_command(text)
    if not words:
        raise ValueError("is empty")
    if any(word.startswith("-") or "{" in word for word in words):
        raise ValueError(
            "must be the program alone: Berth gives the address, port, model and key itself, and "
            "other settings go in options"
        )
    if len(words) > 1 and words[-1] in _SUBCOMMANDS:
        raise ValueError("must be the program alone, without a command of Rapid-MLX")
    return words


def option_problem(name: str, value: Option) -> str | None:
    """Why this option cannot be given with this value, or None."""
    if name == CACHE and value is False:
        return "cannot be left out: give a number of MiB, or 0 for no prompt cache"
    return PROFILE.problem(name, value)


def options_of(
    engine_options: Mapping[str, Option] | None, profile: EffectiveProfile
) -> dict[str, Option]:
    """The model's come over the engine's."""
    return PROFILE.merge(engine_options, dict(profile.options))


def prompt_cache_bytes(
    engine_options: Mapping[str, Option] | None, profile: EffectiveProfile
) -> int:
    """What the prompt cache of one engine instance may take."""
    return mib(options_of(engine_options, profile).get(CACHE, 0))


def in_cache(model: Path) -> tuple[str, Path] | None:
    """The name of a model that is in a Hugging Face cache, and the folder of that cache. None for a
    model anywhere else.

    Rapid-MLX goes by the name of a model for what it knows of it: whether it makes pictures, how it
    calls tools and how it drafts. It looks a name up in the cache only, at a commit of its own
    choice for many models. With the path of a folder it takes any model for one that writes text.
    A cache has the files in `models--<owner>--<name>/snapshots/<commit>`."""
    found = _CACHED.fullmatch(model.parent.parent.name)
    if found is None or model.parent.name != "snapshots":
        return None
    return f"{found[1]}/{found[2]}", model.parent.parent.parent


def build_command(
    program: Sequence[str],
    *,
    port: int,
    model: Path,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
) -> list[str]:
    """The arguments that start one engine instance. A model in a cache is given by its name, and
    the engine has to be told of the cache: see `in_cache`."""
    if profile.task not in ("chat", "images"):
        raise ValueError(f"Berth does not use Rapid-MLX for {profile.task}")
    cached = in_cache(model)
    if profile.task == "images" and cached is None:
        raise ValueError(NOT_IN_CACHE)
    name = cached[0] if cached else str(model)
    command = [*program, "serve", name, "--host", LISTEN_HOST, "--port", str(port)]
    command += ["--served-model-name", MODEL_NAME, "--disable-model-downloads"]
    # Without this it keeps the prompt cache on disk when it stops.
    command += ["--disable-disk-caches"]
    if profile.task == "images":
        return command
    if profile.context_length is None:
        raise ValueError("Rapid-MLX needs a context length for chat")
    command += ["--context-length", str(profile.context_length)]
    options = options_of(engine_options, profile)
    if options.get(CACHE) == 0:  # which it would take for no number at all
        del options[CACHE]
        command.append("--disable-prefix-cache")
    command += added_options(list(options.items()))
    # Without this it leaves the parser unused.
    return command + (["--enable-auto-tool-choice"] if "tool-call-parser" in options else [])


def failure_note(output: str) -> str:
    if "context window" in output and "--context-length" in output:
        return "its model does not have the context length that was asked for"
    if "is not cached" in output:
        return (
            "the cache does not have the commit of this model that Rapid-MLX uses, or not all files"
        )
    return ""
