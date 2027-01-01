"""The keys that Berth keeps itself: `keys.json` in the data folder. See docs/configuration.md,
"Keys that Berth keeps".

They are the keys of clients, of which it has only a digest, and those that Berth sends: the
catalog's token and the keys of oMLX. Each is taken over from the host config once. From then on
only this file counts, and only Berth writes it. The admin key is not among them (`berth.keys`). The
secret for the sign-in provider is not taken over: a file that the host config names for it is read
at each start, and goes before the secret kept here.

No message, log line or answer holds a key or the path of a key file.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StringConstraints

from berth.host_config import EngineName, HostConfig, OmlxEngine, OpenIdConnect
from berth.keys import (
    UNNAMED,
    BadKey,
    KeyRing,
    client_name,
    clients_in,
    digest_of,
    key_in_file,
    one_key,
)
from berth.problems import ConfigError, Problem, place
from berth.profile import Strict
from berth.tasks import to_the_end
from berth.workloads_file import parse, replace_file

log = logging.getLogger(__name__)

FILE_NAME = "keys.json"

SIGN_IN_SECRET = ("openid_connect", "client_secret_file")
"""The place of that file in the host config."""

_ALL_AGAIN = "No key in it is used. Give Berth each key again on the Keys page of the web UI"

Id = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


def _sendable(value: str) -> str:
    try:
        return one_key(value)
    except BadKey as problem:
        raise ValueError(str(problem)) from None


def _kept_name(value: str) -> str:
    """What is wrong with the file is shown without the place in it."""
    try:
        return client_name(value)
    except ValueError as problem:
        raise ValueError(f"the name of a client {problem}") from None


class ClientKey(Strict):
    id: Id
    client: Annotated[str, AfterValidator(_kept_name)] | None = None
    digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(repr=False)
    set_at: str


class SentKey(Strict):
    id: Id
    key: Annotated[str, AfterValidator(_sendable)] = Field(repr=False)
    set_at: str


class KeysFile(Strict):
    """What is not in the file has not been taken over yet. One that was removed is null."""

    version: Literal[1] = 1
    inference: list[ClientKey] = []
    catalog: SentKey | None = None
    engines: dict[EngineName, SentKey | None] = {}
    openid_connect: SentKey | None = None
    """The secret of Berth as a client of the sign-in provider."""


class NotChanged(Exception):
    """An edit that is refused. Nothing has changed."""


class StaleKeys(NotChanged):
    """The keys have changed since the version that the edit names."""


class NoSuchKey(NotChanged):
    pass


class KeyRefused(NotChanged):
    """The message says why, without the key."""


class KeyStore:
    def __init__(
        self, path: Path, file: KeysFile | None = None, problem: str | None = None
    ) -> None:
        self.problem = problem
        """Why the file cannot be used."""
        self.clients: Mapping[bytes, str] = {}
        """The name of the client by the digest of its key."""
        self._path = path
        self._file = file or KeysFile()
        self._taken = False
        """Some keys were taken over and are not on disk yet."""
        self._engines: list[str] = []
        """Those of the host config that have a key there."""
        self._host_sign_in_secret: str | None = None
        """From the file that the host config names. It is never written to keys.json."""
        self._is_admin: Callable[[bytes], bool] = lambda _: False
        self._one_at_a_time = asyncio.Lock()
        self._running: set[asyncio.Task[None]] = set()
        self._use(self._file)

    @classmethod
    def read(cls, path: Path) -> "KeyStore":
        """Never raises: the web UI has to stay reachable to repair it."""
        try:
            return cls(path, parse(path.read_bytes(), KeysFile, FILE_NAME, names=_NAMES))
        except FileNotFoundError:
            return cls(path)
        except OSError as error:
            return cls(path, problem=f"cannot be read: {error.strerror}")
        except ConfigError as error:
            return cls(path, problem=f"cannot be used: {error.problems[0].reason}")

    def _use(self, file: KeysFile) -> None:
        self._file = file
        self.clients = {bytes.fromhex(one.digest): one.client or UNNAMED for one in file.inference}

    # What they are for.

    @property
    def catalog_token(self) -> str | None:
        return self._file.catalog.key if self._file.catalog is not None else None

    def engine_key(self, name: str) -> str | None:
        key = self._file.engines.get(name)
        return key.key if key is not None else None

    @property
    def sign_in_secret(self) -> str | None:
        if self._host_sign_in_secret is not None:
            return self._host_sign_in_secret
        key = self._file.openid_connect
        return key.key if key is not None else None

    # Taking over.

    def takes_over(self, *setting: str) -> bool:
        """Whether this setting of the host config, by its place there, still counts."""
        if self.problem is not None:
            return False  # which keys the file had is not known, nor whether one was removed
        if setting[0] == "engines":
            return setting[1] not in self._file.engines
        part = "inference" if setting[0] == "keys" else "catalog"
        return part not in self._file.model_fields_set

    def not_used(self, config: HostConfig, file: str) -> list[Problem]:
        """The settings of the host config that no longer count. A changed file behind one would
        change nothing, also not when a key was taken out of it."""
        return [
            Problem(
                place(file, *setting),
                f"is not used any more: Berth keeps this in {FILE_NAME}. Change it on the Keys "
                "page of the web UI, also to take a key back, and take it out here",
            )
            for setting in _settings(config)
            if not self.takes_over(*setting)
        ]

    def take_over(self, config: HostConfig, file: str) -> KeyRing:
        """Before anything uses a key. Gives the ring for the keys that Berth itself is asked with.
        Raises ConfigError when a key file of the host config that still counts, or the one with the
        admin key, cannot be used. `write_taken` puts what was taken over on disk."""
        problems = []
        self._engines = [setting[1] for setting in _settings(config) if setting[0] == "engines"]
        path = config.keys.inference_file
        if path is not None and self.takes_over("keys", "inference_file"):
            clients, wrong = clients_in(path)
            where = place(file, "keys", "inference_file")
            problems += [Problem(where, one) for one in wrong]
            keys = [
                ClientKey(
                    id=_new_id(),
                    client=None if client == UNNAMED else client,
                    digest=digest.hex(),
                    set_at=_now(),
                )
                for digest, client in clients.items()
            ]
            self._use(self._with(inference=keys))
            self._taken = True
        try:
            ring = KeyRing(config.keys, file, self)
        except ConfigError as error:
            raise ConfigError([*problems, *error.problems]) from None
        self._is_admin = ring.is_in_admin_file

        for setting, read in _settings(config).items():
            if setting[0] == "keys" or not self.takes_over(*setting):
                continue
            try:
                key = read()
                if setting[0] == "catalog" and self._is_own(key):
                    raise BadKey(_OWN)
            except BadKey as problem:
                # With the local source nothing needs the token, and it may come later.
                if setting[0] == "engines" or config.models.source == "catalog":
                    problems.append(Problem(place(file, *setting), str(problem)))
                continue
            kept = SentKey(id=_new_id(), key=key, set_at=_now())
            if setting[0] == "engines":
                self._use(self._with(engines={**self._file.engines, setting[1]: kept}))
            else:
                self._use(self._with(catalog=kept))
            self._taken = True
        if (path := _sign_in_file(config)) is not None:
            try:
                self._host_sign_in_secret = key_in_file(path)
            except BadKey as problem:
                problems.append(Problem(place(file, *SIGN_IN_SECRET), str(problem)))
        if problems:
            raise ConfigError(problems)
        return ring

    def write_taken(self) -> None:
        """Once no other Berth uses the data folder."""
        if not self._taken:
            return
        try:
            self._write(self._file)
        except OSError as error:
            log.error("%s cannot be written: %s", FILE_NAME, error.strerror)
            return
        self._taken = False
        log.info(
            "%s now has the keys of the host config, but for the admin key, and is what counts for "
            "them from now on",
            FILE_NAME,
        )

    # Shown and edited. Never with a key.

    @property
    def version(self) -> str:
        """Made from the ids, of which each new key gets one, and the names. It tells nothing of a
        key."""
        names = [(one.id, one.client) for one in self._file.inference]
        sent = {name: one and one.id for name, one in self._file.engines.items()}
        catalog = self._file.catalog and self._file.catalog.id
        sign_in = self._file.openid_connect and self._file.openid_connect.id
        text = json.dumps([names, catalog, sent, sign_in, self.problem], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def shown(self, config: HostConfig, sign_in: OpenIdConnect | None) -> dict[str, object]:
        def when(key: SentKey | None) -> dict[str, str] | None:
            return {"set_at": key.set_at} if key is not None else None

        engines = [name for name, one in config.engines.items() if isinstance(one, OmlxEngine)]
        # Also those of engines that are gone, so that they can be removed.
        engines += [n for n, key in self._file.engines.items() if key and n not in engines]
        return {
            "version": self.version,
            "inference": [
                {"id": one.id, "client": one.client, "set_at": one.set_at}
                for one in self._file.inference
            ],
            "catalog": when(self._file.catalog),
            "engines": {name: when(self._file.engines.get(name)) for name in engines},
            "openid_connect": when(self._file.openid_connect),
            "from_host_config": ["openid_connect"] if _sign_in_file(config) is not None else [],
            "problems": [str(one) for one in self.problems(config, sign_in)],
        }

    def problems(self, config: HostConfig, sign_in: OpenIdConnect | None) -> list[Problem]:
        """`sign_in` is the provider that counts (`Checked.sign_in`)."""
        if self.problem is not None:
            return [Problem(FILE_NAME, f"{self.problem}. {_ALL_AGAIN}")]
        found = []
        waits = config.catalog.token_file is not None and self.takes_over("catalog", "token_file")
        if config.models.source == "catalog" and self.catalog_token is None and not waits:
            reason = (
                "there is no token for the catalog, so Berth cannot ask it and the catalog cannot "
                "ask Berth. Set it on the Keys page of the web UI"
            )
            found.append(Problem(FILE_NAME, reason))
        # `berth check` does not read the file, and has looked whether it is there.
        has_secret = self.sign_in_secret is not None or _sign_in_file(config) is not None
        if sign_in is not None and not has_secret:
            reason = (
                "there is no client secret for OpenID Connect, so nobody can sign in that way. Set "
                "it on the Keys page of the web UI"
            )
            found.append(Problem(FILE_NAME, reason))
        return found

    async def add_client(self, key: str, client: str | None, version: str) -> None:
        def edit(file: KeysFile) -> KeysFile:
            new = self._client_key(_new_id(), key, client)
            return self._with(inference=[*file.inference, new])

        await self._edit(version, edit, "added an inference key")

    async def change_client(
        self, key_id: str, key: str | None, client: str | None, version: str
    ) -> None:
        """Without `key` only the name changes."""

        def edit(file: KeysFile) -> KeysFile:
            old = next((one for one in file.inference if one.id == key_id), None)
            if old is None:
                raise NoSuchKey
            if key is None:
                new = ClientKey(id=old.id, client=client, digest=old.digest, set_at=old.set_at)
            else:
                new = self._client_key(_new_id(), key, client)
            return self._with(inference=[new if one is old else one for one in file.inference])

        await self._edit(version, edit, "changed an inference key")

    async def remove_client(self, key_id: str, version: str) -> None:
        def edit(file: KeysFile) -> KeysFile:
            left = [one for one in file.inference if one.id != key_id]
            if len(left) == len(file.inference):
                raise NoSuchKey
            return self._with(inference=left)

        await self._edit(version, edit, "removed an inference key")

    async def set_catalog(self, key: str | None, version: str) -> None:
        """None removes it."""

        def edit(file: KeysFile) -> KeysFile:
            if key is None and file.catalog is None:
                raise NoSuchKey
            new = _sent(key)
            if new is not None and self._is_own(new.key):
                raise KeyRefused(_OWN)
            return self._with(catalog=new)

        await self._edit(version, edit, f"{_did(key)} the catalog's token")

    async def set_sign_in_secret(self, key: str | None, version: str) -> None:
        def edit(file: KeysFile) -> KeysFile:
            if key is None and file.openid_connect is None:
                raise NoSuchKey
            return self._with(openid_connect=_sent(key))

        await self._edit(version, edit, f"{_did(key)} the client secret for OpenID Connect")

    async def set_engine(
        self, name: str, key: str | None, version: str, config: HostConfig
    ) -> None:
        def edit(file: KeysFile) -> KeysFile:
            if key is None and file.engines.get(name) is None:
                raise NoSuchKey
            if key is not None and not isinstance(config.engines.get(name), OmlxEngine):
                raise NoSuchKey
            return self._with(engines={**file.engines, name: _sent(key)})

        await self._edit(version, edit, f"{_did(key)} the key of an engine")

    def _client_key(self, key_id: str, key: str, client: str | None) -> ClientKey:
        digest = digest_of(_checked(key))
        if self._is_admin(digest):
            raise KeyRefused("this is an admin key; an inference key may not give operator access")
        if digest in self.clients:
            raise KeyRefused("Berth has this key already")
        if self.catalog_token is not None and digest == digest_of(self.catalog_token):
            raise KeyRefused("this is the catalog's token; an inference key is another")
        return ClientKey(id=key_id, client=client, digest=digest.hex(), set_at=_now())

    def _is_own(self, key: str) -> bool:
        digest = digest_of(key)
        return self._is_admin(digest) or digest in self.clients

    def _with(self, **parts: object) -> KeysFile:
        return self._file.model_copy(update=parts)

    async def _edit(self, version: str, edit: Callable[[KeysFile], KeysFile], what: str) -> None:
        async def work() -> None:
            async with self._one_at_a_time:
                if version != self.version:
                    raise StaleKeys
                new = edit(self._file)
                if self.problem is not None:
                    # The host config's keys stay out: one of them may have been removed here.
                    engines = {**dict.fromkeys(self._engines), **new.engines}
                    parts = {"inference": new.inference, "catalog": new.catalog}
                    new = new.model_copy(update={**parts, "engines": engines})
                try:
                    await asyncio.to_thread(self._write, new)
                except OSError as error:
                    log.error("not %s: %s cannot be written: %s", what, FILE_NAME, error.strerror)
                    raise
                self._use(new)
                self.problem = None
                self._taken = False
                log.info("%s", what)

        # A client that leaves must not stop an edit between the file and what counts.
        await to_the_end(work(), self._running)

    def _write(self, file: KeysFile) -> None:
        text = json.dumps(file.model_dump(mode="json", exclude_unset=True) | {"version": 1})
        replace_file(self._path, text + "\n", private=True)


_NAMES = frozenset(name for form in (KeysFile, ClientKey, SentKey) for name in form.model_fields)
"""What a message may repeat from the file."""

_OWN = "this is also one of Berth's own keys; the catalog's token is another"

_Reads = Callable[[], str]


def _settings(config: HostConfig) -> dict[tuple[str, ...], _Reads]:
    """Where the host config says that there is a key, by the place of the setting, and how to read
    it. That raises BadKey."""
    found: dict[tuple[str, ...], _Reads] = {}

    def of_file(path: Path) -> _Reads:
        return lambda: key_in_file(path)

    def of_variable(name: str) -> _Reads:
        return lambda: one_key(os.environ.get(name, ""))

    if config.keys.inference_file is not None:
        found["keys", "inference_file"] = of_file(config.keys.inference_file)
    if config.catalog.token_file is not None:
        found["catalog", "token_file"] = of_file(config.catalog.token_file)
    for name, engine in config.engines.items():
        if not isinstance(engine, OmlxEngine):
            continue
        if engine.admin_key_file is not None:
            found["engines", name, "admin_key_file"] = of_file(engine.admin_key_file)
        elif engine.admin_key_env is not None:
            found["engines", name, "admin_key_env"] = of_variable(engine.admin_key_env)
    return found


def _sign_in_file(config: HostConfig) -> Path | None:
    return config.openid_connect.client_secret_file if config.openid_connect is not None else None


def _new_id() -> str:
    return secrets.token_hex(8)


def _now() -> str:
    return datetime.fromtimestamp(time.time(), UTC).isoformat(timespec="seconds")


def _checked(key: str) -> str:
    try:
        return one_key(key)
    except BadKey as problem:
        raise KeyRefused(str(problem)) from None


def _sent(key: str | None) -> SentKey | None:
    return None if key is None else SentKey(id=_new_id(), key=_checked(key), set_at=_now())


def _did(key: str | None) -> str:
    return "removed" if key is None else "set"
