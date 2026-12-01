#!/usr/bin/env python3
"""Compatibility entry point for the retired per-Mod database command."""

from pathlib import Path
from runpy import run_path


def main(argv: list[str] | None = None) -> int:
    retired = Path(__file__).resolve().with_name("bootstrap_mod_dbs.py")
    return run_path(str(retired))["main"](argv)


if __name__ == "__main__":
    raise SystemExit(main())
