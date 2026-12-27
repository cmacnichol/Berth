"""The engine options of a profile on oMLX, where they are saved settings of the model.

oMLX takes no options with a load. Each of its settings for a model is saved for good, and used by
every later load. So Berth writes those that a load's profile gives just before it loads the model,
and remembers on disk what was there. The next load that does not give one gets that back.

The rules and the owner's decision are in docs/design.md, "Engine options on oMLX". A profile
writes a name with `-` where oMLX has `_`. Pure: what is on disk is in `berth.omlx_settings`.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from berth.command_template import why_blocked
from berth.profile import Option
from berth.versions import MadeFrom

# What an engine profile may not give in `options`. Anything else goes to oMLX, also what a later
# version adds, so this list has to be looked at again with each version. It was made from
# `ModelSettingsRequest` in omlx/admin/routes.py.
BLOCKED_FROM = MadeFrom(version="0.8.9", commit="dca25f1", date="2026-12-23")
_DRAFTS = "use the setting drafting"
_LOADED = "Berth decides when a model is loaded and unloaded"
_NAMES = "it is about oMLX's own names and pages"
_BLOCKED = {
    "trust-remote-code": "it lets a model run commands on this host",
    "external-engine": "another program would run the model, which Berth does not see",
    "model-type-override": "Berth relies on what oMLX uses the model for",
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
}
_BLOCKED_BEGINNINGS = {
    "specprefill-": "it loads a second model that Berth does not count",
    "prefill-helper-": "Berth counts and stops what runs on this host only",
}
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
_JSON: dict[str, type] = {"chat-template-kwargs": dict, "forced-ct-kwargs": list}


def option_problem(name: str, value: Option) -> str | None:
    """Why a profile may not give oMLX this option, or None."""
    if (kind := _JSON.get(name)) is not None and not isinstance(_from_json(value), kind):
        what = "an object" if kind is dict else "a list"
        return f"must be {what} of JSON, as text"
    if not _can_be_shown(_from_json(value) if kind is not None else value):
        return "has NaN, an endless number or half a character, which oMLX could not show again"
    return why_blocked(name, _BLOCKED, _BLOCKED_BEGINNINGS)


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
