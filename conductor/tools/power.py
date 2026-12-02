"""Power profile adapter: read via power-profiles-daemon's state file (fallback
powerprofilesctl get), cached; set via powerprofilesctl from a fixed allowlist."""

from __future__ import annotations

import os
import threading
import time

from conductor.tools import _exec

PROFILES: tuple[str, ...] = ("performance", "balanced", "power-saver")
# Lower index = hotter; used by callers to decide whether a switch "cools".
COOLNESS: dict[str, int] = {"performance": 0, "balanced": 1, "power-saver": 2}

_lock = threading.Lock()
_cache: tuple[float, str] = (0.0, "")  # (monotonic ts, profile)


PPD_STATE = "/var/lib/power-profiles-daemon/state.ini"


def _state_file() -> str:
    return os.environ.get("CONDUCTOR_PPD_STATE") or PPD_STATE


def read_state_file(path: str | None = None) -> str:
    """Profile from power-profiles-daemon's world-readable state file ("" if unknown).

    power-profiles-daemon persists the active profile there ([State] Profile=...) on
    every change, so reading it costs one small file read instead of spawning a Python
    process (powerprofilesctl).
    """
    try:
        with open(path or _state_file(), "r", encoding="utf-8", errors="replace") as f:
            text = f.read(16384)
    except OSError:
        return ""
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
        elif section == "State" and line.startswith("Profile="):
            value = line.partition("=")[2].strip()
            return value if value in PROFILES else ""
    return ""


def get() -> str:
    """Current profile, uncached ("" when unknown / tool missing).

    Reads power-profiles-daemon's state file; powerprofilesctl is only the fallback.
    """
    value = read_state_file()
    if value:
        return value
    res = _exec.run(["powerprofilesctl", "get"], timeout=3.0)
    if res is None or res.returncode != 0:
        return ""
    value = res.stdout.strip()
    return value if value in PROFILES else ""


def get_cached(ttl: float = 30.0) -> str:
    """Profile cached for *ttl* seconds (only refreshes outside the hot path)."""
    global _cache
    now = time.monotonic()
    with _lock:
        ts, value = _cache
        if ts and now - ts < ttl:
            return value
    value = get()
    with _lock:
        _cache = (time.monotonic(), value)
    return value


def set_profile(name: str) -> bool:
    """Switch the profile. *name* must be one of PROFILES; never anything else."""
    global _cache
    if name not in PROFILES:
        return False
    res = _exec.run(["powerprofilesctl", "set", name], timeout=5.0)
    ok = res is not None and res.returncode == 0
    with _lock:
        _cache = (time.monotonic(), name) if ok else (0.0, "")
    return ok


def invalidate() -> None:
    global _cache
    with _lock:
        _cache = (0.0, "")
