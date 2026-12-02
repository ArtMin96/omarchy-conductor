"""systemd-oomd configuration (read-only, on demand).

Reads the [OOM] limits from oomd.conf and its drop-ins and whether oomd is running,
so the Memory detail view can show how far memory pressure is from oomd's kill line.
No subprocesses: plain file reads. CONDUCTOR_FS_ROOT prefixes every path (tests).
"""

from __future__ import annotations

import os
import re

DEFAULT_LIMIT_PCT = 60.0      # systemd's built-in DefaultMemoryPressureLimit
DEFAULT_DURATION_S = 30.0     # systemd's built-in DefaultMemoryPressureDurationSec
DEFAULT_SWAP_PCT = 90.0       # systemd's built-in SwapUsedLimit
_CONF_DIRS = ("/usr/lib/systemd/oomd.conf.d", "/run/systemd/oomd.conf.d", "/etc/systemd/oomd.conf.d")
_SLICE_DIRS = ("/usr/lib/systemd/user/app.slice.d", "/etc/systemd/user/app.slice.d")
_SPAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|msec|s|sec|seconds?|m|min|minutes?|h|hr|hours?)?")
_SPAN_UNITS = {"ms": 0.001, "msec": 0.001, "": 1, "s": 1, "sec": 1, "second": 1, "seconds": 1,
               "m": 60, "min": 60, "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600}


def _root() -> str:
    return os.environ.get("CONDUCTOR_FS_ROOT", "").rstrip("/")


def _read(path: str, limit: int = 65536) -> str:
    try:
        with open(_root() + path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def _dropins(dirs: tuple[str, ...]) -> list[str]:
    """*.conf drop-ins by file name (a later directory wins on equal names)."""
    found: dict[str, str] = {}
    for d in dirs:
        try:
            names = os.listdir(_root() + d)
        except OSError:
            continue
        for n in names[:64]:
            if n.endswith(".conf"):
                found[n] = f"{d}/{n}"
    return [found[n] for n in sorted(found)]


def parse_percent(text: str) -> float | None:
    t = text.strip().rstrip("%").strip()
    try:
        v = float(t)
    except ValueError:
        return None
    return v if 0 <= v <= 100 else None


def parse_timespan(text: str) -> float | None:
    """'20s', '1min 30s', '500ms', '20' (seconds) -> seconds."""
    total, found = 0.0, False
    for num, unit in _SPAN_RE.findall(text.strip()):
        total += float(num) * _SPAN_UNITS.get(unit or "", 1)
        found = True
    return total if found else None


def _assignments(text: str, section: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    current = ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;":
            continue
        if s.startswith("[") and s.endswith("]"):
            current = s[1:-1].strip()
            continue
        if current == section and "=" in s:
            k, _, v = s.partition("=")
            out.append((k.strip(), v.strip()))
    return out


def read_config() -> dict[str, object]:
    """{limit_pct, duration_s, swap_limit_pct, app_slice_kill, app_slice_limit_pct}."""
    limit, duration, swap = DEFAULT_LIMIT_PCT, DEFAULT_DURATION_S, DEFAULT_SWAP_PCT
    for path in ["/etc/systemd/oomd.conf", *_dropins(_CONF_DIRS)]:
        for k, v in _assignments(_read(path), "OOM"):
            if k == "DefaultMemoryPressureLimit":
                limit = parse_percent(v) if parse_percent(v) is not None else limit
            elif k == "DefaultMemoryPressureDurationSec":
                duration = parse_timespan(v) or duration
            elif k == "SwapUsedLimit":
                swap = parse_percent(v) if parse_percent(v) is not None else swap
    kill = False
    slice_limit: float | None = None
    for path in _dropins(_SLICE_DIRS):
        for k, v in _assignments(_read(path), "Slice"):
            if k == "ManagedOOMMemoryPressure":
                kill = v == "kill"
            elif k == "ManagedOOMMemoryPressureLimit":
                p = parse_percent(v)
                slice_limit = p if p else None   # 0 / empty: use the default
    return {"limit_pct": slice_limit if slice_limit is not None else limit, "duration_s": duration,
            "swap_limit_pct": swap, "app_slice_kill": kill}


def running() -> bool:
    """systemd-oomd's varlink socket exists (it is created when oomd starts)."""
    return os.path.exists(_root() + "/run/systemd/oom/io.systemd.ManagedOOM")
