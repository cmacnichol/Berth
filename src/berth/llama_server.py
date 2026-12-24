"""The `llama-server` command line: the host config's template and the settings Berth fills in.

Option names were read from llama.cpp's source and server README on 2026-12-22 (commit a1798ca),
not from a run; what was then seen in a run is in docs/design.md, "What `llama-server` does".
Pure: nothing here starts a process.
"""

from collections.abc import Sequence
from pathlib import Path

from berth.command_template import check_placeholders, fill, is_loopback, option_values
from berth.profile import EffectiveProfile

PLACEHOLDERS = ("port", "model", "alias", "total_context", "parallel")

_KEYS = "secrets do not belong in arguments, and the engine would refuse Berth's requests"
_REQUEST_TEXT = "it would write parts of requests to disk"
_DRAFTS = "the drafting setting of a profile decides about drafts"
# The spellings of each option, and why the template may not contain it.
_REFUSED = {
    ("--api-key",): _KEYS,
    ("--api-key-file",): _KEYS,
    ("--kv-unified", "-kvu"): "the context would not be split between the parallel requests",
    ("--no-slots",): "Berth asks the engine which requests are running",
    ("--model-draft", "-md", "--spec-draft-model"): _DRAFTS,
    ("--hf-repo-draft", "-hfd", "-hfrd", "--spec-draft-hf"): _DRAFTS,
    ("--spec-type",): _DRAFTS,
    ("--spec-default",): _DRAFTS,
    ("--log-file",): _REQUEST_TEXT,
}

# What an engine profile may not give in `options`, beside the long names in `_REFUSED`. Anything
# else goes to the engine, also what a later llama-server adds, so this list has to be looked at
# again with each version. It was made from the options in common/arg.cpp on 2026-12-23 (commit
# 1d113fe07).
_COMMANDS = "it lets a model run commands or use tools on this host"
_OTHERS = "it would let others reach the engine, or files and addresses behind it, without Berth"
_FILES = "Berth decides which files the engine loads"
_BERTHS = "Berth sets it, or relies on the engine's own value"
_OVERWRITES = "it could overwrite any file of the account Berth runs as"
_BLOCKED = {
    **{
        name.removeprefix("--"): reason
        for names, reason in _REFUSED.items()
        for name in names
        if name.startswith("--")
    },
    **dict.fromkeys(("agent", "allow-unauthenticated-tools"), _COMMANDS),
    "video-ffmpeg-dir": "it chooses a program that the engine runs",
    **dict.fromkeys(("host", "path", "service-sock"), _OTHERS),
    **dict.fromkeys(("docker-repo", "ple", "shard"), _FILES),
    **dict.fromkeys(("mmproj", "mmproj-url", "mmproj-auto"), _FILES),
    **dict.fromkeys(("no-mmproj", "no-mmproj-auto"), _FILES),
    **dict.fromkeys(("alias", "port", "reuse-port", "api-prefix"), _BERTHS),
    **dict.fromkeys(("log-file", "lookup-cache-dynamic"), _OVERWRITES),
    "ctx-size": "use the setting context_length",
    "parallel": "use the setting parallel",
    "gpu-layers": "use the setting gpu_layers",
    "n-gpu-layers": "use the setting gpu_layers",
    **dict.fromkeys(("embedding", "embeddings", "rerank", "reranking"), "use the setting task"),
    "sleep-idle-seconds": "Berth decides when a model is unloaded",
}
_BLOCKED_BEGINNINGS = {
    "tools": _COMMANDS,
    "mcp-": _COMMANDS,
    "ui-mcp-": _COMMANDS,
    "webui-mcp-": _COMMANDS,
    "connect": _OTHERS,
    "cors-": _OTHERS,
    "media-": _OTHERS,
    "rpc": _OTHERS,
    "ssl-": _BERTHS,
    "fit": _BERTHS,
    "kv-unified": _BERTHS,
    "model": _FILES,  # models-dir and the like too
    "hf-": _FILES,
    "fim-qwen-": _FILES,
}
# --gpt-oss-20b-default and the like: each loads a model of its own on a port of its own.
_BLOCKED_END = "-default"

_TASK_OPTIONS = {"chat": (), "embeddings": ("--embeddings",), "rerank": ("--rerank",)}
_PROMPT_CACHE = ("--cache-ram", "-cram")
_MIB = 1024 * 1024


