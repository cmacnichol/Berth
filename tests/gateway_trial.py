"""What the LLM gateway (Manifest) does with Berth's answers: how long it waits, what a client gets
for each error, and what Berth sees when somebody gives up. Also what happens when Berth's user
stops a request or reserves the host, and what the gateway keeps of a prompt. For issues 13 and 147.

    uv run python tests/gateway_trial.py --image manifestdotbuild/manifest:<version>

starts a throwaway gateway in Docker (`gateway_docker.py`), in front of a real Berth with a fake
engine, and of that engine alone in place of Berth (`gateway_engine.py`). It asks for all cases at
once, each with a model name of its own, and writes a table. Only those for a reserved host wait
until the others have reached Berth. Without `--image` the clients ask Berth and the engine
directly, to have something to compare with. Everything is on this computer, and nothing is
downloaded.

Needs Docker Desktop: on Linux a container does not reach what listens on 127.0.0.1.
"""

import argparse
import asyncio
import contextlib
import json
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import gateway_docker
import yaml
from gateway_engine import SCRIPTS, script_of

PORT = 18300
HOLD_S = 12
"""Of the Berth in the trial. Longer than its loads that work, and shorter than those that do not
get ready. The default is 120."""
RAISED = {
    "PROVIDER_TIMEOUT_MS": "600000",
    "STREAM_WARMUP_MS": "120000",
    "STREAM_IDLE_TIMEOUT_MS": "600000",
}
ENGINE, BERTH = "engine", "berth"
"""Whom the gateway asks. Its clients put this before the name of the model."""
BY_DEFAULT = "by-default"
NEW_KEY = "berth-new-key"
"""Berth again, with a key that is not in its file at first."""
PROMPT = f"Hello {secrets.token_hex(8)}"
"""With something in it that can be searched for."""
STOP_AFTER_S = 2
"""How long a request runs before Berth's user stops it."""

# --- The cases ---


@dataclass(frozen=True)
class Case:
    script: str
    """One of `gateway_engine.py`, or one of `BERTHS_OWN`."""
    stream: bool = True
    behind: str = ENGINE
    route: str | None = None
    """None: the client names the model. Otherwise it asks for the gateway's own route, `auto`, with
    a fallback that does this, or with "no fallback"."""
    leave_s: float | None = None
    """When the client gives up."""
    again_s: float | None = None
    """The client asks for the same once more, this long after its first answer. With `reserved` and
    `new-key` Berth would take the request by then."""
    endpoint: str = "chat/completions"
    by_default: bool = False
    """With a key of the gateway that was made without settings, before Berth was added there."""

    @property
    def name(self) -> str:
        parts = [self.behind, "stream" if self.stream else "plain"]
        parts += [self.route.replace(" ", "-")] if self.route else []
        parts += ["leaves"] if self.leave_s is not None else []
        parts += [self.endpoint] if self.endpoint != "chat/completions" else []
        parts += ["by-default"] if self.by_default else []
        return f"{self.script}--{'-'.join(parts)}"

    @property
    def provider(self) -> str:
        return NEW_KEY if self.script == "new-key" else self.behind

    @property
    def is_stopped(self) -> bool:
        return self.script.startswith("stop-")

    @property
    def fallback_behind(self) -> str:
        """Elsewhere, when it is Berth that takes no request."""
        return ENGINE if self.is_stopped or self.script == "reserved" else self.behind

    @property
    def fallback(self) -> str | None:
        if self.route in (None, "no fallback"):
            return None
        return f"{self.route}--for-{self.name.replace('--', '-')}"

    @property
    def lasts_s(self) -> float:
        if self.leave_s is not None:
            return self.leave_s
        if self.is_stopped:
            return STOP_AFTER_S
        if self.again_s:
            return self.again_s
        steps = SCRIPTS.get(self.script)
        return steps[-1][0] if steps else HOLD_S

    @property
    def asked(self) -> str:
        how = "stream" if self.stream else "plain"
        if self.route == "no fallback":
            how += ", route without fallback"
        elif self.route:
            how += f", route with fallback `{self.route}`"
        how += f", client leaves after {self.leave_s:g} s" if self.leave_s else ""
        how += f", `/v1/{self.endpoint}`" if self.endpoint != "chat/completions" else ""
        return how + (", key without settings" if self.by_default else "")


