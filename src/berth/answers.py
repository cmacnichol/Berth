"""Berth's own error answers, in the shape OpenAI clients expect."""

from typing import Any

from aiohttp import web

from berth.forward import error_response
from berth.logs import CODE

INVALID = "invalid_request_error"
UNAVAILABLE = "unavailable_error"
ENGINE = "engine_error"
SERVER = "server_error"


def error(
    status: int,
    message: str,
    kind: str = INVALID,
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> web.Response:
    response = error_response(status, message, kind, code)
    response.headers.update(headers or {})
    return response


def error_with(status: int, message: str, code: str, **details: Any) -> web.Response:
    """For the management API: `details` stand beside `error`, for a program to use."""
    said = {"message": message, "type": INVALID, "param": None, "code": code}
    response = web.json_response({"error": said, **details}, status=status)
    response[CODE] = code
    return response


def sentence(reason: str) -> str:
    return f"{reason[:1].upper()}{reason[1:]}."
