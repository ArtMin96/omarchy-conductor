"""OOM evidence from the journal (systemd-oomd kills and kernel OOM kills)."""
from __future__ import annotations

import re

from . import proc

_KERNEL_RE = re.compile(r"Out of memory|oom-kill|Killed process", re.IGNORECASE)
MAX_LINES = 50


def _since(start_epoch: float) -> str:
    return f"@{int(start_epoch)}"


def oom_events(start_epoch: float) -> dict[str, list[str]]:
    """{'oomd': [...], 'kernel': [...]} lines since start_epoch (bounded)."""
    out: dict[str, list[str]] = {"oomd": [], "kernel": []}
    rc, text = proc.run(["journalctl", "--no-pager", "-o", "cat", "-u", "systemd-oomd.service",
                         "--since", _since(start_epoch)], timeout=15)
    if rc == 0:
        out["oomd"] = [ln for ln in text.splitlines() if ln.startswith("Killed")][:MAX_LINES]
    rc, text = proc.run(["journalctl", "--no-pager", "-o", "cat", "-k",
                         "--since", _since(start_epoch)], timeout=15)
    if rc == 0:
        out["kernel"] = [ln for ln in text.splitlines() if _KERNEL_RE.search(ln)][:MAX_LINES]
    return out
