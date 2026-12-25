"""Sizes. 1 GB is 1,000,000,000 bytes everywhere in Berth, as macOS and disk makers count it."""

GB = 1_000_000_000
MIB = 1024 * 1024
"""What macOS counts its limit for the GPU in."""


def gb_to_bytes(gb: float) -> int:
    return round(gb * GB)


def show_gb(size: int) -> str:
    return f"{size / GB:.4g} GB"
