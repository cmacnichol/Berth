"""The command line of CrispASR's server, and its support profile: the options that can be set.

Names, values and defaults were read from the source of CrispASR 0.8.61 (CrispStrobe/CrispASR).
What was seen in a run is in docs/design.md, "What CrispASR does". Pure: nothing here starts a
process.
"""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from berth.command_template import added_options, split_command
from berth.profile import EffectiveProfile, Option
from berth.support import SupportOption, SupportProfile
from berth.versions import MadeFrom

LISTEN_HOST = "127.0.0.1"
UNMARKED = "no-watermark"

_OTHERS = "it would let other programs or computers reach the engine without Berth"
_BERTHS = "Berth sets it"
_FILES = "Berth decides which files the engine loads"
_DOWNLOADS = (
    "it could download whole models, which is the catalog's work or that of the host's owner"
)
_HELPERS = "the engine finds its helper models itself, as docs/configuration.md says"
_KEPT = "it would write parts of requests to disk or to the engine's output"
_ALONE = "Berth uses CrispASR for speech and transcription only"
_MARKS = "Berth offers no-watermark, and leaves the other marks of AI speech on"

PROFILE = SupportProfile(
    engine="crispasr",
    made_from=MadeFrom(version="0.8.61", commit="1c8cfaa", date="2026-12-31"),
    options=(
        SupportOption(
            "backend",
            "text",
            "found by what the model file says it is",
            "The kind of model, for a file that CrispASR does not recognise, such as kokoro",
        ),
        SupportOption(
            "voice",
            "text",
            "the model's own default, if it has one",
            "The voice for requests that name none: one that is built into the model, or the name "
            "of a voice file beside the model, without its ending",
        ),
        SupportOption(
            "language",
            "text",
            "auto",
            "The language of requests that name none, such as en. Some models need one",
            default="auto",
        ),
        SupportOption(
            "tts-steps",
            "whole number",
            "the model's own",
            "Steps for speech, on models that work in steps: more take longer and can sound better",
            minimum=1,
            maximum=100,
        ),
        SupportOption(
            "tts-max-input-chars",
            "whole number",
            "4096",
            "The longest text of one request for speech. 0 means no limit",
            minimum=0,
        ),
        SupportOption(
            "threads",
            "whole number",
            "4, or fewer on a small processor",
            "Threads of the processor, for what does not run on the GPU",
            minimum=1,
            maximum=512,
        ),
        SupportOption(
            UNMARKED,
            "flag",
            "speech carries an inaudible mark that says it was made by AI",
            "Leave the inaudible mark out of WAV and MP3. You then take on the duty to say that "
            "speech was made by AI, where the law asks for it. Other formats and streams keep it, "
            "and WAV and MP3 keep a note in the file",
        ),
    ),
    refused={
        **dict.fromkeys(("host", "cors-origin", "ws-port", "ws*"), _OTHERS),
        **dict.fromkeys(("port", "server", "no-prints", "voice-dir", "cache-dir"), _BERTHS),
        "api-keys": "Berth makes a key for each engine instance",
        **dict.fromkeys(("model", "file", "codec-model", "model-quant"), _FILES),
        **dict.fromkeys(("auto-download", "accept-license"), _DOWNLOADS),
        **dict.fromkeys(("punc-model", "vad*", "lid*", "diarize*", "truecase-model"), _HELPERS),
        **dict.fromkeys(("aligner-model", "force-aligner", "sherpa*"), _HELPERS),
        **dict.fromkeys(("verbose", "consent-log", "output*", "tts-output"), _KEPT),
        **dict.fromkeys(("chat-model", "separate-model", "s2s", "translate*"), _ALONE),
        **dict.fromkeys(("no-c2pa", "no-spoken-disclaimer", "speaker-identity"), _MARKS),
        "accept-marking-responsibility": "Berth gives it with no-watermark",
        "i-have-rights": "a request that copies a voice has to say itself that it may",
        "server-workers": "each worker loads the model once more, which Berth does not count",
    },
)

_NAMES = {
    # The engine takes a voice for a path, so nothing that could lead out of the model's folder.
    "voice": (re.compile(r"(?![.~])[^/\\\x00-\x1f\x7f]{1,128}"), "a name, not a path"),
    "backend": (re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"), "a name such as kokoro"),
    "language": (re.compile(r"[A-Za-z]{2,8}([_-][A-Za-z0-9]{2,8})*"), "a language such as en"),
}


def read_program(text: str) -> tuple[str, ...]:
    """The program, and what goes before it when another program runs it. Raise ValueError for
    anything that could be an option: those are set by name."""
    words = split_command(text)
    if not words:
        raise ValueError("is empty")
    if any(word.startswith("-") or "{" in word for word in words):
        raise ValueError(
            "must be the program alone: Berth gives the address, port, model and key itself, and "
            "other settings go in options"
        )
    return words


def option_problem(name: str, value: Option) -> str | None:
    """Why this option cannot be given with this value, or None."""
    if name in _NAMES and value is not False:
        pattern, wanted = _NAMES[name]
        taken = isinstance(value, str) and pattern.fullmatch(value)
        return None if taken else f"must be {wanted}, as text"
    return PROFILE.problem(name, value)


def build_command(
    program: Sequence[str],
    *,
    port: int,
    model: Path,
    helpers: Path,
    profile: EffectiveProfile,
    engine_options: Mapping[str, Option] | None = None,
) -> list[str]:
    """The arguments that start one engine instance. `helpers` is the folder where it keeps
    the small models that some features need."""
    if profile.task not in ("speech", "transcription"):
        raise ValueError(f"Berth does not use CrispASR for {profile.task}")
    command = [*program, "--server", "-m", str(model), "--host", LISTEN_HOST, "--port", str(port)]
    # Without the last one, some models print the sounds of the text that they speak.
    command += ["--cache-dir", str(helpers), "--no-prints"]
    if profile.task == "speech":
        # Else it downloads and loads a model for punctuation, which only transcripts use.
        command += ["--punc-model", "none", "--voice-dir", str(model.parent)]
    options = PROFILE.merge(engine_options, dict(profile.options))
    unmarked = options.pop(UNMARKED, False)
    command += added_options(list(options.items()))
    if unmarked:  # the engine does not start with the first alone
        command += [f"--{UNMARKED}", "--accept-marking-responsibility"]
    return command
