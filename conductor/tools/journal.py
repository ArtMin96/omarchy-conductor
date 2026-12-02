"""journalctl adapter: recent OOM evidence (event-driven only, never per tick)."""

from __future__ import annotations

import re

from conductor.tools import _exec

# Word-bounded: a bare "oom" substring matched "zoom", "room", "bloom" in app stderr.
_PATTERN = (r"\boom\b|oom[-_]kill|out of memory|killed process [0-9]+|systemd-oomd"
            r"|due to memory pressure")
_RE = re.compile(_PATTERN, re.IGNORECASE)
MAX_LINES = 10
MAX_LINE_LEN = 300


def _query(scope_flag: str, since_s: int) -> list[str]:
    argv = ["journalctl", scope_flag, f"--since=-{since_s}s", "--no-pager", "-q",
            "-o", "short-iso", "-n", "500", f"--grep={_PATTERN}"]
    res = _exec.run(argv, timeout=4.0)
    if res is None:
        return []
    return [ln[:MAX_LINE_LEN] for ln in res.stdout.splitlines() if _RE.search(ln)]


def oom_evidence(since_s: int = 60) -> list[str]:
    """OOM / systemd-oomd lines from the user journal and the kernel log (bounded)."""
    since_s = max(1, min(int(since_s), 3600))
    lines = _query("--user", since_s) + _query("-k", since_s)
    return lines[-MAX_LINES:]