BERTHS_OWN = ("unknown", "embeddings", "too-large")
"""Names that Berth answers without an engine: it does not know the first, the second is not for
chat, and the third can never fit."""
REFUSED_AT_FIRST = ("reserved", "new-key")
"""The same, until the host is free again, and until Berth knows the key."""
STOPPED = ("stop-before", "stop-after-status", "stop-middle")


def both(*scripts: str, **more: Any) -> list[Case]:
    return [Case(script, stream, **more) for script in scripts for stream in (True, False)]


CASES = {
    "How long it waits for the status": [
        *both("answers", "status-150s", "status-210s"),
        *both("status-210s", route="answers"),
        Case("silent-210s", stream=False),
        Case("words-210s"),
    ],
    "A stream that is silent after its `200`": [
        Case("silent-30s"),
        Case("silent-30s", route="answers"),
        Case("comments-5s"),
        Case("comments-20s"),
        Case("comment-once"),
        Case("comments-210s"),
        Case("gap-210s"),
    ],
    "Berth's `503`": [
        *both("503-retry", "503-final"),
        *both("503-retry", route="no fallback"),
        *both("503-retry", route="answers"),
        *both("503-retry", route="502"),
    ],
    "Other errors": [
        *both("404", "400", "502"),
        *both("404", "400", route="answers"),
    ],
    "Answers that break off": [
        *both("cut-before", "cut-middle"),
        *both("cut-before", "cut-middle", route="answers"),
        Case("cut-after-status"),
        Case("cut-after-status", route="answers"),
    ],
    "The client gives up": [
        *both("status-150s", leave_s=3),
        Case("words-210s", leave_s=3),
        Case("silent-210s", stream=False, leave_s=3),
    ],
    f"With a real Berth, whose hold limit is {HOLD_S} s": [
        *both("answers", "load-3s", "load-60s", "load-fails", *BERTHS_OWN, behind=BERTH),
        *both("load-60s", behind=BERTH, route="answers"),
        *both("status-210s", "cut-middle", behind=BERTH),
        Case("silent-30s", behind=BERTH),
        Case("comments-5s", behind=BERTH),
        *both("load-60s", behind=BERTH, leave_s=8),
        *both("status-150s", behind=BERTH, leave_s=8),
        Case("words-210s", behind=BERTH, leave_s=8),
    ],
    f"Berth's user stops the request after {STOP_AFTER_S} s, and the client asks again at once": [
        *both(*STOPPED, behind=BERTH, again_s=0),
        *both(*STOPPED, behind=BERTH, route="no fallback", again_s=0),
        *both(*STOPPED, behind=BERTH, route="answers", again_s=0),
    ],
    "The host is reserved, and the client asks again as soon as it is free": [
        *both("reserved", behind=BERTH, again_s=0),
        *both("reserved", behind=BERTH, route="no fallback", again_s=0),
        *both("reserved", behind=BERTH, route="answers", again_s=0),
    ],
    "Berth does not know the gateway's key, and the client asks again when it does": [
        Case("new-key", stream=False, behind=BERTH, again_s=2),
    ],
    "Another endpoint, and a key of the gateway as it makes them by itself": [
        *both("answers", behind=BERTH, endpoint="responses"),
        *both("answers", "embeddings", behind=BERTH, by_default=True),
    ],
}
RAISED_CASES = {
    "With all three limits raised": [
        *both("status-210s", "status-330s"),
        *(Case(script, stream=False) for script in ("silent-210s", "silent-330s")),
        *(Case(script) for script in ("silent-30s", "gap-210s", "gap-330s")),
        *both("status-330s", behind=BERTH),
        Case("new-key", stream=False, behind=BERTH, again_s=310),
    ],
}


# --- What stands behind the gateway ---


