"""The registered models, model defaults and workloads Berth serves now, the settings it keeps
itself, and every change to them.

An edit is checked against the host config and the model files, written, and then used at once.
Edits run one at a time. Each names the version it was based on, so of two made on the same one only
the first succeeds. With the catalog source, each new inventory goes the same way, and the last one
that could be used is kept on disk. Which rules a save has to pass: docs/design.md, "Workloads, the
management API and the UI".
"""

import asyncio
import logging
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Protocol

from berth import logs, settings
from berth.client_side import ClientSide
from berth.host_config import Address, Engine, HostConfig, OneModelEngine, conflicts
from berth.inventory import FILE_NAME as INVENTORY
from berth.inventory import Inventory, write_cache
from berth.key_store import KeyStore
from berth.loads import NotPossible
from berth.resolve import (
    Checked,
    ResidentsDoNotFit,
    Resolved,
    Section,
    budget_problems,
    no_program,
    resolve_file,
    switching,
    with_recorded_draft,
)
from berth.tasks import to_the_end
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


class FromCatalog(NotSaved):
    """The models are the catalog's, so there is nothing to register or delete here."""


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


class CatalogSide(Protocol):
    """What follows a change of the settings for the catalog (`berth.hooks`)."""

    problem: str | None

    def prepare(self, address: Address | None) -> None: ...
    def drop(self) -> None: ...
    async def change(self, config: HostConfig) -> None: ...


class EnginesSide(Protocol):
    """What has to be done around a change of the engines (`berth.load_runner`)."""

    def close_engines(self, config: HostConfig) -> None: ...
    def open_engines(self) -> None: ...


