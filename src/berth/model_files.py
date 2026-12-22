"""Finds registered model files and their sizes. Lists names and reads sizes; opens no file.

Every path, after its links are followed, must be inside a model folder of the host config.
"""

import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path

from berth.host_config import ModelFormat

_SHARD = re.compile(r"^(?P<stem>.*)-(?P<number>\d{5})-of-(?P<count>\d{5})\.gguf$", re.IGNORECASE)


class FileProblem(Exception):
    """Why a registered path cannot be used."""


class ModelFolders:
    def __init__(self, folders: Sequence[Path]) -> None:
        self._folders = [Path(os.path.realpath(folder)) for folder in folders]

    def measure(self, path: Path, model_format: ModelFormat) -> dict[Path, int]:
        """The files behind a registered path, links followed, each with its size in bytes.

        For GGUF the path is the file, or the first shard of a split model. For MLX it is the
        model's folder. Raises FileProblem.
        """
        try:
            if model_format == "gguf":
                return dict(self._file(part) for part in _gguf_files(path))
            return self._mlx_files(path)
        except FileNotFoundError as error:
            missing = Path(error.filename).name if error.filename else path.name
            raise FileProblem(f"{missing} not found") from None
        except OSError as error:
            raise FileProblem(f"cannot be read: {error.strerror}") from None

    def _file(self, path: Path) -> tuple[Path, int]:
        real = self._inside(path)
        status = real.stat()
        if not stat.S_ISREG(status.st_mode):
            raise FileProblem(f"{path.name} is not a file")
        return real, status.st_size

    def _inside(self, path: Path) -> Path:
        """Follows links to find where the path is. Sizes and names are read only after this."""
        real = Path(os.path.realpath(path))
        if not any(real.is_relative_to(folder) for folder in self._folders):
            raise FileProblem(f"{path.name} is outside the model folders in the host config")
        return real

    def _mlx_files(self, path: Path) -> dict[Path, int]:
        if not self._inside(path).is_dir():
            if not path.exists():
                raise FileProblem(f"{path.name} not found")
            raise FileProblem(f"{path.name} is not a folder; an MLX model is given by its folder")
        sizes: dict[Path, int] = {}
        names = []
        for folder, subfolders, files in os.walk(path, onerror=_raise):
            for name in subfolders:
                if (Path(folder) / name).is_symlink() or (Path(folder) / name).is_junction():
                    raise FileProblem(f"{name} is a link to a folder, which Berth does not follow")
            for name in files:
                real, size = self._file(Path(folder) / name)
                sizes[real] = size
                names.append(name)
        if "config.json" not in names:
            raise FileProblem(f"{path.name} has no config.json, so it is not an MLX model")
        if not any(name.endswith(".safetensors") for name in names):
            raise FileProblem(f"{path.name} has no .safetensors file")
        return sizes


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


def _raise(error: OSError) -> None:
    raise error
