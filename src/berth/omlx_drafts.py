"""Which draft settings a model needs in oMLX, and whether oMLX uses them. No I/O.

oMLX keeps a model's draft in its own saved settings, not in the call that loads the model. Berth
changes the four in `DraftSettings` for that (docs/design.md, "Drafting on oMLX"). The options of a
profile are other settings: see `berth.omlx_options`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from berth.instance import EngineError
from berth.omlx_options import not_set, shown
from berth.omlx_profiles import PREFIX

DraftSettings = dict[str, bool | str]
"""Some of `dflash_enabled`, `dflash_draft_model`, `vlm_mtp_enabled`, `vlm_mtp_draft_model`."""

OFF: DraftSettings = {"dflash_enabled": False, "vlm_mtp_enabled": False}
"""The draft that is named stays named: with the switch off oMLX does not use it."""

_AS_TEXT = (
    "it runs this one as text only. If this is a vision model, oMLX could not start it as one: its "
    "log says why, and it tries again once its models are reloaded there"
)
"""It goes on as text by itself then, and only the model's type shows it."""


@dataclass(frozen=True)
class Listed:
    """A model oMLX has found in its model folders, as `GET /admin/api/models` gives it."""

    id: str
    path: str
    type: str | None
    loaded: bool
    loading: bool
    engine_type: str | None
    config_type: str
    """`model_type` in the model's own config.json."""
    is_dflash_draft: bool
    takes_dflash: bool
    runs_elsewhere: bool
    """In another program or on several machines, where oMLX uses no draft and does not say so."""
    tells_draft_failed: bool
    """oMLX 0.8.8 and later. Before that only its log says that a draft was left out."""
    draft_failed: bool
    settings: Mapping[str, Any]
    """Empty when none was ever saved, which leaves everything here off."""

    @property
    def uses_specprefill(self) -> bool:
        return bool(
            self.settings.get("specprefill_enabled")
            and self.settings.get("specprefill_draft_model")
        )

    @property
    def uses_own_heads(self) -> bool:
        return bool(self.settings.get("mtp_enabled"))

    @property
    def applied(self) -> str | None:
        """The profile of Berth's whose settings somebody has made those of the model itself."""
        name = str(self.settings.get("active_profile_name") or "")
        return name if name.startswith(PREFIX) else None


def listed(one: Mapping[str, Any]) -> Listed:
    """Raises KeyError, TypeError or AttributeError when it is not what oMLX sends."""
    settings = one.get("settings") or {}
    return Listed(
        id=str(one["id"]),
        path=str(one["model_path"]),
        type=one.get("model_type"),
        loaded=bool(one["loaded"]),
        loading=bool(one["is_loading"]),
        engine_type=one.get("engine_type"),
        config_type=str(one.get("config_model_type") or "").lower(),
        is_dflash_draft=bool(one.get("is_dflash_draft")),
        takes_dflash=bool(one.get("dflash_compatible")),
        runs_elsewhere=bool(one.get("distributed") or settings.get("external_engine")),
        tells_draft_failed="drafter_error" in one,
        draft_failed=one.get("drafter_error") is not None,
        settings=settings,
    )


def needed(model: Listed, draft: Listed | None) -> DraftSettings:
    """The settings for a load with this draft, or for a plain one. Asked before the load and once
    more after it, because loading can change how oMLX runs the model.

    Raises EngineError when oMLX would leave the draft out, or would use a second model that Berth
    does not count.
    """
    if model.uses_specprefill:
        raise EngineError(
            "SpecPrefill is on for it in oMLX, which loads a second model that Berth does not "
            "count; turn it off there"
        )
    if draft is None:
        return dict(OFF)
    if not model.tells_draft_failed:
        raise EngineError(
            "drafting needs oMLX 0.8.8 or newer; this one does not say whether it uses the draft"
        )
    if model.runs_elsewhere:
        raise EngineError("oMLX runs this model outside its own process, where it uses no draft")
    if model.uses_own_heads:
        raise EngineError(
            "Lightning MTP is on for it in oMLX, which cannot be used together with a draft; turn "
            "it off there"
        )
    if draft.is_dflash_draft:
        if not model.takes_dflash:
            reason = "oMLX cannot use a DFlash draft with this model"
            raise EngineError(
                f"{reason} as it is now: {_AS_TEXT}" if model.engine_type == "batched" else reason
            )
        return OFF | {"dflash_enabled": True, "dflash_draft_model": draft.path}
    if draft.config_type.endswith(("_assistant", "_mtp")):
        if model.engine_type != "vlm":
            raise EngineError(
                f"oMLX uses an MTP draft only for a model it runs as a vision model, and {_AS_TEXT}"
            )
        return OFF | {"vlm_mtp_enabled": True, "vlm_mtp_draft_model": draft.path}
    raise EngineError("oMLX cannot use this draft: it is neither a DFlash draft nor an MTP draft")


def differing(settings: Mapping[str, Any], wanted: DraftSettings) -> DraftSettings:
    """What of `wanted` has to be written. A setting that is missing is off."""
    return {name: value for name, value in wanted.items() if (settings.get(name) or False) != value}


def problems(model: Listed, wanted: DraftSettings, options: Mapping[str, Any]) -> list[str]:
    """What the operator should change in oMLX for a model that Berth has loaded."""
    found = []
    if model.uses_specprefill:
        found.append(
            f"SpecPrefill is on for {model.id} in oMLX, which loads a second model that Berth does "
            "not count; turn it off there"
        )
    if model.uses_own_heads and not options.get("mtp_enabled"):
        found.append(
            f"Lightning MTP is on for {model.id} in oMLX, so it drafts with parts of the model "
            "itself, also where drafting is off in Berth; turn it off there if you do not want that"
        )
    if differing(model.settings, wanted):
        found.append(
            f"the draft settings of {model.id} in oMLX were changed after Berth had loaded it; set "
            "drafting in Berth instead"
        )
    if other := not_set(model.settings, options):
        found.append(
            f"{shown(other)} of {model.id} was changed in oMLX after Berth had loaded it; change "
            "the engine options in Berth instead"
        )
    return found
