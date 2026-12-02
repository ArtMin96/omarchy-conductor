"""Desktop notifications via notify-send (argv only, timeout, untrusted text sanitised)."""

from __future__ import annotations

from conductor.tools.systemd import run

URGENCIES = ("low", "normal", "critical")


def _clean(text: str, limit: int) -> str:
    s = "".join(c if c.isprintable() or c == "\n" else " " for c in str(text))[:limit]
    # notify-send bodies may be rendered as markup by some daemons: neutralise it.
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send(title: str, body: str = "", urgency: str = "normal", app: str = "Conductor") -> bool:
    if urgency not in URGENCIES:
        urgency = "normal"
    argv = ["notify-send", "-a", app, "-u", urgency, "--", _clean(title, 120), _clean(body, 600)]
    r = run(argv, timeout=3.0)
    return r is not None and r.returncode == 0