class Keys:
    """Berth's keys in this trial."""

    def __init__(self) -> None:
        self.inference, self.new, self.admin = (secrets.token_hex(16) for _ in range(3))

    def of(self, provider: str) -> str:
        return self.new if provider == NEW_KEY else self.inference


def write_berths_files(root: Path, port: int, keys: Keys, cases: list[Case], notes: Path) -> Path:
    """A host config and one model for each case. Gives the path of the host config."""
    (root / "data").mkdir()
    (root / "models").mkdir()
    for name, value in (("inference", keys.inference), ("admin", keys.admin)):
        (root / f"{name}.key").write_text(value + "\n", encoding="utf-8")
    models, defaults = {}, {}
    names = [case.name for case in cases]
    names += [case.fallback for case in cases if case.fallback and case.fallback_behind == BERTH]
    for name in names:
        script = script_of(name)
        if script == "unknown":
            continue
        file = root / "models" / f"{name}.gguf"
        file.write_bytes(b"\0" * 1000)
        models[name] = {"format": "gguf", "files": {"model": str(file)}}
        if script == "embeddings":
            defaults[name] = {"profile": {"task": "embeddings"}}
        if script == "too-large":
            defaults[name] = {"profile": {"memory_gb": 1000}}
    engine = f'"{sys.executable}" "{Path(__file__).with_name("gateway_engine.py")}" "{notes}"'
    host = {
        "listen": f"127.0.0.1:{port}",
        "keys": {
            "inference_file": str(root / "inference.key"),
            "admin_file": str(root / "admin.key"),
        },
        "hold_s": HOLD_S,
        "memory": {"budget_gb": 100},
        "data_dir": str(root / "data"),
        "log_level": "debug",
        "models": {
            "source": "local",
            "folders": [str(root / "models")],
            "default_engine": {"gguf": "fake"},
        },
        "engines": {
            "fake": {
                "type": "llama-server",
                "command": f"{engine} --host 127.0.0.1 --port {{port}} --model {{model}} "
                "--alias {alias} --fit off --cache-ram 0 --ctx-size {total_context} "
                "--parallel {parallel}",
                "ports": f"{port + 10}-{port + 99}",
                "formats": ["gguf"],
                "overhead_factor": 1,
                "settings": ["task", "context_length", "parallel", "memory_gb"],
                "context_length": {"default": 4096, "max": 4096},
            }
        },
    }
    store = {"version": 1, "models": models, "model_defaults": defaults, "workloads": {}}
    (root / "data" / "workloads.json").write_text(json.dumps(store), encoding="utf-8")
    config = root / "berth.yml"
    config.write_text(yaml.safe_dump(host, sort_keys=False), encoding="utf-8")
    return config


@contextlib.contextmanager
def program(*command: str | Path, log: Path) -> Iterator[subprocess.Popen[bytes]]:
    group = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    with log.open("wb") as file:
        started = subprocess.Popen(
            [sys.executable, *command], stdout=file, stderr=subprocess.STDOUT, creationflags=group
        )
        try:
            yield started
        finally:
            if started.poll() is None:
                started.send_signal(
                    signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
                )
            try:
                started.wait(45)
            except subprocess.TimeoutExpired:
                started.kill()


async def listening(started: subprocess.Popen[bytes], port: int, log: Path) -> None:
    async with asyncio.timeout(30):
        while True:
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                return
            if started.poll() is not None:
                raise SystemExit(f"{log.stem} did not start: {log}")
            await asyncio.sleep(0.1)