class Entries:
    def __init__(
        self,
        checked: Checked,
        use: Callable[[Mapping[str, Resolved], Mapping[str, Sequence[str]], HostConfig], None],
        with_a_load: Callable[[], Collection[str]] = lambda: (),
        engines: EnginesSide | None = None,
    ) -> None:
        """`use` is given the names to serve after each change, and the config with the settings to
        go by (`LoadRunner.set_names`). `with_a_load` gives those that have one now
        (`LoadRunner.names_with_a_load`)."""
        self.checked = checked
        self.version = version_of(checked.file)
        self.trouble: list[str] = []
        """Why the entries could not be checked again. Berth goes on with what it had."""
        self.catalog: CatalogSide | None = None
        """With the catalog source, once Berth listens for the catalog."""
        self.clients: ClientSide | None = None
        """Once Berth listens for clients."""
        self._use = use
        self._engines = engines
        self._with_a_load = with_a_load
        self._versions = checked.versions
        """The latest ones of the engines' programs."""
        self._offered = checked.inventory
        """The latest inventory. It is not in use while the resident models do not fit with it."""
        self._cached = checked.inventory
        """The one on disk."""
        self.keys = checked.keys
        self._path = checked.config.data_dir / FILE_NAME
        self._cache = checked.config.data_dir / INVENTORY
        self._one_at_a_time = asyncio.Lock()
        self._running: set[asyncio.Task[None]] = set()

    async def save(
        self, section: Section, name: str, entry: Entry, version: str, confirmed: bool
    ) -> None:
        def change(now: Checked) -> WorkloadsFile:
            if section == "workloads" and name in now.models:
                raise CannotServe([f"{name} is the alias of a model; give the workload another"])
            saved = _with(now.file, section, getattr(now.file, section) | {name: entry})
            return _with_recorded_drafts(now, saved, {section: [name]})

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

        self._check_source(section)
        await self._edit(version, change, review, f"saved {section}.{name}")

    async def delete(self, section: Section, name: str, version: str, confirmed: bool) -> None:
        def change(now: Checked) -> WorkloadsFile:
            entries = dict(getattr(now.file, section))
            if entries.pop(name, None) is None:
                raise NoSuchEntry
            return _with(now.file, section, entries)

        def review(before: Checked, after: Checked) -> None:
            if (unavailable := _newly_unavailable(before, after)) and not confirmed:
                raise NeedsConfirming(unavailable, [], {})

        self._check_source(section)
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

        def change(now: Checked) -> WorkloadsFile:
            saved = {part: getattr(file, part) for part in SECTIONS}
            return _with_recorded_drafts(now, file, saved)

        await self._edit(version, change, review, "imported all entries")

    @property
    def settings_version(self) -> str:
        return settings.version_of(self.checked.all_settings, self.checked.bad_settings)

    @property
    def problems(self) -> list[str]:
        """What is wrong on this host, and not with one entry."""
        now = self.checked
        found = [str(one) for one in now.host_problems()] + self.trouble
        found += [str(one) for one in self.keys.problems(now.config, now.sign_in)]
        if self.catalog is not None and self.catalog.problem is not None:
            found.append(self.catalog.problem)
        return found

    def take_over(self) -> None:
        """At the first start: the settings and keys of the host config are Berth's own from now
        on, and so is the inventory that an earlier Berth kept elsewhere."""
        now = self.checked
        self.keys.write_taken()
        if now.inventory is not None and not self._cache.exists():
            try:
                write_cache(self._cache, now.inventory)
            except OSError as error:
                log.error("%s cannot be written: %s", INVENTORY, error.strerror)
        if not self._path.exists():
            try:
                write_workloads_file(self._path, now.file)
            except OSError as error:
                log.error("%s cannot be written: %s", FILE_NAME, error.strerror)
        # Those that cannot be used are left in the file, for whoever repairs them.
        if now.has_settings or now.bad_settings:
            return
        name = settings.FILE_NAME
        try:
            settings.write(now.config.data_dir / name, now.all_settings)
        except OSError as error:
            log.error("%s cannot be written: %s", name, error.strerror)
            return
        now.has_settings = True
        log.info(
            "%s now has the settings of %s that can be changed in the web UI, and is what counts "
            "for them from now on",
            name,
            now.config_name,
        )

    async def save_settings(self, new: settings.Settings, version: str, confirmed: bool) -> None:
        """All of them. What is loaded stays until it is idle, also when it no longer fits."""

        def review(before: Checked, after: Checked) -> None:
            if (unavailable := _newly_unavailable(before, after)) and not confirmed:
                raise NeedsConfirming(unavailable, [], {})

        path = self.checked.config.data_dir / settings.FILE_NAME
        await self._edit(
            version,
            lambda now: now.file,
            review,
            "saved the settings",
            new=new,
            write=lambda _: settings.write(path, self._to_keep(new)),
        )

    def _to_keep(self, new: settings.Settings) -> settings.Settings:
        """With the addresses that are known to work, until the new ones are too."""
        return new if self.clients is None else self.clients.kept.in_place(new)

    async def keep_addresses(self, trial: int) -> None:
        """The new addresses work. Raises OSError when they cannot be written."""

        async def keep() -> None:
            async with self._one_at_a_time:
                if (clients := self._on_trial(trial)) is None:
                    return
                now = self.checked
                path = now.config.data_dir / settings.FILE_NAME
                try:
                    await asyncio.to_thread(settings.write, path, now.all_settings)
                except OSError as error:
                    log.error("%s cannot be written: %s", path.name, error.strerror)
                    raise
                await clients.keep()

        await to_the_end(keep(), self._running)

    async def leave_new_addresses(self, trial: int) -> None:
        """Nobody has shown that they work. The file still has those from before."""
        async with self._one_at_a_time:
            if (clients := self._on_trial(trial)) is None:
                return
            now, before = self.checked, clients.kept
            kept = before.in_place(now.all_settings)
            config = before.in_place(now.config)
            self._change_to(replace(now, config=config, kept_settings=kept))
            await clients.gone_back()

    def _on_trial(self, trial: int) -> ClientSide | None:
        clients = self.clients
        ours = clients is not None and clients.until is not None and clients.trial == trial
        return clients if ours else None

    async def refresh(self) -> None:
        """Look at the model files again: they may have come, changed or gone."""
        async with self._one_at_a_time:
            await self._look_again()

    async def use_inventory(self, inventory: Inventory, url: str | None) -> None:
        """The catalog's latest, and the address it came from. It changes no entry."""

        async def change() -> None:
            async with self._one_at_a_time:
                now = self.checked
                if url != now.config.catalog.url:
                    return  # an edit was before it: these are the models of another catalog
                self._offered = inventory
                same = now.inventory is not None and now.inventory.models == inventory.models
                if same and not now.kept - set(self._with_a_load()) and not self.trouble:
                    now.inventory = inventory  # only its time is new
                    return
                await self._look_again()

        await to_the_end(change(), self._running)

    def use_versions(self, versions: Mapping[str, str | None]) -> None:
        """Those of the engines' programs now. What a model of the catalog needs can depend on it.
        Nobody waits for this."""
        self._versions = versions
        if self.checked.from_catalog:
            task = asyncio.create_task(self._use_versions())
            self._running.add(task)
            task.add_done_callback(self._running.discard)

    async def _use_versions(self) -> None:
        async with self._one_at_a_time:
            if self.checked.versions != self._versions or self.trouble:
                await self._look_again()

    def revisions_with_a_path(self, alias: str) -> set[str]:
        """Of this alias's files, in every inventory Berth could still load from: the one in use,
        one that an edit could take into use, and the one on disk, which it starts with again."""
        inventories = (self._offered, self.checked.inventory, self._cached)
        return {
            each
            for one in inventories
            if one is not None
            for each in one.revisions_with_a_path(alias)
        }

    async def _look_again(self) -> None:
        with_a_load = self._with_a_load()
        try:
            after = await asyncio.to_thread(
                self._resolve, self.checked.file, self._offered, with_a_load
            )
        except ResidentsDoNotFit as problem:
            why = [str(refusal) for refusal in problem.refusals]
            if self._offered is not self.checked.inventory:
                why = [f"the catalog's latest models are not used: {one}" for one in why]
            if why != self.trouble:
                log.warning("%s", "; ".join(why))
            self.trouble = why
            return
        self._change_to(after)
        await self._write_cache()

    async def _write_cache(self) -> None:
        """Only what is in use goes to disk, so that Berth can start with it."""
        now = self.checked.inventory
        if now is None or not self.checked.from_catalog:
            return
        if self._cached is not None and self._cached.models == now.models:
            return
        try:
            await asyncio.to_thread(write_cache, self._cache, now)
        except OSError as error:
            problem = f"the catalog's models cannot be kept on disk: {error.strerror}"
            log.error("%s", problem)
            self.trouble = [problem]
            return
        self._cached = now

    def _check_source(self, section: Section) -> None:
        if section == "models" and self.checked.from_catalog:
            raise FromCatalog

    async def _edit(
        self,
        version: str,
        change: Callable[[Checked], WorkloadsFile],
        review: Callable[[Checked, Checked], None],
        what: str,
        *,
        new: settings.Settings | None = None,
        write: Callable[[Checked], None] | None = None,
    ) -> None:
        """With `new` it is an edit of the settings, which have a version of their own. `write`
        puts it on disk, in place of the entries."""
        write = write or (lambda after: write_workloads_file(self._path, after.file))

        name = FILE_NAME if new is None else settings.FILE_NAME
        catalog = self.catalog if new is not None else None
        clients = self.clients if new is not None else None
        addresses = settings.Addresses.of(new) if new is not None else None

        async def edit() -> None:
            async with self._one_at_a_time:
                if version != (self.version if new is None else self.settings_version):
                    raise Stale
                with_a_load = self._with_a_load()
                before, after = await asyncio.to_thread(self._compare, change, with_a_load, new)
                review(before, after)
                if catalog is not None:
                    _prepare(catalog, after.config.hooks_listen)
                if clients is not None and addresses is not None:
                    try:
                        await clients.prepare(addresses)
                    except OSError as error:
                        if catalog is not None:
                            catalog.drop()
                        why = f"listen: Berth cannot listen there: {error.strerror}"
                        raise CannotServe([why]) from None
                try:
                    with self._closed_engines(after.config):
                        await asyncio.to_thread(write, after)
                        self._change_to(after)
                except NotPossible as problem:
                    await _drop(catalog, clients)
                    raise CannotServe([str(problem)]) from None
                except OSError as error:
                    # Here, because nobody hears of it when the client has left.
                    log.error("not %s: %s cannot be written: %s", what, name, error.strerror)
                    await _drop(catalog, clients)
                    raise
                if clients is not None and addresses is not None:
                    await clients.change(addresses)
                if catalog is not None:
                    await catalog.change(after.config)
                await self._write_cache()
                log.info("%s", what)

        # A client that leaves must not stop an edit between the file and what is served.
        await to_the_end(edit(), self._running)

    @contextmanager
    def _closed_engines(self, config: HostConfig) -> Iterator[None]:
        """Around a change of the engines, so that nothing is loaded on one while Berth is about to
        lose sight of it. Raises NotPossible when something is."""
        if self._engines is None or config.engines == self.checked.config.engines:
            yield
            return
        self._engines.close_engines(config)
        try:
            yield
        except BaseException:
            self._engines.open_engines()
            raise

    def _compare(
        self,
        change: Callable[[Checked], WorkloadsFile],
        with_a_load: Collection[str],
        new: settings.Settings | None = None,
    ) -> tuple[Checked, Checked]:
        """What is served now, looked at again so that the edit is not blamed for a file that has
        gone meanwhile, and what would be."""
        now = self.checked
        kept = self.clients.kept if self.clients is not None else None
        if new is not None and (wrong := _setting_problems(now, new, self.keys, kept)):
            raise CannotServe(wrong)
        # An edit may be what makes the latest inventory usable. Any other goes on with the last.
        inventories = [self._offered]
        if self._offered is not now.inventory:
            inventories.append(now.inventory)
        refused: ResidentsDoNotFit | None = None
        for inventory in inventories:
            file = change(replace(now, inventory=inventory))
            try:
                after = self._resolve(file, inventory, with_a_load, new)
            except ResidentsDoNotFit as problem:
                refused = problem
                continue
            try:
                return self._resolve(now.file, inventory, with_a_load), after
            except ResidentsDoNotFit:
                return now, after
        assert refused is not None
        raise CannotServe([refusal.reason for refusal in refused.refusals])

    def _resolve(
        self,
        file: WorkloadsFile,
        inventory: Inventory | None,
        with_a_load: Collection[str],
        new: settings.Settings | None = None,
    ) -> Checked:
        """The `new` settings were just checked, so none of them is a bad one."""
        now = self.checked
        config = now.config if new is None else settings.applied(now.config, new)
        versions = {
            name: version
            for name, version in self._versions.items()
            if _same_program(now.config.engines.get(name), config.engines.get(name))
        }
        keep = {
            name: served
            for name in with_a_load
            if now.from_catalog
            and (served := now.names.get(name)) is not None
            and (engine := config.engines.get(served.engine)) is not None
            and engine.type == now.config.engines[served.engine].type
            and file.workloads.get(name) == now.file.workloads.get(name)
            and file.model_defaults.get(served.alias) == now.file.model_defaults.get(served.alias)
        }
        return resolve_file(
            config,
            now.config_name,
            file,
            now.measured,
            inventory,
            keep,
            bad_settings=now.bad_settings if new is None else {},
            # Once they fit, edits are held to it again.
            leave_residents_out=now.residents_left_out,
            has_settings=now.has_settings or new is not None,
            kept_settings=new or now.kept_settings,
            custom=now.custom,
            versions=versions,
            # A new default engine counts at once, also for what is loaded.
            stay=config.models.default_engine == now.config.models.default_engine,
        )

    def _change_to(self, checked: Checked) -> None:
        now = self.checked
        new_settings = checked.config != now.config
        if new_settings or (checked.names, checked.rejected) != (now.names, now.rejected):
            self._use(checked.names, checked.rejected, checked.config)
        if checked.config.log_level != now.config.log_level:
            logs.set_level(checked.config.log_level)
        self.checked = checked
        self.version = version_of(checked.file)
        if checked.inventory is self._offered:
            self.trouble = []


