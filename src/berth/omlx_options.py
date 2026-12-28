"""The engine options of a profile on oMLX, where they are saved settings of the model.

oMLX takes no options with a load. Each of its settings for a model is saved for good, and used by
every later load. So Berth writes those that a load's profile gives just before it loads the model,
and remembers on disk what was there. The next load that does not give one gets that back.

The rules and the owner's decision are in docs/design.md, "Engine options on oMLX". A profile
writes a name with `-` where oMLX has `_`, and can give those of the support profile `PROFILE`.

What Berth has written there is put back by name, whatever the support profile offers by then.
Pure: what is on disk is in `berth.omlx_settings`.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from berth.profile import Option
from berth.support import SupportOption, SupportProfile
from berth.versions import MadeFrom


class Setting(SupportOption):
    """One of oMLX's settings. False is a value of its own here: it leaves nothing out."""

    def problem(self, value: Option) -> str | None:
        if self.kind == "true or false":
            return None if isinstance(value, bool) else "must be true or false"
        if self.kind == "text":
            return None if isinstance(value, str) else "must be text"
        if self.kind == "JSON object":
            if isinstance(_from_json(value), dict):
                return None
            return "must be an object of JSON, as text"
        if self.kind == "JSON list":
            names = _from_json(value)
            if isinstance(names, list) and all(isinstance(one, str) for one in names):
                return None
            return "must be a list of names in JSON, as text"
        wrong = f"must be one of {', '.join(self.choices)}"
        if self.kind == "choice":
            return None if isinstance(value, str) and value in self.choices else wrong
        if self.choices:  # a number that oMLX takes only some values of
            types = int if self.kind == "whole number" else (int, float)
            number = isinstance(value, types) and not isinstance(value, bool)
            return None if number and value in map(float, self.choices) else wrong
        if value is False:  # which the base takes for leaving the option out
            value = "false"
        if self.name == "gpu-power-limit-w" and value == 1:
            return "must be 0 or from 2 to 1000"
        if self.name == "index-cache-freq" and value == 1:
            return "must be 0, or 2 or more"
        return super().problem(value)


_DRAFTS = "use the setting drafting"
_LOADED = "Berth decides when a model is loaded and unloaded"
_NAMES = "it is about oMLX's own names and pages"
_UNCOUNTED = "it loads a second model that Berth does not count"
_ELSEWHERE = "Berth counts and stops what runs on this host only"
_TUNING = "Berth offers only the switch of this way to read prompts, qwen35-ane-prefill-enabled"

_REQUEST_SETTINGS = (
    Setting("temperature", "number", "the model's own, else 1", "Sampling temperature", minimum=0),
    Setting("top-p", "number", "0.95", "Nucleus sampling", minimum=0, maximum=1),
    Setting("top-k", "whole number", "0, off", "Sample from this many tokens only", minimum=0),
    Setting("min-p", "number", "0, off", "Lowest probability sampled from", minimum=0, maximum=1),
    Setting("repetition-penalty", "number", "1, none", "Penalty for repeats", minimum=0),
    Setting("presence-penalty", "number", "0, none", "Penalty for a token that was there"),
    Setting(
        "force-sampling",
        "true or false",
        "false",
        "Keep temperature, top-p and top-k over what a request sends",
    ),
    Setting("max-tokens", "whole number", "32768", "Longest answer", minimum=1),
    Setting("enable-thinking", "true or false", "as the model has it", "Whether the model thinks"),
    Setting(
        "preserve-thinking",
        "true or false",
        "kept when the chat template can",
        "Keep the thinking of earlier turns",
    ),
    Setting("thinking-budget-enabled", "true or false", "false", "Limit how long it thinks"),
    Setting(
        "thinking-budget-tokens",
        "whole number",
        "no limit",
        "Tokens it may think for, with thinking-budget-enabled. 0 takes back a saved limit",
        minimum=0,
    ),
    Setting(
        "reasoning-parser",
        "text",
        "found by itself",
        "How grammars treat thinking: the name of a parser of xgrammar, such as qwen_3",
    ),
    Setting(
        "cache-reasoning-output",
        "true or false",
        "cached when later turns keep it",
        "Cache the thinking for the next turn",
    ),
    Setting(
        "max-tool-result-tokens",
        "whole number",
        "no limit",
        "Longer results of tools are cut. 0 takes back a saved limit",
        minimum=0,
    ),
    Setting("chat-template-kwargs", "JSON object", "none", "Further values for the chat template"),
    Setting(
        "forced-ct-kwargs",
        "JSON list",
        "none",
        "Names in chat-template-kwargs that a request cannot change",
    ),
    Setting("guided-grammar-enabled", "true or false", "false", "Hold answers to guided-grammar"),
    Setting("guided-grammar", "text", "none", "A grammar in EBNF"),
)

