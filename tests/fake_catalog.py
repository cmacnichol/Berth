"""A catalog without models: the two hooks as ModelHarbor's agent answers them (its `origin/main` at
87a807c, `agent/listener.py`, `api/agent.py` and `catalog/serving.py`). Tests change what it has and
how it fails."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from aiohttp import web

TOKEN = "hook-token"
GENERATED = "2026-12-22T10:00:{:02}+00:00"


@dataclass
class Artifact:
    alias: str
    path: str
    """Below the serving tier's root."""
    format: str = "gguf"
    bytes: int = 1_000_000
    commit: str = "a" * 40
    on_tier: bool = True
    engines: list[str] = field(default_factory=lambda: ["llama-server"])
    suggested: list[str] | None = field(default_factory=list)
    """None is an older catalog, which does not send it."""
    ruled_out: list[str] | None = field(default_factory=list)
    """The types the user set to Denied, for a draft too. None is an older catalog, as
    ModelHarbor is until its issue 322 is built."""
    context_length: object = None
    """What the model was made for. None is a catalog that does not send it."""
    context_bytes_per_token: object = None
    """What a token of its context takes, for a draft too. None is a catalog that does not say."""
    on_demand_bytes: object = None
    """How many of `bytes` are a table that can stay on the disk. None does not say."""
    needs: list[tuple[str, str]] = field(default_factory=list)
    """The role and alias of what it always needs."""
    table: tuple[str, int] | None = None
    """The path and size of its per-layer embedding table, when that is a file of its own. It is one
    of the model's files, so it has the model's alias and revision."""
    table_on_demand: object = None
    """The `on_demand_bytes` of that file."""
    drafts: list[str] = field(default_factory=list)
    refusal: str | None = None
    """Why prepare cannot make it ready, though it may be listed."""
    silent: bool = False
    """Prepare gives no answer for it."""
    copied: int = 0
    waits_for_unload: bool | None = None
    """Whether it is not on the tier only because an older revision is in memory. None is a catalog
    that does not say."""

    @property
    def revision(self) -> str:
        return f"{self.alias}@{self.commit}"