class BerthsUser:
    """Does through Berth's management API what a person does on its pages."""

    def __init__(self, port: int, keys: Keys, key_file: Path) -> None:
        self._api = f"http://127.0.0.1:{port}/api/v1/"
        self._headers = {"Authorization": f"Bearer {keys.admin}"}
        self._new_key, self._key_file = keys.new, key_file

    async def _call(
        self, session: aiohttp.ClientSession, method: str, path: str, body: object = None
    ) -> Any:
        url = self._api + path
        async with session.request(method, url, json=body, headers=self._headers) as answer:
            answer.raise_for_status()
            return await answer.json()

    async def stop(self, session: aiohttp.ClientSession, names: set[str]) -> dict[str, float]:
        """Stops the first request for each name. Gives the times."""
        stopped: dict[str, float] = {}
        async with asyncio.timeout(60):
            while len(stopped) < len(names):
                state = await self._call(session, "GET", "state")
                for request in (one for load in state["loads"] for one in load["running_requests"]):
                    name = request["name"]
                    due = name in names and request["age_s"] >= STOP_AFTER_S
                    if due and name not in stopped:
                        stopped[name] = time.time()
                        await self._call(session, "POST", f"requests/{request['id']}/stop")
                await asyncio.sleep(0.1)
        return stopped

    @contextlib.asynccontextmanager
    async def reservation(self, session: aiohttp.ClientSession) -> AsyncIterator[None]:
        await self._call(session, "POST", "reservation", {"for": "the trial", "seconds": 60})
        yield
        await self._call(session, "DELETE", "reservation")

    async def accept_the_new_key(self) -> None:
        with self._key_file.open("a", encoding="utf-8") as file:
            file.write(self._new_key + "\n")


# --- The clients ---


@dataclass
class Target:
    """Where a case is asked: the gateway, or what stands behind it."""

    url: str
    key: str
    model: str


@dataclass
class Got:
    """What the client saw. All times are seconds after it asked."""

    began: float
    status: int | None = None
    status_s: float | None = None
    retry_after: str | None = None
    first_s: float | None = None
    """The first text of the answer. Comment lines do not count."""
    comments: int = 0
    over_s: float = 0
    how: str = ""
    stopped_s: float | None = None
    """When Berth's user stopped the request."""
    again: "Got | None" = None


async def ask(session: aiohttp.ClientSession, case: Case, target: Target) -> Got:
    got, start, data, cut = Got(time.time()), time.monotonic(), b"", False
    messages = [{"role": "user", "content": PROMPT}]
    said = "input" if case.endpoint == "responses" else "messages"
    body = {"model": target.model, "stream": case.stream, said: messages}
    headers = {"Authorization": f"Bearer {target.key}"}
    fallback = None
    try:
        async with (
            asyncio.timeout(case.leave_s),
            session.post(f"{target.url}/v1/{case.endpoint}", json=body, headers=headers) as answer,
        ):
            got.status, got.status_s = answer.status, time.monotonic() - start
            got.retry_after = answer.headers.get("Retry-After")
            fallback = answer.headers.get("X-Manifest-Fallback-Index")
            async for piece in answer.content.iter_any():
                data += piece
                text = answer.ok and (b"data:" in data or not case.stream)
                if got.first_s is None and text:
                    got.first_s = time.monotonic() - start
    except TimeoutError:
        got.how = "client left"
    except aiohttp.ClientError:
        cut = True
    got.over_s = time.monotonic() - start
    got.comments = len(re.findall(rb"(?m)^:", data))
    if not got.how:
        got.how = describe(got.status, data, case.stream) + (", then cut off" if cut else "")
    if fallback is not None:
        got.how += ", from the fallback"
    return got


def describe(status: int | None, data: bytes, stream: bool) -> str:
    if status is None:
        return "no answer"
    if not stream or status >= 400:
        try:
            whole = json.loads(data)
        except ValueError:
            return f"{len(data)} bytes that are not JSON"
        return _error(whole) or _text("the whole answer", data)
    events = [line[5:].strip() for line in data.splitlines() if line.startswith(b"data:")]
    for event in events:
        if event != b"[DONE]" and (error := _error(json.loads(event))):
            return f"an error as event {events.index(event) + 1}: {error}"
    ended = b"[DONE]" in events or any(b'"type":"response.completed"' in one for one in events)
    end = "the whole answer" if ended else f"no end after event {len(events)}"
    return _text(end, data) if events else "a stream without events"


def _error(answer: Any) -> str | None:
    error = answer.get("error") if isinstance(answer, dict) else None
    if not isinstance(error, dict):
        return None
    return f"`{error.get('code')}`, {error.get('type')}: {str(error.get('message'))[:90]}"


