"""Feature registry: name -> class (lazy import), lifecycle and fail-safe.

Features live in conductor.services.<name> / conductor.controllers.<name>. A module
may expose FEATURE = <class>; otherwise the Feature subclass whose .name matches is
used. A missing or broken module marks the feature "unavailable" - never fatal.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from typing import TYPE_CHECKING, Any

from conductor.features.base import Feature

if TYPE_CHECKING:
    from conductor.core.daemon import DaemonContext
    from conductor.model import Snapshot, Suggestion

log = logging.getLogger("conductor.registry")

SERVICES: tuple[str, ...] = ("recorder", "advisor", "exit_watch")
CONTROLLERS: tuple[str, ...] = ("focus_boost", "background_tamer", "thermal_guard", "memory_guard", "scheduler")
ALL: tuple[str, ...] = SERVICES + CONTROLLERS   # recorder first: it sets ctx.history
MAX_FAILURES = 3


def module_path(name: str) -> str:
    if name in SERVICES:
        return f"conductor.services.{name}"
    if name in CONTROLLERS:
        return f"conductor.controllers.{name}"
    raise KeyError(name)


def load_class(name: str) -> type[Feature]:
    """Import the feature class for name. Raises ImportError/LookupError on failure."""
    mod = importlib.import_module(module_path(name))
    cls = getattr(mod, "FEATURE", None)
    if inspect.isclass(cls) and issubclass(cls, Feature):
        return cls
    for obj in vars(mod).values():
        if (inspect.isclass(obj) and issubclass(obj, Feature) and obj is not Feature
                and obj.__module__ == mod.__name__ and getattr(obj, "name", None) == name):
            return obj
    raise LookupError(f"{mod.__name__} defines no Feature named {name!r}")


class Slot:
    """Runtime bookkeeping for one feature."""

    __slots__ = ("name", "cls", "instance", "running", "failures", "error", "unavailable")

    def __init__(self, name: str) -> None:
        self.name = name
        self.cls: type[Feature] | None = None
        self.instance: Feature | None = None
        self.running = False
        self.failures = 0
        self.error = ""          # last failure text (feature disabled by fail-safe if set)
        self.unavailable = ""    # import problem

    @property
    def governs(self) -> bool:
        return bool(self.cls is not None and self.cls.governs)


class Registry:
    def __init__(self, ctx: "DaemonContext", names: tuple[str, ...] = ALL) -> None:
        self.ctx = ctx
        self.slots: dict[str, Slot] = {n: Slot(n) for n in names}

    # ------------------------------------------------------------------ loading
    def _ensure_loaded(self, slot: Slot) -> bool:
        if slot.cls is not None:
            return True
        if slot.unavailable:
            return False
        try:
            slot.cls = load_class(slot.name)
        except Exception as e:  # noqa: BLE001 - any import problem => unavailable
            slot.unavailable = f"{type(e).__name__}: {e}"[:300]
            log.warning("feature %s unavailable: %s", slot.name, slot.unavailable)
            return False
        return True

    # ------------------------------------------------------------------ lifecycle
    def wanted(self, name: str) -> bool:
        cfg = self.ctx.config
        sec = cfg.get(name, {})
        return bool(cfg.get("enabled", True)) and isinstance(sec, dict) and bool(sec.get("enabled", False))

    def sync(self) -> None:
        """Start/stop features so that running == wanted (and not failed)."""
        for slot in self.slots.values():
            want = self.wanted(slot.name) and not slot.error
            if want and not slot.running:
                self._start(slot)
            elif not want and slot.running:
                self._stop(slot)

    def _start(self, slot: Slot) -> None:
        if not self._ensure_loaded(slot):
            return
        assert slot.cls is not None
        try:
            slot.instance = slot.cls(self.ctx)
            slot.instance.start()
            slot.running = True
            slot.failures = 0
            log.info("feature %s started", slot.name)
        except Exception as e:  # noqa: BLE001
            log.exception("feature %s failed to start", slot.name)
            slot.error = f"start failed: {type(e).__name__}: {e}"[:300]
            self._stop(slot)

    def _stop(self, slot: Slot) -> None:
        inst = slot.instance
        slot.running = False
        slot.instance = None
        if inst is not None:
            try:
                inst.stop()
            except Exception:  # noqa: BLE001
                log.exception("feature %s failed to stop cleanly", slot.name)
        if slot.governs or slot.cls is None:
            # Backstop: whatever stop() did, no action may outlive its feature.
            self.ctx.ledger.revert_module(slot.name)
        if slot.name == "recorder":
            self.ctx.history = None
        log.info("feature %s stopped", slot.name)

    def restart_governing(self) -> None:
        """Mode changed: restart governing features so they drop/revert their actions."""
        for slot in self.slots.values():
            if slot.running and slot.governs:
                self._stop(slot)
                self._start(slot)

    def stop_all(self) -> None:
        for slot in reversed(list(self.slots.values())):
            if slot.running:
                self._stop(slot)

    def reset_failure(self, name: str) -> None:
        slot = self.slots.get(name)
        if slot is not None:
            slot.error = ""
            slot.failures = 0

    def reset_all_failures(self) -> None:
        """Clear fail-safe and import errors (SIGHUP): unavailable modules are retried."""
        for slot in self.slots.values():
            slot.error = ""
            slot.failures = 0
            if slot.unavailable:
                slot.unavailable = ""
                slot.cls = None

    # ------------------------------------------------------------------ per tick
    def tick(self, snap: "Snapshot", only: frozenset[str] | None = None) -> None:
        """Tick running features (all, or just the names in *only*)."""
        mode = self.ctx.mode
        for slot in list(self.slots.values()):
            inst = slot.instance
            if not slot.running or inst is None or (only is not None and slot.name not in only):
                continue
            if slot.governs and mode == "monitor":
                continue  # governing features do nothing in monitor mode
            try:
                inst.tick(snap)
                slot.failures = 0
            except Exception as e:  # noqa: BLE001 - fail-safe
                slot.failures += 1
                log.exception("feature %s tick failed (%d/%d)", slot.name, slot.failures, MAX_FAILURES)
                if slot.failures >= MAX_FAILURES:
                    slot.error = f"disabled after {MAX_FAILURES} errors: {type(e).__name__}: {e}"[:300]
                    self._stop(slot)
                    self.ctx.notify("Conductor: feature disabled",
                                    f"{slot.name} failed repeatedly and was turned off; its changes were reverted.",
                                    "normal")

    def wants_fast(self) -> bool:
        """Does a running governing feature watch something that needs quick follow-up
        samples (e.g. background_tamer timing a new hog)? Never in monitor mode."""
        if self.ctx.mode == "monitor":
            return False
        for slot in self.slots.values():
            inst = slot.instance
            fn = getattr(inst, "wants_fast", None) if slot.running and slot.governs else None
            if not callable(fn):
                continue
            try:
                if fn():
                    return True
            except Exception:  # noqa: BLE001 - a hint only; never break the loop
                log.exception("feature %s wants_fast failed", slot.name)
        return False

    def focus(self, snap: "Snapshot") -> None:
        """Focus changed between ticks: let governing features release the focused app."""
        if self.ctx.mode == "monitor":
            return
        for slot in list(self.slots.values()):
            inst = slot.instance
            if not slot.running or inst is None or not slot.governs:
                continue
            fn = getattr(inst, "on_focus", None)
            if not callable(fn):
                continue
            try:
                fn(snap)
            except Exception:  # noqa: BLE001 - never let one feature break the others
                log.exception("feature %s on_focus failed", slot.name)

    # ------------------------------------------------------------------ queries
    def statuses(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for slot in self.slots.values():
            st: dict[str, Any] = {}
            if slot.running and slot.instance is not None:
                try:
                    st = dict(slot.instance.status() or {})
                except Exception:  # noqa: BLE001
                    log.exception("feature %s status failed", slot.name)
            text = str(st.get("text", ""))
            if slot.unavailable:
                text = "unavailable: " + slot.unavailable
            elif slot.error:
                text = slot.error
            st.update({
                "enabled": self.wanted(slot.name),
                "running": slot.running,
                "active": bool(st.get("active", False)) and slot.running,
                "text": text[:300],
                "available": not slot.unavailable,
                "governs": slot.governs,
            })
            out[slot.name] = st
        return out

    def suggestions(self) -> list["Suggestion"]:
        out: list[Suggestion] = []
        for slot in self.slots.values():
            if not slot.running or slot.instance is None:
                continue
            if slot.governs and self.ctx.mode != "advise":
                continue  # "would do" suggestions only make sense in advise mode
            try:
                out.extend(slot.instance.suggestions() or [])
            except Exception:  # noqa: BLE001
                log.exception("feature %s suggestions failed", slot.name)
        return out[:100]

    def handle(self, name: str, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        slot = self.slots.get(name)
        if slot is None or not slot.running or slot.instance is None:
            return None
        return slot.instance.handle(cmd, args)

    def instance(self, name: str) -> Feature | None:
        slot = self.slots.get(name)
        return slot.instance if slot is not None and slot.running else None
