"""The web UI's own files, which are in `ui/`. A browser gets them without a key: they hold nothing
about this host. All that they show comes from the management API, which needs the key.
"""

from pathlib import Path

from aiohttp import web

_FILES = {
    "/": ("index.html", "text/html"),
    "/ui/app.css": ("app.css", "text/css"),
    "/ui/icon.svg": ("icon.svg", "image/svg+xml"),
    **{
        f"/ui/{name}": (name, "text/javascript")
        for name in (
            *("app.js", "api.js", "dom.js", "engines.js", "entries.js", "files.js", "keys.js"),
            *("measurements.js", "settings.js", "state.js", "usage.js", "words.js"),
        )
    },
}

_HEADERS = {
    # Nothing from another host, nothing inline, no form that could put the key into an address,
    # and no text turned into HTML: names and reasons may come from an import.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-cache",  # so that a page never runs with the scripts of another version
}


class Page:
    """One file, read once."""

    def __init__(self, name: str, content_type: str) -> None:
        self._body = (Path(__file__).parent / "ui" / name).read_bytes()
        self._content_type = content_type

    async def show(self, request: web.Request) -> web.Response:
        return web.Response(
            body=self._body, content_type=self._content_type, charset="utf-8", headers=_HEADERS
        )


def pages() -> dict[str, Page]:
    return {path: Page(*file) for path, file in _FILES.items()}
