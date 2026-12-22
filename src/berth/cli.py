"""The `berth` command. Nothing is served yet; see docs/plan.md for the build order."""

import argparse
import sys
from pathlib import Path

from berth import __version__
from berth.problems import ConfigError, Problem
from berth.resolve import Checked, check
from berth.units import show_gb


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="berth",
        description="Front door for local inference engines (not built yet: see docs/plan.md).",
    )
    parser.add_argument("--version", action="version", version=f"berth {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")
    for name, description in (
        ("check", "check the host config, models and workloads, and start nothing"),
        ("serve", "check the same, then serve (not built yet)"),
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
    _print_problems(checked.problems)
    if arguments.command == "serve":
        print("berth: serving is not built yet; see docs/plan.md", file=sys.stderr)
        return 1
    _print_names(checked)
    return 1 if checked.problems else 0


def _print_problems(problems: tuple[Problem, ...] | list[Problem]) -> None:
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)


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
        if profile.resident:
            details.append("resident")
        source = "stated" if resolved.size.stated else "estimated"
        details.append(f"{show_gb(resolved.size.size)} {source}")
        print(f"{name}: {', '.join(details)}")
    count = len(checked.names)
    print(f"{count} name{'' if count == 1 else 's'} can be served")


if __name__ == "__main__":
    raise SystemExit(main())
