"""The `llama-server` command line: the host config's template and the settings Berth fills in.

Option names were read from llama.cpp's source and server README on 2026-12-22 (commit a1798ca),
not from a run; what was then seen in a run is in docs/design.md, "What `llama-server` does".
Pure: nothing here starts a process.
"""

from collections.abc import Sequence
from pathlib import Path

from berth.command_template import check_placeholders, fill, is_loopback, option_values
from berth.profile import EffectiveProfile, Task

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
    ("--log-prompts-dir",): _REQUEST_TEXT,
}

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
    if len(limits) != 1 or not (limits[0].isascii() and limits[0].isdigit()):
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


def prompt_cache_bytes(command: Sequence[str], task: Task) -> int:
    """What the prompt cache of one engine instance may take, for a template that passes
    `check_command`. Only chat has one: see `build_command`."""
    return int(option_values(command, *_PROMPT_CACHE)[0]) * _MIB if task == "chat" else 0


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
    return arguments