def _same_program(one: Engine | None, other: Engine | None) -> bool:
    """Whether what is known of the version still holds."""
    return (
        isinstance(one, OneModelEngine)
        and isinstance(other, OneModelEngine)
        and (one.type, one.program) == (other.type, other.program)
    )


def _with(file: WorkloadsFile, section: Section, entries: Mapping[str, Entry]) -> WorkloadsFile:
    return file.model_copy(update={section: dict(entries)})


def _with_recorded_drafts(
    now: Checked, file: WorkloadsFile, saved: Mapping[Section, Iterable[str]]
) -> WorkloadsFile:
    """The file with the choice of a draft written into the entries that are being saved."""
    after = replace(now, file=file)
    defaults = {
        alias: with_recorded_draft(after, alias, file.model_defaults[alias])
        for alias in saved.get("model_defaults", ())
    }
    # A workload may take the name from its model's default, so those come first.
    file = _with(file, "model_defaults", file.model_defaults | defaults)
    after = replace(now, file=file)
    workloads = {
        name: with_recorded_draft(after, file.workloads[name].alias, file.workloads[name])
        for name in saved.get("workloads", ())
    }
    return _with(file, "workloads", file.workloads | workloads)


def _prepare(catalog: CatalogSide, address: Address | None) -> None:
    try:
        catalog.prepare(address)
    except OSError as error:
        why = f"hooks_listen: Berth cannot listen there: {error.strerror}"
        raise CannotServe([why]) from None


