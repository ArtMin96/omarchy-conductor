"""Feature base class (SPEC section 4). Services and controllers subclass this."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # avoid import cycles at runtime
    from conductor.core.daemon import DaemonContext
    from conductor.model import Snapshot, Suggestion


class Feature:
    """A pluggable daemon feature.

    governs=True marks a controller: it may only change the system when
    ctx.mode == "active", must emit "would do" Suggestions in "advise" mode and do
    nothing in "monitor". stop() of a governing feature MUST revert all its actions
    via ctx.ledger.revert_module(self.name) (the registry also does it as a backstop).
    """

    name: str = "base"
    governs: bool = False

    def __init__(self, ctx: "DaemonContext") -> None:
        self.ctx = ctx

    def start(self) -> None:
        """Called when the feature becomes enabled."""

    def stop(self) -> None:
        """Called when disabled, on master off and on daemon shutdown."""

    def tick(self, snap: "Snapshot") -> None:
        """Called once per sample."""

    def status(self) -> dict[str, Any]:
        """UI status: {"active": bool, "text": str, ...}."""
        return {}

    def suggestions(self) -> list["Suggestion"]:
        return []

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Feature-specific IPC command "<name>.<cmd>"; None => unknown command."""
        return None


# The SPEC text calls this "Module"; both names refer to the same class.
Module = Feature
