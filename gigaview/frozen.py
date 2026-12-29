"""Subprocess environment for the standalone Linux executable."""

import os


def system_subprocess_env() -> dict[str, str]:
    """Keep PyInstaller's private libraries out of other executables."""
    env = os.environ.copy()
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original is None:
        env.pop("LD_LIBRARY_PATH", None)
    else:
        env["LD_LIBRARY_PATH"] = original
    return env
