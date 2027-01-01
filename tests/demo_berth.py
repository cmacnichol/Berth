"""A Berth with made-up models and fake engines, to look at the web UI. See docs/demo.md.

The Berth is the real one. Everything it reads and writes is in a temporary folder, which is deleted
at the end, and everything listens on 127.0.0.1.
"""

import argparse
import asyncio
import contextlib
import ctypes
import json
import logging
import os
import signal
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import yaml
from fake_catalog import TOKEN, FakeCatalog
from fake_omlx import FakeOmlx
from fake_provider import CLIENT, SECRET, FakeProvider

from berth import logs, management
from berth.inventory import PROJECTOR
from berth.resolve import check
from berth.serve import Stop, run
from berth.units import MIB

PORT = 18100
INFERENCE_KEY = "demo-inference-key"
ADMIN_KEY = "demo-admin-key"
GB = 1_000_000_000

# --- The data. docs/demo.md says what each part is there to show. ---

GGUF_FILES = {  # in GB. They are empty inside: no file holds a model
    "qwen3-coder-30b-q5.gguf": 21.7,
    "drafts/qwen3-coder-draft-q4.gguf": 0.5,
    "llama-3.3-70b-q4/llama-3.3-70b-q4-00001-of-00002.gguf": 21.3,
    "llama-3.3-70b-q4/llama-3.3-70b-q4-00002-of-00002.gguf": 21.2,
    "gemma-3-27b-q4/gemma-3-27b-q4.gguf": 16.5,
    "gemma-3-27b-q4/mmproj-f16.gguf": 0.9,
    "gemma-3-27b-q4/README.md": 0.000_004,
    "phi-4-14b-q4.gguf": 8.9,
    "minilm-l6-f16.gguf": 0.046,
    "bge-reranker-v2-m3-q8.gguf": 0.64,
    "damaged-7b-q4.gguf": 4.4,
    "mixtral-8x22b-q3.gguf": 62,
    "not-registered/mistral-small-24b-q4.gguf": 14.3,
}
MLX_FILES = {
    "qwen3-30b-a3b-4bit/model.safetensors": 17.2,
    "qwen3-30b-a3b-dflash/model.safetensors": 1.1,
    "gemma-3-12b-4bit/model.safetensors": 7.5,
    "qwen3-embedding-4b-4bit/model.safetensors": 2.3,
    "smollm3-3b-4bit/model.safetensors": 1.7,  # not registered
    "flux-schnell-4bit/transformer/model.safetensors": 6.7,
    "flux-schnell-4bit/text_encoder/model.safetensors": 2.9,
    "flux-schnell-4bit/vae/model.safetensors": 0.2,
}
MODELS: dict[str, dict[str, Any]] = {  # with paths below the folder of their format
    "qwen3-coder-30b-q5": {
        "model": "qwen3-coder-30b-q5.gguf",
        "drafts": {"qwen3-coder-draft-q4": "drafts/qwen3-coder-draft-q4.gguf"},
    },
    "llama-3.3-70b-q4": {"model": "llama-3.3-70b-q4/llama-3.3-70b-q4-00001-of-00002.gguf"},
    "gemma-3-27b-q4": {
        "model": "gemma-3-27b-q4/gemma-3-27b-q4.gguf",
        "projector": "gemma-3-27b-q4/mmproj-f16.gguf",
    },
    "phi-4-14b-q4": {"model": "phi-4-14b-q4.gguf"},
    "minilm-l6-f16": {"model": "minilm-l6-f16.gguf"},
    "bge-reranker-v2-m3-q8": {"model": "bge-reranker-v2-m3-q8.gguf"},
    "damaged-7b-q4": {"model": "damaged-7b-q4.gguf"},
    "mixtral-8x22b-q3": {"model": "mixtral-8x22b-q3.gguf"},
    "moved-13b-q4": {"model": "moved-13b-q4.gguf"},  # there is no such file
    "qwen3-30b-a3b-4bit": {
        "model": "qwen3-30b-a3b-4bit",
        "drafts": {"qwen3-30b-a3b-dflash": "qwen3-30b-a3b-dflash"},
    },
    "gemma-3-12b-4bit": {"model": "gemma-3-12b-4bit"},
    "qwen3-embedding-4b-4bit": {"model": "qwen3-embedding-4b-4bit"},
    "flux-schnell-4bit": {"model": "flux-schnell-4bit"},
}
MODEL_DEFAULTS: dict[str, dict[str, Any]] = {
    "qwen3-coder-30b-q5": {
        "profile": {"context_length": 32768, "parallel": 2, "drafting": True},
    },
    "qwen3-30b-a3b-4bit": {"profile": {"parallel": 4, "drafting": True}},
    "gemma-3-12b-4bit": {"profile": {"memory_gb": 10, "idle_unload_s": 300}},
    "removed-7b-q4": {"profile": {"context_length": 8192}},  # its model is not registered
}
WORKLOADS: dict[str, dict[str, Any]] = {
    "coding": {"alias": "qwen3-coder-30b-q5"},
    "code-review": {"alias": "qwen3-coder-30b-q5", "profile": {"idle_unload_s": 3600}},
    "deep-think": {"alias": "llama-3.3-70b-q4", "profile": {"context_length": 65536}},
    "vision": {"alias": "gemma-3-27b-q4", "profile": {"keep_loaded": "when_possible"}},
    "quick-answers": {
        "alias": "phi-4-14b-q4",
        "profile": {
            "context_length": 16384,
            "gpu_layers": "all",
            "options": {"cache-ram": 512, "threads": 8, "load-mode": "mlock"},
        },
    },
    "search-embeddings": {
        "alias": "minilm-l6-f16",
        "profile": {"task": "embeddings", "context_length": 512, "keep_loaded": "always"},
    },
    "search-rerank": {
        "alias": "bge-reranker-v2-m3-q8",
        "profile": {"task": "rerank", "idle_unload_s": 3600},
    },
    "chat": {"alias": "qwen3-30b-a3b-4bit"},
    "chat-no-thinking": {
        "alias": "qwen3-30b-a3b-4bit",
        "profile": {"options": {"enable-thinking": False}},
    },
    "summaries": {"alias": "gemma-3-12b-4bit"},
    "long-embeddings": {"alias": "qwen3-embedding-4b-4bit", "profile": {"task": "embeddings"}},
    "pictures": {
        "alias": "flux-schnell-4bit",
        "engine": "mlx-serve-images",
        "profile": {"task": "images"},
    },
    "damaged": {"alias": "damaged-7b-q4"},
    "too-large": {"alias": "mixtral-8x22b-q3"},
    "moved": {"alias": "moved-13b-q4"},
    "old-chat": {"alias": "removed-7b-q4"},
}
CUSTOM_OPTIONS = {
    "engines": {"mlx-serve-images": {"log-level": "debug"}},
    "workloads": {"deep-think": {"an-unlisted-option": 1}},
}
"""What the custom options file has. The fake engines take any option."""
BUSY = {"coding": (2, 8, True), "code-review": (1, 8, False), "chat": (2, 4, True)}
"""Workloads in use all the time: how many clients each has, the seconds an answer takes, and
whether it is streamed. oMLX takes `OMLX_ANSWER_S` for an answer that is not streamed."""
OMLX_ANSWER_S = 4
OMLX_SPEEDS = "1400,62"
"""Tokens per second in a measurement, of the prompt and of the answer."""
COUNTED_TOKENS_PER_S = {"coding": 55, "chat": 62}
"""About how fast the fake engine of a workload makes tokens. Sets how long a counted answer is."""
PROMPT = "Hello " * 600
"""The prompt of a request whose tokens are counted: a word is a token to the fake engines."""
STREAMED_IN = 5
"""How many parts of output a streamed answer of `fake_llama_server.py` has."""
ONCE = ["damaged", "vision", "search-rerank", "summaries", "quick-answers"]
"""Asked for once at the start, in this order: `damaged` last would evict `vision`."""


