"""Recorder service: persists every tick to History and detects incidents.

Non-governing (never changes the system). Owns the History connection: opens it in
start() and publishes it as ctx.history, closes it in stop().
"""

from __future__ import annotations

import time
from typing import Any

from conductor import paths
from conductor.features.base import Feature
from conductor.model import Incident, Snapshot
from conductor.observe.history import History
from conductor.observe.incidents import IncidentDetector, IncidentEvent

STATUS_SIZE_EVERY_S = 60.0


class Recorder(Feature):
    name = "recorder"
    governs = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.history: History | None = None
        self.detector: IncidentDetector | None = None
        self._ticks = 0
        self._errors = 0
        self._size = (0, 0.0)   # (bytes, monotonic ts)

    # ------------------------------------------------------------------ config
    def _cfg(self) -> dict:
        cfg = self.ctx.config.get("recorder", {})
        return cfg if isinstance(cfg, dict) else {}

    def _temp_high(self) -> float:
        tg = self.ctx.config.get("thermal_guard", {})
        try:
            return float(tg.get("temp_high", 96.0)) if isinstance(tg, dict) else 96.0
        except (TypeError, ValueError):
            return 96.0

    def _focused_title(self) -> str | None:
        hypr = getattr(self.ctx, "hypr", None)
        fn = getattr(hypr, "focused_title", None)
        return fn() if callable(fn) else None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.history is None:
            self.history = History(paths.history_db())
            try:
                n = self.history.close_dangling_incidents()   # left open by a killed daemon
                if n:
                    self.ctx.log.info("recorder: closed %d incident(s) left open by a previous run", n)
            except Exception:  # noqa: BLE001
                self.ctx.log.exception("recorder: closing dangling incidents failed")
        self.detector = IncidentDetector(temp_high=self._temp_high(), title_fn=self._focused_title)
        self.ctx.history = self.history

    def stop(self) -> None:
        hist, self.history = self.history, None
        if getattr(self.ctx, "history", None) is hist:
            self.ctx.history = None
        if hist is None:
            return
        try:
            if self.detector is not None:
                for ev in self.detector.close_all(time.time()):
                    self._persist(hist, ev)
        finally:
            self.detector = None
            hist.close()

    # ------------------------------------------------------------------ tick
    def tick(self, snap: Snapshot) -> None:
        hist, det = self.history, self.detector
        if hist is None or det is None:
            return
        cfg = self._cfg()
        hist.add_tick(snap, int(cfg.get("top_n", 15) or 15))
        self._ticks += 1
        det.configure(temp_high=self._temp_high())
        heat = getattr(self.ctx, "heat", None)
        chronic_since = heat.run_since if heat is not None and getattr(heat, "chronic", False) else None
        for ev in det.feed(snap, chronic_since):
            self._persist(hist, ev)
            if ev.event == "open":
                self.ctx.emit_incident(ev.incident)
        hist.prune(float(cfg.get("retention_days", 7) or 7))   # throttled to once per hour inside

    def _persist(self, hist: History, ev: IncidentEvent) -> None:
        inc: Incident = ev.incident
        if ev.event == "open":
            hist.add_incident(inc)
            return
        if ev.event == "close":
            inc.details["actions"] = self._actions_during(hist, inc)
            emit = getattr(self.ctx, "emit_incident", None)
            if callable(emit):
                emit(inc)   # the daemon replaces the entry with the same id/object
        hist.update_incident(inc)

    @staticmethod
    def _actions_during(hist: History, inc: Incident) -> list[str]:
        end = inc.end or time.time()
        out = []
        for a in hist.actions(time.time() - inc.start + 1):
            if inc.start <= (a.get("ts") or 0) <= end + 1:
                out.append(f"{a.get('module')}: {a.get('file')}={a.get('new')} on {a.get('label') or a.get('target')}"[:200])
            if len(out) >= 20:
                break
        return out

    # ------------------------------------------------------------------ UI
    def status(self) -> dict[str, Any]:
        hist = self.history
        if hist is None:
            return {"active": False, "text": "Not recording"}
        size, ts = self._size
        now = time.monotonic()
        if not ts or now - ts >= STATUS_SIZE_EVERY_S:
            size = hist.size_bytes()
            self._size = (size, now)
        open_n = len(self.detector.open_incidents()) if self.detector else 0
        text = f"Recording · {size / 1048576:.1f} MB"
        if open_n:
            text += f" · {open_n} incident{'s' if open_n > 1 else ''} open"
        return {"active": True, "text": text, "db_bytes": size, "ticks": self._ticks}

FEATURE = Recorder
