"""exit_watch: record why watched apps (browsers, editors) disappeared (SPEC 10).

Tracks the root process of every watched app (matching process whose parent is not
the same app) keyed by (pid, starttime), so Brave moving its main process into its own
scope is not mistaken for an exit. When a root that lived >= MIN_UPTIME_S vanishes, an
exit record is built from the previous snapshot (state right before the exit) plus
journal OOM evidence (one journalctl query per tick that saw exits; never otherwise),
stored via History.add_exit and kept in a bounded in-memory list.
"""

from __future__ import annotations

import heapq
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from conductor.features.base import Feature
from conductor.model import ProcInfo, Snapshot
from conductor.tools import journal

DEFAULT_APPS = ["brave", "chromium", "chrome", "firefox", "code", "zed"]
MIN_UPTIME_S = 30.0
MAX_TRACKED = 64
MAX_RECENT = 50
_APP_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,31}$")
MB = 1024 * 1024


def _mentions(t: "_Track", line: str) -> bool:
    """Does an OOM journal line name THIS exited app (pid, scope or app name, word-bounded)?

    Any OOM line in the last minute used to be blamed on every app that exited.
    """
    low = line.lower()
    if t.pid and re.search(rf"(?:process|pid)[ =:]*{t.pid}(?![0-9])|\[{t.pid}\]", low):
        return True
    scope = t.scope.rsplit("/", 1)[-1].lower() if t.scope else ""
    if scope and scope in low:
        return True
    return bool(t.app) and re.search(rf"(?<![a-z0-9]){re.escape(t.app.lower())}(?![a-z0-9])", low) is not None


@dataclass
class _Track:
    app: str
    pid: int
    starttime: int
    scope: str
    first_seen: float
    last_seen: float
    mem: int = 0


class ExitWatch(Feature):
    name = "exit_watch"
    governs = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._apps: tuple[str, ...] = ()
        self._app_set: frozenset[str] = frozenset()
        self._dashed: tuple[str, ...] = ()
        self._match: dict[tuple[int, int], str | None] = {}
        self._tracked: dict[tuple[int, int], _Track] = {}
        self._recent: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT)
        self._prev: Snapshot | None = None

    # --------------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._reset()

    def stop(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._match.clear()
        self._tracked.clear()
        self._prev = None

    def _cfg_apps(self) -> tuple[str, ...]:
        sec = (getattr(self.ctx, "config", {}) or {}).get(self.name, {})
        apps = sec.get("apps", DEFAULT_APPS) if isinstance(sec, dict) else DEFAULT_APPS
        if not isinstance(apps, (list, tuple)):
            apps = DEFAULT_APPS
        return tuple(sorted({str(a).lower() for a in apps if _APP_RE.match(str(a).lower())}))[:32]

    def _app_of(self, p: ProcInfo) -> str | None:
        key = (p.pid, p.starttime)
        if key in self._match:
            return self._match[key]
        comm = p.comm.lower()
        base = p.cmdline[0].rsplit("/", 1)[-1].lower() if p.cmdline else ""
        found = None
        for cand in (comm, base):          # exact name or "<app>-suffix" (zed-editor)
            if cand in self._app_set:
                found = cand
                break
            head = cand.split("-", 1)[0]
            if head != cand and head in self._app_set:
                found = head
                break
        if found is None and self._dashed:
            found = next((a for a in self._dashed if comm.startswith(a) or base.startswith(a)), None)
        self._match[key] = found
        return found

    # -------------------------------------------------------------------------- tick
    def tick(self, snap: Snapshot) -> None:
        apps = self._cfg_apps()
        if apps != self._apps:
            self._apps = apps
            self._app_set = frozenset(apps)
            self._dashed = tuple(a for a in apps if "-" in a)
            self._match.clear()
            self._tracked.clear()
        now = snap.ts
        by_pid = {p.pid: p for p in snap.procs}
        live = set()
        for p in snap.procs:
            key = (p.pid, p.starttime)
            live.add(key)
            app = self._app_of(p)
            if app is None:
                continue
            parent = by_pid.get(p.ppid)
            if parent is not None and self._app_of(parent) == app:
                continue  # helper/renderer of an already tracked root
            t = self._tracked.get(key)
            if t is None:
                if len(self._tracked) >= MAX_TRACKED:
                    continue
                t = self._tracked[key] = _Track(app, p.pid, p.starttime, p.cgroup, now, now)
            t.last_seen, t.scope = now, p.cgroup
            info = snap.cgroups.get(p.cgroup)
            t.mem = info.mem_current if info is not None else p.rss_kb * 1024
        for key in self._match.keys() - live:     # evict dead pids (bounded cache)
            del self._match[key]
        exited = [t for key, t in self._tracked.items() if key not in live]
        for t in exited:
            del self._tracked[(t.pid, t.starttime)]
        exited = [t for t in exited if t.last_seen - t.first_seen >= MIN_UPTIME_S]
        if exited:
            self._record(exited, self._prev or snap)
        self._prev = snap

    # ------------------------------------------------------------------------ record
    def _record(self, exited: list[_Track], before: Snapshot) -> None:
        try:
            evidence = journal.oom_evidence(60)
        except Exception:  # noqa: BLE001 - evidence is best effort
            evidence = []
        s = before.system
        system = {
            "psi_mem_some10": s.psi_mem_some10, "psi_mem_full10": s.psi_mem_full10,
            "psi_cpu_some10": s.psi_cpu_some10, "mem_available": s.mem_available,
            "mem_total": s.mem_total, "swap_used": s.swap_used, "swap_total": s.swap_total,
            "temp_c": s.temp_c,
        }
        top = [{"pid": p.pid, "label": (p.label or p.comm)[:120], "cpu_pct": round(p.cpu_pct, 1),
                "rss_mb": p.rss_kb // 1024, "unit": p.unit}
               for p in heapq.nlargest(5, before.procs, key=lambda p: p.rss_kb)]
        hypr = getattr(self.ctx, "hypr", None)
        title = ""
        if hypr is not None:
            try:
                title = hypr.focused_title()
            except Exception:  # noqa: BLE001
                title = ""
        history = getattr(self.ctx, "history", None)
        for t in exited:
            oom = [ln for ln in evidence if _mentions(t, ln)]
            rec = {
                "ts": self.ctx.now(), "app": t.app, "scope": t.scope, "pid": t.pid,
                "uptime_s": round(t.last_seen - t.first_seen, 1), "last_mem": t.mem,
                "system": system, "top": top, "oom": oom[:10],
                "focused": {"pid": before.focused_pid, "title": title[:200]},
                "abnormal": bool(oom),
            }
            self._recent.append(rec)
            if history is not None and hasattr(history, "add_exit"):
                try:
                    history.add_exit(rec)
                except Exception:  # noqa: BLE001
                    self.ctx.log.exception("exit_watch: history.add_exit failed")
            if oom:
                try:
                    self.ctx.notify(f"Conductor: {t.app} was killed",
                                    f"{t.app} exited under memory pressure "
                                    f"(last {t.mem // MB} MB). See 'conductor exits'.", "critical")
                except Exception:  # noqa: BLE001
                    self.ctx.log.exception("exit_watch: notify failed")

    # ---------------------------------------------------------------------------- UI
    def recent(self) -> list[dict[str, Any]]:
        return list(self._recent)

    def status(self) -> dict[str, Any]:
        n = len(self._tracked)
        return {"active": n > 0, "text": f"watching {n} app(s)" if n else "no watched apps running"}

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if cmd == "list":
            return {"ok": True, "exits": self.recent()}
        return None


FEATURE = ExitWatch
