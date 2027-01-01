"""The `llama-server` command line, and its support profile: the options that can be set.

Names, values and defaults were read from common/arg.cpp, common/common.h and the server README of
llama.cpp at commit 96585a55b, not from a run; what was seen in a run is in docs/design.md, "What
`llama-server` does". Pure: nothing here starts a process.
"""

import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile, mib
from berth.versions import MadeFrom

LISTEN_HOST = "127.0.0.1"
"""Berth gives it, though it is also the engine's default."""

DEFAULT_CACHE_RAM_MIB = 2048
"""The prompt cache of one engine instance for a chat load when nobody gives `cache-ram`. Berth
always gives the engine a limit, because its own is 8192 MiB."""

_KEYS = "secrets do not belong in arguments, and the engine would refuse Berth's requests"
_REQUEST_TEXT = "it would write parts of requests to disk"
_COMMANDS = "it lets a model run commands or use tools on this host"
_OTHERS = "it would let others reach the engine, or files and addresses behind it, without Berth"
_FILES = "Berth decides which files the engine loads"
_BERTHS = "Berth sets it, or relies on the engine's own value"
_OVERWRITES = "it could overwrite any file of the account Berth runs as"
_DRAFTS = "use the setting drafting"
_ADAPTERS = "the model would not answer as the one that is registered"
_UNCHECKED = "it takes free text or a file, which Berth cannot check"
_LOAD_MODE = "llama-server no longer has it: use load-mode"

_CACHE_TYPES = ("f32", "f16", "bf16", "f8_e4m3", "q8_0", "q4_0", "q4_1", "iq4_nl", "q5_0", "q5_1")


def _flag(name: str, when_left_out: str, help: str) -> SupportOption:
    return SupportOption(name, "flag", when_left_out, help)


def _whole(
    name: str,
    when_left_out: str,
    help: str,
    minimum: float,
    maximum: float | None = None,
    default: str = "",
) -> SupportOption:
    return SupportOption(
        name,
        "whole number",
        when_left_out,
        help,
        minimum=minimum,
        maximum=maximum,
        default=default,
    )


def _number(
    name: str, when_left_out: str, help: str, minimum: float, maximum: float | None = None
) -> SupportOption:
    return SupportOption(name, "number", when_left_out, help, minimum=minimum, maximum=maximum)


def _choice(name: str, when_left_out: str, help: str, *choices: str) -> SupportOption:
    return SupportOption(name, "choice", when_left_out, help, choices=choices)


