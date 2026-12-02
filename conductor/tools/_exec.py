"""Minimal, hardened subprocess runner shared by the tool adapters.

Security: argv lists only (never a shell), absolute binary paths resolved from a
fixed list of system directories first, stdin closed, bounded output, hard timeout.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass

_SYSTEM_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/usr/sbin")
MAX_OUTPUT = 256 * 1024  # bytes kept per stream


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


def which(name: str) -> str | None:
    """Resolve *name* preferring trusted system dirs over $PATH (avoids PATH hijack)."""
    if os.sep in name:
        return name if os.access(name, os.X_OK) else None
    for d in _SYSTEM_DIRS:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)


def run(argv: list[str], timeout: float = 5.0) -> RunResult | None:
    """Run argv; None if the binary is missing, times out or cannot be started."""
    if not argv or not all(isinstance(a, str) for a in argv):
        return None
    exe = which(argv[0])
    if exe is None:
        return None
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    for key in ("HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        cp = subprocess.run(
            [exe, *argv[1:]], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout, env=env, check=False, close_fds=True,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return RunResult(
        cp.returncode,
        cp.stdout[:MAX_OUTPUT].decode("utf-8", "replace"),
        cp.stderr[:MAX_OUTPUT].decode("utf-8", "replace"),
    )
