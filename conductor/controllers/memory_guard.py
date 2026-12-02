"""memory_guard: squeeze the biggest background cgroup before systemd-oomd kills (SPEC 10).

Pressure = psi_mem_some10 >= psi_some or MemAvailable < avail_min_pct %, sustained
sustain_s (default 5 s, i.e. well before oomd's 50 % / 20 s). Then the largest
non-focused, windowless, unprotected unit cgroup (>= 300 MB) gets
memory.high = max(mem_current * squeeze_ratio, 256 MB); one more cgroup per further
sustain_s of pressure.

No ratchet: a squeezed cgroup that keeps allocating stalls on its own memory.high,
and those stalls count in the system-wide PSI. Once something is squeezed, pressure is
therefore judged by the PSI of the cgroups that are NOT squeezed (plus MemAvailable),
so the guard's own throttling can neither trigger more squeezes nor block relaxing.
Squeezes are released oldest first (one per RELAX_STEP_S) after RELAX_S of relaxed
pressure, and none lives longer than MAX_SQUEEZE_S (then a cooldown before that
cgroup may be squeezed again).

Freeze (opt-in): psi >= freeze_psi => cgroup.freeze=1 on the squeezed cgroup for at
most freeze_max_s. Thawing is guaranteed three ways: the tick checks the deadline, a
backstop timer thaws even if the loop stalls, and stop()/mode change thaws.
"""

from __future__ import annotations

import threading
from typing import Any

from conductor.controllers._common import MB, GoverningFeature, SnapIndex, index_for, short
from conductor.model import Snapshot
from conductor.tools import cgroupfs

HIGH = "memory.high"
FREEZE = "cgroup.freeze"
MIN_TARGET = 300 * MB
MIN_HIGH = 256 * MB
RELAX_S = 30.0
RELAX_STEP_S = 10.0           # then release one more squeeze per this many seconds
MAX_SQUEEZE_S = 600.0         # no squeeze outlives this ...
SQUEEZE_COOLDOWN_S = 120.0    # ... and the same cgroup is left alone this long afterwards
FREEZE_COOLDOWN = 60.0
MAX_SQUEEZED = 8
PAGE = 4096


