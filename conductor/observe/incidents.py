"""Incident detection (SPEC 11).

kind      condition per sample                     threshold (default)
cpu       system cpu_pct                           >= 90 %
memory    psi_mem_some10                           >= 10
io        psi_io_full10                            >= 10
thermal   temp_c                                   >= temp_high (thermal_guard.temp_high)

An incident opens when the condition holds in 3 of the last 4 samples, stays open
while it keeps recurring, and closes once it has been clear for merge_s (60 s), so
episodes less than 60 s apart merge into one. Memory is O(kinds): one 4-slot window
and at most one open incident per kind.

Chronic heat (observe.heat, e.g. a laptop that idles at 95-100 °C): the thermal
incident is not left open for days. Once the hot run turns chronic, exactly one
thermal row is recorded for it (the open incident is closed, or a closed one is
written spanning the run) with details["chronic"] = True, and no further thermal
incident opens until the CPU has really cooled down.
"""

from __future__ import annotations

from collections import deque
from typing import Callable, NamedTuple

from conductor.model import Incident, ProcInfo, Snapshot
from conductor.observe.attribution import unit_rows

KINDS = ("cpu", "memory", "io", "thermal")
UPDATE_MIN_S = 5.0          # at most one peak update event per kind per 5 s
CHRONIC_CULPRIT = "chronic heat (cooling problem)"


class IncidentEvent(NamedTuple):
    event: str              # "open" | "update" | "close"
    incident: Incident


class _KindState:
    __slots__ = ("window", "inc", "last_hit", "last_update", "chronic_done")

    def __init__(self) -> None:
        self.window: deque[tuple[float, bool]] = deque(maxlen=4)
        self.inc: Incident | None = None
        self.last_hit = 0.0
        self.last_update = 0.0
        self.chronic_done = False   # the current chronic hot run is already recorded


def top_labels(procs: list[ProcInfo], key: str = "cpu", n: int = 5) -> list[dict]:
    """Processes grouped by label, top n by summed cpu (key="cpu") or rss (key="rss")."""
    groups: dict[str, list[float]] = {}
    for p in procs:
        g = groups.get(p.label or p.comm)
        if g is None:
            groups[p.label or p.comm] = [p.cpu_pct, p.rss_kb, 1]
        else:
            g[0] += p.cpu_pct
            g[1] += p.rss_kb
            g[2] += 1
    idx = 0 if key == "cpu" else 1
    best = sorted(groups.items(), key=lambda kv: kv[1][idx], reverse=True)[:n]
    return [{"label": lbl, "cpu_pct": round(v[0], 1), "rss_mb": round(v[1] / 1024.0, 1), "procs": int(v[2])}
            for lbl, v in best]


