"""Finds model files and their sizes. Lists names and reads sizes; opens no file.

Every path must be inside a model folder of the host config, as it is written and after its links
are followed.
"""

import os
import re
import stat
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from berth.host_config import ModelFormat

_SHARD = re.compile(r"^(?P<stem>.*)-(?P<number>\d{5})-of-(?P<count>\d{5})\.gguf$", re.IGNORECASE)


class FileProblem(Exception):
    """Why a path cannot be used."""


class FileMissing(FileProblem):
    """The file is not there or cannot be read now. It may be back later."""


@dataclass(frozen=True)
class Found:
    """What a folder holds. A link counts as what it leads to, when that is in a model folder."""

    path: Path
    kind: Literal["folder", "file", "link"]
    """`link` is one that leads out of the model folders or to nothing. It is not followed."""
    size: int | None = None


@dataclass(frozen=True)
class Measured:
    """What is behind a registered path."""

    real: Path
    """The path with links followed and each name as it is on disk. Two paths to one model have the
    same."""
    sizes: dict[Path, int]
    """The files, links followed, each with its size in bytes."""


class ModelFolders:
    def __init__(self, folders: Sequence[Path]) -> None:
        self._given = [Path(os.path.normpath(folder)) for folder in folders]
        self._folders = [Path(os.path.realpath(folder)) for folder in folders]

    def measure(self, path: Path, model_format: ModelFormat) -> Measured:
        """Follows links to the files behind a registered path.

        For GGUF the path is the file, or the first shard of a split model. For MLX it is the
        model's folder. Raises FileProblem.
        """
        try:
            if model_format == "gguf":
                sizes = dict(self._file(part) for part in _gguf_files(path))
            else:
                sizes = self._mlx_files(path)
            return Measured(self._as_on_disk(self._inside(path)), sizes)
        except FileNotFoundError as error:
            missing = Path(error.filename).name if error.filename else path.name
            raise FileMissing(f"{missing} not found") from None
        except OSError as error:
            raise FileMissing(f"cannot be read: {error.strerror}") from None

    def contents(self, folder: Path | None) -> list[Found]:
        """What one folder holds, folders first, or the model folders themselves for None.

        Raises FileProblem.
        """
        if folder is None:
            return [Found(path, "folder") for path in self._given]
        folder = Path(os.path.normpath(folder))
        found = []
        try:
            with os.scandir(self._inside(folder)) as entries:
                for entry in entries:
                    one = self._look_at(Path(entry.path), folder / entry.name)
                    if one is not None:
                        found.append(one)
        except NotADirectoryError:
            raise FileProblem(f"{folder.name} is not a folder") from None
        except FileNotFoundError:
            raise FileProblem(f"{folder.name} not found") from None
        except OSError as error:
            raise FileProblem(f"{folder.name} cannot be read: {error.strerror}") from None
        return sorted(found, key=lambda one: (one.kind != "folder", one.path.name.lower()))

    def _look_at(self, path: Path, shown: Path) -> Found | None:
        """None for what is neither a file nor a folder, or has just gone."""
        try:
            status = path.lstat()
            if _leads_elsewhere(status):
                try:
                    status = self._inside(path).stat()
                except (FileProblem, OSError):
                    return Found(shown, "link")
        except OSError:
            return None
        if stat.S_ISDIR(status.st_mode):
            return Found(shown, "folder")
        return Found(shown, "file", status.st_size) if stat.S_ISREG(status.st_mode) else None

    def _file(self, path: Path) -> tuple[Path, int]:
        real = self._inside(path)
        status = real.stat()
        if not stat.S_ISREG(status.st_mode):
            raise FileProblem(f"{path.name} is not a file")
        return real, status.st_size

    def _inside(self, path: Path) -> Path:
        """Follows links to find where the path is. Sizes and names are read only after this.

        The path is looked at as text first: following one could already contact another computer.
        """
        outside = FileProblem(f"{path.name} is outside the model folders in the host config")
        text = Path(os.path.normpath(path))
        if not any(text.is_relative_to(folder) for folder in (*self._given, *self._folders)):
            raise outside
        real = Path(os.path.realpath(path))
        if not any(real.is_relative_to(folder) for folder in self._folders):
            raise outside
        return real

    def _as_on_disk(self, real: Path) -> Path:
        """macOS finds a name in any case, and keeps the spelling it was asked with."""
        found = next(folder for folder in self._folders if real.is_relative_to(folder))
        for name in real.relative_to(found).parts:
            names = os.listdir(found)
            if name not in names:
                name = next((one for one in names if _folded(one) == _folded(name)), name)
            found /= name
        return found

    def _mlx_files(self, path: Path) -> dict[Path, int]:
        if not self._inside(path).is_dir():
            if not path.exists():
                raise FileMissing(f"{path.name} not found")
            raise FileProblem(f"{path.name} is not a folder; an MLX model is given by its folder")
        sizes: dict[Path, int] = {}
        names = []
        parts = set()
        """The folders that directly hold a weight file, as they are inside the model's."""
        for folder, subfolders, files in os.walk(path, onerror=_raise):
            for name in subfolders:
                if (Path(folder) / name).is_symlink() or (Path(folder) / name).is_junction():
                    raise FileProblem(f"{name} is a link to a folder, which Berth does not follow")
            for name in files:
                real, size = self._file(Path(folder) / name)
                sizes[real] = size
                names.append(name)
                if name.endswith(".safetensors"):
                    parts.add(os.path.relpath(folder, path))
        # Some image models have no config.json. They have these two parts instead.
        if "config.json" not in names and not parts >= {"transformer", "vae"}:
            raise FileProblem(f"{path.name} has no config.json, so it is not an MLX model")
        if not parts:
            raise FileProblem(f"{path.name} has no .safetensors file")
        return sizes


def can_be(path: Path, model_format: ModelFormat) -> bool:
    """Whether a path has the right form for a model or draft of this format. Looks at the text
    only."""
    if model_format == "mlx":
        return path.suffix.lower() not in (".gguf", ".safetensors")
    try:
        _gguf_files(path)
    except FileProblem:
        return False
    return True


def _gguf_files(path: Path) -> list[Path]:
    if path.suffix.lower() != ".gguf":
        raise FileProblem(f"{path.name} is not a .gguf file")
    shard = _SHARD.match(path.name)
    if shard is None:
        return [path]
    if int(shard["number"]) != 1 or int(shard["count"]) < 1:
        raise FileProblem(f"{path.name} is not the first shard; give the 00001 file")
    return [
        path.with_name(f"{shard['stem']}-{number:05}-of-{shard['count']}{path.suffix}")
        for number in range(1, int(shard["count"]) + 1)
    ]


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _leads_elsewhere(status: os.stat_result) -> bool:
    """A symbolic link, and on Windows also a junction or a mounted drive."""
    if stat.S_ISLNK(status.st_mode):
        return True
    return bool(getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _raise(error: OSError) -> None:
    raise error
