"""Shared command-line options for viewer tile cache budgets."""

import argparse


def positive_mib(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError('cache budget must be a positive integer in MiB') from None
    if value <= 0:
        raise argparse.ArgumentTypeError('cache budget must be a positive integer in MiB')
    return value


def add_cache_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--cpu-cache-mib', type=positive_mib, metavar='MIB',
                        help='shared compressed tile cache budget; default: 192 tiles per image')
    parser.add_argument('--gpu-cache-mib', type=positive_mib, metavar='MIB',
                        help='tile texture allocation budget; default: discard after 120 unused rendered frames')
