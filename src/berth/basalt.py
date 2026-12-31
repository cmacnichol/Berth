"""The `basalt serve` command line, and its support profile: the options that can be set.

Names, values and defaults were read from the source of Basalt 0.25.0 (goodmai/basalt), not from a
run; what was seen in a run is in docs/design.md, "What Basalt does". Pure: nothing here starts a
process.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile, mib
from berth.versions import MadeFrom

LISTEN_HOST = "127.0.0.1"
CACHE = "prompt-cache-mb"
"""The limit of the prompt cache, which Berth counts for each load. An engine has to give one."""

_STUB_MODE = "running in stub mode"
"""How the line ends in which it says that it goes on without the model. What is before it is its
error text, which can hold a path."""

# As the first argument, each makes the program do something else. Berth gives `serve` itself.
_SUBCOMMANDS = ("serve", "chat", "app", "models", "list", "compose", "launch", "cluster", "bench")

_KEYS = "secrets do not belong in arguments, and Berth makes a key for each engine instance"
_REQUEST_TEXT = "it would write parts of requests to disk"
_TOOLS = "it lets requests or a model use tools, run code or reach other servers"
_OTHERS = "it would let other programs or computers reach the engine without Berth"
_TWO_HOSTS = "Berth counts and stops what runs on this host only"
_CLOUD = "it would send requests to another server"
_FILES = "Berth decides which files the engine loads, and counts their memory"
_DRAFTS = "drafting with Basalt is not supported"
_BERTHS = "Berth sets it"

# The options that can be set, for the engine as a whole and for a model in its
# engine profile. An option of `basalt serve` that is not here cannot be set until it is added, so
# this list and the reasons below have to be looked at again with each version of it.
PROFILE = SupportProfile(
    engine="basalt",
    made_from=MadeFrom(version="0.25.0", commit="db4d596", date="2026-12-27"),
    options=(
        SupportOption(
            CACHE,
            "whole number",
            "half of what the GPU may use beside the model, so an engine has to give it",
            "MiB that the prompt cache may take, which Berth counts for each load. 0 turns it off",
            minimum=0,
            maximum=2**30,
        ),
        SupportOption(
            "max-tokens",
            "whole number",
            "65536",
            "Longest answer: of a request that sets none, and no request gets a longer one. With "
            "parallel above 1, a low one lets more requests run at once",
            minimum=2048,
            maximum=128_000,
        ),
        SupportOption(
            "no-wired-limit",
            "flag",
            "the model's memory is kept wired while it is loaded",
            "Do not keep the model's memory wired, so macOS may take it for other programs",
        ),
    ),
    refused={
        "host": _OTHERS,
        "port": _BERTHS,
        **dict.fromkeys(("model", "model-path", "quant"), _FILES),
        **dict.fromkeys(("rest", "pin-model", "no-default-config", "no-cloud-fallback"), _BERTHS),
        "config": "a file could then set any option",
        **dict.fromkeys(("api-key", "auto-generate-key", "telemetry-key"), _KEYS),
        "max-concurrent": "use the setting parallel",
        "max-queue": "Berth lets no more requests through than the setting parallel says",
        "session-*": "Berth turns the session log off, which would keep prompts and replies",
        **dict.fromkeys(("prompt-cache-dir", "prompt-cache-disk*", "fwem*"), _REQUEST_TEXT),
        **dict.fromkeys(("mtp*", "no-mtp", "experimental-mtp*", "batch-mtp"), _DRAFTS),
        **dict.fromkeys(("speculative*", "no-speculative*", "experimental-dflash*"), _DRAFTS),
        **dict.fromkeys(("cloud*", "decision*"), _CLOUD),
        **dict.fromkeys(("mcp*", "research-tools", "enable-*", "compose*"), _TOOLS),
        **dict.fromkeys(("allow-*", "tls-*"), _OTHERS),
        **dict.fromkeys(("split-serve*", "experimental-ring*"), _TWO_HOSTS),
        **dict.fromkeys(("adapter", "default-adapter", "harness-adapter", "overlay"), _FILES),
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
        raise ValueError("must be the program alone, without a command of Basalt")
    return words


def gave_up(output: str) -> str:
    """The reason when `output`, of an engine instance that is starting, says that Basalt goes on
    without the model: it is then never ready. Else nothing. Read in the source of 0.25.0."""
    return "Basalt could not load the model" if _STUB_MODE in output else ""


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


def build_command(
    program: Sequence[str],
    *,
    port: int,
    model: Path,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
) -> list[str]:
    """The arguments that start one engine instance."""
    if profile.task != "chat":
        raise ValueError(f"Berth does not use Basalt for {profile.task}")
    command = [*program, "serve", "--rest", "--host", LISTEN_HOST, "--port", str(port)]
    # With `--pin-model` no request loads or switches a model, and the engine answers to any name.
    command += ["--model-path", str(model), "--pin-model"]
    # Without these it keeps prompts and replies on disk, reads settings from a file in its home,
    # which can also name a server to send requests to, and loads a draft it finds with the model.
    command += ["--session-log", "off", "--no-default-config", "--no-cloud-fallback", "--no-mtp"]
    command += ["--max-concurrent", str(profile.parallel)]
    options = options_of(engine_options, profile)
    return command + added_options(list(options.items()))
