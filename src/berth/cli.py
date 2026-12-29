"""The `berth` command. What it does: docs/configuration.md, "Commands"."""

import argparse
import sys
from pathlib import Path

from berth import __version__, logs
from berth.memory import above_gpu_limit
from berth.problems import ConfigError, Problem
from berth.processes import gpu_limit, host_memory
from berth.resolve import Checked, check, memory_limits, memory_maxima
from berth.serve import serve
from berth.units import gb_to_bytes, show_gb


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
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument(
            "--config", type=Path, required=True, metavar="PATH", help="the host config"
        )
    arguments = parser.parse_args(argv)

    if arguments.command is None:
        parser.print_help()
        return 0
    try:
        checked = check(arguments.config)
    except ConfigError as error:
        _print_problems(error.problems)
        return 1
    of_keys = checked.keys.problems(checked.config)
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


def _serve(checked: Checked, file: str) -> int:
    logs.set_up(checked.config.log_level)
    try:
        serve(checked, file)
    except ConfigError as error:
        _print_problems(error.problems)
        return 1
    return 0


def _print_problems(problems: tuple[Problem, ...] | list[Problem]) -> None:
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)


def _print_gpu_limit(checked: Checked) -> None:
    total, _ = host_memory() or (None, None)
    budget = gb_to_bytes(checked.config.memory.budget_gb)
    if (warning := above_gpu_limit(budget, gpu_limit(), total)) is not None:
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
        details.append(f"parallel {profile.parallel}")
        if resolved.draft is not None:
            details.append(f"draft {resolved.draft.alias}")
        if profile.options:
            details.append(f"options {' '.join(name for name, _ in profile.options)}")
        if profile.resident:
            details.append("resident")
        source = "stated" if resolved.size.stated else "estimated"
        details.append(f"{show_gb(resolved.size.size)} {source}")
        print(f"{name}: {', '.join(details)}")
    count = len(checked.names)
    print(f"{count} name{'' if count == 1 else 's'} can be served")


if __name__ == "__main__":
    raise SystemExit(main())
