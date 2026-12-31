"""Read and replace the `model` part of a form, leaving every other byte as is: that of an image
edit, or of a recording to transcribe. `berth.model_field` does the same for JSON.

`mlx-serve` reads the form itself, more loosely than the standard (RFC 7578): it takes the boundary
wherever it stands, and ignores what it does not know. oMLX reads it with the parser of its web
framework. Berth routes by the form and refuses parts in it, so it accepts only forms that can be
read in one way, as the clients in use write them.
"""

import re
from dataclasses import dataclass

from berth.model_field import ADAPTER_FILES, NO_ADAPTERS, BadRequestBody

# The scales too: the engine puts their text into its own JSON as it is, so it could hold a path.
_REFUSED = (*ADAPTER_FILES, "lora_scale", "lora_scales")
_MAX_PARTS = 256

_CONTENT_TYPE = re.compile(
    r"multipart/form-data[ \t]*;[ \t]*boundary=(?:\"([^\"\\\s]{1,70})\"|([^\"\\\s;,]{1,70}))",
    re.IGNORECASE | re.ASCII,
)
_HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[^\r\n\x00]*")
# The name comes first, because after a file name it could be read as a part of that. Only a file
# name may follow: of two names, `mlx-serve` reads the first and oMLX the last.
_DISPOSITION = re.compile(
    rb'content-disposition:[ \t]*form-data[ \t]*;[ \t]*name="([^"\\\r\n]+)"'
    rb'(?:[ \t]*;[ \t]*filename="[^"\\\r\n]*")?'
    rb"(?:[ \t]*;[ \t]*filename\*=utf-8'[a-z-]*'[a-z0-9!#$&+.^_`|~%-]*)?",
    re.IGNORECASE,
)
_CANNOT_READ = "the form cannot be read for certain"


@dataclass(frozen=True, slots=True)
class ModelPart:
    """Where the value of the part `model` is in a form. `start` and `end` are byte positions."""

    name: str
    start: int
    end: int
    delimiter: bytes

    def replace(self, body: bytes, name: str) -> bytes:
        value = name.encode()
        if self.delimiter in value:
            raise BadRequestBody("the boundary of the form is a part of the model's name")
        # In one step: the form can be over 100 MB, and each copy stops everything else.
        whole = memoryview(body)
        return b"".join((whole[: self.start], value, whole[self.end :]))


def find_model_part(body: bytes, content_type: str, instead: str = "") -> ModelPart:
    """Raises BadRequestBody, also for a form that names adapter files. `instead` is what to tell a
    client that has sent no form."""
    if not content_type.strip().lower().startswith("multipart/form-data"):
        raise BadRequestBody(f"this endpoint takes a multipart form{instead}")
    boundary = _CONTENT_TYPE.fullmatch(content_type.strip())
    if boundary is None:
        raise BadRequestBody("the Content-Type of the form has no boundary that Berth can use")
    delimiter = b"--" + (boundary[1] or boundary[2]).encode()

    found: tuple[int, int] | None = None
    for name, start, end in _parts(body, delimiter):
        if name in _REFUSED:
            raise BadRequestBody(NO_ADAPTERS)
        if name == "model":
            if found is not None:
                raise BadRequestBody("the form has more than one part 'model'")
            found = start, end
    if found is None:
        raise BadRequestBody("the form has no part 'model'")
    try:
        model = body[slice(*found)].decode()
    except UnicodeDecodeError:
        model = ""
    if not model:
        raise BadRequestBody("the part 'model' must be a name")
    return ModelPart(model, *found, delimiter)


def _parts(body: bytes, delimiter: bytes) -> list[tuple[str, int, int]]:
    """The name of each part, and where its value is. The delimiter is looked for as the engine
    does, at any place, and has to be where it belongs each time."""
    found = []
    if not body.startswith(delimiter):
        raise BadRequestBody(_CANNOT_READ)
    at = len(delimiter)
    while not body.startswith(b"--", at):
        end = body.find(delimiter, at)
        headers_end = body.find(b"\r\n\r\n", at, end)
        start = headers_end + 4
        if (
            end < 0  # The form was cut off.
            or headers_end < 0
            or not body.startswith(b"\r\n", at)
            # The value may be empty, but its line end is not the one of the headers.
            or not body.endswith(b"\r\n", start, end)
            or len(found) == _MAX_PARTS
        ):
            raise BadRequestBody(_CANNOT_READ)
        found.append((_name(body[at + 2 : headers_end]), start, end - 2))
        at = end + len(delimiter)
    if body[at + 2 :] not in (b"", b"\r\n"):
        raise BadRequestBody(_CANNOT_READ)
    return found


def _name(headers: bytes) -> str:
    names = []
    for line in headers.split(b"\r\n"):
        header = _HEADER.fullmatch(line)
        if header is None:
            raise BadRequestBody(_CANNOT_READ)
        if header[1].lower() == b"content-disposition":
            disposition = _DISPOSITION.fullmatch(line)
            if disposition is None:
                raise BadRequestBody(_CANNOT_READ)
            if disposition[1] == b"model" and disposition.end(1) + 1 != len(line):
                raise BadRequestBody(_CANNOT_READ)  # with a file name, oMLX takes it for a file
            names.append(disposition[1])
    if len(names) != 1:
        raise BadRequestBody(_CANNOT_READ)
    # Only compared with the names Berth knows. Any byte is a character here.
    return names[0].decode("latin-1")
