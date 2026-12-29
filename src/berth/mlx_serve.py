"""The `mlx-serve` command line, and its support profile: the options that can be set.

Names, values and defaults were read from the source and docs/cli.md of mlx-serve 26.12.6, not from
a run; what was seen in a run is in docs/design.md, "What `mlx-serve` does". Pure: nothing here
starts a process.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import MEDIA_TASKS, EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile
from berth.versions import MadeFrom

KEY_VARIABLE = "BERTH_ENGINE_KEY"
"""Has the key of an engine instance. A name that `mlx-serve` itself does not know."""
LISTEN_HOST = "127.0.0.1"
"""Berth gives it: without one, `mlx-serve` listens on every address."""

# As the first argument, each makes the program do something else than serve one model.
_SUBCOMMANDS = ("run", "pull", "list", "serve", "launch", "plugin", "worker", "dist-probe")

_KEYS = "secrets do not belong in arguments: Berth gives each engine instance a key"
_REQUEST_TEXT = "it would write parts of requests to disk"
_OTHERS = "it would let other programs or computers reach the engine without Berth"
_TWO_HOSTS = "Berth counts and stops what runs on this host only"
_ADAPTERS = "the model would not answer as the one that is registered"

# The options that can be set, for the engine as a whole and for a model in its
# engine profile. An option of mlx-serve that is not here cannot be set until it is added, so this
# list and the reasons below have to be looked at again with each version of it.
PROFILE = SupportProfile(
    engine="mlx-serve",
    made_from=MadeFrom(commit="9b6e8e1", date="2026-12-27"),
    options=(
        SupportOption(
            "log-level",
            "choice",
            "info, which writes the beginning of each prompt to the output",
            "How much the engine writes. debug is not offered: it writes answers",
            choices=("error", "warn", "info"),
        ),
        SupportOption(
            "prefix-cache-mem",
            "size",
            "2GB, or more on some kinds of model",
            "Memory for the prefix cache. KB, MB and GB count in powers of 1024, a bare number "
            "is GB",
        ),
        SupportOption(
            "prefix-cache-entries",
            "whole number",
            "32",
            "Entries in the prefix cache. 0 turns reuse off",
            minimum=0,
        ),
        SupportOption(
            "kv-quant",
            "choice",
            "off",
            "Quantize the KV cache to this many bits",
            choices=("off", "4", "8"),
        ),
        SupportOption(
            "prefill-chunk",
            "whole number",
            "8192",
            "Tokens of a prompt processed at once. Lower takes less memory at the peak",
            minimum=1,
        ),
        SupportOption(
            "no-mtp",
            "flag",
            "drafts",
            "Do not draft with the model's own MTP head, when it has one",
        ),
        SupportOption("no-pld", "flag", "drafts", "Do not draft from repeated text of the prompt"),
        SupportOption(
            "no-vision", "flag", "reads pictures", "Do not load the part that reads pictures"
        ),
        SupportOption(
            "max-tokens",
            "whole number",
            "what is left of the context window, or 4096 when that is not known",
            "Longest answer of a request that sets none",
            minimum=1,
        ),
        SupportOption(
            "temp",
            "number",
            "the model's own, else 1",
            "Temperature of a request that sets none",
            minimum=0,
            maximum=2,
        ),
        SupportOption(
            "reasoning-budget",
            "whole number",
            "-1, no limit",
            "Tokens a model may think for. 0 turns thinking off",
            minimum=-1,
        ),
        SupportOption(
            "no-w8a8",
            "flag",
            "w8a8 on an M5 with 64 GB or more",
            "For image and video models: keep the weights as they are in the files",
        ),
        SupportOption(
            "w8a8",
            "flag",
            "on an M5 with 64 GB or more",
            "For image and video models: the faster way that changes pictures a little and can "
            "take more memory",
        ),
    ),
    refused={
        "host": _OTHERS,
        "port": "Berth sets it",
        "ctx-size": "use the setting context_length",
        "embedding-max-length": "use the setting context_length",
        "drafter": "use the setting drafting",
        "no-drafter": "use the setting drafting",
        "log-file": "Berth turns the log file off",
        "idle-evict-secs": "Berth decides when a model is unloaded",
        "strict-model-ids": "the engine would refuse the names Berth gives its models",
        "model*": "Berth decides which files the engine loads",
        "api-key*": _KEYS,
        "ablation-*": _KEYS,
        "cache-transfer*": _OTHERS,
        "lan-*": _OTHERS,
        "dist*": _TWO_HOSTS,
        "prefix-cache-disk": _REQUEST_TEXT,
        "recall*": _REQUEST_TEXT,
        "lora*": _ADAPTERS,
        "glp*": _ADAPTERS,
    },
    opposites=(("w8a8", "no-w8a8"),),
)


def read_program(text: str) -> tuple[str, ...]:
    """The program, and what goes before its options when another program runs it. Raise ValueError
    for anything that could be an option: those are set by name."""
    words = split_command(text)
    if not words:
        raise ValueError("is empty")
    if any(word.startswith("-") or "{" in word for word in words):
        raise ValueError(
            "must be the program alone: Berth gives the address, port and model itself, and "
            "other settings go in options"
        )
    if len(words) > 1 and words[1] in _SUBCOMMANDS:
        raise ValueError("must be the program alone, without a command of mlx-serve")
    return words


def build_command(
    program: Sequence[str],
    *,
    port: int,
    model: Path,
    draft: Path | None,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
) -> list[str]:
    """The arguments that start one engine instance."""
    if profile.task == "rerank":
        raise ValueError("mlx-serve has no rerank")
    command = [*program, "--host", LISTEN_HOST, "--port", str(port), "--model", str(model)]
    if profile.task not in MEDIA_TASKS:
        if profile.context_length is None:
            raise ValueError(f"mlx-serve needs a context length for {profile.task}")
        command += ["--ctx-size", str(profile.context_length)]
    command += ["--log-file", "off"]
    # Without the second, every program on this host could use the engine without the key.
    command += ["--api-key-env", KEY_VARIABLE, "--api-key-strict"]
    # Without the first, some drafts inside the model's folder are loaded, which nobody has asked
    # for. It overrides --drafter, so only one of them is given.
    command += ["--no-drafter"] if draft is None else ["--drafter", str(draft)]
    # Without the last, the engine does not say which requests it is working on.
    command += ["--no-plugins", "--metrics"]
    if profile.task == "embeddings":
        # --ctx-size is no limit for these.
        command += ["--embedding-max-length", str(profile.context_length)]
    # The model's come over the engine's, and false leaves one out.
    given = PROFILE.merge(engine_options, dict(profile.options))
    return [*command, *added_options(list(given.items()))]
