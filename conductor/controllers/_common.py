"""Shared policy helpers for governing features (not a controller itself).

- GoverningFeature: base class with mode tracking, ledger-backed apply/release,
  "advise" suggestion plumbing and the apply-command dispatch.
- SnapIndex: per-snapshot derived indexes (process tree, unit cgroups, focused and
  windowed cgroup sets), built once per snapshot and shared by all controllers.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from conductor import paths
from conductor.features.base import Feature
from conductor.model import Action, CgroupInfo, ProcInfo, Snapshot, Suggestion
from conductor.tools import cgroupfs, procfs

if TYPE_CHECKING:
    from conductor.core.daemon import DaemonContext

UNIT_SUFFIXES = (".scope", ".service")
# Interactive shells. A job a shell starts in a cgroup of its own (systemd-run --scope,
# uwsm app, a 'just' recipe using run-*.scope ...) was deliberately moved out of the
# terminal: it is not part of the focused/windowed app.
SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "nu", "elvish", "xonsh", "login"})
ISOLATED_PREFIX = "conductor-isolated-"
MAX_SUGGESTIONS = 10
SURFACE_INPUT_S = 60.0       # pty input newer than this marks a Ghostty surface as focused
FAILED_APPLY_TTL = 120.0     # do not retry a failed write to the same (cgroup, file) sooner
MAX_FAILED_APPLY = 256
MB = 1024 * 1024


def is_under(path: str, root: str) -> bool:
    """Component-wise: path == root or path is below root."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def section(config: dict[str, Any], name: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """Config section merged over defaults; values coerced to the default's type."""
    raw = config.get(name) if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    for key, default in defaults.items():
        val = raw.get(key, default)
        try:
            if isinstance(default, bool):
                val = bool(val)
            elif isinstance(default, (int, float)):
                val = type(default)(val)
            elif isinstance(default, list):
                val = [str(v) for v in val] if isinstance(val, (list, tuple)) else list(default)
            elif isinstance(default, str):
                val = str(val)
        except (TypeError, ValueError):
            val = default
        out[key] = val
    return out


