"""A host config and models and workloads file that pass, for a test to change."""

import argparse
import copy
import json
import logging
import os
import re
import socket
import subprocess
import sys
import zlib
from collections.abc import Iterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
import yaml
from fake_catalog import FakeCatalog

from berth.resolve import Checked, check

FAKE_COMMAND = (
    f'"{sys.executable}" "fake engine.py" --host 127.0.0.1 --port {{port}} --model {{model}} '
    "--alias {alias} --fit off --cache-ram 0 --ctx-size {total_context} --parallel {parallel}"
)
ALL_LLAMA_SETTINGS = [
    "task",
    "context_length",
    "parallel",
    "drafting",
    "gpu_layers",
    "idle_unload_s",
    "resident",
    "memory_gb",
    "options",
]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--part",
        metavar="K/N",
        type=part,
        help="run only the K-th of N parts of the tests. All N together are all tests",
    )


def part(text: str) -> tuple[int, int]:
    number, _, of = text.partition("/")
    if not (number.isdecimal() and of.isdecimal() and 1 <= int(number) <= int(of)):
        raise argparse.ArgumentTypeError(f"{text!r} is not a part such as 1/3")
    return int(number), int(of)


def part_of(test: str, parts: int) -> int:
    """From 1. By the test's name alone, so that computers that never speak to each other leave no
    test out, in whatever order each of them finds the tests."""
    return zlib.crc32(test.encode()) % parts + 1


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (wanted := config.getoption("part")) is None:
        return
    number, of = wanted
    others = [item for item in items if part_of(item.nodeid, of) != number]
    items[:] = [item for item in items if part_of(item.nodeid, of) == number]
    config.hook.pytest_deselected(items=others)


class Files:
    """Berth's two files under a temporary folder. 1 MB is 0.001 GB."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.models = root / "models"
        self.models.mkdir()
        (root / "data").mkdir()
        for name in ("inference.keys", "admin.key", "omlx.key"):
            (root / name).write_text("very-secret-key\n", encoding="utf-8")
        self.add_file("coder.gguf", 1_000_000)
        self.add_file("draft.gguf", 200_000)
        self.add_file("small-mlx/config.json", 1_000)
        self.add_file("small-mlx/model.safetensors", 499_000)

        self.host: dict[str, Any] = {
            "listen": "127.0.0.1:8080",
            "keys": {
                "inference_file": str(root / "inference.keys"),
                "admin_file": str(root / "admin.key"),
            },
            "memory": {"budget_gb": 0.01},
            "data_dir": str(root / "data"),
            "models": {
                "source": "local",
                "folders": [str(self.models)],
                "default_engine": {"gguf": "llama", "mlx": "omlx"},
            },
            "engines": {
                "llama": {
                    "type": "llama-server",
                    "command": FAKE_COMMAND,
                    "ports": "9100-9119",
                    "formats": ["gguf"],
                    "overhead_factor": 1.5,
                    "settings": list(ALL_LLAMA_SETTINGS),
                    "context_length": {"default": 4096, "max": 32768},
                },
                "omlx": {
                    "type": "omlx",
                    "endpoint": "http://127.0.0.1:8001",
                    "admin_key_file": str(root / "omlx.key"),
                    "formats": ["mlx"],
                    "memory_pool_gb": 0.004,
                    "overhead_factor": 1.2,
                    "settings": ["task", "parallel", "idle_unload_s", "resident", "memory_gb"],
                },
            },
        }
        self.store: dict[str, Any] = {
            "version": 1,
            "models": {
                "coder": {"format": "gguf", "files": {"model": self.path("coder.gguf")}},
                "small": {"format": "mlx", "files": {"model": self.path("small-mlx")}},
            },
            "model_defaults": {},
            "workloads": {"coding": {"alias": "coder"}, "chat": {"alias": "small"}},
        }

    def path(self, name: str) -> str:
        return str(self.models / name)

    def add_file(self, name: str, size: int) -> None:
        path = self.models / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)

    @property
    def config_path(self) -> Path:
        return self.root / "berth.yml"

    @property
    def store_path(self) -> Path:
        return self.root / "data" / "workloads.json"

    def write(self) -> Path:
        self.config_path.write_text(yaml.safe_dump(self.host), encoding="utf-8")
        self.store_path.write_text(json.dumps(self.store), encoding="utf-8")
        return self.config_path

    def check(self) -> Checked:
        return check(self.write())

    def use_catalog(self, catalog: FakeCatalog) -> None:
        """The catalog source, with the same two models. The files stay where they are, but Berth
        is not told of any folder."""
        (self.root / "hook.token").write_text("hook-token\n", encoding="utf-8")
        self.host["models"] = {
            "source": "catalog",
            "default_engine": self.host["models"]["default_engine"],
        }
        self.host["hooks_listen"] = "127.0.0.1:8767"
        self.host["catalog"] = {
            "url": f"http://127.0.0.1:{catalog.port or 8770}",
            "token_file": str(self.root / "hook.token"),
            "inventory_poll_s": 30,
            "inventory_cache": str(self.cache),
        }
        self.store["models"] = {}

    @property
    def cache(self) -> Path:
        return self.root / "data" / "inventory.json"

    def cache_inventory(self, catalog: FakeCatalog) -> None:
        """As an earlier Berth has left it."""
        self.cache.write_text(json.dumps(catalog.inventory()), encoding="utf-8")

    def add_draft(self, *aliases: str) -> None:
        self.store["models"]["coder"]["drafts"] = {
            alias: self.path("draft.gguf") for alias in aliases
        }

    def second_engine(self, name: str, **changes: Any) -> None:
        engine = copy.deepcopy(self.host["engines"]["llama"])
        self.host["engines"][name] = engine | {"ports": "9200-9219"} | changes


@pytest.fixture
def files(tmp_path: Path) -> Files:
    return Files(tmp_path)


@pytest.fixture
def catalog(files: Files) -> FakeCatalog:
    """Has the files of `files.models` on its serving tier, and the config of `files` uses it."""
    fake = FakeCatalog(files.models)
    fake.put("coder", "coder.gguf")
    fake.put("small", "small-mlx", format="mlx", bytes=500_000, engines=["omlx"])
    files.use_catalog(fake)
    return fake


@pytest.fixture
def stack() -> AsyncExitStack:
    """What a test has opened. It closes that with `async with`."""
    return AsyncExitStack()


@pytest.fixture
def no_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails the test when anything tries to start a process or open a listener."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("started a process or a listener")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    monkeypatch.setattr(socket.socket, "bind", refuse)


@pytest.fixture
def restored_logging() -> Iterator[None]:
    """`berth serve` sets up logging for its own process, which here is the test's."""
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    own = [logging.getLogger(name) for name in ("berth", "berth.http")]
    levels = [logger.level for logger in own]
    yield
    root.handlers[:] = before
    root.setLevel(level)
    for logger, was in zip(own, levels, strict=True):
        logger.setLevel(was)


def has_number(text: str, number: int) -> bool:
    """Whether it is there by itself, and not as some digits of an ID or of a longer number, which
    happens by chance."""
    return re.search(rf"(?<![0-9a-f]){number}(?![0-9a-f])", text) is not None


def reasons(checked: Checked) -> str:
    return "\n".join(str(problem) for problem in checked.problems)