def check_command(command: Sequence[str]) -> None:
    """Raise ValueError when Berth could not use this template safely."""
    check_placeholders(command, PLACEHOLDERS)
    if option_values(command, "--fit", "-fit") != ["off"]:
        raise ValueError(
            "must contain --fit off once: otherwise llama-server changes unset options to fit "
            "the memory it finds"
        )
    limits = option_values(command, *_PROMPT_CACHE)
    if len(limits) != 1 or not _is_whole(limits[0]):
        raise ValueError(
            "must contain --cache-ram once, with the MiB that the prompt cache of one engine "
            "instance may take, or 0 for none: Berth counts it for each chat load, and without it "
            "llama-server takes up to 8192"
        )
    if not all(is_loopback(host) for host in option_values(command, "--host")):
        raise ValueError("must give --host a loopback address, such as 127.0.0.1")
    for names, reason in _REFUSED.items():
        if option_values(command, *names):
            raise ValueError(f"must not contain {names[0]}: {reason}")


def _is_whole(text: str | None) -> bool:
    return text is not None and text.isascii() and text.isdigit()


def option_problem(name: str, text: str | None) -> str | None:
    """Why a profile may not give the engine this option, or None. `text` is its argument."""
    if name == "cache-ram":
        whole = _is_whole(text)
        return None if whole else "must be a whole number of MiB, 0 or more: Berth counts it"
    if (reason := _BLOCKED.get(name)) is not None:
        return f"is not allowed: {reason}"
    for beginning, reason in _BLOCKED_BEGINNINGS.items():
        if name.startswith(beginning):
            return f"is not allowed: {reason}"
    return f"is not allowed: {_FILES}" if name.endswith(_BLOCKED_END) else None


def prompt_cache_bytes(command: Sequence[str], profile: EffectiveProfile) -> int:
    """What the prompt cache of one engine instance may take: the profile's limit, else that of the
    template, which has to pass `check_command`. Only chat has one: see `build_command`."""
    if profile.task != "chat":
        return 0
    limit = dict(profile.options).get("cache-ram") or option_values(command, *_PROMPT_CACHE)[0]
    return int(limit) * _MIB


def listen_host(command: Sequence[str]) -> str:
    """The loopback address an engine instance listens on."""
    return (option_values(command, "--host") or ["127.0.0.1"])[-1]


def build_command(
    command: Sequence[str],
    *,
    port: int,
    alias: str,
    model: Path,
    projector: Path | None,
    draft: Path | None,
    profile: EffectiveProfile,
    simple_draft: bool = False,
) -> list[str]:
    """The arguments that start one engine instance.

    `simple_draft` is for a draft that is an ordinary smaller model. The engine finds out by itself
    only about the kinds made for one model (MTP and DFlash), and else does not use the draft.
    """
    if profile.context_length is None:
        raise ValueError("llama-server needs a context length")
    values = {
        "port": str(port),
        "model": str(model),
        "alias": alias,
        # llama-server divides --ctx-size evenly among its --parallel slots.
        "total_context": str(profile.context_length * profile.parallel),
        "parallel": str(profile.parallel),
    }
    arguments = fill(command, values)
    arguments += _TASK_OPTIONS[profile.task]
    if profile.task != "chat":
        # These tasks read one input in a single physical batch, so it must hold a whole request.
        # llama-server lowers --ubatch-size to --batch-size, which is 2048 unless given.
        batch = str(profile.context_length)
        arguments += ["--batch-size", batch, "--ubatch-size", batch]
        # They never read the prompt cache, but fill it before llama.cpp's commit 2639a3b4e
        # (2026-10-15). The last value given counts.
        arguments += ["--cache-ram", "0"]
    if profile.gpu_layers is not None:
        arguments += ["--n-gpu-layers", str(profile.gpu_layers)]
    if projector is not None:
        arguments += ["--mmproj", str(projector)]
    if draft is not None:
        arguments += ["--model-draft", str(draft)]
        if simple_draft:
            arguments += ["--spec-type", "draft-simple"]
    # Last, so that they override the template's. No value of one is read as another option: see
    # `berth.profile`.
    for name, text in profile.options:
        if name != "cache-ram" or profile.task == "chat":
            arguments += [f"--{name}"] if text is None else [f"--{name}", text]
    return arguments