# ------------------------------------------------------------------------------------
class SnapIndex:
    """Derived, read-only views over one Snapshot (O(procs + cgroups) to build)."""

    __slots__ = ("snap", "by_pid", "children", "units", "unit_of", "focused_pid",
                 "focused_pids", "focused_cgroups", "window_pids", "windowed_cgroups", "roots",
                 "windows_fresh", "window_counts", "surface_cgroups", "focused_surface")

    def __init__(self, snap: Snapshot, window_pids: Iterable[int] = (),
                 focused_pid: int | None = None, windows_fresh: bool = True,
                 window_counts: Mapping[int, int] | None = None,
                 surface_atime: Callable[[int], float | None] | None = None,
                 now: float | None = None) -> None:
        self.snap = snap
        # pid -> number of mapped windows (Ghostty and other single-process apps own
        # several windows under one pid). Unknown pids count as one window.
        self.window_counts: dict[int, int] = dict(window_counts or {})
        # False when Hyprland focus/window data is missing or stale: every app would
        # look windowless and unfocused, so no NEW restrictive action may start.
        self.windows_fresh = windows_fresh
        self.roots = tuple(paths.manageable_roots_rel())
        self.by_pid: dict[int, ProcInfo] = {p.pid: p for p in snap.procs}
        self.children: dict[int, list[int]] = {}
        for p in snap.procs:
            if p.ppid != p.pid:
                self.children.setdefault(p.ppid, []).append(p.pid)
        self.unit_of: dict[str, str] = {}
        units: set[str] = set()
        for path in snap.cgroups:
            u = self._unit_for(path)
            if u is not None:
                self.unit_of[path] = u
                units.add(u)
        self.units = frozenset(units)
        self.focused_pid = focused_pid if focused_pid is not None else snap.focused_pid
        self.focused_pids = self.app_tree(self.focused_pid) if self.focused_pid else frozenset()
        # Multi-window terminal focused: the surface whose terminal had the most recent
        # input (pty atime) is the one the user is typing in, if that is unambiguous.
        self.focused_surface: int | None = None
        if surface_atime is not None and self.focused_pid and self.ambiguous(self.focused_pid):
            self.focused_surface = self.recent_surface(self.focused_pid, surface_atime, now)
            if self.focused_surface is not None:
                self.focused_pids = self.focused_pids | self.app_tree(self.focused_surface)
        # Subtrees Conductor deliberately isolated are not part of the focused app.
        fcg = {self.by_pid[p].cgroup for p in self.focused_pids if p in self.by_pid
               and (p == self.focused_pid or not self._is_isolated(self.by_pid[p].cgroup))}
        self.focused_cgroups = self._with_ancestors(
            fcg | {c.path for c in snap.cgroups.values() if c.focused})
        wp = set(window_pids)
        self.window_pids = frozenset(wp)
        tree: set[int] = set()
        for pid in wp:
            if pid not in tree:
                tree |= self.app_tree(pid)
        self.windowed_cgroups = self._with_ancestors(
            {self.by_pid[p].cgroup for p in tree if p in self.by_pid
             and not self._is_isolated(self.by_pid[p].cgroup)}
            | {c.path for c in snap.cgroups.values() if c.has_window})
        # Per-window sessions of a multi-window app (Ghostty surfaces) that cannot be
        # attributed to a window: neither focused nor windowed (see app_tree()).
        surf: set[str] = set()
        for pid in wp | ({self.focused_pid} if self.focused_pid else set()):
            if self.ambiguous(pid):
                for c in self.surface_children(pid):
                    surf |= {self.by_pid[q].cgroup for q in self.app_tree(c) if q in self.by_pid}
        self.surface_cgroups = frozenset(surf - self.windowed_cgroups - self.focused_cgroups)

    @staticmethod
    def _is_isolated(path: str) -> bool:
        return ("/" + ISOLATED_PREFIX) in path

    def root_of(self, path: str) -> str | None:
        for r in self.roots:
            if path != r and is_under(path, r):
                return r
        return None

    def _unit_for(self, path: str) -> str | None:
        """Top-most .scope/.service cgroup containing path, below a manageable root."""
        root = self.root_of(path)
        if root is None:
            return None
        cur = root
        for part in path[len(root):].strip("/").split("/"):
            cur = cur + "/" + part
            if part.endswith(UNIT_SUFFIXES):
                return cur
        return None

    def _with_ancestors(self, cgroups: Iterable[str]) -> frozenset[str]:
        out: set[str] = set()
        for c in cgroups:
            root = self.root_of(c)
            while root is not None and c and c != root and c not in out:
                out.add(c)
                c = c.rsplit("/", 1)[0]
        return frozenset(out)

    def subtree(self, pid: int | None) -> frozenset[int]:
        """pid and all its descendants present in the snapshot (iterative, cycle-safe)."""
        if not pid:
            return frozenset()
        seen = {pid}
        stack = [pid]
        while stack:
            for c in self.children.get(stack.pop(), ()):
                if c not in seen:
                    seen.add(c)
                    stack.append(c)
        return frozenset(seen)

    def surface_children(self, pid: int | None) -> list[int]:
        """Children of pid that start a per-window session in a cgroup of their own:
        a shell whose cgroup differs from pid's. Ghostty runs every window and tab in one
        process and starts each surface's shell in app-ghostty-surface-transient-<pid>.scope.
        Brave's renderers (not shells) are never surface children."""
        parent = self.by_pid.get(pid) if pid else None
        if parent is None:
            return []
        out = []
        for c in self.children.get(pid, ()):
            child = self.by_pid.get(c)
            if child is not None and child.comm in SHELLS and child.cgroup != parent.cgroup:
                out.append(c)
        return out

    def recent_surface(self, pid: int, atime: Callable[[int], float | None],
                       now: float | None = None) -> int | None:
        """The surface child of pid whose terminal saw input most recently, within
        SURFACE_INPUT_S; None when no surface qualifies or the newest two tie.

        The kernel stamps a pty's atime when its reader consumes input (8 s
        granularity, the same signal 'w' shows as IDLE). A focus switch can stamp
        two terminals at once (focus-in/focus-out reports), which is a tie: then
        nothing is attributed until the user types again."""
        now = time.time() if now is None else now
        seen: list[tuple[float, int]] = []
        for c in self.surface_children(pid):
            try:
                a = atime(c)
            except Exception:  # noqa: BLE001 - unreadable pty: no evidence
                a = None
            if a is not None and 0 <= now - a <= SURFACE_INPUT_S:
                seen.append((a, c))
        if not seen:
            return None
        seen.sort(reverse=True)
        if len(seen) > 1 and seen[0][0] == seen[1][0]:
            return None
        return seen[0][1]

    def ambiguous(self, pid: int | None) -> bool:
        """Does pid serve several windows or surfaces? Then knowing that pid is focused
        does not say WHICH surface is: Hyprland reports one pid for all Ghostty windows."""
        if not pid:
            return False
        if self.window_counts.get(pid, 1) > 1:
            return True
        return len({self.by_pid[c].cgroup for c in self.surface_children(pid)}) > 1

    def app_tree(self, pid: int | None) -> frozenset[int]:
        """pid and the descendants that belong to its app.

        Like subtree(), but once the walk has passed through a shell, a child in a
        different cgroup than its parent is left out with its own subtree: that is a
        job launched from a terminal into its own scope, not part of the window.
        Without a shell in between (e.g. Brave's renderers, which stay in the launch
        scope while the main process moves itself), children are followed anywhere.

        A multi-window/multi-surface app (ambiguous()) keeps only its own process
        tree: its per-surface sessions (surface_children()) are left out, because the
        focused pid cannot tell which surface the user is looking at.
        """
        if not pid:
            return frozenset()
        by_pid = self.by_pid
        skip = frozenset(self.surface_children(pid)) if self.ambiguous(pid) else frozenset()
        seen = {pid}
        stack = [(pid, False)]
        while stack:
            cur, crossed = stack.pop()
            parent = by_pid.get(cur)
            crossed_c = crossed or (parent is not None and parent.comm in SHELLS)
            for c in self.children.get(cur, ()):
                if c in seen or (cur == pid and c in skip):
                    continue
                child = by_pid.get(c)
                if crossed_c and parent is not None and child is not None and child.cgroup != parent.cgroup:
                    continue
                seen.add(c)
                stack.append((c, crossed_c))
        return frozenset(seen)

    def procs_in(self, path: str) -> list[ProcInfo]:
        info = self.snap.cgroups.get(path)
        if info is None:
            return []
        return [self.by_pid[p] for p in info.pids if p in self.by_pid]

    def label(self, path: str) -> str:
        """Human label: busiest process label/comm in the cgroup, else its name."""
        procs = self.procs_in(path)
        name = path.rsplit("/", 1)[-1]
        if not procs:
            return name
        top = max(procs, key=lambda p: (p.cpu_pct, p.rss_kb))
        return (top.label or top.comm or name)[:120]