_LOAD_SETTINGS = (
    Setting(
        "max-context-window",
        "whole number",
        "the model's own, else 32768",
        "Longest prompt that is accepted, in tokens. 0 switches the check of a prompt's length off",
        minimum=0,
    ),
    Setting(
        "gpu-power-limit-w",
        "whole number",
        "no limit",
        "Watts the GPU of the whole Mac may draw while this model answers: 0 for no limit, "
        "else from 2",
        minimum=0,
        maximum=1000,
    ),
    Setting("turboquant-kv-enabled", "true or false", "false", "Compress the KV cache"),
    Setting(
        "turboquant-kv-scheme",
        "choice",
        "turboquant",
        "Format of the compressed cache. affine4 needs 4 bits and affine8 needs 8",
        choices=("turboquant", "affine4", "affine8"),
    ),
    Setting(
        "turboquant-kv-bits",
        "number",
        "4",
        "Bits of the compressed cache",
        choices=("2", "2.5", "3", "3.5", "4", "6", "8"),
    ),
    Setting(
        "turboquant-skip-last",
        "true or false",
        "true",
        "Leave the last layer's cache as it is, which some models need",
    ),
    Setting(
        "mtp-enabled",
        "true or false",
        "false, but oMLX turns it on for models that can",
        "Lightning MTP: draft with the model's own head. Not together with drafting",
    ),
    Setting(
        "mtp-adaptive-max-depth",
        "whole number",
        "by the model",
        "Most tokens Lightning MTP drafts at once",
        minimum=1,
        maximum=8,
    ),
    Setting(
        "mtp-fixed-depth",
        "whole number",
        "adaptive",
        "Draft exactly this many tokens with Lightning MTP",
        minimum=1,
        maximum=8,
    ),
    Setting(
        "activation-fp16-enabled",
        "true or false",
        "false",
        "Compute in float16 in place of the weights' bfloat16",
    ),
    Setting(
        "a8-prefill-enabled",
        "true or false",
        "false",
        "Faster reading of prompts on an M5, which changes results a little. Some models only",
    ),
    Setting(
        "a8-prefill-min-tokens",
        "whole number",
        "128",
        "Shortest input that a8-prefill-enabled is used for",
        minimum=1,
    ),
    Setting(
        "qwen35-ane-prefill-enabled",
        "true or false",
        "false",
        "Read prompts on the Neural Engine too. Experimental, for some models, not with "
        "a8-prefill-enabled",
    ),
    Setting(
        "moe-expert-offload-enabled",
        "true or false",
        "false",
        "Read experts of a mixture-of-experts model from disk when needed: less memory, slower",
    ),
    Setting(
        "moe-expert-offload-resident-fraction",
        "number",
        "0.25",
        "Part of the experts kept in memory",
        minimum=0.01,
        maximum=1,
    ),
    Setting(
        "qwen4-ple-ssd-offload",
        "true or false",
        "false",
        "Keep a large table of the weights on disk. For Qwen4 models",
    ),
    Setting(
        "deepseek-v41-engram-ssd-offload",
        "true or false",
        "false",
        "Keep a large table of the weights on disk. For DeepSeek V4.1",
    ),
    Setting(
        "hy4-engram-ssd-offload",
        "true or false",
        "false",
        "Keep a large table of the weights on disk. For Hy4",
    ),
    Setting(
        "deepseek-v41-ced-prefill-enabled",
        "true or false",
        "true",
        "A shorter way through the decoder while reading a prompt. For DeepSeek V4.1",
    ),
    Setting(
        "index-cache-freq",
        "whole number",
        "off",
        "IndexCache: every Nth layer keeps its indexer, from 2. For DeepSeek's sparse attention",
        minimum=0,
    ),
    Setting("skip-vision-encoder", "true or false", "false", "Do not load what reads pictures"),
    Setting(
        "embedding-audio-enabled",
        "true or false",
        "false",
        "Let an embedding model read audio, which takes more memory",
    ),
    Setting(
        "embedding-audio-max-seconds",
        "number",
        "the model's own",
        "Longest audio an embedding model reads, in seconds",
        minimum=0.1,
    ),
    Setting("loopcd-enabled", "true or false", "false", "LoopCD, for looped Inkling 2 models"),
    Setting("loopcd-skip-thinking", "true or false", "false", "Leave LoopCD off while thinking"),
    Setting(
        "dflash-draft-quant-enabled",
        "true or false",
        "true",
        "With a DFlash draft: quantize the draft when it is loaded",
    ),
    Setting(
        "dflash-draft-quant-weight-bits",
        "whole number",
        "4",
        "Bits of the quantized DFlash draft",
        choices=("2", "4", "8"),
    ),
    Setting(
        "dflash-draft-quant-group-size",
        "whole number",
        "64",
        "Group size of the quantized DFlash draft",
        choices=("32", "64", "128"),
    ),
    Setting(
        "dflash-draft-window-size",
        "whole number",
        "the draft's own, else 2048",
        "Tokens of context a DFlash draft looks at. 0 for the draft's own",
        minimum=0,
    ),
    Setting(
        "dflash-block-size",
        "whole number",
        "the draft's own",
        "Tokens a DFlash draft proposes at once",
        minimum=1,
    ),
    Setting(
        "dflash-verify-mode",
        "choice",
        "adaptive",
        "How many of a DFlash draft's tokens are checked at once",
        choices=("adaptive", "dflash", "off"),
    ),
    Setting(
        "vlm-mtp-draft-block-size",
        "whole number",
        "by mlx-vlm",
        "Tokens an MTP draft of a vision model proposes at once",
        minimum=1,
    ),
)

