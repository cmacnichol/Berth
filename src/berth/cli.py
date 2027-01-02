"""The `berth` command. What it does: docs/configuration.md, "Commands"."""

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path

from berth import __version__, logs, settings
from berth.host_config import read_yaml
from berth.memory import gpu_limit_warning
from berth.problems import ConfigError, Problem, place
from berth.processes import InstanceFile, gpu_limit, host_memory
from berth.resolve import Checked, check, data_folder, memory_limits, memory_maxima
from berth.serve import Stop, serve, signals
from berth.units import gb_to_bytes, show_gb
from berth.video_jobs import read_settings, run_videos


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="berth",
        description="Front door for local inference engines. What is built: docs/plan.md.",
    )
    parser.add_argument("--version", action="version", version=f"berth {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")
    for name, description in (
        ("check", "check the host config, models and workloads, and start nothing"),
        ("serve", "check the same, then serve until asked to stop"),
        ("settings", "show the settings that Berth keeps, or repair them while it is stopped"),
        (
            "videos",
            "a program of its own beside Berth: make MP4 files for clients such as Open WebUI",
        ),
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument(
            "--config",
            type=Path,
            required=True,
            metavar="PATH",
            help="the settings of this program" if name == "videos" else "the host config",
        )
        if name == "settings":
            repair = command.add_mutually_exclusive_group()
            repair.add_argument(
                "--restore",
                action="store_true",
                help="put back the settings from before the last change. Again: undo that",
            )
            repair.add_argument(
                "--reset-addresses",
                action="store_true",
                help="listen on this computer only, at 127.0.0.1:8080, with the web UI on and "
                "without public_url and trusted_proxies",
            )
    arguments = parser.parse_args(argv)

    if arguments.command is None:
        parser.print_help()
        return 0
    try:
        if arguments.command == "videos":
            return _videos(arguments.config)
        if arguments.command == "settings" and (arguments.restore or arguments.reset_addresses):
            return _repair(arguments.config, settings.restore if arguments.restore else None)
        checked = check(arguments.config)
    except ConfigError as error:
        _print_problems(error.problems)
        return 1
    if arguments.command == "settings":
        return _show_settings(checked)
    of_keys = checked.keys.problems(checked.config, checked.sign_in)
    if arguments.command == "serve":
        _print_problems([*of_keys, *checked.problems])
        return _serve(checked, arguments.config.name)
    _print_problems([*of_keys, *checked.problems])
    for note in (*checked.not_used, *checked.custom_notes, *checked.notes):
        print(f"note: {note}")
    _print_gpu_limit(checked)
    _print_shared_budget(checked)
    _print_names(checked)
    return 1 if checked.problems or of_keys else 0


def _show_settings(checked: Checked) -> int:
    wrong = checked.setting_problems()
    _print_problems(wrong)
    if not wrong:
        print(json.dumps(checked.all_settings.model_dump(mode="json"), indent=2))
    return 1 if wrong else 0


def _repair(config: Path, how: Callable[[Path], None] | None) -> int:
    folder = data_folder(read_yaml(config))
    if folder is None:
        raise ConfigError([Problem(place(config.name, "data_dir"), "must be an absolute path")])
    file = folder / settings.FILE_NAME
    try:
        with InstanceFile(folder).while_berth_is_stopped():
            (how or settings.reset_addresses)(file)
    except OSError as error:
        why = f"cannot be written: {error.strerror}"
        raise ConfigError([Problem(file.name, why)]) from None
    done = "has the settings from before the last change" if how else "has the first addresses"
    print(f"{file.name} {done}. Start Berth again")
    return 0


def _serve(checked: Checked, file: str) -> int:
    logs.set_up(checked.config.log_level)
    try:
        serve(checked, file)
    except ConfigError as error:
        _print_problems(error.problems)
        return 1
    return 0


def _videos(config: Path) -> int:
    """Raises ConfigError. Berth itself may be stopped, or run on another host."""
    settings = read_settings(config)
    logs.set_up("info")

    async def until_a_signal() -> None:
        stop = Stop()
        with signals(stop.ask):
            await run_videos(settings, config.name, stop)

    asyncio.run(until_a_signal())
    return 0


def _print_problems(problems: tuple[Problem, ...] | list[Problem]) -> None:
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)


def _print_gpu_limit(checked: Checked) -> None:
    total, _ = host_memory() or (None, None)
    budget = gb_to_bytes(checked.config.memory.budget_gb)
    if (warning := gpu_limit_warning(budget, gpu_limit(), total)) is not None:
        print(f"note: {warning}")


def _print_shared_budget(checked: Checked) -> None:
    """How the budget is used when a multi-model engine shares it. Nothing when none does."""
    maxima = memory_maxima(checked.config)
    if not maxima:
        return
    [budget, *others] = memory_limits(checked.config)
    engines = [
        f"{name} (at most {show_gb(maxima[name])})" if name in maxima else name
        for name in checked.config.engines
        if name in budget.engines
    ]
    print(f"{budget.name}: {show_gb(budget.capacity)}, shared by {', '.join(engines)}")
    for pool in others:
        if pool.engine not in maxima:
            print(f"{pool.name}: {show_gb(pool.capacity)}")


def _print_names(checked: Checked) -> None:
    for name in sorted(checked.names):
        resolved = checked.names[name]
        profile = resolved.profile
        details = [resolved.alias, resolved.engine, profile.task]
        if profile.context_length is not None:
            details.append(f"context {profile.context_length}")
        elif resolved.context is not None:
            details.append("context picked by the engine")
        details.append(f"parallel {profile.parallel}")
        if resolved.draft is not None:
            details.append(f"draft {resolved.draft.alias}")
        if profile.options:
            details.append(f"options {' '.join(name for name, _ in profile.options)}")
        if profile.resident:
            details.append("resident")
        elif profile.keep_loaded == "when_possible":
            details.append("kept loaded when possible")
        source = "stated" if resolved.size.stated else "estimated"
        details.append(f"{show_gb(resolved.size.size)} {source}")
        print(f"{name}: {', '.join(details)}")
    count = len(checked.names)
    print(f"{count} name{'' if count == 1 else 's'} can be served")


if __name__ == "__main__":
    raise SystemExit(main())