_index_key: tuple[int, float, int | None, int, int, bool] | None = None
_index_val: SnapIndex | None = None


def windows_fresh(ctx: Any) -> bool:
    """Is the focus/window data current? No watcher (TTY start, private daemon, missing
    HYPRLAND_INSTANCE_SIGNATURE) or a disconnected/failed one means no."""
    hypr = getattr(ctx, "hypr", None)
    if hypr is None:
        return False
    fn = getattr(hypr, "fresh", None)
    if not callable(fn):
        return True     # an adapter without a freshness signal
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 - when unsure, treat as stale
        return False


def index_for(ctx: "DaemonContext", snap: Snapshot) -> SnapIndex:
    """SnapIndex for snap; one-entry cache so all controllers share one build per tick."""
    global _index_key, _index_val
    fresh = windows_fresh(ctx)
    hypr = getattr(ctx, "hypr", None)
    wpids: frozenset[int] = frozenset()
    counts: dict[int, int] = {}
    focused = snap.focused_pid
    if hypr is not None:
        try:
            wpids = hypr.window_pids()
            if focused is None:
                focused = hypr.focused_pid()
            fn = getattr(hypr, "window_counts", None)
            if callable(fn):
                counts = dict(fn() or {})
        except Exception:  # noqa: BLE001 - watcher trouble must not break governing
            wpids = frozenset()
    key = (id(snap), snap.ts, focused, hash(wpids), hash(frozenset(counts.items())), fresh)
    if _index_key == key and _index_val is not None and _index_val.snap is snap:
        return _index_val
    idx = SnapIndex(snap, wpids, focused, fresh, counts, procfs.tty_atime)
    _index_key, _index_val = key, idx
    return idx


