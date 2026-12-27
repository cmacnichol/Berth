"""A throwaway LLM gateway (Manifest) with a database of its own, in Docker, for `gateway_trial.py`.

Everything has a name with `berth-gateway-trial` and a label, and is removed at the end. What a
killed trial has left is removed with `uv run python tests/gateway_docker.py`, while no other trial
runs. Nothing else in Docker is touched, and no image is ever downloaded: that is up to the user.

The gateway listens on 127.0.0.1 only. It reaches this computer as `host.docker.internal`, which on
Docker Desktop includes what listens on 127.0.0.1. No other name can be looked up in it, so what
it would report to or fetch from its maker fails.
"""

import asyncio
import os
import secrets
import socket
import subprocess
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp

NAME = LABEL = "berth-gateway-trial"
DATABASE_IMAGE = "postgres:16-alpine"  # the version in the gateway's own compose file
STARTS_WITHIN_S = 180


def docker(*arguments: str, secret: Mapping[str, str] | None = None) -> str:
    """`secret` goes into the environment, for `--env NAME`, and not on the command line."""
    done = subprocess.run(
        ["docker", *arguments],
        env=os.environ | dict(secret or {}),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode:
        raise SystemExit(f"docker {arguments[0]} failed: {done.stdout.strip()}")
    return done.stdout.strip()


def remove(label: str = LABEL) -> None:
    """Remove what has the label: by default what any trial has left."""
    chosen = f"label={label}"
    if containers := docker("ps", "--all", "--quiet", "--filter", chosen).split():
        docker("rm", "--force", "--volumes", *containers)
    for kind in ("network", "volume"):
        if found := docker(kind, "ls", "--quiet", "--filter", chosen).split():
            docker(kind, "rm", *found)


def free_port() -> int:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        return taken.getsockname()[1]


class Gateway:
    """One that runs, and its management API. The admin exists for this trial only."""

    def __init__(self, name: str, port: int, database: str, session: aiohttp.ClientSession) -> None:
        self.url = f"http://127.0.0.1:{port}"
        self._name = name
        self._database = database
        self._session = session

    async def clock(self) -> float:
        """Seconds by the clock that the gateway's limits go by. That of Docker's virtual machine
        can be several percent faster than this computer's, and not always by the same."""
        # Asked of the database's container: the gateway's has no programs for it.
        ask = ("exec", self._database, "cat", "/proc/uptime")
        return float((await asyncio.to_thread(docker, *ask)).split()[0])

    async def _call(self, method: str, path: str, body: object = None) -> Any:
        # The gateway wants the browser's `Origin` for signing in.
        headers = {"Origin": self.url}
        async with self._session.request(
            method, self.url + path, json=body, headers=headers
        ) as answer:
            if not answer.ok:
                said = (await answer.text())[:500]
                raise SystemExit(
                    f"The gateway answered {method} {path} with {answer.status}: {said}"
                )
            return await answer.json(content_type=None)

    async def ready(self) -> None:
        async with asyncio.timeout(STARTS_WITHIN_S):
            while True:
                try:
                    async with self._session.get(self.url + "/api/v1/health") as answer:
                        if answer.ok:
                            return
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(0.5)

    async def sign_in(self) -> None:
        admin = {"email": "trial@example.com", "password": secrets.token_urlsafe(24)}
        await self._call("POST", "/api/v1/setup/admin", admin | {"name": "Trial"})
        await self._call("POST", "/api/auth/sign-in/email", admin)

    async def add_key(self, name: str, *, by_default: bool = False) -> str:
        """A key for clients. The gateway calls it an agent or harness. `by_default`: with the
        settings that the gateway gives a key by itself."""
        # Autofix would send failed requests to a service of the gateway's maker.
        settings = {} if by_default else {"autofix_enabled": False, "record_messages": False}
        return (await self._call("POST", "/api/v1/agents", {"name": name} | settings))["apiKey"]

    async def add_provider(
        self, key_name: str, name: str, port: int, key: str, models: list[str]
    ) -> None:
        """Clients then ask for `<name>/<model>`. Every key can use it."""
        body = {
            "name": name,
            "alias": name,
            "base_url": f"http://host.docker.internal:{port}/v1",
            "api_kind": "openai",
            "apiKey": key,
            "models": [{"model_name": model} for model in models],
        }
        await self._call("POST", f"/api/v1/routing/{key_name}/custom-providers", body)

    async def recorded(self) -> dict[str, tuple[int, int]]:
        """For each key: how many requests were passed on, and of how many the gateway has kept the
        text and the answer. Those are encrypted files, so that a search for a text finds none."""
        ask = "SELECT agent_name, count(*), count(recording_key) FROM agent_messages GROUP BY 1"
        psql = ("psql", "--username", "manifest", "--tuples-only", "--csv", "--command", ask)
        rows = await asyncio.to_thread(docker, "exec", self._database, *psql)
        cells = [row.split(",") for row in rows.splitlines()]
        return {name: (int(all_of_them), int(kept)) for name, all_of_them, kept in cells}

    async def log(self) -> str:
        return await asyncio.to_thread(docker, "logs", self._name)

    async def everything_in_its_database(self) -> str:
        dump = ("pg_dump", "--username", "manifest", "manifest")
        return await asyncio.to_thread(docker, "exec", self._database, *dump)

    async def set_route(self, key_name: str, model: str, fallback: str | None) -> None:
        """What the key gets when it asks for `auto`."""
        tier = f"/api/v1/routing/{key_name}/tiers/default"
        await self._call("PUT", tier, {"model": model})
        if fallback is not None:
            await self._call("PUT", f"{tier}/fallbacks", {"models": [fallback]})


@asynccontextmanager
async def running(image: str, settings: Mapping[str, str], log: Path) -> AsyncIterator[Gateway]:
    """`settings` are environment variables of the gateway. Its log is written to `log`."""
    for needed in (image, DATABASE_IMAGE):
        try:
            docker("image", "inspect", needed, "--format", "{{.Id}}")
        except SystemExit:
            raise SystemExit(
                f"The image {needed} is not on this computer. The trial does not download it: "
                f"run `docker pull {needed}` once that is approved."
            ) from None
    run = f"{NAME}-{secrets.token_hex(3)}"
    database, port, password = f"{run}-db", free_port(), secrets.token_hex(24)
    own = ("--label", LABEL, "--label", run)
    contained = ("--detach", "--pull", "never", *own, "--network", run)
    secret = {
        "POSTGRES_PASSWORD": password,
        "DATABASE_URL": f"postgresql://manifest:{password}@{database}:5432/manifest",
        "BETTER_AUTH_SECRET": secrets.token_hex(32),
        "MANIFEST_ENCRYPTION_KEY": secrets.token_hex(32),
    }
    environment = {
        "PORT": "2099",
        "BETTER_AUTH_URL": f"http://127.0.0.1:{port}",
        "MANIFEST_MODE": "selfhosted",  # else it refuses private addresses
        "MANIFEST_TELEMETRY_DISABLED": "1",
        "MANIFEST_UPDATE_CHECK_DISABLED": "1",
        "MODEL_DEPRECATIONS_DISABLED": "true",
        # All cases run at once.
        "MANIFEST_CONCURRENCY_MAX": "1000",
        "MANIFEST_RATE_MAX_REQUESTS": "100000",
        "MANIFEST_IP_RATE_MAX_REQUESTS": "100000",
        "THROTTLE_LIMIT": "100000",
        **settings,
    }
    try:
        docker("network", "create", *own, run)
        docker("volume", "create", *own, run)
        docker(
            *("run", *contained, "--name", database),
            *("--volume", f"{run}:/var/lib/postgresql/data", "--env", "POSTGRES_PASSWORD"),
            *("--env", "POSTGRES_USER=manifest", "--env", "POSTGRES_DB=manifest"),
            DATABASE_IMAGE,
            secret=secret,
        )
        async with asyncio.timeout(STARTS_WITHIN_S):
            # Over TCP: during its first start the database answers on its socket only.
            ask = ("exec", database, "pg_isready", "--quiet", "--host", "127.0.0.1")
            while subprocess.run(["docker", *ask], capture_output=True).returncode:
                await asyncio.sleep(0.5)
        docker(
            *("run", *contained, "--name", run, "--publish", f"127.0.0.1:{port}:2099"),
            *("--add-host", "host.docker.internal:host-gateway", "--dns", "127.0.0.1"),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "1g"),
            *(part for name in secret if name != "POSTGRES_PASSWORD" for part in ("--env", name)),
            *(part for pair in environment.items() for part in ("--env", "=".join(pair))),
            image,
            secret=secret,
        )
        jar = aiohttp.CookieJar(unsafe=True)  # which takes cookies from an address too
        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            gateway = Gateway(run, port, database, session)
            try:
                try:
                    await gateway.ready()
                except TimeoutError:
                    raise SystemExit(f"The gateway did not start. Its log: {log}") from None
                await gateway.sign_in()
                yield gateway
            finally:
                log.write_text(docker("logs", run), encoding="utf-8")
    finally:
        remove(run)


if __name__ == "__main__":
    remove()
