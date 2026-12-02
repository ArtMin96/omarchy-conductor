"""scxctl / scx_loader adapter (sched_ext scheduler control).

Upstream CLI (github.com/sched-ext/scx-loader, crates/scxctl):
  scxctl get                       -> "no scx scheduler running" | "running Bpfland in Auto mode" | ...
  scxctl start -s <sched> -m <mode> (fails if a scheduler is already running)
  scxctl switch -s <sched> -m <mode>
  scxctl stop
Modes: auto, gaming, powersave, lowlatency, server. Scheduler names may be given with
or without the "scx_" prefix. scx_loader runs as a system service (D-Bus org.scx.Loader).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from conductor.tools import _exec

MODES: tuple[str, ...] = ("auto", "gaming", "powersave", "lowlatency", "server")
INSTALL_HINT = "pacman -S scx-scheds scx-tools"
_SCHED_RE = re.compile(r"^(?:scx_)?([a-z][a-z0-9_]{0,31})$")
_RUNNING_RE = re.compile(r"running\s+(\w+)(?:\s+in\s+(\w+)\s+mode)?", re.IGNORECASE)
_LOADER_PATHS = (
    "/usr/bin/scx_loader",
    "/usr/lib/systemd/system/scx_loader.service",
    "/etc/systemd/system/scx_loader.service",
)
_help_cache: str | None = None


@dataclass(frozen=True)
class ScxState:
    running: bool
    sched: str | None
    mode: str | None
    raw: str


def available() -> bool:
    """True when both the scxctl client and the scx_loader service are installed."""
    if _exec.which("scxctl") is None:
        return False
    return _exec.which("scx_loader") is not None or any(os.path.exists(p) for p in _LOADER_PATHS)


def normalize_sched(name: str) -> str | None:
    """'scx_bpfland' / 'bpfland' -> 'bpfland'; None for anything not a plain identifier."""
    m = _SCHED_RE.match((name or "").strip().lower())
    return m.group(1) if m else None


def normalize_mode(mode: str) -> str | None:
    mode = (mode or "").strip().lower()
    return mode if mode in MODES else None


def help_text() -> str:
    """'scxctl --help' output (cached for the process lifetime, "" if missing)."""
    global _help_cache
    if _help_cache is None:
        res = _exec.run(["scxctl", "--help"], timeout=3.0)
        _help_cache = (res.stdout if res else "")[:8192]
    return _help_cache


def parse_get(text: str) -> ScxState:
    text = text.strip()
    if not text or "no scx scheduler running" in text.lower():
        return ScxState(False, None, None, text)
    m = _RUNNING_RE.search(text)
    if not m:
        return ScxState(False, None, None, text)
    mode = m.group(2).lower() if m.group(2) else None
    return ScxState(True, m.group(1).lower(), mode, text)


def get() -> ScxState | None:
    """Current scheduler; None when scxctl failed (loader down, D-Bus error, missing)."""
    res = _exec.run(["scxctl", "get"], timeout=5.0)
    if res is None or res.returncode != 0:
        return None
    return parse_get(res.stdout)


def _call(argv: list[str]) -> tuple[bool, str]:
    res = _exec.run(argv, timeout=15.0)
    if res is None:
        return False, "scxctl not runnable or timed out"
    msg = (res.stdout or res.stderr).strip()[:300]
    return res.returncode == 0, msg


def start(sched: str, mode: str = "auto") -> tuple[bool, str]:
    s, m = normalize_sched(sched), normalize_mode(mode)
    if s is None or m is None:
        return False, "invalid scheduler or mode"
    return _call(["scxctl", "start", "--sched", s, "--mode", m])


def switch(sched: str, mode: str = "auto") -> tuple[bool, str]:
    s, m = normalize_sched(sched), normalize_mode(mode)
    if s is None or m is None:
        return False, "invalid scheduler or mode"
    return _call(["scxctl", "switch", "--sched", s, "--mode", m])


def stop() -> tuple[bool, str]:
    return _call(["scxctl", "stop"])