class FakeCatalog:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.port = 0
        self.artifacts: dict[str, Artifact] = {}
        self.listed: set[str] = set()
        """The others are only a draft or a projector of one."""
        self.asked: list[str] = []
        """`inventory` and `prepare <alias> <draft>`, in the order they came."""
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.roles: list[str | None] = []
        """What came with each question, whether or not this catalog reads it."""
        self.reads_roles = True
        """False is a catalog from before the role `ple`."""
        self.service_is_down = False
        self.answers: dict[str, web.Response | None] = {}
        """By hook, an answer it gives instead of its own. None is no answer at all."""
        self.retry_after_s: float = 5
        self._made = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def put(self, alias: str, path: str, *, listed: bool = True, **more: Any) -> Artifact:
        artifact = self.artifacts[alias] = Artifact(alias, path, **more)
        if listed:
            self.listed.add(alias)
        return artifact

    def prepared(self) -> list[str]:
        return [one for one in self.asked if one != "inventory"]

    def file(self, artifact: Artifact) -> str:
        return str(self.root / artifact.path)

    @asynccontextmanager
    async def running(self) -> AsyncIterator["FakeCatalog"]:
        """One life of the agent's process. The next one is on the same port."""
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._answer)
        runner = web.AppRunner(app, handler_cancellation=True, shutdown_timeout=0.05)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.port).start()
        self.port = runner.addresses[0][1]
        try:
            yield self
        finally:
            await runner.cleanup()

    # The listener.

    async def _answer(self, request: web.Request) -> web.Response:
        self.headers.append(dict(request.headers))
        if request.headers.get("Host", "").rpartition(":")[0] not in ("127.0.0.1", "[::1]"):
            return _error(403, "only callers on this machine, by a loopback address")
        hook = {("GET", "/v1/inventory"): "inventory", ("POST", "/v1/prepare"): "prepare"}.get(
            (request.method, request.path)
        )
        if hook is None:
            return _error(404, "only /ready is served here")
        raw = await request.read()
        self.roles.append(request.query.get("roles"))
        known = frozenset({"model", "mmproj", "draft"})
        if self.reads_roles and "roles" in request.query:
            known = frozenset(request.query["roles"].split(","))
        if hook == "inventory":
            self.asked.append(hook)
        if hook in self.answers and (hook == "inventory" or self.answers[hook] is None):
            return await self._instead(hook)
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return _error(401, "Berth hook token required")
        if hook == "inventory":
            if self.service_is_down:
                return _error(502, "catalog is not reachable")
            return _json(200, self.inventory(known))
        if request.content_type != "application/json":
            return _error(415, "the body must be application/json")
        try:
            body = json.loads(raw) if 0 < len(raw) <= 1024 else None
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"alias", "draft", "request_id"}:
            return _error(400, "invalid Berth hook request")
        self.bodies.append(body)
        self.asked.append(f"prepare {body['alias']} {body['draft']}")
        if hook in self.answers:
            return await self._instead(hook)
        if self.service_is_down:
            return _error(502, "catalog is not reachable")
        if body["alias"] in self.artifacts and self.artifacts[body["alias"]].silent:
            await asyncio.sleep(60)
        return _json(*self.prepare(body["alias"], body["draft"], known))

    async def _instead(self, hook: str) -> web.Response:
        answer = self.answers[hook]
        if answer is None:
            await asyncio.sleep(60)
            raise AssertionError("nobody gave up waiting")
        # A response can be sent once only.
        return web.Response(status=answer.status, body=answer.body, headers=answer.headers)

    # The service.

    def _needs(self, one: Artifact) -> list[tuple[str, Artifact]]:
        needs = [(role, self.artifacts[alias]) for role, alias in one.needs]
        if one.table is not None:
            path, size = one.table
            needs.append(
                ("ple", replace(one, path=path, bytes=size, on_demand_bytes=one.table_on_demand))
            )
        return needs

    def inventory(self, known: frozenset[str] | None = None) -> dict[str, Any]:
        """Without the models that need a role which is not `known`. None is all of them."""
        self._made += 1
        listed = [self.artifacts[alias] for alias in sorted(self.listed)]
        if known is not None:
            listed = [one for one in listed if all(role in known for role, _ in self._needs(one))]
        return {
            "host": "ai-01",
            "generated_at": GENERATED.format(self._made % 60),
            "models": [self._model(one) for one in listed],
        }

    def _model(self, one: Artifact) -> dict[str, Any]:
        needs = self._needs(one)
        ready = one.on_tier and all(needed.on_tier for _, needed in needs)
        files = {"model": self.file(one)} | {role: self.file(needed) for role, needed in needs}
        return {
            "alias": one.alias,
            "revision": one.revision,
            "bytes": one.bytes,
            **({"context_length": one.context_length} if one.context_length is not None else {}),
            **_per_token(one),
            **_on_demand(one),
            "format": one.format,
            "engines": one.engines,
            **({"suggested_engines": one.suggested} if one.suggested is not None else {}),
            **_ruled_out(one),
            "on_serving_tier": ready,
            **({"files": files} if ready else {}),
            "dependencies": [
                {
                    "alias": needed.alias,
                    "revision": needed.revision,
                    "bytes": needed.bytes,
                    **_on_demand(needed),
                    "role": role,
                }
                for role, needed in needs
            ],
            "drafts": [
                {
                    "alias": draft.alias,
                    "revision": draft.revision,
                    "engines": draft.engines,
                    **_ruled_out(draft),
                    **_per_token(draft),
                    "bytes": draft.bytes,
                    **_on_demand(draft),
                    "on_serving_tier": draft.on_tier,
                    **({"file": self.file(draft)} if draft.on_tier else {}),
                }
                for draft in (self.artifacts[alias] for alias in one.drafts)
            ],
        }

    def prepare(
        self, alias: str, draft: str | None, known: frozenset[str]
    ) -> tuple[int, dict[str, Any]]:
        one = self.artifacts.get(alias)
        if one is None:
            return 409, {"state": "refused", "reason": f"unknown alias '{alias}'"}
        if draft is not None and draft not in one.drafts:
            reason = f"'{draft}' is not a draft that matches {alias}"
            return 409, {"state": "refused", "reason": reason}
        parts = {"model": one} | dict(self._needs(one))
        if unknown := parts.keys() - known:
            reason = f"it needs a role that the front door does not know: {min(unknown)}"
            return 409, {"state": "refused", "reason": reason}
        if draft is not None:
            parts["draft"] = self.artifacts[draft]
        for part in parts.values():
            if part.refusal is not None:
                return 409, {"state": "refused", "reason": part.refusal}
        if not all(part.on_tier for part in parts.values()):
            done = sum(part.bytes if part.on_tier else part.copied for part in parts.values())
            waits = [part.waits_for_unload for part in parts.values() if not part.on_tier]
            said = {} if None in waits else {"waits_for_unload": all(waits)}
            return 202, said | {
                "state": "preparing",
                "done_bytes": done,
                "total_bytes": sum(part.bytes for part in parts.values()),
                "retry_after_s": self.retry_after_s,
            }
        return 200, {
            "state": "ready",
            "files": {role: self.file(part) for role, part in parts.items()},
            "revisions": {role: part.revision for role, part in parts.items()},
        }


def _ruled_out(one: Artifact) -> dict[str, list[str]]:
    return {"incompatible_engines": one.ruled_out} if one.ruled_out is not None else {}


def _per_token(one: Artifact) -> dict[str, object]:
    per_token = one.context_bytes_per_token
    return {} if per_token is None else {"context_bytes_per_token": per_token}


def _on_demand(one: Artifact) -> dict[str, object]:
    return {} if one.on_demand_bytes is None else {"on_demand_bytes": one.on_demand_bytes}


def _json(status: int, body: dict[str, Any]) -> web.Response:
    return web.json_response(body, status=status, headers={"Connection": "close"})


def _error(status: int, text: str) -> web.Response:
    return _json(status, {"error": text})