async def _drop(catalog: CatalogSide | None, clients: ClientSide | None) -> None:
    if catalog is not None:
        catalog.drop()
    if clients is not None:
        await clients.drop()


def _setting_problems(
    now: Checked,
    new: settings.Settings,
    keys: KeyStore,
    kept: settings.Addresses | None,
) -> list[str]:
    """What is wrong with settings that are each fine. After a restart too, Berth has to be able to
    start with them."""
    config = settings.after_a_restart(now.config, new)
    problems = budget_problems(config) + [f"{where}: {why}" for where, why in conflicts(config)]
    if kept is not None and kept.listen != config.listen and not problems:
        # Berth may have to go back there.
        problems += [
            f"{where}: {why}, at its address from before the change. It can use that once the new "
            "address is kept"
            for where, why in conflicts(kept.in_place(config))
        ]
    for name, engine in new.engines.items():
        # One that has lost its program can stay, or no other setting could be edited.
        same = now.all_settings.engines.get(name) == engine
        if isinstance(engine, OneModelEngine) and not config.engines[name].program and not same:
            problems.append(f"engines.{name}.program: {no_program(engine)}")
    for folder in new.models.folders:
        # One that was there before may be on a disk that is not mounted now.
        if folder not in now.all_settings.models.folders and not folder.is_dir():
            problems.append(f"models.folders: there is no folder at {folder}")
    # One that has the catalog as its source already can be without it, and has to be editable.
    without = config.models.source == "catalog" and not now.from_catalog
    if without and keys.catalog_token is None:
        problems.append("there is no token for the catalog: set it on the Keys page first")
    return problems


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
