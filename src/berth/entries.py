"""The registered models, model defaults and workloads Berth serves now, and every change to them.

An edit is checked against the host config and the model files, written, and then used at once.
Edits run one at a time. Each names the version it was based on, so of two made on the same one only
the first succeeds. Which rules a save has to pass: docs/design.md, "Workloads, the management API
and the UI".
"""

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from berth.resolve import (
    Checked,
    ResidentsDoNotFit,
    Resolved,
    Section,
    resolve_file,
    switching,
    with_recorded_draft,
)
from berth.workloads_file import (
    FILE_NAME,
    ModelDefault,
    RegisteredModel,
    Workload,
    WorkloadsFile,
    version_of,
    write_workloads_file,
)

log = logging.getLogger(__name__)

SECTIONS: tuple[Section, ...] = ("models", "model_defaults", "workloads")

Entry = RegisteredModel | ModelDefault | Workload
Names = dict[Section, list[str]]


class NotSaved(Exception):
    """An edit that was not made. Nothing has changed."""


class Stale(NotSaved):
    """It was based on a version that is not the current one."""


class NoSuchEntry(NotSaved):
    pass


class CannotServe(NotSaved):
    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


@dataclass
class NeedsConfirming(NotSaved):
    """It does more than change the one entry, so the user has to agree first."""

    unavailable: dict[str, list[str]]
    """Names that can be served now and could not be any more, with the reasons."""
    switches_with: list[str]
    """Workloads that would switch one model of a multi-model engine back and forth with it."""
    replaces: Names
    """Entries an import would remove or change."""


class Entries:
    def __init__(
        self,
        checked: Checked,
        use: Callable[[Mapping[str, Resolved], Mapping[str, Sequence[str]]], None],
    ) -> None:
        """`use` is given the names to serve after each change (`LoadRunner.set_names`)."""
        self.checked = checked
        self.version = version_of(checked.file)
        self.trouble: list[str] = []
        """Why the entries could not be checked again. Berth goes on with what it had."""
        self._use = use
        self._path = checked.config.data_dir / FILE_NAME
        self._one_at_a_time = asyncio.Lock()
        self._running: set[asyncio.Task[None]] = set()

    async def save(
        self, section: Section, name: str, entry: Entry, version: str, confirmed: bool
    ) -> None:
        def change(file: WorkloadsFile) -> WorkloadsFile:
            if section == "workloads" and name in file.models:
                raise CannotServe([f"{name} is the alias of a model; give the workload another"])
            saved = _with(file, section, getattr(file, section) | {name: entry})
            return _with_recorded_drafts(saved, {section: [name]})

        def review(before: Checked, after: Checked) -> None:
            own = after.reasons(section, name)
            if section == "model_defaults":
                own += after.reasons("models", name)
            if own:
                raise CannotServe(own)
            unavailable = _newly_unavailable(before, after)
            others = switching(after).get(name, []) if section == "workloads" else []
            already = switching(before).get(name, [])
            others = [other for other in others if other not in already]
            if (unavailable or others) and not confirmed:
                raise NeedsConfirming(unavailable, others, {})

        await self._edit(version, change, review, f"saved {section}.{name}")

    async def delete(self, section: Section, name: str, version: str, confirmed: bool) -> None:
        def change(file: WorkloadsFile) -> WorkloadsFile:
            entries = dict(getattr(file, section))
            if entries.pop(name, None) is None:
                raise NoSuchEntry
            return _with(file, section, entries)

        def review(before: Checked, after: Checked) -> None:
            if (unavailable := _newly_unavailable(before, after)) and not confirmed:
                raise NeedsConfirming(unavailable, [], {})

        await self._edit(version, change, review, f"deleted {section}.{name}")

    async def replace(self, file: WorkloadsFile, version: str, confirmed: bool) -> None:
        """Use an exported file instead. What it has that cannot be served is kept."""

        def review(before: Checked, after: Checked) -> None:
            replaces: Names = {}
            for section in SECTIONS:
                old, new = getattr(before.file, section), getattr(after.file, section)
                if lost := [name for name in old if old[name] != new.get(name)]:
                    replaces[section] = lost
            if replaces and not confirmed:
                raise NeedsConfirming({}, [], replaces)

        def change(_: WorkloadsFile) -> WorkloadsFile:
            return _with_recorded_drafts(file, {part: getattr(file, part) for part in SECTIONS})

        await self._edit(version, change, review, "imported all entries")

    async def refresh(self) -> None:
        """Look at the model files again: they may have come, changed or gone."""
        async with self._one_at_a_time:
            try:
                after = await asyncio.to_thread(self._resolve, self.checked.file)
            except ResidentsDoNotFit as problem:
                self.trouble = [str(refusal) for refusal in problem.refusals]
                return
            self._change_to(after)

    async def _edit(
        self,
        version: str,
        change: Callable[[WorkloadsFile], WorkloadsFile],
        review: Callable[[Checked, Checked], None],
        what: str,
    ) -> None:
        async def edit() -> None:
            async with self._one_at_a_time:
                if version != self.version:
                    raise Stale
                file = change(self.checked.file)
                before, after = await asyncio.to_thread(self._compare, file)
                review(before, after)
                await asyncio.to_thread(write_workloads_file, self._path, file)
                self._change_to(after)
                log.info("%s", what)

        # A client that leaves must not stop an edit between the file and what is served.
        await _to_the_end(edit(), self._running)

    def _compare(self, file: WorkloadsFile) -> tuple[Checked, Checked]:
        """What is served now, looked at again so that the edit is not blamed for a file that has
        gone meanwhile, and what would be."""
        try:
            before = self._resolve(self.checked.file)
        except ResidentsDoNotFit:
            before = self.checked
        try:
            return before, self._resolve(file)
        except ResidentsDoNotFit as problem:
            raise CannotServe([refusal.reason for refusal in problem.refusals]) from None

    def _resolve(self, file: WorkloadsFile) -> Checked:
        now = self.checked
        return resolve_file(now.config, now.config_name, file, now.measured)

    def _change_to(self, checked: Checked) -> None:
        now = self.checked
        if (checked.names, checked.rejected) != (now.names, now.rejected):
            self._use(checked.names, checked.rejected)
        self.checked = checked
        self.version = version_of(checked.file)
        self.trouble = []