# ------------------------------------------------------------------------------------
class GoverningFeature(Feature):
    """Base for controllers: mode handling, ledger plumbing, advise suggestions."""

    governs = True
    DEFAULTS: dict[str, Any] = {}
    # Restrictive features (demote/squeeze/freeze/cap) need current focus/window data:
    # without it they only keep or revert what they already hold.
    NEEDS_WINDOWS = True
    # May this feature restrict a WHOLE per-surface scope of a multi-window terminal
    # (SnapIndex.surface_cgroups)? No: it may be the tab the user is typing in (with
    # Claude Code, an editor or a shell in it). Heavy child jobs inside it are still
    # isolated and demoted by background_tamer; the shell/claude/terminal never are.
    SURFACES_ELIGIBLE = False
    PAUSED_TEXT = "paused: no current window/focus data from Hyprland"

    def __init__(self, ctx: "DaemonContext") -> None:
        super().__init__(ctx)
        self._mode: str | None = None
        self._suggestions: list[Suggestion] = []
        self._failed_apply: dict[tuple[str, str], float] = {}   # negative cache (see apply_change)
        self._text = ""

    # ---- config / mode ------------------------------------------------------------------
    @property
    def log(self) -> logging.Logger:
        return getattr(self.ctx, "log", None) or logging.getLogger("conductor." + self.name)

    def cfg(self) -> dict[str, Any]:
        return section(getattr(self.ctx, "config", {}) or {}, self.name, self.DEFAULTS)

    def mode(self) -> str:
        return str(getattr(self.ctx, "mode", "monitor"))

    def sync_mode(self) -> str:
        """Revert everything on any mode change (rule: auto-revert leaving 'active')."""
        mode = self.mode()
        if self._mode is not None and mode != self._mode:
            self.release_all()
        self._mode = mode
        return mode

    def start(self) -> None:
        self._mode = self.mode()

    def stop(self) -> None:
        self.release_all()

    def release_all(self) -> None:
        """Revert all of this module's ledger entries and forget internal state."""
        try:
            self.ctx.ledger.revert_module(self.name)
        finally:
            self._failed_apply.clear()
            self._suggestions = []
            self.reset()

    def reset(self) -> None:
        """Subclasses drop their hysteresis/tracking state here."""

    # ---- ledger plumbing ----------------------------------------------------------------
    def can_act(self, idx: SnapIndex) -> bool:
        """May this feature START a new action now? (releasing is always allowed)"""
        return idx.windows_fresh or not self.NEEDS_WINDOWS

    def apply_change(self, target: str, file: str, value: str, reason: str, label: str = "") -> bool:
        key = (target, file)
        now = self.ctx.now()
        until = self._failed_apply.get(key)
        if until is not None:
            if now < until:
                return False   # failed recently (file missing, EACCES...): do not retry every tick
            del self._failed_apply[key]
        action = Action(module=self.name, target=target, file=file, old="", new=value,
                        reason=reason[:300], ts=now, label=label[:120])
        if not self.ctx.ledger.apply(action):
            if len(self._failed_apply) >= MAX_FAILED_APPLY:
                self._failed_apply.pop(next(iter(self._failed_apply)))
            self._failed_apply[key] = now + FAILED_APPLY_TTL
            return False
        try:
            self.ctx.record_action(action)
        except Exception:  # noqa: BLE001 - recording must never undo safety logic
            self.log.exception("%s: record_action failed", self.name)
        return True

    def release(self, target: str, file: str) -> None:
        """Drop only THIS module's hold on (target, file) (Ledger.release, SPEC 6 owner stack)."""
        self.ctx.ledger.release(target, file, self.name)

    def on_focus(self, snap: Snapshot) -> None:
        """Focus changed between ticks: drop holds on cgroups that are focused NOW.

        Without this a frozen/capped/squeezed/demoted app the user just clicked would
        stay restricted until the next full tick (up to interval_idle seconds).
        """
        if self.mode() == "monitor":
            return
        idx = index_for(self.ctx, snap)
        if idx.focused_cgroups:
            self.release_focused(idx)

    def release_focused(self, idx: SnapIndex) -> None:
        """Subclasses release their holds on idx.focused_cgroups and forget them."""

    def held(self) -> list[Action]:
        """This module's effective (top-of-stack) actions."""
        return [a for a in self.ctx.ledger.active() if a.module == self.name]

    # ---- protection ---------------------------------------------------------------------
    def eligible(self, idx: SnapIndex, path: str, *, allow_windowed: bool = False) -> bool:
        """Never: outside manageable roots, focused, windowed, protected, own cgroup."""
        if idx.root_of(path) is None or path in idx.focused_cgroups:
            return False
        if not allow_windowed and path in idx.windowed_cgroups:
            return False
        if not self.SURFACES_ELIGIBLE and path in idx.surface_cgroups:
            return False
        try:
            return not self.ctx.is_protected(path, idx.snap.procs)
        except Exception:  # noqa: BLE001 - when unsure, treat as protected
            return False

    # ---- advise -------------------------------------------------------------------------
    def suggest(self, kind: str, target: str, severity: str, title: str, body: str,
                args: dict[str, Any], label: str = "Apply") -> None:
        if len(self._suggestions) >= MAX_SUGGESTIONS:
            return
        self._suggestions.append(Suggestion(
            id=f"{self.name}:{kind}:{target}", severity=severity, title=title[:160],
            body=body[:500], action={"cmd": f"{self.name}.apply", "args": args, "label": label},
            module=self.name))

    def suggestions(self) -> list[Suggestion]:
        return list(self._suggestions)

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if cmd != "apply":
            return None
        if self.mode() not in ("advise", "active"):
            return {"ok": False, "error": "not available in monitor mode"}
        snap = getattr(self.ctx, "last_snapshot", None)
        if snap is None:
            return {"ok": False, "error": "no snapshot yet"}
        if not isinstance(args, dict):
            return {"ok": False, "error": "bad arguments"}
        idx = index_for(self.ctx, snap)
        if not self.can_act(idx):
            return {"ok": False, "error": "no current window/focus data from Hyprland; not changing anything"}
        try:
            return self.apply_suggestion(idx, args)
        except (KeyError, TypeError, ValueError) as e:
            return {"ok": False, "error": f"bad arguments: {e}"[:200]}

    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "error": "nothing to apply"}

    # ---- UI -----------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        held = self.held()
        return {"active": bool(held), "text": self._text, "holding": len(held)}


def cgroup(snap: Snapshot, path: str) -> CgroupInfo | None:
    return snap.cgroups.get(path)


def short(path: str) -> str:
    return path.rsplit("/", 1)[-1]