class MemoryGuard(GoverningFeature):
    name = "memory_guard"
    DEFAULTS: dict[str, Any] = {
        "enabled": True, "psi_some": 15.0, "avail_min_pct": 12.0, "sustain_s": 5.0,
        "squeeze_ratio": 0.85, "freeze_enabled": False, "freeze_psi": 35.0, "freeze_max_s": 30.0,
    }

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._timers: dict[str, threading.Timer] = {}
        self._timer_lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self._press_since: float | None = None
        self._relax_since: float | None = None
        self._last_squeeze = float("-inf")
        self._last_thaw = float("-inf")
        self._notified = False
        self._squeezed: dict[str, int] = {}
        self._squeezed_at: dict[str, float] = {}
        self._cooldown: dict[str, float] = {}       # path -> no new squeeze before this time
        self._last_release = float("-inf")
        self._frozen: dict[str, float] = {}

    def release_all(self) -> None:
        frozen = list(self._frozen)
        try:
            for path in frozen:
                self._thaw(path)
        finally:
            super().release_all()
            for path in frozen:
                self._cancel_timer_if_thawed(path)

    # ------------------------------------------------------------------------- tick
    def tick(self, snap: Snapshot) -> None:
        mode = self.sync_mode()
        self._suggestions = []
        if mode == "monitor":
            self._text = "monitoring"
            return
        cfg = self.cfg()
        now = self.ctx.now()
        idx = index_for(self.ctx, snap)
        s = snap.system
        avail_pct = (100.0 * s.mem_available / s.mem_total) if s.mem_total else 100.0
        self._maintain(idx, cfg, now)
        psi = self.effective_psi(idx)
        pressure = psi >= cfg["psi_some"] or avail_pct < cfg["avail_min_pct"]

        act = self.can_act(idx)     # no NEW squeeze/freeze without current window data
        if pressure:
            self._relax_since = None
            if self._press_since is None:
                self._press_since = now
            sustained = now - self._press_since >= cfg["sustain_s"]
            if act and sustained and now - self._last_squeeze >= cfg["sustain_s"]:
                cand = self.candidates(idx, cfg)
                if cand:
                    path, value = cand[0]
                    if mode == "advise":
                        self._suggest(idx, path, value, psi, avail_pct)
                    elif self._squeeze(idx, path, value, f"memory pressure {psi:.0f}% / {avail_pct:.0f}% free"):
                        self._last_squeeze = now
            if (act and mode == "active" and cfg["freeze_enabled"] and psi >= cfg["freeze_psi"] and sustained
                    and not self._frozen and now - self._last_thaw >= FREEZE_COOLDOWN and self._squeezed):
                target = max(self._squeezed, key=lambda p: idx.snap.cgroups[p].mem_current
                             if p in idx.snap.cgroups else 0)
                self._freeze(idx, target, float(cfg["freeze_max_s"]), now)
        else:
            self._press_since = None
            relaxed = psi < cfg["psi_some"] / 2 and avail_pct >= cfg["avail_min_pct"]
            if self._squeezed and relaxed:
                if self._relax_since is None:
                    self._relax_since = now
                if now - self._relax_since >= RELAX_S and now - self._last_release >= RELAX_STEP_S:
                    oldest = min(self._squeezed, key=lambda p: self._squeezed_at.get(p, 0.0))
                    self._unsqueeze(oldest)         # gradually, oldest first
                    self._last_release = now
                    if not self._squeezed:
                        self._notified = False
                        self._relax_since = None
            else:
                self._relax_since = None
        parts = []
        if self._squeezed:
            parts.append(f"limiting {len(self._squeezed)} cgroup(s)")
        if self._frozen:
            parts.append(f"froze {', '.join(short(p) for p in self._frozen)}")
        self._text = "; ".join(parts) or ("pressure" if pressure else "ok")
        if not act:
            self._text = self.PAUSED_TEXT + (f" ({self._text})" if parts else "")

    def release_focused(self, idx: SnapIndex) -> None:
        now = self.ctx.now()
        for path in list(self._frozen):
            if path in idx.focused_cgroups:
                self._thaw(path)
                self._cancel_timer_if_thawed(path)
                self._last_thaw = now
        for path in list(self._squeezed):
            if path in idx.focused_cgroups:
                self._unsqueeze(path)

    def _maintain(self, idx: SnapIndex, cfg: dict[str, Any], now: float) -> None:
        for path, since in list(self._frozen.items()):
            gone = path not in idx.snap.cgroups and not cgroupfs.exists(path)
            if gone or now - since >= cfg["freeze_max_s"] or not self.eligible(idx, path):
                self._thaw(path)
                self._cancel_timer_if_thawed(path)
                self._last_thaw = now
        for path in list(self._squeezed):
            gone = path not in idx.snap.cgroups and not cgroupfs.exists(path)
            expired = now - self._squeezed_at.get(path, now) >= MAX_SQUEEZE_S
            if gone or expired or not self.eligible(idx, path):
                self._unsqueeze(path)
                if expired and not gone:
                    self._cooldown[path] = now + SQUEEZE_COOLDOWN_S
        for path in [p for p, until in self._cooldown.items() if until <= now]:
            del self._cooldown[path]

    def effective_psi(self, idx: SnapIndex) -> float:
        """Memory PSI that the guard's own squeezes cannot inflate.

        Nothing squeezed: the system-wide psi_mem_some10. Otherwise the worst PSI among
        unit cgroups that are not squeezed (stalls inside a cgroup held at memory.high
        are the intended effect, not new pressure).
        """
        s = idx.snap.system
        if not self._squeezed:
            return s.psi_mem_some10
        squeezed = tuple(p.rstrip("/") + "/" for p in self._squeezed)
        worst = 0.0
        for path in idx.units:
            if path in self._squeezed or path.startswith(squeezed):
                continue
            info = idx.snap.cgroups.get(path)
            if info is not None and info.psi_mem_some10 > worst:
                worst = info.psi_mem_some10
        return min(worst, s.psi_mem_some10)

    # ---------------------------------------------------------------------- squeeze
    def candidates(self, idx: SnapIndex, cfg: dict[str, Any]) -> list[tuple[str, int]]:
        """[(unit path, memory.high value)] biggest first."""
        ratio = min(1.0, max(0.3, float(cfg["squeeze_ratio"])))
        out = []
        for path in idx.units:
            info = idx.snap.cgroups.get(path)
            if info is None or info.mem_current < MIN_TARGET or path in self._squeezed or path in self._cooldown:
                continue
            if self.eligible(idx, path):
                out.append((info.mem_current, path))
        out.sort(reverse=True)
        # Page-aligned so the value reads back exactly as written.
        return [(p, max(int(mem * ratio) // PAGE * PAGE, MIN_HIGH)) for mem, p in out]

    def _squeeze(self, idx: SnapIndex, path: str, value: int, reason: str) -> bool:
        if len(self._squeezed) >= MAX_SQUEEZED:
            return False
        current = cgroupfs.read(path, HIGH)
        if current is not None and current != "max":
            try:
                if int(current) <= value:
                    return False  # already limited at least this hard
            except ValueError:
                return False
        label = idx.label(path)
        if not self.apply_change(path, HIGH, str(value), reason, label):
            return False
        self._squeezed[path] = value
        self._squeezed_at[path] = self.ctx.now()
        if not self._notified:
            self._notified = True
            self._notify("Conductor: memory pressure",
                         f"Limiting {label} to {value // MB} MB so the desktop stays responsive.")
        return True

    def _unsqueeze(self, path: str) -> None:
        self.release(path, HIGH)
        self._squeezed.pop(path, None)
        self._squeezed_at.pop(path, None)

    # ----------------------------------------------------------------------- freeze
    def _freeze(self, idx: SnapIndex, path: str, max_s: float, now: float) -> bool:
        if not self.eligible(idx, path) or cgroupfs.read(path, FREEZE) != "0":
            return False  # never take over a freeze someone else set
        try:
            if not self.apply_change(path, FREEZE, "1", "severe memory pressure", idx.label(path)):
                return False
            self._frozen[path] = now
            timer = threading.Timer(max(1.0, max_s) + 2.0, self._backstop_thaw, (path,))
            timer.daemon = True
            with self._timer_lock:
                old = self._timers.pop(path, None)
                self._timers[path] = timer
            if old is not None:
                old.cancel()
            timer.start()
        except BaseException:
            self._thaw(path)  # never leave a cgroup frozen because of an error
            raise
        self._notify("Conductor: froze a background app",
                     f"Paused {idx.label(path)} for up to {max_s:.0f}s to avoid an out-of-memory kill.",
                     "critical")
        return True

    def _thaw(self, path: str) -> None:
        try:
            self.release(path, FREEZE)
        finally:
            self._frozen.pop(path, None)
            if cgroupfs.read(path, FREEZE) == "1":
                cgroupfs.write(path, FREEZE, "0")  # belt and braces: the ledger may defer

    def _backstop_thaw(self, path: str) -> None:
        """Timer thread: thaw even if the daemon loop is stalled (idempotent)."""
        with self._timer_lock:
            self._timers.pop(path, None)
        if cgroupfs.read(path, FREEZE) == "1":
            cgroupfs.write(path, FREEZE, "0")

    def _cancel_timer_if_thawed(self, path: str) -> None:
        if cgroupfs.read(path, FREEZE) in (None, "0"):
            with self._timer_lock:
                t = self._timers.pop(path, None)
            if t is not None:
                t.cancel()

    def _notify(self, title: str, body: str, urgency: str = "normal") -> None:
        try:
            self.ctx.notify(title, body, urgency)
        except Exception:  # noqa: BLE001
            self.log.exception("memory_guard: notify failed")

    # ---------------------------------------------------------------------- advise
    def _suggest(self, idx: SnapIndex, path: str, value: int, psi: float, avail_pct: float) -> None:
        info = idx.snap.cgroups[path]
        self.suggest("squeeze", path, "critical", f"Memory pressure: limit {idx.label(path)}",
                     f"Memory pressure {psi:.0f}% ({avail_pct:.0f}% available). {short(path)} uses "
                     f"{info.mem_current // MB} MB; would cap it at {value // MB} MB (memory.high) "
                     f"before systemd-oomd starts killing apps.",
                     {"target": path}, label="Limit memory")

    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args["target"])
        for path, value in self.candidates(idx, self.cfg()):
            if path == target:
                ok = self._squeeze(idx, path, value, "memory pressure (user applied)")
                return {"ok": ok} if ok else {"ok": False, "error": "could not change the cgroup"}
        return {"ok": False, "error": "that cgroup is gone or no longer eligible"}


FEATURE = MemoryGuard
