"""On disk: which settings of oMLX's models Berth has changed for the engine options of a profile,
and what was there before. When each is written and put back is in `berth.omlx_options`.
"""

import asyncio
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Self

from berth.instance import EngineError
from berth.omlx_options import Replaced
from berth.workloads_file import replace_file

log = logging.getLogger(__name__)

FILE_NAME = "omlx-settings.json"
"""In the data folder."""


class SettingsBefore:
    """What Berth has changed in the settings of oMLX's models, on disk, for all engines.

    It is written before oMLX is, so that a crash in between loses nothing.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._all: dict[str, dict[str, dict[str, Replaced]]] = {}
        """By engine and model folder, then by oMLX's name for the setting."""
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
                "%s in the data folder cannot be read, so what engine options have changed in "
                "oMLX's settings of a model is not put back; look at them there",
                path.name,
            )
        return kept

    def of(self, engine: str, model: str) -> Mapping[str, Replaced]:
        return self._all.get(engine, {}).get(model, {})

    async def keep(self, engine: str, model: str, replaced: Mapping[str, Replaced]) -> None:
        """Returns once it is on disk. Raises EngineError when it cannot be written."""
        async with self._writing:
            if self.of(engine, model) == replaced:
                return
            models = {**self._all.get(engine, {}), model: dict(replaced)}
            new = self._all | {engine: {path: one for path, one in models.items() if one}}
            try:
                await asyncio.to_thread(replace_file, self._path, _text(new))
            except OSError as error:
                log.error("%s cannot be written: %s", self._path.name, error.strerror)
                raise EngineError("the data folder cannot be written") from None
            self._all = new


def _text(engines: Mapping[str, Mapping[str, Mapping[str, Replaced]]]) -> str:
    kept = {
        engine: {
            model: {
                name: {"before": one.before, "written": one.written}
                for name, one in settings.items()
            }
            for model, settings in models.items()
        }
        for engine, models in engines.items()
        if models
    }
    return json.dumps({"version": 1, "engines": kept}, indent=2) + "\n"


def _parse(content: Any) -> dict[str, dict[str, dict[str, Replaced]]]:
    if content["version"] != 1:
        raise ValueError("another version")
    return {
        engine: {
            model: {
                name: Replaced(one["before"], tuple(one["written"]))
                for name, one in settings.items()
            }
            for model, settings in models.items()
        }
        for engine, models in content["engines"].items()
    }
