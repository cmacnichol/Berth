"""The `berth` command. Nothing is served yet; see docs/plan.md for the build order."""

import argparse

from berth import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="berth",
        description="Front door for local inference engines (not built yet: see docs/plan.md).",
    )
    parser.add_argument("--version", action="version", version=f"berth {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