# The settings of a model that an engine profile can give in `options`. oMLX has no setting of its
# own for how it is started here: Berth does not start it. A setting that is not here cannot be set
# until it is added, so this list and the reasons below have to be looked at again with each
# version. Made from `ModelSettingsRequest` in omlx/admin/routes.py, with the defaults from
# `ModelSettings` in omlx/model_settings.py and from omlx/server.py.
PROFILE = SupportProfile(
    engine="omlx",
    made_from=MadeFrom(version="0.8.9", commit="7053ba8", date="2026-12-27"),
    options=_REQUEST_SETTINGS + _LOAD_SETTINGS,
    refused={
        "trust-remote-code": "it lets a model run commands on this host",
        "external-engine": "another program would run the model, which Berth does not see",
        "model-type-override": "Berth relies on what oMLX uses the model for",
        "lora-adapter": "the model would not answer as the one that is registered",
        "dflash-enabled": _DRAFTS,
        "dflash-draft-model": _DRAFTS,
        "vlm-mtp-enabled": _DRAFTS,
        "vlm-mtp-draft-model": _DRAFTS,
        "is-pinned": _LOADED,
        "ttl-seconds": _LOADED,
        "model-alias": _NAMES,
        "additional-aliases": _NAMES,
        "active-profile-name": _NAMES,
        "display-name": _NAMES,
        "description": _NAMES,
        "is-default": _NAMES,
        "is-favorite": _NAMES,
        "is-hidden": _NAMES,
        "specprefill-*": _UNCOUNTED,
        "prefill-helper-*": _ELSEWHERE,
        "qwen35-ane-prefill-*": _TUNING,
    },
)

# With these oMLX builds its engine for a model, and a change makes it try again a model whose load
# had failed. Also looked at again with each version: made from `_engine_runtime_signature` in
# omlx/engine_pool.py on 2026-12-25 (0.8.9, commit 7053ba8). Its `max_context_window` is left out,
# because it counts there for a few kinds of model only.
_FOR_THE_LOAD = (
    "a8_prefill_",
    "activation_fp16_",
    "deepseek_v41_",
    "dflash_",
    "embedding_audio_",
    "external_engine",
    "hy4_engram_",
    "index_cache_freq",
    "loopcd_",
    "lora_adapter",
    "moe_expert_offload_",
    "mtp_",
    "qwen35_ane_prefill_",
    "qwen4_ple_",
    "skip_vision_encoder",
    "trust_remote_code",
    "turboquant_",
    "vlm_mtp_",
)
# oMLX uses these with each request and none of them at the load, so names that differ only in them
# can share a load: each has a profile of oMLX's (`berth.omlx_profiles`). Also looked at again with
# each version: made from `UNIVERSAL_PROFILE_FIELDS` in omlx/model_profiles.py, and each was tried
# with a real oMLX 0.8.9 on 2026-12-26. An option that is not here separates loads, so one that is
# missing costs a load and never gives a wrong answer. Two of oMLX's list are left out on purpose:
# `max-context-window`, which some kinds of model are loaded with, and `gpu-power-limit-w`, which is
# for the whole computer.
_FOR_A_REQUEST = frozenset(
    {
        "cache-reasoning-output",
        "chat-template-kwargs",
        "enable-thinking",
        "force-sampling",
        "forced-ct-kwargs",
        "guided-grammar",
        "guided-grammar-enabled",
        "max-tokens",
        "max-tool-result-tokens",
        "min-p",
        "presence-penalty",
        "preserve-thinking",
        "reasoning-parser",
        "repetition-penalty",
        "temperature",
        "thinking-budget-enabled",
        "thinking-budget-tokens",
        "top-k",
        "top-p",
    }
)
# In the model's own settings oMLX takes 0 for none at all here. A profile would keep the 0.
_NONE_AT_0 = {"max-tool-result-tokens", "thinking-budget-tokens"}
# A profile gives these as JSON text, because an option has one value.
_JSON = {"chat-template-kwargs", "forced-ct-kwargs"}


