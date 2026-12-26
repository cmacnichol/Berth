"""Berth's own error answers, in the shape OpenAI clients expect."""

import math
from typing import Any

from aiohttp import web

from berth.forward import error_response
from berth.load_runner import ShuttingDown
from berth.loads import (
    CannotLoadNow,
    HoldExpired,
    HostReserved,
    LoadFailed,
    Rejected,
    RequestRefused,
    UnknownName,
)
from berth.logs import CODE

INVALID = "invalid_request_error"
UNAVAILABLE = "unavailable_error"
ENGINE = "engine_error"
SERVER = "server_error"

STOPPED = "request_stopped"
"""The `code` of the answer to a request that the user has stopped."""

RETRY_AFTER_S = 10
"""How long to wait before asking again, unless the catalog has said how long for a copy."""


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


def stopped() -> web.Response:
    """The status is one that no client library repeats by itself, and that the LLM gateway passes
    on with the code: docs/design.md, "How Berth answers"."""
    message = "This request was stopped by hand. Nothing is wrong with the request itself."
    return error(400, message, INVALID, STOPPED)


def why(refused: RequestRefused) -> str:
    """The reason in words that stand alone."""
    match refused:
        case HoldExpired():
            return f"the model is not ready yet: {refused}"
        case CannotLoadNow():
            return f"the model cannot be loaded now: {refused}"
        case LoadFailed():
            return f"the model could not be loaded, or its engine stopped: {refused}"
        case Rejected():
            return f"the model cannot be served: {refused}"
    return str(refused)


def refusal(refused: RequestRefused) -> web.Response:
    """Why a name gets no answer, or no load."""
    retry = {"Retry-After": str(RETRY_AFTER_S)}
    message = sentence(why(refused))
    match refused:
        case UnknownName():
            return error(404, message, INVALID, "model_not_found")
        case HoldExpired():
            message += " Try again later."
            if refused.retry_after_s is not None:
                retry = {"Retry-After": str(math.ceil(refused.retry_after_s))}
            return error(503, message, UNAVAILABLE, "model_not_ready", retry)
        case CannotLoadNow():
            message += " Try again later."
            return error(503, message, UNAVAILABLE, "model_not_ready", retry)
        case HostReserved():
            retry = {"Retry-After": str(refused.retry_after_s)}
            return error(503, message, UNAVAILABLE, "host_reserved", retry)
        case ShuttingDown():
            return error(503, message, UNAVAILABLE, "shutting_down", retry)
        case LoadFailed():
            return error(502, message, ENGINE, "load_failed")
        case Rejected():
            return error(503, message, UNAVAILABLE, "model_unavailable")
    return error(503, message, UNAVAILABLE)
