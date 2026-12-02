"""Builds the SPEC section-8 state dict once per tick (and serializes it once)."""

from __future__ import annotations

import dataclasses
import heapq
import os
from collections import deque
from typing import Any, Iterable

from conductor import __version__
from conductor.core.ipc import encode
from conductor.model import Action, Incident, ProcInfo, Snapshot, Suggestion

SPARK_LEN = 60
TOP_N = 8
_GB = 1024 ** 3


def _r(v: float | None, nd: int = 1) -> float | None:
    return None if v is None else round(float(v), nd)


def describe_action(a: Action) -> str:
    """Human text for an intervention, e.g. "CPU share lowered to 10"."""
    if a.file == "cpu.weight":
        try:
            verb = "raised" if int(a.new) > int(a.old) else "lowered"
        except ValueError:
            verb = "set"
        return f"CPU share {verb} to {a.new}"
    if a.file == "cpu.idle":
        return "CPU idle-only scheduling" if a.new.strip() == "1" else "CPU idle scheduling off"
    if a.file == "cpu.max":
        quota, _, period = a.new.partition(" ")
        if quota == "max":
            return "CPU cap removed"
        try:
            return f"CPU capped to {int(quota) / int(period or 100000):.1f} cores"
        except (ValueError, ZeroDivisionError):
            return f"CPU capped ({a.new})"
    if a.file == "memory.high":
        if a.new == "max":
            return "Memory limit removed"
        try:
            return f"Memory soft limit {int(a.new) // (1024 * 1024)} MB"
        except ValueError:
            return f"Memory soft limit {a.new}"
    if a.file == "cgroup.freeze":
        return "Frozen" if a.new.strip() == "1" else "Thawed"
    return f"{a.file} = {a.new}"


def _label(p: ProcInfo) -> str:
    return p.label or p.comm


def _proc_row(p: ProcInfo) -> dict[str, Any]:
    return {"pid": p.pid, "label": _label(p), "cpu_pct": round(p.cpu_pct, 1),
            "rss_mb": round(p.rss_kb / 1024, 1), "unit": p.unit}


def top_cpu(procs: Iterable[ProcInfo], n: int = TOP_N) -> list[dict[str, Any]]:
    return [_proc_row(p) for p in heapq.nlargest(n, procs, key=lambda p: p.cpu_pct)]


def top_mem(procs: Iterable[ProcInfo], n: int = TOP_N) -> list[dict[str, Any]]:
    """Top memory grouped per app label; pid/unit are those of the biggest member."""
    groups: dict[str, list[Any]] = {}   # label -> [rss_kb, cpu, biggest proc]
    for p in procs:
        g = groups.get(_label(p))
        if g is None:
            groups[_label(p)] = [p.rss_kb, p.cpu_pct, p]
        else:
            g[0] += p.rss_kb
            g[1] += p.cpu_pct
            if p.rss_kb > g[2].rss_kb:
                g[2] = p
    rows = sorted(groups.items(), key=lambda kv: kv[1][0], reverse=True)[:n]
    return [{"pid": g[2].pid, "label": label, "cpu_pct": round(g[1], 1),
             "rss_mb": round(g[0] / 1024, 1), "unit": g[2].unit} for label, g in rows]


def system_dict(snap: Snapshot | None) -> dict[str, Any]:
    if snap is None:
        return {}
    s = snap.system
    used = max(0, s.mem_total - s.mem_available)
    return {
        "cpu_pct": _r(s.cpu_pct),
        "mem_pct": _r(100.0 * used / s.mem_total if s.mem_total else 0.0),
        "mem_used_gb": _r(used / _GB, 2),
        "mem_total_gb": _r(s.mem_total / _GB, 2),
        "swap_used_gb": _r(s.swap_used / _GB, 2),
        "psi_cpu": _r(s.psi_cpu_some10, 2),
        "psi_mem": _r(s.psi_mem_some10, 2),
        "psi_io": _r(s.psi_io_some10, 2),
        "temp_c": _r(s.temp_c),
        "throttling": s.throttle_per_s > 1.0,
        "freq_mhz": _r(s.freq_mhz, 0),
        "power_profile": s.power_profile,
    }