def _text(what: str, data: bytes) -> str:
    """The fake engine answers with this word. The gateway puts errors of its own into an answer."""
    return what if b"word" in data else f"{what}, but of other text: {data[-300:]!r}"


# --- The table ---


class GatewaysClock:
    """The gateway's clock against this computer's: `Gateway.clock` says why."""

    def __init__(self) -> None:
        self.samples: list[tuple[float, float]] = []

    async def sample(self, gateway: gateway_docker.Gateway) -> None:
        before = time.time()
        its = await gateway.clock()
        self.samples.append(((before + time.time()) / 2, its))

    async def watch(self, gateway: gateway_docker.Gateway) -> None:
        while True:
            await asyncio.sleep(5)
            await self.sample(gateway)

    def seconds(self, began: float, lasted: float) -> float:
        """How long something took for the gateway."""
        return self._at(began + lasted) - self._at(began)

    def _at(self, when: float) -> float:
        later = next(
            (i for i, (ours, _) in enumerate(self.samples) if ours > when), len(self.samples) - 1
        )
        (ours, its), (next_ours, next_its) = self.samples[max(0, later - 1) : max(0, later - 1) + 2]
        return its + (when - ours) * (next_its - its) / (next_ours - ours)


def read_notes(folder: Path) -> dict[str, list[list[dict[str, Any]]]]:
    """What the engine saw: for each name, each request with its notes."""
    requests: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for file in folder.glob("*.jsonl"):
        for line in file.read_text(encoding="utf-8").splitlines():
            note = json.loads(line)
            requests.setdefault(note["name"], {}).setdefault(note["id"], []).append(note)
    return {name: list(by_id.values()) for name, by_id in requests.items()}


def behind(notes: dict[str, list[list[dict[str, Any]]]], name: str, began: float) -> str:
    seen = []
    for request in notes.get(name, []):
        said = [f"{note['what']} {max(0, note['at'] - began):.1f}" for note in request]
        seen.append(", ".join(said if len(said) > 1 else [*said, "not over"]))
    return "; ".join(seen) or "not asked"


def berths_lines(log: Path) -> dict[str, list[str]]:
    """What Berth logged about the end of each request, by model."""
    what = "ended before its whole answer was sent|failed|answered"
    ends = rf"({what}): POST (\S+) for (\S+) from client [^\s,]+, (.*)"
    lines: dict[str, list[str]] = {}
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if found := re.search(rf"request \w+ {ends}", line):
            what, path, name, more = found.groups()
            path = "" if path == "/v1/chat/completions" else f" {path}"
            lines.setdefault(name, []).append(f"{what}{path}, {more}"[:150])
    return lines


def table(
    groups: dict[str, list[Case]],
    results: dict[Case, Got],
    notes: Path,
    berth_log: Path,
    clock: GatewaysClock,
) -> str:
    asked, logged = read_notes(notes), berths_lines(berth_log)

    def seconds(value: float | None) -> str:
        return "" if value is None else f"{value:.1f}"

    lines = []
    for title, cases in groups.items():
        rows = []
        for case in cases:
            if case not in results:
                continue
            got = results[case]
            seen = behind(asked, case.name, got.began)
            if case.fallback:
                seen += f"; fallback: {behind(asked, case.fallback, got.began)}"
            if case.behind == BERTH:
                seen += f". Berth: {'; '.join(logged.get(case.name, ['nothing']))}"
            how = got.how + (f", comment lines: {got.comments}" if got.comments else "")
            if got.stopped_s is not None:
                how += f"; stopped at {got.stopped_s:.2f}, over at {got.over_s:.2f}"
            if again := got.again:
                at = again.began - got.began
                how += f"; asked again at {at:.1f}: {again.status}, {again.how}, over at "
                how += f"{at + again.over_s:.1f}"
            cells = [
                f"`{case.script}`",
                case.asked,
                str(got.status or "none"),
                got.retry_after or "",
                seconds(got.status_s),
                seconds(got.first_s),
                seconds(got.over_s),
                *([seconds(clock.seconds(got.began, got.over_s))] if clock.samples else []),
                how,
                seen,
            ]
            rows.append("| " + " | ".join(cell.replace("|", "/") for cell in cells) + " |")
        if rows:
            head = "| Case | Asked | Status | `Retry-After` | Status at | First text at | Over at |"
            head += " Over at, by the gateway's clock |" if clock.samples else ""
            head += " What the client got | What the engine saw |"
            lines += [f"### {title}", "", head, "|" + "---|" * (head.count("|") - 1), *rows, ""]
    fields = {
        field
        for requests in asked.values()
        for request in requests
        for note in request
        for field in note["fields"]
    }
    lines.append(f"Fields in the requests that the engine got: {', '.join(sorted(fields))}.\n")
    return "\n".join(lines)


