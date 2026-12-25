"""The `mlx-serve` command line: the host config's template and what Berth adds to it.

Option names were read from the source and docs/cli.md of mlx-serve 26.12.6 on 2026-12-23, not from
a run; what was seen in a run is in docs/design.md, "What `mlx-serve` does". Pure: nothing here
starts a process.
"""

import re
from collections.abc import Sequence
from pathlib import Path

from berth.command_template import (
    added_options,
    check_placeholders,
    fill,
    is_loopback,
    option_values,
    placeholders,
    why_blocked,
)
from berth.profile import EffectiveProfile, Option, Task
from berth.versions import MadeFrom

PLACEHOLDERS = ("port", "model")
CONTEXT = "context_length"
"""A placeholder that a template must have, except one for images, which may not."""

# These are found by exact name, and the value of one is always the next argument.
_NOT_AN_OPTION = re.compile(r"--[^=]*[=_]")
# As the first argument, each makes the program do something else than serve one model.
_SUBCOMMANDS = ("run", "pull", "list", "serve", "launch", "plugin", "worker", "dist-probe")

_KEYS = "secrets do not belong in arguments, and Berth sends this engine no key"
_REQUEST_TEXT = "it would write parts of requests to disk"
_OTHERS = "it would let other programs or computers reach the engine without Berth"
_TWO_HOSTS = "Berth counts and stops what runs on this host only"
_ADAPTERS = "the model would not answer as the one that is registered"
_DRAFTS = "Berth decides about drafts, and counts their memory"
# Each option, and why the template may not contain it.
_REFUSED = {
    ("--api-key", "--api-key-env", "--api-key-file", "--api-key-strict"): _KEYS,
    ("--ablation-profiles", "--ablation-key-file"): _KEYS,
    ("--recall", "--recall-shared", "--recall-read-only", "--recall-dir", "--recall-gib"): (
        _REQUEST_TEXT
    ),
    ("--cache-transfer", "--cache-transfer-key-file"): _OTHERS,
    ("--lan-share", "--lan-discover", "--lan-name"): _OTHERS,
    (
        "--dist",
        "--dist-model",
        "--dist-coordinator",
        "--dist-device",
        "--dist-split",
        "--dist-size",
        "--dist-join-timeout",
    ): _TWO_HOSTS,
    ("--lora", "--lora-module", "--glp", "--glp-alpha"): _ADAPTERS,
    ("--drafter", "--no-drafter"): _DRAFTS,
    ("--model-dir",): "an engine instance serves one model",
    ("--idle-evict-secs",): "Berth decides when a model is unloaded",
    ("--strict-model-ids",): "the engine would refuse the names Berth gives its models",
}

# What an engine profile may not give in `options`. Anything else goes to the engine, also what a
# later mlx-serve adds, so this list has to be looked at again with each version. It was made from
# the options in src/main.zig. Unlike the template, a profile may give an adapter, and options that
# write parts of requests to disk.
BLOCKED_FROM = MadeFrom(commit="9b6e8e1", date="2026-12-23")
_BLOCKED = {
    "host": _OTHERS,
    "port": "Berth sets it",
    **dict.fromkeys(("ctx-size", "embedding-max-length"), "use the setting context_length"),
    **dict.fromkeys(("drafter", "no-drafter"), "use the setting drafting"),
    "log-file": "it could overwrite any file of the account Berth runs as",
    "idle-evict-secs": "Berth decides when a model is unloaded",
    "strict-model-ids": "the engine would refuse the names Berth gives its models",
}
_BLOCKED_BEGINNINGS = {
    "api-key": _KEYS,
    "ablation-": _KEYS,
    "cache-transfer": _OTHERS,
    "lan-": _OTHERS,
    "dist": _TWO_HOSTS,
    "model": "Berth decides which files the engine loads",
}


def check_command(command: Sequence[str]) -> None:
    """Raise ValueError when Berth could not use this template safely. What depends on the task is
    in `check_task`."""
    used = placeholders(command)
    if "total_context" in used or "parallel" in used:
        raise ValueError(
            "must not contain {total_context} or {parallel}: mlx-serve takes the context length "
            "of one request, {context_length}, and Berth itself limits the parallel requests"
        )
    check_placeholders(command, PLACEHOLDERS, (CONTEXT,))
    if len(command) > 1 and command[1] in _SUBCOMMANDS:
        raise ValueError("must have options after the program, not a command of mlx-serve")
    if any(_NOT_AN_OPTION.match(part) for part in command):
        raise ValueError("must give each option as --name value: mlx-serve knows no other form")

    hosts = option_values(command, "--host")
    # It takes no IPv6 address.
    if not hosts or not all(is_loopback(host) and ":" not in host for host in hosts):
        raise ValueError(
            "must contain --host with a loopback IPv4 address, such as 127.0.0.1: otherwise "
            "mlx-serve listens on every address"
        )
    logs = option_values(command, "--log-file")
    if not logs or not all(value in ("off", "none") for value in logs):
        raise ValueError("must contain --log-file off: otherwise mlx-serve writes a log file")
    if "debug" in option_values(command, "--log-level"):
        raise ValueError("must not contain --log-level debug: it would write answers to its output")
    if any(value not in ("0", "off") for value in option_values(command, "--prefix-cache-disk")):
        raise ValueError(f"must not turn on --prefix-cache-disk: {_REQUEST_TEXT}")
    for names, reason in _REFUSED.items():
        for name in names:
            if name in command:
                raise ValueError(f"must not contain {name}: {reason}")


def check_task(command: Sequence[str], task: Task) -> None:
    """Raise ValueError when a template that passes `check_command` is not one for this task."""
    given = CONTEXT in placeholders(command)
    if task == "images" and given:
        raise ValueError("must not contain {context_length}: a load for images has no context")
    if task != "images" and not given:
        raise ValueError("must contain {context_length}")


def option_problem(name: str, value: Option) -> str | None:
    """Why a profile may not give the engine this option, or None."""
    return why_blocked(name, _BLOCKED, _BLOCKED_BEGINNINGS)


def listen_host(command: Sequence[str]) -> str:
    """The loopback address an engine instance listens on."""
    return option_values(command, "--host")[-1]


def build_command(
    command: Sequence[str],
    *,
    port: int,
    model: Path,
    draft: Path | None,
    profile: EffectiveProfile,
) -> list[str]:
    """The arguments that start one engine instance."""
    if profile.task == "rerank":
        raise ValueError("mlx-serve has no rerank")
    values = {"port": str(port), "model": str(model)}
    if profile.task != "images":
        if profile.context_length is None:
            raise ValueError(f"mlx-serve needs a context length for {profile.task}")
        values[CONTEXT] = str(profile.context_length)
    # Without the first, some drafts inside the model's folder are loaded, which nobody has asked
    # for. It overrides --drafter, so only one of them is given.
    own = ["--no-drafter"] if draft is None else ["--drafter", str(draft)]
    # Without the last, the engine does not say which requests it is working on.
    own += ["--no-plugins", "--metrics"]
    if profile.task == "embeddings":
        # The context length in the template is no limit for these.
        own += ["--embedding-max-length", values[CONTEXT]]
    return [*fill(command, values), *own, *added_options(profile.options)]
