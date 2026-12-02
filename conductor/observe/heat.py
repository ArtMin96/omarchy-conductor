"""Chronic heat detection: tells a long-running hot spell apart from an acute incident.

Some laptops sit at 95-100 °C even at idle (dust, dried paste, a weak fan curve). For
them "CPU overheating" is not an incident that ends; treating it as one leaves an
endless open incident, a permanently red bar icon and emergency caps that never lift.

A hot *run* starts when temp_c >= temp_high (or the package throttles hard when there
is no sensor) and lasts until the CPU has been at or below temp_ok for COOL_S. A run
longer than CHRONIC_S is *chronic*. idle_hot records whether the CPU was hot while the
system was nearly idle during the run (the signature of a cooling problem).

One tracker lives on the daemon context (ctx.heat) and is fed once per full tick, so
the recorder, the advisor, thermal_guard and the UI all see the same state.
"""

from __future__ import annotations

from typing import Any

from conductor.model import Snapshot

CHRONIC_S = 600.0        # hot for 10 min without a real cool-down => chronic
COOL_S = 120.0           # this long at/below temp_ok ends a hot run
IDLE_CPU_PCT = 30.0      # system CPU below this (of all cores) counts as "nearly idle"
THROTTLE_HOT = 50.0
THROTTLE_COOL = 5.0


def thresholds(config: dict[str, Any]) -> tuple[float, float]:
    """(temp_high, temp_ok) from the thermal_guard config section."""
    tg = config.get("thermal_guard", {}) if isinstance(config, dict) else {}
    tg = tg if isinstance(tg, dict) else {}
    try:
        high = float(tg.get("temp_high", 96.0))
    except (TypeError, ValueError):
        high = 96.0
    try:
        ok = float(tg.get("temp_ok", 88.0))
    except (TypeError, ValueError):
        ok = 88.0
    return high, min(ok, high - 1.0)


class HeatTracker:
    __slots__ = ("run_since", "cool_since", "idle_hot", "peak", "last_temp", "last_ts")

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.run_since: float | None = None
        self.cool_since: float | None = None
        self.idle_hot = False
        self.peak = 0.0
        self.last_temp: float | None = None
        self.last_ts = 0.0

    def feed(self, snap: Snapshot, temp_high: float, temp_ok: float) -> str:
        s = snap.system
        ts = snap.ts
        if ts <= self.last_ts and self.last_ts:   # same snapshot twice (focus re-tick)
            return self.state(ts)
        self.last_ts = ts
        t = s.temp_c
        self.last_temp = t
        if t is not None:
            hot, cool = t >= temp_high, t <= temp_ok
        else:
            hot, cool = s.throttle_per_s > THROTTLE_HOT, s.throttle_per_s <= THROTTLE_COOL
        if self.run_since is None:
            if not hot:
                return "ok"
            self.run_since, self.cool_since, self.idle_hot, self.peak = ts, None, False, 0.0
        if cool:
            if self.cool_since is None:
                self.cool_since = ts
            if ts - self.cool_since >= COOL_S:
                self.reset()
                self.last_ts = ts
                return "ok"
        else:
            self.cool_since = None
        if hot:
            if t is not None:
                self.peak = max(self.peak, t)
            if s.cpu_pct < IDLE_CPU_PCT:
                self.idle_hot = True
        return self.state(ts)

    def state(self, now: float) -> str:
        if self.run_since is None:
            return "ok"
        return "chronic" if now - self.run_since >= CHRONIC_S else "hot"

    @property
    def chronic(self) -> bool:
        return self.state(self.last_ts) == "chronic"

    def to_dict(self) -> dict[str, Any]:
        st = self.state(self.last_ts)
        return {
            "state": st,
            "since": round(self.run_since, 3) if self.run_since is not None else None,
            "idle_hot": bool(self.idle_hot) if st != "ok" else False,
            "peak_c": round(self.peak, 1) if st != "ok" and self.peak else None,
        }


def is_chronic(ctx: Any) -> bool:
    heat = getattr(ctx, "heat", None)
    try:
        return bool(heat is not None and heat.chronic)
    except Exception:  # noqa: BLE001
        return False