# --- Running it ---


async def ask_all(targets: dict[Case, Target], user: BerthsUser) -> dict[Case, Got]:
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0, force_close=True),
        timeout=aiohttp.ClientTimeout(total=None),
    ) as session:

        async def ask_as_said(case: Case) -> Got:
            got = await ask(session, case, targets[case])
            if case.script == "new-key":
                await user.accept_the_new_key()
            if case.again_s is not None and case.script != "reserved":
                await asyncio.sleep(case.again_s)
                got.again = await ask(session, case, targets[case])
            return got

        async def ask_while_reserved(cases: list[Case]) -> list[Got]:
            # The last of the others comes to Berth as a fallback, when its hold limit is over.
            if others:
                await asyncio.wait(others.values(), timeout=HOLD_S + 5)
            async with user.reservation(session):
                gots = await asyncio.gather(*(ask(session, case, targets[case]) for case in cases))
            repeated = await asyncio.gather(*(ask(session, case, targets[case]) for case in cases))
            for got, again in zip(gots, repeated, strict=True):
                got.again = again
            return gots

        reserved = [case for case in targets if case.script == "reserved"]
        others = {
            case: asyncio.create_task(ask_as_said(case)) for case in targets if case not in reserved
        }
        stops = asyncio.create_task(
            user.stop(session, {case.name for case in targets if case.is_stopped})
        )
        results = {}
        if reserved:
            results |= zip(reserved, await ask_while_reserved(reserved), strict=True)
        results |= {case: await answer for case, answer in others.items()}
        for name, at in (await stops).items():
            got = next(got for case, got in results.items() if case.name == name)
            got.stopped_s = at - got.began
        return results


async def through_the_gateway(
    gateway: gateway_docker.Gateway, cases: list[Case], ports: dict[str, int], keys: Keys
) -> dict[Case, Target]:
    by_default = await gateway.add_key(BY_DEFAULT, by_default=True)
    client = await gateway.add_key("names")
    models: dict[str, list[str]] = {}
    for case in cases:
        models.setdefault(case.provider, []).append(case.name)
        if case.fallback:
            models.setdefault(case.fallback_behind, []).append(case.fallback)
    for provider, names in models.items():
        port = ports[ENGINE if provider == ENGINE else BERTH]
        await gateway.add_provider("names", provider, port, keys.of(provider), names)
    targets = {}
    for number, case in enumerate(cases):
        model = f"{case.provider}/{case.name}"
        if case.route is None:
            key = by_default if case.by_default else client
            targets[case] = Target(gateway.url, key, model)
            continue
        own = f"route-{number}"
        targets[case] = Target(gateway.url, await gateway.add_key(own), "auto")
        fallback = f"{case.fallback_behind}/{case.fallback}" if case.fallback else None
        await gateway.set_route(own, model, fallback)
    return targets


async def what_is_kept(gateway: gateway_docker.Gateway, options: argparse.Namespace) -> str:
    """Of the prompt, after all was asked."""
    recorded = await gateway.recorded()
    total, kept = recorded.pop(BY_DEFAULT, (0, 0))
    others = [sum(numbers) for numbers in zip(*recorded.values(), strict=True)] or [0, 0]
    places = {"the gateway's database": await gateway.everything_in_its_database()}
    places["the gateway's log"] = await gateway.log()
    places["Berth's log"] = (options.out / f"{BERTH}.log").read_text("utf-8", errors="replace")
    found = [place for place, text in places.items() if PROMPT in text]
    return (
        f"The gateway has kept the text of {kept} of {total} requests of its key without settings, "
        f"and of {others[1]} of {others[0]} of the keys with recording off.\n"
        f"The prompt can be read in: {', '.join(found) or 'none'} of {', '.join(places)}.\n"
    )


