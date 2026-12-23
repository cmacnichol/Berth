"""The `llama-server` command line: the host config's template and the settings Berth fills in.

Option names were read from llama.cpp's source and server README on 2026-12-22 (commit a1798ca),
not from a run; what was then seen in a run is in docs/design.md, "What `llama-server` does".
Pure: nothing here starts a process.
"""

import ipaddress
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from berth.profile import EffectiveProfile

PLACEHOLDERS = ("port", "model", "alias", "total_context", "parallel")

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")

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


def split_command(text: str) -> tuple[str, ...]:
    """Split a command template into arguments. No shell is involved.

    Quotes group words. A backslash is an ordinary character, so Windows paths work.
    """
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        return tuple(lexer)
    except ValueError:
        raise ValueError("has a quote that is not closed") from None


def check_command(command: Sequence[str]) -> None:
    """Raise ValueError when Berth could not use this template safely."""
    if not command:
        raise ValueError("is empty")
    if _PLACEHOLDER.search(command[0]):
        raise ValueError("must start with the program, not a placeholder")
    used = [name for part in command for name in _PLACEHOLDER.findall(part)]
    known = ", ".join(f"{{{name}}}" for name in PLACEHOLDERS)
    if any(name not in PLACEHOLDERS for name in used):
        raise ValueError(f"has an unknown placeholder; the known ones are {known}")
    missing = [f"{{{name}}}" for name in PLACEHOLDERS if name not in used]
    if missing:
        raise ValueError(f"must contain {', '.join(missing)}")

    if _option_values(command, "--fit", "-fit") != ["off"]:
        raise ValueError(
            "must contain --fit off once: otherwise llama-server changes unset options to fit "
            "the memory it finds"
        )
    if not all(_is_loopback(host) for host in _option_values(command, "--host")):
        raise ValueError("must give --host a loopback address, such as 127.0.0.1")
    for names, reason in _REFUSED.items():
        if _option_values(command, *names):
            raise ValueError(f"must not contain {names[0]}: {reason}")


def listen_host(command: Sequence[str]) -> str:
    """The loopback address an engine instance listens on."""
    return (_option_values(command, "--host") or ["127.0.0.1"])[-1]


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

    Values are put into arguments that are already split, so no value can add an argument.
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
    arguments = [_PLACEHOLDER.sub(lambda found: values[found[1]], part) for part in command]
    arguments += _TASK_OPTIONS[profile.task]
    if profile.task != "chat":
        # These tasks read one input in a single physical batch, so it must hold a whole request.
        # llama-server lowers --ubatch-size to --batch-size, which is 2048 unless given.
        batch = str(profile.context_length)
        arguments += ["--batch-size", batch, "--ubatch-size", batch]
    if profile.gpu_layers is not None:
        arguments += ["--n-gpu-layers", str(profile.gpu_layers)]
    if projector is not None:
        arguments += ["--mmproj", str(projector)]
    if draft is not None:
        arguments += ["--model-draft", str(draft)]
        if simple_draft:
            arguments += ["--spec-type", "draft-simple"]
    return arguments


def _option_values(command: Sequence[str], *names: str) -> list[str]:
    """The values given to an option, in either form: `--name value` or `--name=value`.

    `llama-server` reads `_` as `-` in the name of a long option.
    """
    values = []
    for index, part in enumerate(command):
        name, equals, value = part.partition("=")
        if name.startswith("--"):
            name = name.replace("_", "-")
        if name in names:
            if not equals:
                value = command[index + 1] if index + 1 < len(command) else ""
            values.append(value)
    return values


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"