# The options that can be set, for the engine as a whole and for a model in its
# engine profile. An option of llama-server that is not here cannot be set until it is added, so
# this list and the reasons below have to be looked at again with each version of it.
PROFILE = SupportProfile(
    engine="llama-server",
    made_from=MadeFrom(commit="96585a55b", date="2026-12-27"),
    options=(
        # Memory and the cache of prompts
        _whole(
            "cache-ram",
            f"{DEFAULT_CACHE_RAM_MIB}, which Berth gives",
            "MiB the prompt cache of one engine instance may take, or 0 for none. Berth adds it "
            "to the size of each chat load",
            0,
            default=str(DEFAULT_CACHE_RAM_MIB),
        ),
        _flag("no-cache-idle-slots", "saved", "Do not copy idle slots to the prompt cache"),
        _flag("no-cache-prompt", "reused", "Do not reuse the prompt of an earlier request"),
        _whole("cache-reuse", "0", "Smallest chunk reused from the cache by shifting it", 0),
        _whole("ctx-checkpoints", "32", "Context checkpoints kept for each slot at most", 0),
        _whole("checkpoint-min-step", "8192", "Tokens between checkpoints at least", 0),
        _flag("swa-full", "off", "Full-size cache for models with a sliding window"),
        _choice("cache-type-k", "f16", "Data type of the K cache", *_CACHE_TYPES),
        _choice("cache-type-v", "f16", "Data type of the V cache", *_CACHE_TYPES),
        _flag("no-kv-offload", "on the GPU", "Keep the KV cache off the GPU"),
        _choice(
            "load-mode",
            "auto",
            "How the model file is read. mlock keeps the model in memory",
            "auto",
            "none",
            "mmap",
            "mlock",
            "mmap+mlock",
            "dio",
        ),
        _flag("no-repack", "repacked", "Do not repack the weights in memory"),
        # Speed
        _whole("threads", "chosen by the engine", "CPU threads while generating", 1),
        _whole("threads-batch", "as threads", "CPU threads while reading a prompt", 1),
        _whole(
            "batch-size",
            "2048; for embeddings and rerank the context length",
            "Tokens in one logical batch",
            1,
        ),
        _whole(
            "ubatch-size",
            "512; for embeddings and rerank the context length",
            "Tokens in one physical batch",
            1,
        ),
        _choice("flash-attn", "auto", "Flash Attention", "on", "off", "auto"),
        _flag("no-warmup", "warms up", "No empty run after loading"),
        _flag("no-op-offload", "offloaded", "Keep host tensor operations off the GPU"),
        _choice(
            "split-mode",
            "layer",
            "How the model is split over several GPUs",
            "none",
            "layer",
            "row",
            "tensor",
        ),
        _whole("main-gpu", "0", "The GPU for split-mode none or row", 0),
        _flag("cpu-moe", "off", "Keep the expert weights of a mixture of experts on the CPU"),
        _whole("n-cpu-moe", "0", "Layers whose expert weights stay on the CPU", 0, 1000),
        # Vision
        _flag("no-mmproj-offload", "on the GPU", "Keep the vision projector off the GPU"),
        _whole("image-min-tokens", "the model's own", "Tokens a picture takes at least", 1),
        _whole("image-max-tokens", "the model's own", "Tokens a picture takes at most", 1),
        # Drafting
        _whole("spec-draft-n-max", "3", "Tokens drafted at once at most", 0),
        _whole("spec-draft-n-min", "0", "Tokens a draft needs at least to be used", 0),
        _number("spec-draft-p-min", "0", "Least probability of a drafted token", 0, 1),
        # Serving
        _flag("no-webui", "served", "Do not serve the engine's own web page"),
        _whole(
            "sse-ping-interval",
            "30",
            "Seconds between pings on a silent stream, or -1 for none",
            -1,
        ),
        _number("slot-prompt-similarity", "0.1", "How alike a prompt picks a slot", 0, 1),
        _flag("context-shift", "off", "Drop old tokens when the context is full"),
        # Chat and reasoning
        _flag("no-jinja", "used", "Do not use the Jinja template engine for chat"),
        _choice("reasoning", "auto", "Thinking, as the chat template has it", "on", "off", "auto"),
        _choice(
            "reasoning-format",
            "auto",
            "Where the thoughts of an answer are put",
            "none",
            "auto",
            "deepseek",
            "deepseek-legacy",
        ),
        _choice(
            "reasoning-effort",
            "default",
            "Reasoning effort given to the chat template",
            "default",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ),
        _whole("reasoning-budget", "-1, no limit", "Tokens of thinking. 0 ends it at once", -1),
        SupportOption(
            "chat-template-kwargs", "JSON object", "none", "Further values for the chat template"
        ),
        _flag(
            "no-reasoning-preserve",
            "kept",
            "Do not keep earlier thinking in the history, only that of the last answer",
        ),
        # What applies to a request that does not say
        _whole("predict", "-1, no limit", "Longest answer in tokens", -1),
        _number("temp", "the model's own, else 0.8", "Temperature", 0),
        _whole("top-k", "the model's own, else 40", "Top-k sampling, 0 for off", 0),
        _number("top-p", "the model's own, else 0.95", "Top-p sampling, 1 for off", 0, 1),
        _number("min-p", "the model's own, else 0.05", "Min-p sampling, 0 for off", 0, 1),
        _number(
            "repeat-penalty", "the model's own, else 1 (off)", "Penalty for repeated tokens", 0.01
        ),
        _number("presence-penalty", "0, off", "Presence penalty", -2, 2),
        _number("frequency-penalty", "0, off", "Frequency penalty", -2, 2),
        _whole(
            "repeat-last-n",
            "the model's own, else 64",
            "Tokens the penalties look back over, 0 for off",
            0,
        ),
        _whole("seed", "-1, random", "Seed of the random numbers", -1, 4_294_967_295),
        _choice(
            "pooling",
            "the model's own",
            "Pooling of embeddings",
            "none",
            "mean",
            "cls",
            "last",
            "rank",
        ),
    ),
    # Every option that was blocked before, with its reason, and the others worth one.
    refused={
        **dict.fromkeys(("api-key*", "hf-token"), _KEYS),
        **dict.fromkeys(("log-prompts-dir", "cache-disk*", "slot-save-path"), _REQUEST_TEXT),
        **dict.fromkeys(("tools*", "mcp-*", "ui-mcp-*", "webui-mcp-*"), _COMMANDS),
        **dict.fromkeys(("agent", "allow-unauthenticated-tools"), _COMMANDS),
        "video-ffmpeg-dir": "it chooses a program that the engine runs",
        **dict.fromkeys(("host", "path", "service-sock"), _OTHERS),
        **dict.fromkeys(("connect*", "cors-*", "media-*", "rpc*"), _OTHERS),
        **dict.fromkeys(("model*", "hf-*", "fim-qwen-*", "mmproj*", "no-mmproj*"), _FILES),
        **dict.fromkeys(("docker-repo", "ple", "shard"), _FILES),
        **dict.fromkeys(("alias", "port", "reuse-port", "api-prefix", "no-slots"), _BERTHS),
        **dict.fromkeys(("ssl-*", "fit*", "kv-unified*"), _BERTHS),
        **dict.fromkeys(("log-file", "lookup-cache-dynamic"), _OVERWRITES),
        "ctx-size": "use the setting context_length",
        "parallel": "use the setting parallel",
        **dict.fromkeys(("gpu-layers", "n-gpu-layers"), "use the setting gpu_layers"),
        **dict.fromkeys(("embedding*", "rerank*"), "use the setting task"),
        "sleep-idle-seconds": "Berth decides when a model is unloaded",
        **dict.fromkeys(
            ("spec-draft-model", "spec-draft-hf", "spec-type", "spec-default"), _DRAFTS
        ),
        **dict.fromkeys(("lora*", "control-vector*"), _ADAPTERS),
        **dict.fromkeys(("chat-template*", "grammar*", "json-schema*"), _UNCHECKED),
        **dict.fromkeys(("device", "tensor-split", "override-tensor", "override-kv"), _UNCHECKED),
        **dict.fromkeys(("mlock", "mmap", "no-mmap"), _LOAD_MODE),
        **dict.fromkeys(("jinja", "cache-prompt"), "it is on already: leave it out"),
        "slots": "it is on already, and Berth relies on it: leave it out",
        "metrics": "Berth does not read the engine's metrics",
        "n-predict": "its name here is predict",
        "temperature": "its name here is temp",
    },
    opposites=(("cpu-moe", "n-cpu-moe"),),
)