class IncidentDetector:
    def __init__(self, temp_high: float = 96.0, cpu_pct: float = 90.0, psi_mem: float = 10.0,
                 psi_io_full: float = 10.0, merge_s: float = 60.0,
                 title_fn: Callable[[], str | None] | None = None) -> None:
        self.thresholds = {"cpu": cpu_pct, "memory": psi_mem, "io": psi_io_full, "thermal": temp_high}
        self.merge_s = merge_s
        self._title_fn = title_fn
        self._state = {k: _KindState() for k in KINDS}

    def configure(self, temp_high: float | None = None) -> None:
        if temp_high is not None:
            self.thresholds["thermal"] = float(temp_high)

    def open_incidents(self) -> list[Incident]:
        return [s.inc for s in self._state.values() if s.inc is not None]

    @staticmethod
    def _value(kind: str, snap: Snapshot) -> float | None:
        s = snap.system
        if kind == "cpu":
            return s.cpu_pct
        if kind == "memory":
            return s.psi_mem_some10
        if kind == "io":
            return s.psi_io_full10
        return s.temp_c

    def _details(self, kind: str, value: float, snap: Snapshot) -> tuple[str, dict]:
        top = top_labels(snap.procs, "rss" if kind == "memory" else "cpu")
        units = [c for c in snap.cgroups.values() if c.path.endswith((".scope", ".service"))]
        order = (lambda c: c.mem_current) if kind == "memory" else (lambda c: c.cpu_pct)
        cgroups = [{"path": c.path, "name": c.name, "cpu_pct": round(c.cpu_pct, 1),
                    "mem_mb": round(c.mem_current / 1048576.0, 1)}
                   for c in sorted(units, key=order, reverse=True)[:5]]
        focused = None
        if self._title_fn is not None:
            try:
                focused = self._title_fn() or None
            except Exception:
                focused = None
        if focused is None and snap.focused_pid is not None:
            focused = next((p.label for p in snap.procs if p.pid == snap.focused_pid), None)
        s = snap.system
        units = unit_rows(snap, min_cpu=20.0) if kind in ("cpu", "thermal") else []
        culprit = top[0]["label"] if top else ""
        # CPU burned by short-lived children is invisible per process: blame the unit
        # when its unexplained cgroup CPU beats the busiest live process group.
        hidden = next((u for u in units if u["short_lived"]), None)
        if hidden is not None and hidden["unattributed_pct"] > (top[0]["cpu_pct"] if top else 0.0):
            culprit = hidden["label"]
        details = {
            "value": round(value, 2), "top": top, "cgroups": cgroups, "units": units,
            "focused": (focused or "")[:200], "temp_c": s.temp_c, "cpu_pct": round(s.cpu_pct, 1),
            "psi_mem": s.psi_mem_some10, "psi_io_full": s.psi_io_full10,
            "mem_available_mb": round(s.mem_available / 1048576.0), "throttle_per_s": round(s.throttle_per_s, 1),
            "actions": [],
        }
        return culprit, details

    def feed(self, snap: Snapshot, chronic_since: float | None = None) -> list[IncidentEvent]:
        """chronic_since: start of the current hot run when it is chronic (observe.heat), else None."""
        events: list[IncidentEvent] = []
        ts = snap.ts
        for kind in KINDS:
            st = self._state[kind]
            value = self._value(kind, snap)
            if kind == "thermal":
                if chronic_since is not None:
                    events.extend(self._chronic(st, snap, value, chronic_since))
                    continue
                st.chronic_done = False
            hit = value is not None and value >= self.thresholds[kind]
            st.window.append((ts, hit))
            if hit:
                st.last_hit = ts
            inc = st.inc
            if inc is None:
                if sum(1 for _, h in st.window if h) >= 3:
                    start = next(t for t, h in st.window if h)
                    culprit, details = self._details(kind, value or 0.0, snap)
                    st.inc = Incident(None, kind, start, None, float(value or 0.0), culprit, details)
                    st.last_update = ts
                    events.append(IncidentEvent("open", st.inc))
                continue
            if hit and value is not None and value > inc.peak and ts - st.last_update >= UPDATE_MIN_S:
                inc.peak = float(value)
                inc.culprit, details = self._details(kind, value, snap)
                details["actions"] = inc.details.get("actions", [])
                inc.details = details
                st.last_update = ts
                events.append(IncidentEvent("update", inc))
            elif hit and value is not None and value > inc.peak:
                inc.peak = float(value)
            if not hit and ts - st.last_hit >= self.merge_s:
                inc.end = st.last_hit
                st.inc = None
                st.window.clear()
                events.append(IncidentEvent("close", inc))
        return events

    def _chronic(self, st: _KindState, snap: Snapshot, value: float | None,
                 since: float) -> list[IncidentEvent]:
        """Record the chronic hot run once (closed), instead of an endless open incident."""
        st.window.clear()
        if st.chronic_done:
            return []
        st.chronic_done = True
        ts = snap.ts
        out: list[IncidentEvent] = []
        inc = st.inc
        if inc is None:
            culprit, details = self._details("thermal", value or 0.0, snap)
            inc = Incident(None, "thermal", min(since, ts), None, float(value or 0.0), culprit, details)
            out.append(IncidentEvent("open", inc))
        st.inc = None
        if value is not None and value > inc.peak:
            inc.peak = float(value)
        inc.details["chronic"] = True
        inc.details["top_culprit"] = inc.culprit
        inc.culprit = CHRONIC_CULPRIT
        inc.end = ts
        out.append(IncidentEvent("close", inc))
        return out

    def close_all(self, ts: float) -> list[IncidentEvent]:
        """Close every open incident (daemon stop / recorder disabled)."""
        events = []
        for st in self._state.values():
            if st.inc is not None:
                st.inc.end = max(st.last_hit, st.inc.start) if st.last_hit else ts
                events.append(IncidentEvent("close", st.inc))
                st.inc = None
            st.window.clear()
        return events