# --- The files ---


def make_file(path: Path, size: int) -> None:
    """A file that says it has this size and takes no room on the disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        if sys.platform == "win32":  # other systems leave the holes out by themselves
            import msvcrt

            handle = ctypes.c_void_p(msvcrt.get_osfhandle(file.fileno()))
            set_sparse, done = 0x900C4, ctypes.c_ulong()
            if not ctypes.windll.kernel32.DeviceIoControl(
                handle, set_sparse, None, 0, None, 0, ctypes.byref(done), None
            ):
                raise SystemExit("The temporary folder is on a disk without sparse files.")
        file.seek(size - 1)
        file.write(b"\0")


def make_models(root: Path) -> None:
    for folder, files in (("gguf", GGUF_FILES), ("mlx", MLX_FILES)):
        for name, size in files.items():
            make_file(root / folder / name, round(size * GB))
    for name in MLX_FILES:
        if name.count("/") == 1:  # image models have none
            (root / "mlx" / name).with_name("config.json").write_text("{}", encoding="utf-8")
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    link = root / "gguf" / "on-another-disk"
    if sys.platform == "win32":  # a symbolic link needs more rights there
        import _winapi

        _winapi.CreateJunction(str(elsewhere), str(link))
    else:
        link.symlink_to(elsewhere)


def path_of(root: Path, alias: str, name: str) -> str:
    return str(root / ("mlx" if is_mlx(alias) else "gguf") / name)


def is_mlx(alias: str) -> bool:
    return not MODELS[alias]["model"].endswith(".gguf")


def entries(root: Path) -> dict[str, Any]:
    """What `workloads.json` holds, with the local model source."""
    models = {}
    for alias, one in MODELS.items():
        files = {role: one[role] for role in ("model", "projector") if role in one}
        models[alias] = {
            "format": "mlx" if is_mlx(alias) else "gguf",
            "files": {role: path_of(root, alias, name) for role, name in files.items()},
            "drafts": {
                draft: path_of(root, alias, name) for draft, name in one.get("drafts", {}).items()
            },
        }
    return {
        "version": 1,
        "models": models,
        "model_defaults": MODEL_DEFAULTS,
        "workloads": WORKLOADS,
    }


def write_berths_files(
    root: Path, port: int, from_catalog: bool = False, provider: FakeProvider | None = None
) -> Path:
    """The host config, the keys and the entries. Gives the path of the host config."""
    (root / "data").mkdir()
    keys = {"inference": INFERENCE_KEY, "admin": ADMIN_KEY, "omlx": FakeOmlx.key, "hook": TOKEN}
    for name, key in keys.items():
        (root / f"{name}.key").write_text(key + "\n", encoding="utf-8")
    engine = f'"{sys.executable}" "{Path(__file__).with_name("demo_engine.py")}" {os.getpid()}'
    host: dict[str, Any] = {
        "listen": f"127.0.0.1:{port}",
        "keys": {
            "inference_file": str(root / "inference.key"),
            "admin_file": str(root / "admin.key"),
        },
        "memory": {"budget_gb": 110},
        "data_dir": str(root / "data"),
        "models": {
            "source": "local",
            "folders": [str(root / "gguf"), str(root / "mlx")],
            "default_engine": {"gguf": "llama-server", "mlx": "omlx"},
        },
        "engines": {
            "omlx": {
                "type": "omlx",
                "endpoint": f"http://127.0.0.1:{port + 1}",
                "admin_key_file": str(root / "omlx.key"),
                "formats": ["mlx"],
                "memory_pool_gb": 40,
                "overhead_factor": 1.15,
                "overhead_gb": 1.2,
                "settings": [
                    *("task", "parallel", "drafting", "idle_unload_s"),
                    *("keep_loaded", "memory_gb", "options"),
                ],
            },
            "llama-server": {
                "type": "llama-server",
                "program": f"{engine} llama_server",
                "ports": f"{port + 10}-{port + 29}",
                "formats": ["gguf"],
                "overhead_factor": 1.2,
                "settings": [
                    *("task", "context_length", "parallel", "drafting", "gpu_layers"),
                    *("idle_unload_s", "keep_loaded", "memory_gb", "options"),
                ],
                "context_length": {"default": 16384, "max": 131072},
            },
            "mlx-serve-images": {
                "type": "mlx-serve",
                "tasks": ["images"],
                "program": f"{engine} mlx_serve",
                "options": {"no-w8a8": True, "log-level": "warn"},
                "ports": f"{port + 30}-{port + 39}",
                "formats": ["mlx"],
                "overhead_factor": 1.2,
                "overhead_gb": 8,
                "settings": ["task", "idle_unload_s", "keep_loaded", "memory_gb", "options"],
            },
        },
    }
    # For the Engines page: a program that no engine uses yet, and options from the host.
    host["programs"] = {
        "llama-server-new": {"type": "llama-server", "program": f"{engine} llama_server"}
    }
    host["custom_options_file"] = str(root / "custom.yml")
    (root / "custom.yml").write_text(yaml.safe_dump(CUSTOM_OPTIONS), encoding="utf-8")
    if provider is not None:
        (root / "sign-in.secret").write_text(SECRET + "\n", encoding="utf-8")
        host["openid_connect"] = {
            "issuer": provider.issuer,
            "client_id": CLIENT,
            "allowed_group": "operators",
            "client_secret_file": str(root / "sign-in.secret"),
        }
    store = entries(root)
    if from_catalog:
        store["models"] = {}
        host["models"] |= {"source": "catalog", "folders": []}
        host["hooks_listen"] = f"127.0.0.1:{port + 3}"
        host["catalog"] = {
            "url": f"http://127.0.0.1:{port + 2}",
            "token_file": str(root / "hook.key"),
            "inventory_poll_s": 10,
        }
    (root / "data" / "workloads.json").write_text(json.dumps(store), encoding="utf-8")
    config = root / "berth.yml"
    config.write_text(yaml.safe_dump(host, sort_keys=False), encoding="utf-8")
    return config


# --- What stands around Berth ---


def new_omlx(root: Path, port: int) -> FakeOmlx:
    omlx = FakeOmlx(load_s=3, answer_s=OMLX_ANSWER_S, speeds=OMLX_SPEEDS, port=port + 1)
    for name, size in MLX_FILES.items():
        model, *inside = name.split("/")
        if len(inside) == 1:
            kind = "embedding" if "embedding" in model else "llm"
            omlx.put(
                root / "mlx" / model,
                kind,
                takes=round(size * 1.1 * GB),
                dflash_draft=model.endswith("dflash"),
            )
    return omlx


def new_catalog(root: Path, port: int) -> FakeCatalog:
    """The same models but `moved-13b-q4`, some of them not on the serving tier."""
    catalog = FakeCatalog(root)
    catalog.port = port + 2
    catalog.retry_after_s = 2
    for alias, one in MODELS.items():
        if alias == "moved-13b-q4":
            continue
        kind = "mlx" if is_mlx(alias) else "gguf"
        sizes = MLX_FILES if kind == "mlx" else GGUF_FILES
        more: dict[str, Any] = {"format": kind}
        more["engines"] = ["omlx", "mlx-serve"] if kind == "mlx" else ["llama-server"]

        def size_of(name: str, sizes: dict[str, float] = sizes) -> int:
            """Of a file, a folder, or all parts of a split model."""
            start = name.removesuffix("-00001-of-00002.gguf")
            return round(GB * sum(size for file, size in sizes.items() if file.startswith(start)))

        drafts = one.get("drafts", {})
        for draft, name in drafts.items():
            catalog.put(draft, f"{kind}/{name}", listed=False, bytes=size_of(name), **more)
        needs = []
        if "projector" in one:
            name, projector = one["projector"], f"{alias}-mmproj"
            catalog.put(projector, f"{kind}/{name}", listed=False, bytes=size_of(name), **more)
            needs.append((PROJECTOR, projector))
        size = size_of(one["model"])
        path = f"{kind}/{one['model']}"
        catalog.put(alias, path, bytes=size, needs=needs, drafts=list(drafts), **more)
    catalog.artifacts["llama-3.3-70b-q4"].on_tier = False
    catalog.artifacts["phi-4-14b-q4"].on_tier = False
    catalog.artifacts["gemma-3-12b-4bit"].suggested = ["omlx"]
    catalog.artifacts["qwen3-coder-30b-q5"].context_bytes_per_token = 98_304
    for alias in ("gemma-3-12b-4bit", "qwen3-30b-a3b-dflash"):
        catalog.artifacts[alias].engines = ["omlx"]
        catalog.artifacts[alias].ruled_out = ["mlx-serve"]
    damaged = catalog.artifacts["damaged-7b-q4"]
    damaged.on_tier, damaged.refusal = False, "damaged-7b-q4 is retired"
    return catalog


async def keep_omlx_size(omlx: FakeOmlx) -> None:
    while True:
        omlx.takes = GB + sum(model.takes for model in omlx.known.values() if model.loaded)
        await asyncio.sleep(1)


async def work_as_catalog(catalog: FakeCatalog) -> None:
    """Copies what Berth has asked for, at 0.5 GB/s, and after a minute has a new revision of a
    model that is loaded."""
    seconds = 0
    while True:
        await asyncio.sleep(1)
        seconds += 1
        for alias in {asked.split()[1] for asked in catalog.prepared()}:
            one = catalog.artifacts.get(alias)
            if one is not None and not one.on_tier and one.refusal is None:
                one.copied = min(one.bytes, one.copied + GB // 2)
                one.on_tier = one.copied == one.bytes
        if seconds == 60:
            catalog.artifacts["gemma-3-27b-q4"].commit = "b" * 40


async def make_trouble(omlx: FakeOmlx, catalog: FakeCatalog | None) -> None:
    """Every 90 s: 30 s in order, 30 s with a model that somebody else has loaded in oMLX and uses,
    then 30 s in which neither oMLX nor the catalog can be used."""
    stranger = omlx.known["smollm3-3b-4bit"]
    omlx.idle_timeout = 1800
    while True:
        await asyncio.sleep(30)
        await omlx.load_from_outside(stranger.id)
        stranger.active += 1
        await asyncio.sleep(30)
        stranger.active -= 1
        omlx.silent = True
        if catalog is not None:
            catalog.service_is_down = True
        await asyncio.sleep(30)
        omlx.silent = False
        if catalog is not None:
            catalog.service_is_down = False


# --- The clients ---


async def ask(
    session: aiohttp.ClientSession,
    port: int,
    name: str,
    wait_s: float,
    stream: bool = False,
    counted: bool = False,
) -> str:
    """One request, as a client sends it. Gives the status, and the reason when it is refused.

    With `counted`, a request for chat asks for a streamed answer with the number of tokens: only
    then do the fake engines say it, and Berth has token counts and a rate to show."""
    task = WORKLOADS.get(name, {}).get("profile", {}).get("task", "chat")
    path, body = {
        "chat": ("chat/completions", {"messages": [{"role": "user", "content": "Hello"}]}),
        "embeddings": ("embeddings", {"input": "Hello"}),
        "rerank": ("rerank", {"query": "Hello", "documents": ["Hello", "Goodbye"]}),
        "images": ("images/generations", {"prompt": "A harbour"}),
    }[task]
    url = f"http://127.0.0.1:{port}/v1/{path}"
    headers = {"Authorization": f"Bearer {INFERENCE_KEY}"}
    # For the fake engines: how long they take to answer, or how long after each part of it.
    time = {"stream": True, "pause": wait_s / STREAMED_IN} if stream else {"wait": wait_s}
    if counted and task == "chat":
        time = {"stream": True, "stream_options": {"include_usage": True}}
        time["max_tokens"] = round(wait_s * COUNTED_TOKENS_PER_S.get(name, 50))
        body = {"messages": [{"role": "user", "content": PROMPT}]}
    asked = {"model": name, **time, **body}
    async with session.post(url, json=asked, headers=headers) as answer:
        said = await answer.read()
    reason = "" if answer.ok else f": {json.loads(said)['error']['message']}"
    return f"{answer.status}{reason}"


async def go_on_asking(
    session: aiohttp.ClientSession, port: int, name: str, wait_s: float, stream: bool
) -> None:
    while True:
        with contextlib.suppress(aiohttp.ClientError):
            await ask(session, port, name, wait_s, counted=stream)
        await asyncio.sleep(1)


async def ask_once(session: aiohttp.ClientSession, port: int) -> None:
    await asyncio.sleep(2)  # until Berth has the catalog's models
    for name in ONCE:
        with contextlib.suppress(aiohttp.ClientError):
            await ask(session, port, name, 0.5, counted=True)


# --- Running it ---


@contextlib.asynccontextmanager
async def running_catalog(catalog: FakeCatalog | None) -> AsyncIterator[None]:
    if catalog is None:
        yield
    else:
        async with catalog.running():
            yield


async def serve(root: Path, options: argparse.Namespace) -> None:
    port = options.port
    make_models(root)
    provider = FakeProvider(port + 4) if options.sign_in else None
    checked = check(write_berths_files(root, port, options.catalog, provider))
    # Not that of the Mac the demo may run on: the budget is made up too.
    management.gpu_limit = lambda: 98_304 * MIB if options.trouble else None
    omlx = new_omlx(root, port)
    catalog = new_catalog(root, port) if options.catalog else None
    stop = Stop()
    tasks: list[asyncio.Task[None]] = []
    loop = asyncio.get_running_loop()

    def end() -> None:
        for task in tasks:
            task.cancel()  # else Berth waits for their answers
        stop.ask()

    for number in {signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", signal.SIGINT)}:
        signal.signal(number, lambda *_: loop.call_soon_threadsafe(end))

    async with (
        omlx.running(),
        running_catalog(catalog),
        contextlib.nullcontext() if provider is None else provider.running(),
        aiohttp.ClientSession() as session,
    ):

        def listening() -> None:
            work = [keep_omlx_size(omlx)]
            if catalog is not None:
                work.append(work_as_catalog(catalog))
            if options.trouble:
                work.append(make_trouble(omlx, catalog))
            if not options.quiet:
                work.append(ask_once(session, port))
                work += [
                    go_on_asking(session, port, name, wait_s, stream)
                    for name, (clients, wait_s, stream) in BUSY.items()
                    for _ in range(clients)
                ]
            tasks.extend(asyncio.create_task(one) for one in work)
            # The provider is at 127.0.0.1. As another name, Berth is another site, as in real life.
            name = "127.0.0.1" if provider is None else "localhost"
            print(f"\nThe demo is at http://{name}:{port}", flush=True)
            print(f"The admin key is {ADMIN_KEY}. Ctrl-C ends it and deletes its files.\n")

        await run(checked, "berth.yml", stop, listening)


async def ask_the_demo(port: int, name: str, wait_s: float, stream: bool) -> None:
    async with aiohttp.ClientSession() as session:
        try:
            print(await ask(session, port, name, wait_s, stream))
        except aiohttp.ClientConnectorError:
            raise SystemExit(f"No demo runs on port {port}.") from None
        except aiohttp.ClientError:
            print("The answer broke off.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Berth with demo data. See docs/demo.md.")
    parser.add_argument("--port", type=int, default=PORT, help="and up to 39 above it")
    parser.add_argument("--catalog", action="store_true", help="take the models from a catalog")
    parser.add_argument(
        "--trouble",
        action="store_true",
        help="oMLX and the catalog come and go, and the GPU limit is too low",
    )
    parser.add_argument(
        "--sign-in",
        action="store_true",
        help="with a made-up OpenID Connect provider, which signs everybody in at once",
    )
    parser.add_argument("--quiet", action="store_true", help="send no requests")
    parser.add_argument("--ask", metavar="NAME", help="send one request to the demo that runs")
    parser.add_argument("--wait", type=float, default=1, help="seconds the answer to it takes")
    parser.add_argument("--stream", action="store_true", help="have it streamed, in five parts")
    options = parser.parse_args()
    if options.ask is not None:
        return asyncio.run(ask_the_demo(options.port, options.ask, options.wait, options.stream))
    logs.set_up("info")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)  # that of the fakes
    # What a killed engine still has open cannot be deleted at once on Windows.
    with tempfile.TemporaryDirectory(prefix="berth-demo-", ignore_cleanup_errors=True) as folder:
        asyncio.run(serve(Path(folder).resolve(), options))


if __name__ == "__main__":
    main()
