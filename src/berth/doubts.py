"""Which files the catalog's last inventory may be wrong about.

While the catalog does not answer, a load may use the paths of the last inventory. An update
replaces files in place, so once prepare has said something else than the inventory, the same path
can hold half a file, or another revision of another size. That has to outlive the load that heard
it and a restart of Berth, since the inventory on disk does too.

A load does not wait for the disk. A release does, because the catalog changes the files after it.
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


class NotKept(Exception):
    """A doubt is not on disk, so it would not outlive Berth. The message says why."""


class Doubts:
    """By alias, the revisions in an inventory that prepare has contradicted, or whose files the
    catalog has had released.

    Only prepare saying "ready" with that same revision takes a doubt away. The alias's next
    revision in the inventory is another matter, and not in doubt.
    """

    def __init__(self, path: Path | None = None) -> None:
        """Without `path` they are only kept in memory."""
        self._path = path
        self._revisions: dict[str, frozenset[str]] = {}
        """Without empty ones, so that it can be compared with the next."""
        self._on_disk: dict[str, frozenset[str]] = {}
        self._replacing_it: dict[str, frozenset[str]] | None = None
        """What is being written. Until that is over, either of the two may be on disk."""
        self._unreadable = False
        self._why_not_kept: str | None = None
        """Why the last write failed, or why there will be none."""
        self._saving: asyncio.Task[None] | None = None

    @classmethod
    def read(cls, path: Path) -> Self:
        """Never raises: Berth starts all the same, and is then in doubt about everything."""
        doubts = cls(path)
        with suppress(FileNotFoundError):
            try:
                kept = _parse(path.read_bytes())
                doubts._revisions, doubts._on_disk = kept, dict(kept)
            except FileNotFoundError:
                raise
            except (OSError, ValueError) as error:
                doubts._unreadable = True
                if isinstance(error, OSError):
                    # Unlike a broken file, it may be readable at the next start.
                    doubts._why_not_kept = f"Berth cannot read {path.name} in its data folder"
                log.error(
                    "%s in the data folder cannot be read, so nothing is loaded while the catalog "
                    "does not answer; delete it while the catalog answers, and restart Berth",
                    path.name,
                )
        return doubts

    def about(self, load: Resolved) -> bool:
        """Whether the inventory's paths for this load may be wrong."""
        return self._unreadable or any(
            revision in self._revisions.get(alias, ()) for _, alias, revision in _parts(load)
        )

    def learn(self, load: Resolved, answer: Ready | Copying) -> None:
        """What prepare answered for `load`, which is as the inventory has it."""
        if isinstance(answer, Copying):
            # It does not say which file. One without a path in the inventory cannot be misused.
            for role, alias, revision in _parts(load):
                if _has_path(load, role):
                    self._add(alias, revision)
        else:
            other = [
                (alias, revision)
                for role, alias, revision in _parts(load)
                if answer.revisions.get(role) != revision
            ]
            for _, alias, revision in _parts(load):
                if (alias, revision) not in other:
                    self._put(alias, self._revisions.get(alias, frozenset()) - {revision})
            if not other and answer.revisions != load.revisions:
                other = [(load.alias, load.revisions[MODEL])]  # it now needs one more file
            for alias, revision in other:
                self._add(alias, revision)
        self._save_soon()

    async def expect_change(self, alias: str, revisions: Iterable[str], limit_s: float) -> None:
        """The catalog is about to replace or remove this alias's files, and may stop answering
        before it has. `revisions` are all those an inventory has a path for, the one on disk
        included.

        Returns once this would outlive a crash of Berth. Raises NotKept when it cannot be written,
        or not within `limit_s`. It counts from now on all the same, and the writing goes on.
        """
        expected = frozenset(revisions)
        if not expected:
            return
        self._put(alias, expected)
        self._save_soon()
        if self._path is None:
            return
        if self._unreadable:
            if self._why_not_kept is not None:
                raise NotKept(self._why_not_kept)
            return  # A broken file puts everything in doubt after a restart too.
        if self._saving is not None and not self._is_kept(alias, expected):
            await asyncio.wait([self._saving], timeout=limit_s)
        if not self._is_kept(alias, expected):
            raise NotKept(
                self._why_not_kept or f"Berth is still writing {self._path.name} in its data folder"
            )

    def _is_kept(self, alias: str, expected: frozenset[str]) -> bool:
        """Prepare may have ended the doubt meanwhile. Then there is nothing to keep."""
        still = expected & self._revisions.get(alias, frozenset())
        either = [self._on_disk]
        if self._replacing_it is not None:
            either.append(self._replacing_it)
        return all(still <= one.get(alias, frozenset()) for one in either)

    def _add(self, alias: str, revision: str) -> None:
        self._put(alias, self._revisions.get(alias, frozenset()) | {revision})

    def _put(self, alias: str, revisions: frozenset[str]) -> None:
        if revisions:
            self._revisions[alias] = revisions
        else:
            self._revisions.pop(alias, None)

    async def close(self) -> None:
        if self._saving is not None:
            await self._saving

    def _save_soon(self) -> None:
        """In a task of its own, which goes on when the load that heard it is given up."""
        if self._path is None or self._unreadable or self._revisions == self._on_disk:
            return
        if self._saving is None or self._saving.done():
            self._why_not_kept = None
            self._saving = asyncio.create_task(self._save(self._path))

    async def _save(self, path: Path) -> None:
        while self._revisions != self._on_disk:
            now = self._replacing_it = dict(self._revisions)
            text = json.dumps({alias: sorted(each) for alias, each in now.items()}, indent=2)
            try:
                await asyncio.to_thread(replace_file, path, text + "\n")
            except OSError as error:
                self._why_not_kept = (
                    f"Berth cannot write {path.name} in its data folder: {error.strerror}"
                )
                return log.error(
                    "%s in the data folder cannot be written: %s; after a restart Berth may load "
                    "files that the catalog was replacing",
                    path.name,
                    error.strerror,
                )
            finally:
                self._replacing_it = None
            self._on_disk = now
        return None


def _parse(data: bytes) -> dict[str, frozenset[str]]:
    """Raises ValueError."""
    kept = json.loads(data)
    if not isinstance(kept, dict):
        raise ValueError
    found = {}
    for alias, revisions in kept.items():
        if isinstance(revisions, str):
            revisions = [revisions]  # until 2026-12-23 there was one for each alias
        if not isinstance(revisions, list) or not all(isinstance(r, str) for r in revisions):
            raise ValueError
        if revisions:
            found[alias] = frozenset(revisions)
    return found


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
