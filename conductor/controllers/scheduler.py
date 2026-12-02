"""scheduler: run a sched_ext scheduler through scx_loader while active (SPEC 10).

Starts the configured scheduler when the feature is enabled in "active" mode and stops
it again on stop()/mode change — but only if Conductor started it; a scheduler that was
already running is left alone. Missing scx => status text with the install command and
no-op. Subprocesses run only on these transitions, never per tick.
The scheduler is system state outside the ledger; scx_loader keeps it until stopped.
"""

from __future__ import annotations

from typing import Any

from conductor.controllers._common import GoverningFeature, SnapIndex
from conductor.model import Action, Snapshot
from conductor.tools import scx

RETRY_S = 300.0


class Scheduler(GoverningFeature):
    name = "scheduler"
    DEFAULTS: dict[str, Any] = {"enabled": False, "scheduler": "scx_bpfland", "scx_mode": "auto"}
    NEEDS_WINDOWS = False   # system-wide, not per app

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._available: bool | None = None
        self._started: str | None = None     # scheduler we started (and must stop)
        self._last_try = float("-inf")
        self._want: tuple[str, str] | None = None

    def _check(self) -> bool:
        if self._available is None:
            self._available = scx.available()
        if not self._available:
            self._text = f"scx not installed ({scx.INSTALL_HINT})"
        return self._available

    def _target(self) -> tuple[str, str] | None:
        cfg = self.cfg()
        s, m = scx.normalize_sched(cfg["scheduler"]), scx.normalize_mode(cfg["scx_mode"])
        return (s, m) if s and m else None

    def start(self) -> None:
        super().start()
        self._available = None

    def release_all(self) -> None:
        try:
            if self._started is not None:
                ok, msg = scx.stop()
                if ok:
                    self._record(self._started, "none", "scheduler stopped")
                else:
                    self.log.warning("scheduler: scxctl stop failed: %s", msg)
                self._started = None
        finally:
            super().release_all()

    def reset(self) -> None:
        self._want = None
        self._last_try = float("-inf")

    def tick(self, snap: Snapshot) -> None:
        mode = self.sync_mode()
        self._suggestions = []
        if mode == "monitor":
            if self._check():
                self._text = "monitoring"
            return
        if not self._check():
            return
        target = self._target()
        if target is None:
            self._text = "invalid scheduler/mode in config"
            return
        if mode == "advise":
            if self._started is None:
                self.suggest("start", target[0], "info", f"Use the {target[0]} CPU scheduler",
                             f"Would start scx_{target[0]} ({target[1]} mode) via scx_loader for "
                             "smoother desktop response under load.",
                             {"sched": target[0], "mode": target[1]}, label="Start")
            self._text = "advise"
            return
        if target != self._want or self._started is None:
            now = self.ctx.now()
            if target != self._want or now - self._last_try >= RETRY_S:
                self._want, self._last_try = target, now
                self._ensure(*target)

    def _ensure(self, sched: str, mode: str) -> bool:
        state = scx.get()
        if state is None:
            self._text = "scx_loader not reachable"
            return False
        if state.running and self._started is None:
            self._text = f"{state.sched} already running (not managed)"
            return False
        if state.running and state.sched == sched and (state.mode or "auto") == mode:
            self._text = f"running {sched} ({mode})"
            return True
        ok, msg = (scx.switch if state.running else scx.start)(sched, mode)
        if not ok:
            self._text = f"scxctl failed: {msg}"[:200]
            return False
        prev = self._started or "none"
        self._started = sched
        self._record(prev, sched, f"sched_ext scheduler {sched} ({mode})")
        self._text = f"running {sched} ({mode})"
        return True

    def _record(self, old: str, new: str, reason: str) -> None:
        try:
            self.ctx.record_action(Action(module=self.name, target="sched_ext", file="scheduler",
                                          old=old, new=new, reason=reason, ts=self.ctx.now(),
                                          label="CPU scheduler"))
        except Exception:  # noqa: BLE001
            self.log.exception("scheduler: record_action failed")

    def status(self) -> dict[str, Any]:
        return {"active": self._started is not None, "text": self._text,
                "installed": bool(self._available)}

    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        if not self._check():
            return {"ok": False, "error": self._text}
        target = self._target()
        if target is None or (str(args.get("sched")), str(args.get("mode"))) != target:
            return {"ok": False, "error": "suggestion is out of date"}
        ok = self._ensure(*target)
        return {"ok": ok} if ok else {"ok": False, "error": self._text}


FEATURE = Scheduler
