"""How `mlx-serve` 26.12.6 reads a form, after `src/host/http/multipart.zig`. It is looser than the
standard, and that is what matters: Berth may not accept a form that this reads in another way."""


def boundary_of(kind: str) -> str | None:
    low = kind.lower()
    if "multipart/form-data" not in low or "boundary=" not in low:
        return None
    value = kind[low.index("boundary=") + len("boundary=") :].lstrip(" \t")
    if value.startswith('"'):
        value, quote, _ = value[1:].partition('"')
        return value if quote and value else None
    end = next((at for at, char in enumerate(value) if char in "; \r\n"), len(value))
    return value[:end] if 0 < end <= 70 else None


def read_form(body: bytes, kind: str) -> list[tuple[str, bytes]]:
    boundary = boundary_of(kind)
    if boundary is None or len(boundary) > 70:
        return []
    delimiter = b"--" + boundary.encode()
    parts = []
    at = 0
    while (start := body.find(delimiter, at)) >= 0:
        here = start + len(delimiter)
        if body.startswith(b"--", here):
            break
        if body.startswith(b"\r\n", here):
            here += 2
        elif body.startswith(b"\n", here):
            here += 1
        else:
            break
        headers_end = body.find(b"\r\n\r\n", here)
        if headers_end < 0:
            break
        data = headers_end + 4
        following = body.find(delimiter, data)
        end = len(body) if following < 0 else following
        at = end
        if following >= 0 and end >= data + 2 and body[end - 2 : end] == b"\r\n":
            end -= 2
        name = b""
        for line in body[here:headers_end].split(b"\r\n"):
            if line.lower().startswith(b"content-disposition:"):
                name = _parameter(line, b"name=")
        parts.append((name.decode("latin-1"), body[data:end]))
        if following < 0:
            break
    return parts


def _parameter(line: bytes, key: bytes) -> bytes:
    at = -1
    while True:
        at = line.lower().find(key, at + 1)
        if at < 0:
            return b""
        before = line[:at].rstrip(b" \t")
        if not before or before.endswith(b";"):
            break
    value = line[at + len(key) :]
    if value.startswith(b'"'):
        value, quote, _ = value[1:].partition(b'"')
        return value if quote else b""
    end = next((i for i, char in enumerate(value) if char in b"; "), len(value))
    return value[:end]
