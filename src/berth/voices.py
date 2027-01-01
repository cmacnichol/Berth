"""The voice folder: recordings of people and voice files, for the speech models of CrispASR.

Berth makes the folder and lists names in it. It never opens, writes, moves or deletes what is
there, and no name of a voice goes into the log or into a reason: it may be the name of a person.
"""

import json
import os
import re
import unicodedata
from pathlib import Path

FOLDER = "voices"
"""In the data folder."""

NOT_A_NAME = (
    "voice must name one voice, without a path and without the ending of its file, such as .wav"
)
LEADS_OUT = "the file of this voice is a link that leads out of the voice folder"

# An engine takes what it is given for a path. A colon is a drive or a second stream on Windows.
_NAME = re.compile(r"(?![.~])(?!.*\.\.)[^/\\:\x00-\x1f\x7f]{1,128}")
# With one of these CrispASR looks in the folder it runs in, and not in the voice folder.
_ENDING = re.compile(
    r".*\.(gguf|npy|safetensors|wav|mp3|flac|ogg|opus|m4a|mp4|aac|aiff|aif|webm|wma|amr|caf)",
    re.IGNORECASE,
)


def is_name(voice: str) -> bool:
    """Whether it can only mean a voice of the model or a file in the voice folder. Looks at the
    text alone."""
    return _NAME.fullmatch(voice) is not None and _ENDING.fullmatch(voice) is None


def make_folder(data_dir: Path) -> Path:
    """The voice folder, which only Berth's account can read. On Windows that is up to the data
    folder. Raises OSError."""
    folder = data_dir / FOLDER
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.is_junction():
        raise OSError(None, "it is a link")
    if os.name != "nt" and folder.stat().st_mode & 0o077:
        folder.chmod(0o700)
    return folder


def leads_out(folder: Path, voice: str) -> bool:
    """Whether a file that an engine could take for this voice is a link to somewhere else."""
    real = Path(os.path.realpath(folder))
    wanted = _folded(voice)
    for inside, folders, files in os.walk(folder):  # which follows no link to a folder
        for name in (*folders, *files):
            # Also what belongs to it, such as the text of a recording or a language's version.
            rest = _folded(name).removeprefix(wanted)
            if len(rest) == len(_folded(name)) or rest[:1] not in ("", ".", "_"):
                continue
            if not Path(os.path.realpath(Path(inside, name))).is_relative_to(real):
                return True
    return False


def request_problem(body: bytes, folder: Path) -> str | None:
    """Why the voice that a request for speech names is not passed on, or None. The body is a JSON
    object, and nothing else in it is looked at. Another kind of value is for the engine to refuse.
    """
    # Numbers stay text: one with very many digits is the engine's to refuse, and fails to convert.
    for name, voice in json.loads(body, object_pairs_hook=list, parse_int=str, parse_float=str):
        if name != "voice" or not isinstance(voice, str) or not voice:
            continue
        if not is_name(voice):
            return NOT_A_NAME
        if leads_out(folder, voice):
            return LEADS_OUT
    return None


def _folded(name: str) -> str:
    """Some systems find a name in any case."""
    return unicodedata.normalize("NFC", name).casefold()
