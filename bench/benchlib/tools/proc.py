"""Subprocess helper: argv lists only, always with a timeout, never a shell."""
from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence


def run(argv: Sequence[str], timeout: float = 15.0,
        env: Mapping[str, str] | None = None) -> tuple[int, str]:
    """Run argv, return (exit code, stdout). Exit code -1 on spawn failure/timeout."""
    if isinstance(argv, str):
        raise TypeError("argv must be a sequence, not a string")
    try:
        cp = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                            env=dict(env) if env is not None else None, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return cp.returncode, cp.stdout
