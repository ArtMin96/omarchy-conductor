"""focus_boost: raise cpu.weight of the focused app's cgroups (SPEC 10).

Targets: the cgroups of the focused pid and all its descendants, plus each ancestor
cgroup up to but excluding the manageable root (app.slice / background.slice).
Never lowers a weight that is already higher; previous focus is reverted on change.
"""

from __future__ import annotations

from typing import Any

from conductor.controllers._common import GoverningFeature, SnapIndex, index_for, short
from conductor.model import Snapshot
from conductor.tools import cgroupfs

FILE = "cpu.weight"
MAX_TARGETS = 32  # a focused app spans a handful of cgroups; cap pathological trees


class FocusBoost(GoverningFeature):
    name = "focus_boost"
    DEFAULTS: dict[str, Any] = {"enabled": True, "weight": 500}
    NEEDS_WINDOWS = False   # only ever raises the focused app's share

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._boosted: set[str] = set()
        self._key: tuple[int | None, frozenset[str], int] | None = None

    def reset(self) -> None:
        self._boosted = set()
        self._key = None

    def targets(self, idx: SnapIndex) -> list[str]:
        """Boostable cgroups for the current focus (protected ones excluded)."""
        out: list[str] = []
        for path in sorted(idx.focused_cgroups):
            if path not in idx.snap.cgroups and not cgroupfs.exists(path):
                continue
            try:
                if self.ctx.is_protected(path, idx.snap.procs):
                    continue
            except Exception:  # noqa: BLE001 - unsure => skip
                continue
            out.append(path)
            if len(out) >= MAX_TARGETS:
                break
        return out

    def tick(self, snap: Snapshot) -> None:
        mode = self.sync_mode()
        if mode == "monitor":
            self._text = "monitoring"
            return
        idx = index_for(self.ctx, snap)
        weight = max(1, min(10000, int(self.cfg()["weight"])))
        wanted = self.targets(idx)
        key = (idx.focused_pid, frozenset(wanted), weight)
        if key == self._key:
            return  # focus unchanged: no per-tick file reads or writes
        self._key = key
        self._suggestions = []
        # Drop boosts for cgroups that lost focus (also covers advise-mode user applies).
        for path in list(self._boosted - set(wanted)):
            self.release(path, FILE)
            self._boosted.discard(path)
        if mode == "advise":
            todo = [p for p in wanted if p not in self._boosted and self._needs_boost(p, weight)]
            if todo:
                label = idx.label(todo[-1])
                self.suggest("boost", str(idx.focused_pid), "info",
                             f"Boost focused app: {label}",
                             f"Would raise CPU share to {weight} for {len(todo)} cgroup(s) of the focused window.",
                             {"pid": idx.focused_pid, "weight": weight}, label="Boost")
            self._text = f"advise: {len(todo)} cgroup(s) could be boosted" if todo else "advise: nothing to do"
            return
        for path in wanted:
            if path in self._boosted or not self._needs_boost(path, weight):
                continue
            if self.apply_change(path, FILE, str(weight), "focused window", idx.label(path)):
                self._boosted.add(path)
        self._text = (f"boosting {short(wanted[-1])} ({len(self._boosted)} cgroups)"
                      if self._boosted and wanted else "idle")

    @staticmethod
    def _needs_boost(path: str, weight: int) -> bool:
        current = cgroupfs.read_int(path, FILE)
        return current is not None and current < weight

    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        pid = int(args["pid"])
        if pid != idx.focused_pid:
            return {"ok": False, "error": "that window is no longer focused"}
        weight = max(1, min(10000, int(self.cfg()["weight"])))
        done = 0
        for path in self.targets(idx):
            if path in self._boosted or not self._needs_boost(path, weight):
                continue
            if self.apply_change(path, FILE, str(weight), "focused window (user applied)", idx.label(path)):
                self._boosted.add(path)
                done += 1
        return {"ok": True, "applied": done}


FEATURE = FocusBoost
