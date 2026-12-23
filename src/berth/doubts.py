"""Which files the catalog's last inventory may be wrong about.

While the catalog does not answer, a load may use the paths of the last inventory. An update
replaces files in place, so once prepare has said something else than the inventory, the same path
can hold half a file, or another revision of another size. That has to outlive the load that heard
it and a restart of Berth, since the inventory on disk does too.
"""

import asyncio
import json
import logging
from collections.abc import Iterable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Self

from berth.catalog import Copying, Ready
from berth.inventory import DRAFT, MODEL, PROJECTOR
from berth.resolve import Resolved
from berth.workloads_file import replace_file

log = logging.getLogger(__name__)

FILE_NAME = "catalog-doubts.json"
"""In the data folder."""


class Doubts:
    """By alias, the revision in the inventory that prepare has contradicted, or whose files the
    catalog has had released.

    Only prepare saying "ready" with that same revision takes a doubt away. The alias's next
    revision in the inventory is another matter, and not in doubt.
    """

    def __init__(self, path: Path | None = None) -> None:
        """Without `path` they are only kept in memory."""
        self._path = path
        self._revisions: dict[str, str] = {}
        self._on_disk: dict[str, str] = {}
        self._unreadable = False
        self._saving: asyncio.Task[None] | None = None

    @classmethod
    def read(cls, path: Path) -> Self:
        """Never raises: Berth starts all the same, and is then in doubt about everything."""
        doubts = cls(path)
        with suppress(FileNotFoundError):
            try:
                kept = json.loads(path.read_bytes())
                if not isinstance(kept, dict) or not all(isinstance(r, str) for r in kept.values()):
                    raise ValueError
                doubts._revisions, doubts._on_disk = kept, dict(kept)
            except FileNotFoundError:
                raise
            except (OSError, ValueError):
                doubts._unreadable = True
                log.error(
                    "%s in the data folder cannot be read, so nothing is loaded while the catalog "
                    "does not answer; delete it while the catalog answers, and restart Berth",
                    path.name,
                )
        return doubts

    def about(self, load: Resolved) -> bool:
        """Whether the inventory's paths for this load may be wrong."""
        return self._unreadable or any(
            self._revisions.get(alias) == revision for _, alias, revision in _parts(load)
        )

    def learn(self, load: Resolved, answer: Ready | Copying) -> None:
        """What prepare answered for `load`, which is as the inventory has it."""
        if isinstance(answer, Copying):
            # It does not say which file. One without a path in the inventory cannot be misused.
            for role, alias, revision in _parts(load):
                if _has_path(load, role):
                    self._revisions[alias] = revision
        else:
            other = [
                (alias, revision)
                for role, alias, revision in _parts(load)
                if answer.revisions.get(role) != revision
            ]
            for _, alias, revision in _parts(load):
                if (alias, revision) not in other and self._revisions.get(alias) == revision:
                    del self._revisions[alias]
            if not other and answer.revisions != load.revisions:
                other = [(load.alias, load.revisions[MODEL])]  # it now needs one more file
            self._revisions.update(other)
        self._save_soon()

    def expect_change(self, alias: str, served: Iterable[Resolved]) -> None:
        """The catalog is about to replace or remove this alias's files, and may stop answering
        before it has. `served` are the loads that use them, as the inventory has them."""
        for load in served:
            for role, part, revision in _parts(load):
                if part == alias and _has_path(load, role):
                    self._revisions[alias] = revision
        self._save_soon()

    async def close(self) -> None:
        if self._saving is not None:
            await self._saving

    def _save_soon(self) -> None:
        """In a task of its own, which goes on when the load that heard it is given up."""
        if self._path is None or self._unreadable or self._revisions == self._on_disk:
            return
        if self._saving is None or self._saving.done():
            self._saving = asyncio.create_task(self._save(self._path))

    async def _save(self, path: Path) -> None:
        while self._revisions != self._on_disk:
            now = dict(self._revisions)
            try:
                await asyncio.to_thread(replace_file, path, json.dumps(now, indent=2) + "\n")
            except OSError as error:
                return log.error(
                    "%s in the data folder cannot be written: %s; after a restart Berth may load "
                    "files that the catalog was replacing",
                    path.name,
                    error.strerror,
                )
            self._on_disk = now
        return None


def _parts(load: Resolved) -> Iterator[tuple[str, str, str]]:
    """Role, alias and revision of each file the load uses."""
    for role, alias in load.aliases.items():
        if role in load.revisions:
            yield role, alias, load.revisions[role]


def _has_path(load: Resolved, role: str) -> bool:
    if role == PROJECTOR:
        return load.projector is not None
    if role == DRAFT:
        return load.draft is not None and load.draft.path is not None
    return load.model is not None  # the inventory has the model's other files with it