def option_problem(name: str, value: Option) -> str | None:
    """Why a profile may not give oMLX this option, or None."""
    if any(one.name == name for one in PROFILE.options):
        read = _from_json(value) if name in _JSON else None
        if not _can_be_shown(value if read is None else read):
            return "has NaN, an endless number or half a character, which oMLX could not show again"
    return PROFILE.problem(name, value)


def _can_be_shown(value: Any) -> bool:
    """Python reads and writes more than JSON allows. By its source, oMLX saves that, and then fails
    to answer its list of models, which has every setting of every model."""
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return False
    return True


def _from_json(value: Option) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else None
    except (ValueError, RecursionError):
        return None


def settings_of(options: Sequence[tuple[str, Option]]) -> dict[str, Any]:
    """The options by oMLX's names, with the values it is sent."""
    return {
        name.replace("-", "_"): _from_json(value) if name in _JSON else value
        for name, value in options
    }


def for_a_request(name: str, value: Option) -> bool:
    """Whether oMLX can use this option for some requests to a loaded model and not for others.

    A profile can only add to the settings of the model, so one that takes a setting back cannot be
    given so: empty text, and 0 where that means none.
    """
    if isinstance(value, str) and not value.strip():
        return False
    if name in _NONE_AT_0 and not (type(value) is int and value > 0):
        return False
    return name in _FOR_A_REQUEST


def used_at_load(settings: Iterable[str]) -> bool:
    """Whether a change of these settings, by oMLX's names, makes it try a failed load again."""
    return any(name.startswith(_FOR_THE_LOAD) for name in settings)


def shown(settings: Sequence[str] | Mapping[str, Any]) -> str:
    """Settings by the names a profile gives them, for a message."""
    return ", ".join(name.replace("_", "-") for name in sorted(settings))


def is_set(saved: Any, value: Any) -> bool:
    """Whether what oMLX has saved is this value. It strips text."""
    if isinstance(saved, bool) != isinstance(value, bool):
        return False
    if isinstance(saved, str) and isinstance(value, str):
        return saved.strip() == value.strip()
    return bool(saved == value)


def is_taken(saved: Any, value: Any) -> bool:
    """The same after this value was written: for some settings oMLX then saves nothing for 0 or
    empty text. Before that, nothing saved is the default, which is another value."""
    nothing = value is not False and value in (0, "")
    return is_set(saved, value) or (saved is None and nothing)


def not_set(settings: Mapping[str, Any], wanted: Mapping[str, Any]) -> list[str]:
    """Those of `wanted`, once written, that `settings` has otherwise."""
    return [name for name, value in wanted.items() if not is_taken(settings.get(name), value)]


@dataclass(frozen=True)
class Replaced:
    """One setting of a model that Berth has changed."""

    before: Any
    """What it goes back to. None is oMLX's own default."""
    written: tuple[Any, ...]
    """What Berth wrote, or was about to write. Anything else there was set by hand since."""

    def still_there(self, saved: Any) -> bool:
        return any(is_taken(saved, value) for value in self.written)


@dataclass(frozen=True)
class Change:
    """What has to be written for a load, and what is to be remembered before and after that."""

    settings: dict[str, Any] = field(default_factory=dict)
    during: dict[str, Replaced] = field(default_factory=dict)
    after: dict[str, Replaced] = field(default_factory=dict)


def change_for(
    settings: Mapping[str, Any], wanted: Mapping[str, Any], replaced: Mapping[str, Replaced]
) -> Change:
    """`settings` are those the model has, and `replaced` those that Berth has changed before.

    A setting that was changed by hand after Berth had written it belongs to the operator again: it
    is what a later load gets back.
    """
    ours = {name: one for name, one in replaced.items() if one.still_there(settings.get(name))}
    back = {name: one.before for name, one in ours.items() if name not in wanted}
    write = {
        name: value
        for name, value in {**wanted, **back}.items()
        if not is_set(settings.get(name), value)
    }
    during, after = dict(ours), {}
    for name, value in wanted.items():
        known = ours.get(name)
        if known is None and name not in write:
            continue  # it was so before Berth, and stays
        before = known.before if known is not None else settings.get(name)
        during[name] = Replaced(before, (*(known.written if known is not None else ()), value))
        after[name] = Replaced(before, (value,))
    return Change(write, during, after)