def _as_dict(o: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    return dict(o) if isinstance(o, dict) else {}


def _module_row(m: dict[str, Any]) -> dict[str, Any]:
    row = {"enabled": m.get("enabled", False), "active": m.get("active", False),
           "text": m.get("text", ""), "available": m.get("available", True)}
    if isinstance(m.get("freeze_enabled"), bool):   # memory_guard's sub-toggle
        row["freeze_enabled"] = m["freeze_enabled"]
    return row


class ActionTally:
    """Automatic actions per module over the last 24 h, in hourly buckets (bounded).

    Lets the panel show "auto-actions today" without querying the history database
    on every tick. Seeded once from history so a daemon restart does not reset it.
    """

    HOURS = 24

    def __init__(self) -> None:
        self._buckets: dict[int, dict[str, int]] = {}

    def add(self, module: str, ts: float) -> None:
        hour = int(ts // 3600)
        bucket = self._buckets.setdefault(hour, {})
        bucket[module] = bucket.get(module, 0) + 1
        for old in [h for h in self._buckets if h <= hour - self.HOURS]:
            del self._buckets[old]

    def seed(self, rows: Iterable[dict[str, Any]]) -> None:
        """Replace the tally with history rows ({"ts", "module", ...})."""
        self._buckets = {}
        for r in rows:
            try:
                self.add(str(r["module"]), float(r["ts"]))
            except (KeyError, TypeError, ValueError):
                continue

    def counts(self, now: float) -> dict[str, Any]:
        lo = int(now // 3600) - self.HOURS + 1
        by_module: dict[str, int] = {}
        for hour, bucket in self._buckets.items():
            if hour >= lo:
                for m, n in bucket.items():
                    by_module[m] = by_module.get(m, 0) + n
        return {"total": sum(by_module.values()), "by_module": by_module}


class StateBuilder:
    """Holds the bounded sparkline deques and produces the state dict."""

    def __init__(self) -> None:
        self.spark_cpu: deque[float] = deque(maxlen=SPARK_LEN)
        self.spark_mem: deque[float] = deque(maxlen=SPARK_LEN)
        self.spark_temp: deque[float] = deque(maxlen=SPARK_LEN)
        self._last_ts: float | None = None

    def push_sample(self, snap: Snapshot) -> None:
        if snap.ts == self._last_ts:
            return
        self._last_ts = snap.ts
        sysd = system_dict(snap)
        self.spark_cpu.append(sysd["cpu_pct"] or 0.0)
        self.spark_mem.append(sysd["mem_pct"] or 0.0)
        self.spark_temp.append(sysd["temp_c"] or 0.0)

    def build(
        self,
        *,
        ts: float,
        enabled: bool,
        mode: str,
        modules: dict[str, dict[str, Any]],
        snap: Snapshot | None,
        actions: list[Action],
        suggestions: list[Suggestion],
        incidents: Iterable[Incident],
        heat: dict[str, Any] | None = None,
        actions_24h: dict[str, Any] | None = None,
        user_patterns: list[str] | None = None,
    ) -> dict[str, Any]:
        procs = snap.procs if (snap is not None and enabled) else []
        return {
            "ts": round(ts, 3),
            "version": __version__,
            "enabled": enabled,
            "mode": mode,
            "pid": os.getpid(),
            "modules": {n: _module_row(m) for n, m in modules.items()},
            "system": system_dict(snap) if enabled else {},
            "top": top_cpu(procs),
            "top_mem": top_mem(procs),
            "interventions": [
                {"module": a.module, "target": a.target, "file": a.file,
                 "label": a.label or a.target.rsplit("/", 1)[-1],
                 "what": describe_action(a), "since": a.ts}
                for a in sorted(actions, key=lambda a: a.ts)[:50]
            ],
            "suggestions": [_as_dict(s) for s in suggestions[:30]],
            "incidents": [_as_dict(i) for i in list(incidents)[-5:]],
            # "chronic" = hot for a long time (cooling problem): a warning, not an incident.
            "heat": dict(heat) if (heat and enabled) else {"state": "ok", "since": None,
                                                           "idle_hot": False, "peak_c": None},
            # Automatic actions in the last 24 h (ActionTally.counts), for "auto-actions today".
            "actions_24h": dict(actions_24h) if actions_24h else {"total": 0, "by_module": {}},
            # "Never touch" list (protect.user_patterns): the panel pins matching rows.
            "protect": {"user_patterns": [str(p)[:120] for p in (user_patterns or [])][:64]},
            "spark": {"cpu": list(self.spark_cpu), "mem": list(self.spark_mem), "temp": list(self.spark_temp)},
        }


def serialize(state: dict[str, Any]) -> bytes:
    """One JSON line (built once per tick, shared by all subscribers)."""
    return encode(state)
