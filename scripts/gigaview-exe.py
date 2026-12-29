#!/usr/bin/env python3
"""Run gigaview commands inside the gigaview pyenv environment."""

import argparse
import os
import subprocess
import sys


PYENV_ENV = "gigaview"
DEFAULT_SORT = "mtime-reverse"
DEFAULT_BACKGROUND = "4b5262"
DEFAULT_SELECTION_BORDER = "B02A37"
DEFAULT_SPACING = "3"
DEFAULT_GEOMETRY = "1600x1000"

COMMAND_MAP = {
    "view": "gigaview-view",
    "prepare": "gigaview-prepare",
    "clean": "gigaview-clean",
}

VIEW_DEFAULTS = [
    "--sort", DEFAULT_SORT,
    "--background-color", DEFAULT_BACKGROUND,
    "--selection-border-color", DEFAULT_SELECTION_BORDER,
    "--spacing", DEFAULT_SPACING,
    "--geometry", DEFAULT_GEOMETRY,
    "--show-filenames",
    "--ignore-pattern-case",
    "--resort-on-change",
]


def build_parser() -> argparse.ArgumentParser:
    commands = ", ".join(COMMAND_MAP)
    frozen = getattr(sys, "frozen", False)
    external_help = (
        "Other commands use pyenv when available, otherwise PATH."
        if frozen else "Any other command is executed as-is within the environment."
    )
    parser = argparse.ArgumentParser(
        prog="gigaview-exe" if frozen else "gigaview-exe.py",
        description="Run bundled Gigaview commands." if frozen else "Run gigaview commands inside the gigaview pyenv environment.",
        epilog=(
            "shortcut commands:\n"
            "  view       mapped to gigaview-view\n"
            "  prepare    mapped to gigaview-prepare\n"
            "  clean      mapped to gigaview-clean\n"
            f"\n{external_help}\n\n"
            "examples:\n"
            "  %(prog)s view /path/to/images\n"
            "  %(prog)s prepare -t 8 /path/to/images\n"
            "  %(prog)s clean\n"
            "  %(prog)s python -c \"import gigaview\"\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--pyenv-env",
        default=PYENV_ENV,
        help=f"pyenv environment name (default: {PYENV_ENV})" + (" for external commands" if frozen else ""),
    )
    parser.add_argument(
        "command",
        metavar="COMMAND",
        help=f"shortcut ({commands}) or arbitrary executable",
    )
    parser.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        metavar="ARGS",
        help="arguments passed to the command",
    )
    return parser


def main() -> int:
    parser = build_parser()
    parsed = parser.parse_args()

    frozen = getattr(sys, "frozen", False)
    executable = COMMAND_MAP.get(parsed.command, parsed.command)
    extra = VIEW_DEFAULTS if parsed.command == "view" else []
    args = extra + parsed.args
    if frozen:
        from gigaview import cli, cli_prepare, cli_view
        from gigaview.frozen import system_subprocess_env

        bundled = {
            "gigaview": cli.main,
            "gigaview-view": cli_view.main,
            "gigaview-prepare": cli_prepare.main,
            "gigaview-clean": cli.cleanup_main,
        }
        if executable in bundled:
            return bundled[executable](args) or 0
        env = system_subprocess_env()
    else:
        env = os.environ.copy()

    pyenv_root = env.get("PYENV_ROOT", os.path.expanduser("~/.pyenv"))
    venv_root = os.path.join(pyenv_root, "versions", parsed.pyenv_env)
    venv_bin = os.path.join(venv_root, "bin")
    if os.path.isdir(venv_bin):
        env["PYENV_ROOT"] = pyenv_root
        env["VIRTUAL_ENV"] = venv_root
        env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
        env.pop("PYTHONHOME", None)
    elif not frozen or parsed.pyenv_env != PYENV_ENV:
        parser.error(f"pyenv environment not found: {venv_bin}")

    try:
        result = subprocess.run([executable, *args], env=env)
    except KeyboardInterrupt:
        return 130
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