def _with(file: WorkloadsFile, section: Section, entries: Mapping[str, Entry]) -> WorkloadsFile:
    return file.model_copy(update={section: dict(entries)})


def _with_recorded_drafts(
    file: WorkloadsFile, saved: Mapping[Section, Iterable[str]]
) -> WorkloadsFile:
    """The file with the choice of a draft written into the entries that are being saved."""
    defaults = {
        alias: with_recorded_draft(file, alias, file.model_defaults[alias])
        for alias in saved.get("model_defaults", ())
    }
    # A workload may take the name from its model's default, so those come first.
    file = _with(file, "model_defaults", file.model_defaults | defaults)
    workloads = {
        name: with_recorded_draft(file, file.workloads[name].alias, file.workloads[name])
        for name in saved.get("workloads", ())
    }
    return _with(file, "workloads", file.workloads | workloads)


def _newly_unavailable(before: Checked, after: Checked) -> dict[str, list[str]]:
    """Names that are served before and get a reason they did not have.

    One whose file is missing has a reason and still answers while it is loaded, so being rejected
    counts as well.
    """
    found = {}
    for name in before.names:
        section: Section = "workloads" if name in after.file.workloads else "models"
        reasons = after.reasons(section, name)
        if name in after.rejected or (reasons and not before.reasons(section, name)):
            found[name] = reasons
    return found


async def _to_the_end(work: Coroutine[Any, Any, None], running: set[asyncio.Task[None]]) -> None:
    task = asyncio.create_task(work)
    running.add(task)

    def done(task: asyncio.Task[None]) -> None:
        running.discard(task)
        if not task.cancelled():
            task.exception()  # seen, also when nobody waits for it any more

    task.add_done_callback(done)
    await asyncio.shield(task)