_TASK_OPTIONS = {"chat": (), "embeddings": ("--embeddings",), "rerank": ("--rerank",)}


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
    return words


def _cache_ram(profile: EffectiveProfile, engine_options: Mapping[str, Option] | None) -> Option:
    """The limit that one engine instance is given. Only chat has a prompt cache.

    The model's option comes over the engine's, and false leaves both out."""
    if profile.task != "chat":
        # They never read the cache, but fill it before llama.cpp's commit 2639a3b4e (2026-10-15).
        return 0
    given = PROFILE.merge(engine_options, dict(profile.options))
    return given.get("cache-ram", DEFAULT_CACHE_RAM_MIB)


def prompt_cache_bytes(
    profile: EffectiveProfile, engine_options: Mapping[str, Option] | None = None
) -> int:
    """What the prompt cache of one engine instance may take."""
    return mib(_cache_ram(profile, engine_options))


def context_bytes(
    profile: EffectiveProfile, engine_options: Mapping[str, Option] | None, per_token: int
) -> int:
    """What the KV cache takes, which `llama-server` has for all its slots from the start.
    `per_token` is with 16-bit values. A smaller data type counts as that, and a larger one as
    large as it is."""
    options = PROFILE.merge(engine_options, dict(profile.options))
    halves = sum(2 if options.get(f"cache-type-{one}") == "f32" else 1 for one in "kv")
    return (profile.context_length or 0) * profile.parallel * per_token * halves // 2


