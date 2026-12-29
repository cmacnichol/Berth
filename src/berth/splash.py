"""The `splash serve` command line, and its support profile: the options that can be set.

Names, values and defaults are those of `splash serve --help` of Splash 1.9.3, read in its
source. What was seen with a real Splash is in docs/design.md, "What Splash does". Pure: nothing
here starts a process.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile
from berth.versions import MadeFrom

LISTEN_HOST = "127.0.0.1"

MODEL_NAME = "berth/model"
"""The name an engine instance answers to. Splash takes only `owner/repo` here, which an alias of
Berth's need not be, and answers `404` to any other name in a request."""

MAX_PARALLEL = 64

PROMPT_CACHE_GB = 32 * 1024**3 / 1e9
"""32 GiB, the default size of the prompt cache on disk, and the most Splash's own `auto` takes."""

PERSISTENT_STOP_TIMEOUT_S = 30
"""How long an instance with a persistent cache may take to stop. By Splash's documentation it lets
running requests finish for 5 s and gives its engine 15 s to write the cache and end; its own app
waits 30 s."""
MAX_CONTEXT = 1_048_576

# As the word after the program, each makes it do something else than what Berth asks.
_COMMANDS = ("serve", "pi", "opencode", "claude", "codex", "hermes")

_SET = "Berth sets it"
_FILES = "Berth decides which files the engine loads"
_DRAFTS = "Berth decides about drafts, and counts their memory"
_NAMES = "Berth sets the name the engine answers to"
_PROMPT_CACHE = "use the settings prompt_cache, prompt_cache_gb and prompt_cache_daily_writes_gb"
_OTHERS = "it would let other programs or computers reach the engine without Berth"
_ADAPTERS = "the model would not answer as the one that is registered"

FAMILIES = (
    ("Qwen3.8-27B", "incoai/Qwen3.8-27B-DFlash2"),
    ("Qwen3.6-35B-A3B", "incoai/Qwen3.6-35B-A3B-DFlash2"),
    ("Qwen3.5-122B-A10B and Ornith-1.5-122B", "incoai/Ornith-1.5-122B-DFlash2"),
    ("Qwen3.8-Flash-Next", "incoai/Qwen3.8-Flash-Next-DFlash2"),
    ("Qwen4-35B-A3B", "incoai/Qwen4-35B-A3B-DFlash2"),
    ("Flint", "incoai/Flint-DFlash2"),
    ("Inkling-2-Mini", "incoai/Inkling-2-Mini-DFlash2"),
    ("Muse-Glimmer-1.5-30B", "meta-models/Muse-Glimmer-1.5-30B-assistant"),
    ("Mistral 5 Nano (NemoChonk-Nano-95B-A7B)", "tlwu/NemoChonk-Nano-95B-A7B-DFlash2"),
)
"""The model families that Splash 1.9.3 runs, each with its DFlash2 draft."""

NOTES = (
    "Splash runs only these model families, for chat, each with the DFlash2 draft of its own: "
    f"{', '.join(f'{family} (draft {draft})' for family, draft in FAMILIES)}."
)

_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# context_length and parallel are settings of every engine. Not offered without being refused:
# options whose values no kind of `SupportOption` can check (sizes as Splash writes them, times,
# name=value). Look at this list again with each version of Splash.
_OPTIONS = (
    SupportOption(
        "language-only", "flag", "off", "Do not load the part that reads pictures, to save memory"
    ),
    SupportOption(
        "kv-format",
        "choice",
        "int8",
        "How the KV cache is stored. bf16 takes about twice the memory; nvfp4 is for "
        "Qwen4-35B-A3B and q4_gs32_zpf16 for Muse Glimmer",
        choices=("int8", "bf16", "nvfp4", "q4_gs32_zpf16"),
    ),
    SupportOption(
        "state-format",
        "choice",
        "fp32",
        "How the recurrent state of running requests is stored. bf16 takes half the memory "
        "and rounds",
        choices=("fp32", "bf16"),
    ),
    SupportOption(
        "cached-states",
        "choice",
        "int8",
        "How cached recurrent states are stored. exact gives back the state that was cached",
        choices=("int8", "exact"),
    ),
    SupportOption(
        "weights",
        "choice",
        "original",
        "auto loads some weights in a smaller form, which changes answers",
        choices=("original", "auto"),
    ),
    SupportOption(
        "activations",
        "choice",
        "auto",
        "auto rounds activations to 8 bits where an M5 or later is faster with them; for "
        "Inkling-2 auto is bf16",
        choices=("auto", "bf16"),
    ),
    SupportOption(
        "verify-rows",
        "choice",
        "auto",
        "How much of the draft each step verifies",
        choices=("auto", "all"),
    ),
    SupportOption(
        "decode-share",
        "number",
        "0.5",
        "Decode time owed for prompt reading time while other requests decode",
        minimum=0,
    ),
    SupportOption(
        "decode-gap",
        "whole number",
        "500",
        "Longest a prompt is read at once while other requests decode, in milliseconds",
        minimum=1,
        maximum=30000,
    ),
    SupportOption(
        "gpu-share",
        "whole number",
        "100",
        "Percent of the time the GPU is kept at work",
        minimum=50,
        maximum=100,
    ),
    SupportOption("disable-ane", "flag", "off", "Read prompts with the GPU alone"),
    SupportOption(
        "reasoning-effort",
        "choice",
        "the request's",
        "Reasoning effort of every request, whatever it asks",
        choices=_EFFORTS,
    ),
    SupportOption(
        "default-reasoning-effort",
        "choice",
        "the model's",
        "Reasoning effort of a request that sets none",
        choices=_EFFORTS,
    ),
    SupportOption(
        "thinking-token-budget",
        "whole number",
        "no limit",
        "Tokens of thinking of a request that sets no limit",
        minimum=0,
    ),
    SupportOption(
        "strict-thinking",
        "choice",
        "off",
        "Keep an answer from ending while the model is still thinking",
        choices=("auto", "on", "off"),
    ),
    SupportOption(
        "max-image-pixels",
        "whole number",
        "4194304",
        "Pixels a picture of a request is scaled down to",
        minimum=65536,
        maximum=4194304,
    ),
)

