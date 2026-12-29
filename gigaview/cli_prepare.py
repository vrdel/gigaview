from __future__ import annotations

import argparse
from pathlib import Path

from .models import ViewerOptions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gigaview-prepare")
    parser.add_argument("-d", "--database", default=str(Path.home() / ".gigaview"))
    parser.add_argument("-t", "--threads", type=int, default=4)
    parser.add_argument("-p", "--pattern", action="append", default=[])
    parser.add_argument("--ignore-pattern-case", action="store_true")
    parser.add_argument("--rust", action="store_true")
    parser.add_argument("--jpeg-quality", type=int, default=85)
    parser.add_argument("--preserve-symlink-name", action="store_true")
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)

    from .app import GigaviewApp

    options = ViewerOptions(
        database=Path(args.database).expanduser(),
        threads=args.threads,
        jpeg_quality=max(1, min(100, args.jpeg_quality)),
        prepare_with_rust=args.rust,
        preserve_symlink_name=args.preserve_symlink_name,
        ignore_pattern_case=args.ignore_pattern_case,
    )
    try:
        return 0 if GigaviewApp(options).prepare(args.paths, patterns=args.pattern) else 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