@contextlib.asynccontextmanager
async def asked_where(
    options: argparse.Namespace,
    cases: list[Case],
    ports: dict[str, int],
    keys: Keys,
    clock: GatewaysClock,
    kept: list[str],
) -> AsyncIterator[dict[Case, Target]]:
    if options.image is None:
        yield {
            case: Target(
                f"http://127.0.0.1:{ports[case.behind]}", keys.of(case.provider), case.name
            )
            for case in cases
        }
        return
    settings = RAISED if options.raised else {}
    log = options.out / "gateway.log"
    async with gateway_docker.running(options.image, settings, log) as gateway:
        targets = await through_the_gateway(gateway, cases, ports, keys)
        await clock.sample(gateway)
        watching = asyncio.create_task(clock.watch(gateway))
        try:
            yield targets
        finally:
            watching.cancel()
        await clock.sample(gateway)
        kept.append(await what_is_kept(gateway, options))


async def trial(options: argparse.Namespace, groups: dict[str, list[Case]], root: Path) -> str:
    cases = [
        case
        for group in groups.values()
        for case in group
        if (options.image or (case.route is None and not case.by_default))
        and (not options.short or case.lasts_s <= 60)
    ]
    ports = {BERTH: options.port, ENGINE: options.port + 1}
    keys, notes, clock, kept = Keys(), root / "notes", GatewaysClock(), []
    notes.mkdir()
    through_berth = [case for case in cases if case.behind == BERTH]
    config = write_berths_files(root, ports[BERTH], keys, through_berth, notes)
    user = BerthsUser(ports[BERTH], keys, root / "inference.key")
    engine = Path(__file__).with_name("gateway_engine.py")
    logs = {name: options.out / f"{name}.log" for name in ports}
    with (
        program(engine, notes, "--port", str(ports[ENGINE]), log=logs[ENGINE]) as alone,
        program("-m", "berth.cli", "serve", "--config", config, log=logs[BERTH]) as berth,
    ):
        await listening(alone, ports[ENGINE], logs[ENGINE])
        await listening(berth, ports[BERTH], logs[BERTH])
        async with asked_where(options, cases, ports, keys, clock, kept) as targets:
            longest = max(case.lasts_s for case in cases)
            print(f"Asking for {len(cases)} cases at once. The longest takes {longest:g} s.")
            results = await ask_all(targets, user)
            await asyncio.sleep(3)  # for who sees late that the client is gone
        return "\n".join([table(groups, results, notes, logs[BERTH], clock), *kept])


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--image", help="the gateway's image, which has to be on this computer")
    parser.add_argument(
        "--raised", action="store_true", help="other cases, with the gateway's limits raised"
    )
    parser.add_argument("--short", action="store_true", help="only the cases of up to 60 s")
    parser.add_argument("--port", type=int, default=PORT, help="and up to 99 above it")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).parent.parent / "local" / "gateway-trial",
        help="the folder for the table and the logs",
    )
    options = parser.parse_args()
    options.out.mkdir(parents=True, exist_ok=True)
    groups = RAISED_CASES if options.raised else CASES
    limits = "raised limits" if options.raised else "its own limits"
    through = f"Through {options.image}, with {limits}" if options.image else "Without a gateway"
    with tempfile.TemporaryDirectory(prefix="berth-gateway-", ignore_cleanup_errors=True) as folder:
        rows = asyncio.run(trial(options, groups, Path(folder).resolve()))
    kind = "raised" if options.raised else "limits"
    file = options.out / f"{'gateway' if options.image else 'direct'}-{kind}.md"
    began = time.strftime("%Y-%m-%d %H:%M")
    file.write_text(f"{through}. {began}. Times are in seconds.\n\n{rows}", encoding="utf-8")
    print(f"{rows}\nThe table is in {file}")


if __name__ == "__main__":
    main()
