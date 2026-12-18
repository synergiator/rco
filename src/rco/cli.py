"""Bootstrap CLI; optimization commands are specified in docs/02-architecture.md."""

import argparse
from collections.abc import Sequence

from rco import __version__


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rco",
        description="Release Candidate Optimizer — initial scaffold; optimizer not implemented.",
    )
    parser.add_argument("--version", action="version", version=f"rco {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
