"""The profiles that Berth keeps in oMLX, so that names which differ only in request settings share
one load. The rules are in docs/design.md, "Engine options on oMLX".

A profile is a set of settings of one model. oMLX uses it for each request under the name
`<model>:<profile>`, on top of what it has saved for the model itself, and without another load. Its
name follows from its settings, so other settings make another profile, and a request that runs
keeps its own.

Only a profile that Berth has made is ever changed or removed. Which those are is on disk.

oMLX looks for a request's profile more than once, and when it has gone in between, it uses its own
defaults and says nothing. So one that a request may be using is never deleted, and is put right in
place, which oMLX does in one step.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote

from berth.instance import EngineError
from berth.omlx_options import is_set, shown
from berth.workloads_file import replace_file

log = logging.getLogger(__name__)

FILE_NAME = "omlx-profiles.json"
"""In the data folder."""
PREFIX = "berth-"

Call = Callable[..., Awaitable[tuple[int, Any]]]
"""`Omlx._call`: a method, a path, and `body` by name."""
Applied = Callable[[str], Awaitable[str | None]]
"""The profile that is applied to this model itself, as oMLX says now."""


class NoProfile(EngineError):
    """oMLX cannot have a profile with these settings. The message is the reason."""

    def __init__(self, reason: str, *, lasting: bool = False) -> None:
        super().__init__(reason)
        self.lasting = lasting
        """It is the settings themselves, so trying again is no use."""


def name_for(settings: Mapping[str, Any]) -> str:
    """The profile's name for these settings, by oMLX's names. Up to 32 characters are allowed."""
    text = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    return PREFIX + hashlib.sha256(text.encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Profile:
    """One as oMLX gives it."""

    name: str
    api_name: str | None
    """What a request names it by. oMLX picks another one than was asked for when it is taken."""
    exposed: bool
    """Whether a request can name it at all."""
    settings: Mapping[str, Any]

    def gives(self, settings: Mapping[str, Any]) -> bool:
        """Whether a request under the name for these settings gets exactly them."""
        return (
            self.exposed
            and self.name == self.api_name == name_for(settings)
            and self.settings.keys() == settings.keys()
            and all(_is_same(self.settings[name], value) for name, value in settings.items())
        )


def _is_same(saved: Any, value: Any) -> bool:
    if isinstance(value, dict | list):  # to Python [1] == [True]
        return json.dumps(saved, sort_keys=True) == json.dumps(value, sort_keys=True)
    return is_set(saved, value)


def _profile(one: Mapping[str, Any]) -> Profile:
    """Raises KeyError, TypeError or AttributeError when it is not what oMLX sends."""
    settings = one["settings"]
    if not isinstance(settings, dict):
        raise TypeError
    return Profile(
        str(one["name"]), one.get("api_name"), one.get("expose_as_model") is True, settings
    )


class OwnProfiles:
    """The names of the profiles that Berth has made in oMLX, on disk, for all engines.

    One is written down before it is made, so that a crash in between leaves none that is forgotten.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._all: dict[str, dict[str, frozenset[str]]] = {}
        """By engine and oMLX's name for the model. It keeps them by that too, whatever folder the
        name stands for."""
        self._writing = asyncio.Lock()

    @classmethod
    def read(cls, path: Path) -> Self:
        """Never raises: Berth starts all the same."""
        kept = cls(path)
        try:
            kept._all = _parse(json.loads(path.read_bytes()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            log.error(
                "%s in the data folder cannot be read, so the profiles that Berth has made in oMLX "
                "are not removed; delete those there that begin with %s and are not needed",
                path.name,
                PREFIX,
            )
        return kept

    def of(self, engine: str) -> Mapping[str, frozenset[str]]:
        """By model."""
        return self._all.get(engine, {})

    async def add(self, engine: str, model: str, name: str) -> None:
        """Returns once it is on disk. Raises NoProfile when it cannot be written."""
        async with self._writing:
            names = self.of(engine).get(model, frozenset())
            if name in names:
                return
            new = self._with(engine, model, names | {name})
            if not await self._write(new):
                raise NoProfile("the data folder cannot be written")
            self._all = new

    async def forget(self, engine: str, model: str, name: str) -> None:
        """When it cannot be written, Berth asks oMLX for this one again after its next start."""
        async with self._writing:
            names = self.of(engine).get(model, frozenset())
            self._all = self._with(engine, model, names - {name})
            await self._write(self._all)

    def _with(
        self, engine: str, model: str, names: frozenset[str]
    ) -> dict[str, dict[str, frozenset[str]]]:
        models = {**self.of(engine), model: names}
        return self._all | {engine: {name: some for name, some in models.items() if some}}

    async def _write(self, new: Mapping[str, Mapping[str, frozenset[str]]]) -> bool:
        engines = {
            engine: {model: sorted(names) for model, names in models.items()}
            for engine, models in new.items()
            if models
        }
        text = json.dumps({"version": 1, "engines": engines}, indent=2) + "\n"
        try:
            await asyncio.to_thread(replace_file, self._path, text)
        except OSError as error:
            log.error("%s cannot be written: %s", self._path.name, error.strerror)
            return False
        return True


def _parse(content: Any) -> dict[str, dict[str, frozenset[str]]]:
    if content["version"] != 1:
        raise ValueError("another version")
    found = {
        engine: {model: frozenset(names) for model, names in models.items()}
        for engine, models in content["engines"].items()
    }
    names = [name for models in found.values() for some in models.values() for name in some]
    if not all(name.startswith(PREFIX) for name in names):
        raise ValueError("a name that is not Berth's")
    return found


class Profiles:
    """Those of the models of one oMLX. Whatever `call` raises goes through."""

    def __init__(self, engine: str, own: OwnProfiles, call: Call, applied: Applied) -> None:
        self._engine = engine
        self._own = own
        self._call = call
        self._applied = applied

    async def of(self, model: str) -> dict[str, Profile]:
        """By name, also the operator's. Raises NoProfile when oMLX does not show them."""
        status, answer = await self._call("GET", _path(model))
        if status != 200:
            raise NoProfile("oMLX does not show the profiles of the model")
        try:
            return {one.name: one for one in map(_profile, answer["profiles"])}
        except (KeyError, TypeError, AttributeError):
            raise NoProfile("Berth does not understand oMLX's list of profiles") from None

    async def make(self, model: str, settings: Mapping[str, Any]) -> str:
        """Gives the name of a profile with exactly these settings, once oMLX has shown it. Raises
        NoProfile. What was written down stays so then: oMLX can have it although it failed."""
        name = name_for(settings)
        all_there = await self.of(model)
        there = all_there.get(name)
        if there is not None and there.gives(settings):
            return name
        if there is not None and name not in self._own.of(self._engine).get(model, ()):
            raise NoProfile(
                f"there is another one named {name}, which Berth did not make; delete it there"
            )
        for other in all_there.values():
            if other.api_name == name != other.name:
                raise NoProfile(
                    f"the profile {other.name} there has its name for requests, as one of Berth's "
                    f"that was renamed; delete that one there, or name it {name} again"
                )

        body = {"api_name": name, "settings": dict(settings), "expose_as_model": True}
        if there is not None:
            await self._check_not_applied(model, name)
            status, answer = await self._call("PUT", f"{_path(model)}/{name}", body=body)
        else:
            await self._own.add(self._engine, model, name)
            body |= {"name": name, "display_name": name}
            status, answer = await self._call("POST", _path(model), body=body)
        if status != 200:
            raise _refusal(status, settings)
        try:
            made = _profile(answer["profile"])
        except (KeyError, TypeError, AttributeError):
            made = None
        if made is None or not made.gives(settings):
            if there is None:  # so no request has used it
                await self._delete(model, name)
            raise _refusal(status, settings)
        log.info("engine %s: made the profile %s for %s", self._engine, name, model)
        return name

    async def remove(self, model: str, name: str) -> None:
        """One of Berth's own, of a model that oMLX has just listed: for any other it says `404`
        too. Raises NoProfile when it may be there still."""
        await self._check_not_applied(model, name)
        await self._delete(model, name)
        await self._own.forget(self._engine, model, name)
        log.info("engine %s: removed the profile %s of %s", self._engine, name, model)

    async def _check_not_applied(self, model: str, name: str) -> None:
        """oMLX would forget that its settings are in those of the model, and they would stay."""
        if await self._applied(model) == name:
            raise NoProfile("it is applied to the model itself, so Berth leaves it as it is")

    async def _delete(self, model: str, name: str) -> None:
        status, _ = await self._call("DELETE", f"{_path(model)}/{name}")
        if status not in (200, 404):
            raise NoProfile("oMLX does not delete a profile that Berth made")


def _refusal(status: int, settings: Mapping[str, Any]) -> NoProfile:
    if status == 200:
        return NoProfile("it does not keep these settings as they are given", lasting=True)
    if status in (400, 422):
        return NoProfile(f"it refuses {shown(settings)}: a value cannot be used", lasting=True)
    if status == 409:
        return NoProfile("another model or profile there has the name that Berth needs for it")
    return NoProfile("it could not make one; its own log says why")


def _path(model: str) -> str:
    return f"/admin/api/models/{quote(model, safe='')}/profiles"
