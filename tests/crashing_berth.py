"""Starts one engine instance as Berth would, says which, and crashes. The launcher tests run it."""

import asyncio
import os
import sys
from pathlib import Path

from berth.forward import new_engine_session
from berth.launcher import LlamaServerLauncher
from berth.resolve import check


async def main() -> None:
    checked = check(Path(sys.argv[1]))
    async with (
        new_engine_session() as session,
        LlamaServerLauncher(checked.config, session) as launcher,
    ):
        instance = launcher.new_instance(checked.names["coder"])
        await instance.start()
        print(instance.url, flush=True)
        os._exit(1)


asyncio.run(main())
