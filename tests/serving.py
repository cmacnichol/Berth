"""Berth's transport with the smallest possible handler: one engine, no loading, no keys."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any

from aiohttp import web

from berth.forward import error_response, forward, new_app, new_engine_session, new_runner
from berth.model_field import BadRequestBody, find_model


def run_async(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """Run an async test, and fail it after a minute instead of hanging."""

    @wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        asyncio.run(asyncio.wait_for(test(*args, **kwargs), 60))

    return run


@asynccontextmanager
async def serving(
    engine_url: str,
    engine_model: str = "engine-name",
    output_came: Callable[[], None] = lambda: None,
    alias: str = "the-alias",
    left: Callable[[Awaitable[None]], None] | None = None,
) -> AsyncIterator[int]:
    """Serve on a free port and give the port."""
    async with new_engine_session() as session:

        async def handle(request: web.Request) -> web.StreamResponse:
            body = await request.read()
            try:
                model = find_model(body)
            except BadRequestBody as error:
                return error_response(400, str(error), "invalid_request_error")
            body = model.replace(body, engine_model)
            return await forward(
                request, body, engine_url, session, model.name, alias, output_came, left=left
            )

        app = new_app()
        app.router.add_post("/v1/{path:.*}", handle)
        runner = new_runner(app, shutdown_timeout=1)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            yield runner.addresses[0][1]
        finally:
            await runner.cleanup()