_READS_TABLES_SINCE = 11669
"""The build of llama.cpp's v0.7.0 (commit 620d2225c). Before it, all of the table was in memory on
macOS."""
_BUILD = re.compile(r"b(\d+)-", re.ASCII)
_MAPS_TABLES = ("auto", "none", "mmap", "mlock", "dio")
"""The load modes with which the table is mapped and not locked. `mmap+mlock` locks it."""
_WHERE_TENSORS_GO = (
    *("mlock", "mmap", "no-mmap", "direct-io", "no-direct-io", "models-preset"),
    *("device", "override-tensor", "rpc", "no-host"),
    *("spec-draft-device", "device-draft"),
    *("spec-draft-override-tensor", "override-tensor-draft"),
)
"""Options that only the custom options file can give. What they do to the table is not known."""


def reads_on_demand(
    options: Mapping[str, Option], version: str | None, system: str = sys.platform
) -> bool:
    """Whether it is sure that the engine reads a model's large per-layer embedding table from the
    file when it needs it, as `--lazy-mode auto` does, and has no memory for it.

    With `auto` that depends on the devices: one without support for mapped files turns it off, as
    an integrated GPU does on Linux and Windows. Berth does not know the devices, and only on macOS
    is that no question."""
    found = _BUILD.match(version or "")
    if found is None or int(found[1]) < _READS_TABLES_SINCE:
        return False
    # The engine takes an underscore for a hyphen.
    given = {name.replace("_", "-"): value for name, value in options.items()}
    if given.get("load-mode", "auto") not in _MAPS_TABLES or any(
        name in given for name in _WHERE_TENSORS_GO
    ):
        return False
    lazy = given.get("lazy-mode", "auto")
    return lazy == "on" or (lazy == "auto" and system == "darwin")


def _one_of_a_list(path: Path) -> str:
    """For an option that takes a comma-separated list of files, with quotes as in CSV."""
    text = str(path)
    if "," in text or '"' in text:
        return '"' + text.replace('"', '""') + '"'
    return text


def build_command(
    program: Sequence[str],
    *,
    port: int,
    alias: str,
    model: Path,
    projector: Path | None,
    draft: Path | None,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
    simple_draft: bool = False,
    table: Path | None = None,
) -> list[str]:
    """The arguments that start one engine instance. `table` is the file with the model's per-layer
    embeddings, when they are not in the model's own.

    `simple_draft` is for a draft that is an ordinary smaller model. The engine finds out by itself
    only about the kinds made for one model (MTP and DFlash), and else does not use the draft.
    """
    if profile.context_length is None:
        raise ValueError("llama-server needs a context length")
    own = dict(profile.options)

    def added(options: Mapping[str, Option]) -> list[str]:
        return added_options(
            [
                (name, value)
                for name, value in options.items()
                if value is not False and name != "cache-ram"
            ]
        )

    command = [*program, "--host", LISTEN_HOST, "--port", str(port), "--model", str(model)]
    # Without the last, the engine changes what is not set to fit the memory it finds.
    command += ["--alias", alias, "--fit", "off"]
    # llama-server divides --ctx-size evenly among its --parallel slots.
    command += ["--ctx-size", str(profile.context_length * profile.parallel)]
    command += ["--parallel", str(profile.parallel)]
    command += added_options([("cache-ram", _cache_ram(profile, engine_options))])
    # The engine's options that the model does not give. What Berth adds below comes over them.
    merged = PROFILE.merge(engine_options, own)
    command += added({k: v for k, v in merged.items() if k not in own})
    command += _TASK_OPTIONS[profile.task]
    if profile.task != "chat":
        # These tasks read one input in a single physical batch, so it must hold a whole request.
        # llama-server lowers --ubatch-size to --batch-size, which is 2048 unless given.
        batch = str(profile.context_length)
        command += ["--batch-size", batch, "--ubatch-size", batch]
    if profile.gpu_layers is not None:
        command += ["--n-gpu-layers", str(profile.gpu_layers)]
    if projector is not None:
        command += ["--mmproj", str(projector)]
    if table is not None:
        command += ["--ple", _one_of_a_list(table)]
    if draft is not None:
        command += ["--model-draft", str(draft)]
        if simple_draft:
            command += ["--spec-type", "draft-simple"]
    # Last, so that the model's options override what is above.
    return command + added(own)