PROFILE = SupportProfile(
    engine="splash",
    made_from=MadeFrom(commit="0f6074d", date="2026-12-28", version="1.9.3"),
    options=_OPTIONS,
    notes=NOTES,
    opposites=(("reasoning-effort", "default-reasoning-effort"),),
    refused={
        "host": _OTHERS,
        "port": _SET,
        "offline": _SET,
        "no-webui": _SET,
        "api-key": "secrets do not belong in arguments: Berth gives each engine instance a key",
        "model*": _FILES,
        "mmproj": _FILES,
        "revision": _FILES,
        "draft*": _DRAFTS,
        "served-model-name": _NAMES,
        "announce-served-name": _NAMES,
        "max-memory": "Berth gives each load the memory it has reserved for it",
        "max-context": "use the setting context_length",
        "max-concurrent-requests": "use the setting parallel",
        "queue-size": "requests that wait are held by Berth",
        "chat-template-file": "it names a file or takes free text",
        "thinking-end-text": "it names a file or takes free text",
        "allow-idle-sleep": "the computer could sleep while a request runs",
        "idle-release": "Berth decides when a model is unloaded",
        "max-cache*": _PROMPT_CACHE,
        "persistent-cache": _PROMPT_CACHE,
        "cache-dir": "Berth keeps the prompt cache in its data_dir",
        "allowed-host": _OTHERS,
        "allowed-origin": _OTHERS,
        "lora": _ADAPTERS,
        "loop-adapter": _ADAPTERS,
    },
)


def failure_note(output: str) -> str:
    """Why Splash ended while it was starting, as far as what it wrote says. Its words are not
    repeated: they hold paths."""
    text = output.lower()
    if "serves at most" in text:
        return "The context is longer than the model's family takes: ask for a shorter one"
    if (
        "--max-context" in text and "exceeds" in text
    ) or "resource_assembly/memory_planning" in text:
        return (
            "The model and this context do not fit in the memory reserved for the load: state a "
            "larger memory_gb, or ask for a shorter context"
        )
    if "--kv-format" in text and "takes int8" in text:
        return "The model's family does not take this kv-format: give another, or leave it out"
    if "no supported model has this architecture" in text:
        return NOTES
    if "is not a dflash2" in text or "draft loads" in text:
        return f"Splash cannot use the draft. {NOTES}"
    return (
        "Its output is in Berth's log. Splash also ends like this when the memory reserved for the "
        f"load is too small or the context too long. {NOTES}"
    )


def read_program(text: str) -> tuple[str, ...]:
    """The program, and what goes before its command when another program runs it. Raise ValueError
    for a command or anything that could be an option: Berth gives those."""
    words = split_command(text)
    if not words:
        raise ValueError("is empty")
    if any(word.startswith("-") or "{" in word for word in words):
        raise ValueError("must be the program alone: Berth gives serve and every option itself")
    if len(words) > 1 and words[-1] in _COMMANDS:
        raise ValueError("must be the program alone, without a command of Splash")
    return words


def build_command(
    program: Sequence[str],
    *,
    port: int,
    model: Path,
    projector: Path | None,
    draft: Path | None,
    max_memory: int,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
    cache_dir: Path | None = None,
    cache_bytes: int = 0,
    cache_daily_writes: int | None = None,
) -> list[str]:
    """The arguments that start one engine instance. `max_memory` and the sizes of the prompt cache
    are in bytes. `cache_dir` is where a persistent cache is kept."""
    if profile.task != "chat":
        raise ValueError(f"Berth uses Splash for chat only, not for {profile.task}")
    if draft is None:
        raise ValueError("Splash always drafts, so the load needs a draft")
    if profile.context_length is None:
        raise ValueError("Splash needs a context length")
    command = [*program, "serve", "--host", LISTEN_HOST, "--port", str(port)]
    command += ["--model", MODEL_NAME, "--model-dir", str(model), "--draft-model", str(draft)]
    options = PROFILE.merge(engine_options, dict(profile.options))
    if projector is not None and not options.get("language-only"):
        command += ["--mmproj", str(projector)]
    command += ["--offline", "--no-webui"]
    # Without it Splash refuses a request with an `Origin` header, which Berth passes on. Only a
    # request with the instance's key gets an answer.
    command += ["--allowed-origin", "*"]
    command += ["--max-context", str(profile.context_length)]
    command += ["--max-concurrent-requests", str(profile.parallel)]
    # What it reads from the SSD to stay within this is its own choice: some of its models are
    # made to run so.
    command += ["--max-memory", str(max_memory)]
    mode = profile.prompt_cache or "off"
    command += ["--max-cache-disk", "0" if mode == "off" else str(cache_bytes)]
    if mode != "off" and cache_daily_writes is not None:
        command += ["--max-cache-disk-writes", str(cache_daily_writes)]
    if mode == "persistent":
        if cache_dir is None:
            raise ValueError("a persistent prompt cache needs a folder")
        command += ["--persistent-cache", "--cache-dir", str(cache_dir)]
    # Otherwise it frees the weights after 10 minutes by itself.
    command += ["--idle-release", "off"]
    return [*command, *added_options(list(options.items()))]
