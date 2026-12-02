"""background_tamer: demote sustained windowless CPU hogs; isolate heavy subtrees (SPEC 10).

1. A unit cgroup (.scope/.service) under app.slice/background.slice that has no window,
   is not focused/protected and uses >= cpu_threshold in at least HOT_NEED of the last
   HOT_WINDOW samples (the latest one included) covering >= sustain_s gets
   cpu.weight=weight (or cpu.idle=1). Reverted after cpu < threshold/2 for calm_s.
   While a hog is being watched, wants_fast() asks the daemon for the busy sampling
   interval, so with the defaults (2 s, 3 of 4, 6 s) a new hog is demoted ~6-9 s
   after it starts instead of ~15-18 s.
2. isolate_from_windowed: a heavy JOB inside a windowed, focused or terminal surface
   scope (a build, test runner or dev server started from a terminal or Claude Code) is
   moved into a new scope (tools.cgroupfs.isolate_pids) and that scope is demoted.
   A job is a process subtree whose root's parent is a shell, terminal, coding agent or
   editor (JOB_PARENTS). Never isolated: a subtree holding a window, the focused process,
   a protected or never-touch process, a browser/Electron helper (--type=renderer,
   gpu-process, utility, zygote, ...), or anything whose ancestor chain reaches a
   windowed or focused app's main process other than a terminal; nothing in a protected
   unit or cgroup ([protect] units, cgroup_globs, comms, user_patterns, own cgroup).
   Isolated scopes go to app.slice/app-conductor.slice (ISOLATE_SLICE): background.slice
   has no cpu controller delegated on the target machine. isolate_pids creates the
   scope with CPUWeight=100 so systemd delegates cpu to it, and the scope itself is
   demoted; if it still lacks cpu.weight, the shared slice is demoted instead.
   The move is reversible: each moved pid's original cgroup is recorded in the ledger
   (Ledger.record_move, with its starttime). When the job is calm for calm_s, becomes
   protected/focused/windowed, or on feature disable, mode change, 'off', 'revert' and
   daemon stop (and crash recovery), the processes are written back to their original
   cgroup and systemd collects the empty scope (SPEC 6).
"""

from __future__ import annotations

import fnmatch
import os
from typing import Any

from conductor.controllers._common import (
    SHELLS, GoverningFeature, SnapIndex, index_for, short,
)
from conductor.model import Action, ProcInfo, Snapshot
from conductor.tools import cgroupfs, procfs

# Processes that anchor an interactive session: never moved, and their direct
# children are the natural subtree roots.
INTERACTIVE = frozenset({
    "claude", "ghostty", "kitty", "alacritty", "foot", "wezterm", "wezterm-gui", "konsole",
    "gnome-terminal-", "xterm", "tmux", "tmux: server", "tmux: client", "zellij", "screen",
    "ssh", "sshd", "sudo", "doas", "su", "nvim", "vim", "vi", "nano", "hx", "helix",
    "emacs", "micro", "kak", "codex", "crush", "aider", "opencode", "conductor",
})
# A job's root must be a direct child of one of these: something the user or an agent
# types commands into. (comm is at most 15 chars: "gnome-terminal-".)
TERMINALS = frozenset({
    "ghostty", "kitty", "alacritty", "foot", "wezterm", "wezterm-gui", "konsole",
    "gnome-terminal-", "xterm", "tmux", "tmux: server", "zellij", "screen",
})
AGENTS = frozenset({"claude", "codex", "crush", "aider", "opencode"})
EDITORS = frozenset({"nvim", "vim", "vi", "nano", "hx", "helix", "emacs", "micro", "kak"})
JOB_PARENTS = SHELLS | TERMINALS | AGENTS | EDITORS
# Chromium/Electron helper processes (renderers, GPU, utility, zygote ...): never moved.
HELPER_TYPES = frozenset({"renderer", "gpu-process", "utility", "zygote", "broker",
                          "crashpad-handler", "ppapi", "nacl-loader"})
ISOLATE_SLICE = "app-conductor.slice"
PENDING_TTL = 30.0          # seconds to wait for a new isolated scope to appear
FAIL_BACKOFF = 300.0        # do not retry a failed isolation of the same subtree for 5 min
MAX_TRACKED = 256
HOT_NEED = 3                # hot samples needed ...
HOT_WINDOW = 4              # ... among the most recent this many (one dip is tolerated)
MAX_SAMPLE_SPAN = 10.0      # a sample stands for at most this many seconds of CPU time


def _norm_comm(comm: str) -> str:
    return comm.lower()


class BackgroundTamer(GoverningFeature):
    name = "background_tamer"
    DEFAULTS: dict[str, Any] = {
        "enabled": True, "cpu_threshold": 120.0, "sustain_s": 6.0, "calm_s": 45.0,
        "weight": 10, "use_cpu_idle": False, "isolate_from_windowed": True, "exclude": [],
    }

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.reset()

    def reset(self) -> None:
        self._hot: dict[str, list[tuple[float, float, bool]]] = {}   # unit -> recent (ts, span, hot)
        self._calm: dict[str, float] = {}              # demoted unit -> since (cpu < thr/2)
        self._demoted: dict[str, str] = {}             # unit -> file used
        self._sub_hot: dict[tuple[int, int], list[tuple[float, float, bool]]] = {}   # (pid, starttime) -> samples
        self._pending: dict[str, float] = {}           # isolated scope -> created at
        self._failed: dict[tuple[int, int], float] = {}    # (pid, starttime) -> failed at
        self._iso_calm: dict[str, float] = {}          # isolated scope -> calm since

    # ------------------------------------------------------------------- sustain rule
    @staticmethod
    def observe(store: dict[Any, list[tuple[float, float, bool]]], key: Any, now: float,
                span: float, hot: bool, sustain: float) -> float | None:
        """Record one sample for *key*; return the covered hot time in seconds once the
        rule holds (latest sample hot, >= HOT_NEED of the last HOT_WINDOW hot, covering
        >= sustain), else None. A sample's CPU% is measured over the preceding *span*
        seconds, so coverage starts one span before the first counted hot sample."""
        hist = store.get(key)
        if hist is None:
            if not hot:
                return None
            hist = store[key] = []
        hist.append((now, span, hot))
        del hist[:-HOT_WINDOW]
        hots = [h for h in hist if h[2]]
        if not hots:
            del store[key]
            return None
        need = HOT_NEED if sustain > 0 else 1
        if not hot or len(hots) < need:
            return None
        first_ts, first_span, _ = hots[0]
        covered = now - (first_ts - first_span)
        return covered if covered >= sustain else None

    def wants_fast(self) -> bool:
        """A possible hog is being watched: the daemon samples at the busy interval."""
        return bool(self._hot or self._sub_hot or self._pending)

    @staticmethod
    def _span(snap: Snapshot) -> float:
        iv = float(getattr(snap, "interval", 0.0) or 0.0)
        return min(MAX_SAMPLE_SPAN, iv) if iv > 0 else 0.0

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
        thr = max(1.0, float(cfg["cpu_threshold"]))
        self._maintain_isolated(idx, thr, float(cfg["calm_s"]), now)
        self._maintain_demoted(idx, thr, float(cfg["calm_s"]), now)
        if not cfg["isolate_from_windowed"]:
            for scope in self._moved_scopes():
                self._unisolate(scope, "isolation turned off")
        if not self.can_act(idx):
            # Fail closed: no new demotions/isolations without current window data.
            self._hot.clear()
            self._sub_hot.clear()
            n = len(self._demoted)
            self._text = self.PAUSED_TEXT + (f" (keeping {n})" if n else "")
            return
        self._scan_units(idx, cfg, thr, now, mode)
        if cfg["isolate_from_windowed"]:
            self._scan_subtrees(idx, cfg, thr, now, mode)
        else:
            self._sub_hot.clear()
        self._adopt_pending(idx, cfg, now)
        n = len(self._demoted)
        self._text = f"taming {n} cgroup(s)" if n else ("advise" if mode == "advise" else "idle")

    def release_focused(self, idx: SnapIndex) -> None:
        for path, file in list(self._demoted.items()):
            if path in idx.focused_cgroups:
                self.release(path, file)
                self._demoted.pop(path, None)
                self._calm.pop(path, None)
                self._hot.pop(path, None)
        for scope in self._moved_scopes():
            if scope in idx.focused_cgroups:
                self._unisolate(scope, "focused")

    # --------------------------------------------------------------- moved processes
    def _moved_scopes(self) -> list[str]:
        try:
            return [m["scope"] for m in self.ctx.ledger.moves(self.name)]
        except Exception:  # noqa: BLE001 - a ledger without move support
            return []

    def _unisolate(self, scope: str, reason: str) -> None:
        """Release our holds on an isolated scope and move its processes back."""
        for file in ("cpu.weight", "cpu.idle"):
            self.release(scope, file)
            self._demoted.pop(scope, None)
        self._calm.pop(scope, None)
        self._hot.pop(scope, None)
        self._iso_calm.pop(scope, None)
        self._pending.pop(scope, None)
        n = self.ctx.ledger.undo_move(scope)
        self.log.info("background_tamer: %s: moved %d process(es) back from %s", reason, n, short(scope))

    def _isolated_still_ok(self, idx: SnapIndex, scope: str, origins: tuple[str, ...] = ()) -> bool:
        """Still fine to keep isolated? No when focused, windowed or protected, and no
        when the job's ORIGINAL scope became protected (a unit, glob or never-touch
        pattern added for the terminal/app the job came from)."""
        info = idx.snap.cgroups.get(scope)
        if scope in idx.focused_cgroups:
            return False
        pids = set(info.pids) if info is not None else set()
        if pids & set(idx.window_pids) or (idx.focused_pid and idx.focused_pid in pids):
            return False
        try:
            if self.ctx.is_protected(scope, idx.snap.procs):
                return False
            return not any(self.ctx.is_protected(o, idx.snap.procs) for o in origins)
        except Exception:  # noqa: BLE001 - unsure => move it back
            return False

    def _move_origins(self) -> dict[str, tuple[str, ...]]:
        """Isolated scope -> the distinct original cgroups recorded for its processes."""
        try:
            moves = self.ctx.ledger.moves(self.name)
        except Exception:  # noqa: BLE001 - a ledger without move support
            return {}
        out: dict[str, tuple[str, ...]] = {}
        for m in moves:
            seen: list[str] = []
            for rec in m.get("pids", []):
                o = rec[2] if len(rec) > 2 else None
                if isinstance(o, str) and o not in seen:
                    seen.append(o)
            out[m["scope"]] = tuple(seen[:16])
        return out

    def _maintain_isolated(self, idx: SnapIndex, thr: float, calm_s: float, now: float) -> None:
        """Move a job back when it is calm for calm_s, or became protected, focused or
        windowed. A scope whose processes all exited is simply forgotten."""
        origins = self._move_origins()
        for scope in self._moved_scopes():
            if scope in self._pending:
                continue        # just created: the snapshot may not show it yet
            info = idx.snap.cgroups.get(scope)
            if info is None and not cgroupfs.exists(scope):
                self._unisolate(scope, "job ended")
                continue
            if not self._isolated_still_ok(idx, scope, origins.get(scope, ())):
                self._unisolate(scope, "now focused, windowed or protected")
                continue
            if info is not None and info.cpu_pct < thr / 2:
                since = self._iso_calm.setdefault(scope, now)
                if now - since >= calm_s:
                    self._unisolate(scope, "calm")
            else:
                self._iso_calm.pop(scope, None)
        live = set(self._moved_scopes())
        for scope in list(self._iso_calm):
            if scope not in live:
                del self._iso_calm[scope]

    def _maintain_demoted(self, idx: SnapIndex, thr: float, calm_s: float, now: float) -> None:
        moved = set(self._moved_scopes())
        for path, file in list(self._demoted.items()):
            if path in moved:
                continue        # an isolated scope: _maintain_isolated decides
            info = idx.snap.cgroups.get(path)
            reason = None
            if info is None and not cgroupfs.exists(path):
                reason = "gone"
            elif not self.eligible(idx, path):
                reason = "now focused, windowed or protected"
            elif info is not None and info.cpu_pct < thr / 2:
                since = self._calm.setdefault(path, now)
                if now - since >= calm_s:
                    reason = "calm"
            else:
                self._calm.pop(path, None)
            if reason:
                self.release(path, file)
                self._demoted.pop(path, None)
                self._calm.pop(path, None)
                self._hot.pop(path, None)

    def _excluded(self, idx: SnapIndex, path: str, patterns: list[str]) -> bool:
        if not patterns:
            return False
        names = [short(path)] + [p.comm for p in idx.procs_in(path)[:64]]
        return any(fnmatch.fnmatchcase(n, pat) for pat in patterns for n in names)

    def _scan_units(self, idx: SnapIndex, cfg: dict[str, Any], thr: float, now: float, mode: str) -> None:
        sustain = float(cfg["sustain_s"])
        span = self._span(idx.snap)
        for path in list(self._hot):
            if path not in idx.snap.cgroups:
                del self._hot[path]
        for path in self._unit_candidates(idx):
            info = idx.snap.cgroups.get(path)
            if info is None or path in self._demoted:
                continue
            if not self.eligible(idx, path) or self._excluded(idx, path, cfg["exclude"]):
                self._hot.pop(path, None)
                continue
            covered = self.observe(self._hot, path, now, span, info.cpu_pct >= thr, sustain)
            if covered is None:
                continue
            label = idx.label(path)
            if mode == "advise":
                self.suggest("demote", path, "warning", f"Background hog: {label}",
                             f"{short(path)} uses {info.cpu_pct:.0f}% CPU without a window. "
                             f"Would lower its CPU share so foreground apps stay responsive.",
                             {"kind": "demote", "target": path}, label="Lower priority")
            else:
                self._demote(path, cfg, f"{info.cpu_pct:.0f}% CPU for {covered:.0f}s, no window", label)

    @staticmethod
    def _in_iso_slice(path: str) -> bool:
        return ("/" + ISOLATE_SLICE + "/") in path or path.endswith("/" + ISOLATE_SLICE)

    def _unit_candidates(self, idx: SnapIndex) -> list[str]:
        """Units to watch; isolated scopes are represented by their shared slice."""
        out = [u for u in idx.units if not self._in_iso_slice(u)]
        for root in idx.roots:
            slice_path = root + "/" + ISOLATE_SLICE
            if slice_path in idx.snap.cgroups:
                out.append(slice_path)
        return out

    def _demote(self, path: str, cfg: dict[str, Any], reason: str, label: str) -> bool:
        if len(self._demoted) >= MAX_TRACKED:
            return False
        if cfg["use_cpu_idle"]:
            file, value = "cpu.idle", "1"
        else:
            file, value = "cpu.weight", str(max(1, min(10000, int(cfg["weight"]))))
            current = cgroupfs.read_int(path, file)
            if current is not None and current <= int(value):
                return False  # already at or below our weight: never raise it
        if self.apply_change(path, file, value, reason, label):
            self._demoted[path] = file
            self._hot.pop(path, None)
            return True
        return False

    # ------------------------------------------------------------------- isolation
    def subtree_candidates(self, idx: SnapIndex, unit: str, thr: float) -> list[tuple[ProcInfo, list[int], float]]:
        """Heavy movable JOBS in a windowed/terminal unit: [(root proc, pids, cpu)].

        A job's root is a direct child of a JOB_PARENTS process (shell, terminal, agent,
        editor). The whole subtree must be movable (see _movable_subtree)."""
        if idx.root_of(unit) is None or self._protected(idx, unit):
            return []
        procs = idx.procs_in(unit)
        if len(procs) < 2:
            return []
        in_unit = {p.pid: p for p in procs}
        prot = self._protected_comms()
        own = os.getpid()
        # Pids whose subtree holds a window, the focused process or ourselves: never moved.
        anchors = set(idx.window_pids) | {own}
        if idx.focused_pid:
            anchors.add(idx.focused_pid)
        pinned: set[int] = set()
        for a in anchors:
            p = idx.by_pid.get(a)
            hops = 0
            while p is not None and p.pid not in pinned and hops < 512:
                pinned.add(p.pid)
                p = idx.by_pid.get(p.ppid) if p.ppid != p.pid else None
                hops += 1

        def hard(p: ProcInfo) -> bool:
            c = _norm_comm(p.comm)
            return (p.pid in pinned or c in INTERACTIVE or p.comm in prot
                    or self._user_pinned(p) or self.is_helper(p))

        out: list[tuple[ProcInfo, list[int], float]] = []
        for p in procs:
            if hard(p) or _norm_comm(p.comm) in SHELLS:
                continue    # a shell is never a job root (its children are)
            parent = idx.by_pid.get(p.ppid)
            if parent is None or parent.pid == p.pid or _norm_comm(parent.comm) not in JOB_PARENTS:
                continue    # not a job: only a child of a shell/terminal/agent/editor qualifies
            if self._reaches_app(idx, p):
                continue
            sub = [q for q in idx.subtree(p.pid) if q in in_unit]
            if any(hard(in_unit[q]) for q in sub):
                continue
            if any(self._protected(idx, c) for c in {in_unit[q].cgroup for q in sub}):
                continue
            cpu = sum(in_unit[q].cpu_pct for q in sub)
            if cpu >= thr:
                out.append((p, sorted(sub), cpu))
        # Keep only top-most candidates (a nested candidate is part of an outer one).
        chosen = {p.pid for p, _, _ in out}
        result = []
        for p, sub, cpu in out:
            anc, hops = in_unit.get(p.ppid), 0
            nested = False
            while anc is not None and hops < 512:
                if anc.pid in chosen:
                    nested = True
                    break
                anc, hops = in_unit.get(anc.ppid), hops + 1
            if not nested:
                result.append((p, sub, cpu))
        return result

    @staticmethod
    def is_helper(p: ProcInfo) -> bool:
        """A Chromium/Electron helper (renderer, GPU, utility, zygote ...)."""
        for arg in (p.cmdline or [])[:64]:
            if isinstance(arg, str) and arg.startswith("--type="):
                return arg[7:] in HELPER_TYPES
        return False

    @staticmethod
    def _reaches_app(idx: SnapIndex, p: ProcInfo) -> bool:
        """Does p's ancestor chain reach a windowed or focused app's main process that is
        not a terminal? (a VS Code terminal, a browser's children, an Electron app)"""
        apps = set(idx.window_pids)
        if idx.focused_pid:
            apps.add(idx.focused_pid)
        cur, hops = idx.by_pid.get(p.ppid), 0
        while cur is not None and hops < 512:
            if cur.pid in apps and _norm_comm(cur.comm) not in TERMINALS:
                return True
            if cur.ppid == cur.pid:
                break
            cur, hops = idx.by_pid.get(cur.ppid), hops + 1
        return False

    def _protected(self, idx: SnapIndex, path: str) -> bool:
        try:
            return bool(self.ctx.is_protected(path, idx.snap.procs))
        except Exception:  # noqa: BLE001 - when unsure, treat as protected
            return True

    @staticmethod
    def _interactive_unit(idx: SnapIndex, unit: str) -> bool:
        """A scope that holds a window, the focused app or a terminal surface: never
        demoted as a whole; only heavy child subtrees inside it are isolated."""
        return unit in idx.windowed_cgroups or unit in idx.surface_cgroups or unit in idx.focused_cgroups

    def _user_pinned(self, p: ProcInfo) -> bool:
        prot = getattr(self.ctx, "protector", None)
        fn = getattr(prot, "proc_matches", None)
        try:
            return bool(fn(p)) if callable(fn) else False
        except Exception:  # noqa: BLE001 - unsure => treat as pinned
            return True

    def _protected_comms(self) -> frozenset[str]:
        prot = (getattr(self.ctx, "config", {}) or {}).get("protect", {})
        comms = prot.get("comms", []) if isinstance(prot, dict) else []
        return frozenset(str(c) for c in comms)

    def _scan_subtrees(self, idx: SnapIndex, cfg: dict[str, Any], thr: float, now: float, mode: str) -> None:
        sustain = float(cfg["sustain_s"])
        span = self._span(idx.snap)
        seen: set[tuple[int, int]] = set()
        for unit in idx.units:
            info = idx.snap.cgroups.get(unit)
            if info is None or info.cpu_pct < thr or not self._interactive_unit(idx, unit):
                continue
            if self._in_iso_slice(unit) or unit.rsplit("/", 1)[-1].startswith("conductor-isolated-"):
                continue
            if self._excluded(idx, unit, cfg["exclude"]) or self._protected(idx, unit):
                continue
            for root, sub, cpu in self.subtree_candidates(idx, unit, thr):
                key = (root.pid, root.starttime)
                seen.add(key)
                if now - self._failed.get(key, -FAIL_BACKOFF) < FAIL_BACKOFF:
                    continue
                if self._excluded_procs([idx.by_pid[q] for q in sub if q in idx.by_pid], cfg["exclude"]):
                    continue
                if self.observe(self._sub_hot, key, now, span, True, sustain) is None:
                    continue
                label = root.label or root.comm
                if mode == "advise":
                    self.suggest("isolate", f"{root.pid}-{root.starttime}", "warning",
                                 f"Heavy job in a window's scope: {label}",
                                 f"{label} (pid {root.pid}, {len(sub)} processes) uses {cpu:.0f}% CPU inside "
                                 f"{short(unit)}. Would move it to its own background scope ({ISOLATE_SLICE}) and lower its CPU share.",
                                 {"kind": "isolate", "unit": unit, "pid": root.pid,
                                  "starttime": root.starttime}, label="Move to background")
                else:
                    self._isolate(unit, root, sub, cpu, cfg, now, self._starttimes(idx, sub),
                                  self._cgroups(idx, sub))
        live = {(p.pid, p.starttime) for p in idx.snap.procs}
        for key in list(self._sub_hot):
            if key not in seen:
                if key in live:      # below threshold this sample: a dip, not the end
                    self.observe(self._sub_hot, key, now, span, False, sustain)
                else:
                    del self._sub_hot[key]
        for key in list(self._failed):
            if key not in live or now - self._failed[key] >= FAIL_BACKOFF:
                del self._failed[key]

    @staticmethod
    def _excluded_procs(procs: list[ProcInfo], patterns: list[str]) -> bool:
        return bool(patterns) and any(
            fnmatch.fnmatchcase(p.comm, pat) for pat in patterns for p in procs[:64])

    @staticmethod
    def _starttimes(idx: SnapIndex, sub: list[int]) -> dict[int, int]:
        return {q: idx.by_pid[q].starttime for q in sub if q in idx.by_pid}

    @staticmethod
    def _cgroups(idx: SnapIndex, sub: list[int]) -> dict[int, str]:
        return {q: idx.by_pid[q].cgroup for q in sub if q in idx.by_pid}

    @staticmethod
    def verify_pids(root: ProcInfo, sub: list[int], starttimes: dict[int, int]) -> list[int] | None:
        """Re-read /proc/<pid>/stat right before the move: the snapshot is up to one
        interval old (plus the user's click delay in advise mode), so a pid may have
        been reused by an unrelated process. Reused pids are dropped; a reused root
        aborts (None). Unreadable pids are left to systemd (it rejects dead ones)."""
        keep: list[int] = []
        for pid in sub:
            want = starttimes.get(pid)
            st = procfs.read_stat(pid)
            if st is not None and want is not None and st.starttime != want:
                if pid == root.pid:
                    return None
                continue
            keep.append(pid)
        return keep

    def _isolate(self, unit: str, root: ProcInfo, sub: list[int], cpu: float,
                 cfg: dict[str, Any], now: float, starttimes: dict[int, int] | None = None,
                 cgroups: dict[int, str] | None = None) -> bool:
        key = (root.pid, root.starttime)
        self._sub_hot.pop(key, None)
        if len(self._pending) >= 16:
            return False
        if starttimes is not None:
            checked = self.verify_pids(root, sub, starttimes)
            if not checked:
                self._failed[key] = now
                self.log.info("background_tamer: pid %d changed since the snapshot; not moving it", root.pid)
                return False
            sub = checked
        origins = self.origins(unit, sub, starttimes or {}, cgroups or {})
        if not any(o[0] == root.pid for o in origins):
            self._failed[key] = now
            self.log.info("background_tamer: pid %d left %s; not moving it", root.pid, short(unit))
            return False
        sub = [o[0] for o in origins]
        label = root.label or root.comm
        # Root first: its original cgroup is the default for processes forked later.
        origins.sort(key=lambda o: o[0] != root.pid)
        recorded: list[str] = []

        def write_ahead(path: str) -> bool:
            # Persist the move record (fsync) BEFORE systemd moves anything, so a stop
            # or crash from here on always finds it and moves the processes back.
            if self.ctx.ledger.record_move(self.name, path, origins, label, now):
                recorded.append(path)
                return True
            return False

        scope = self._isolate_call(sub, label, write_ahead)
        if scope is None:
            for path in recorded:          # systemd refused the scope: drop the record
                self.ctx.ledger.forget_move(path)
            self._failed[key] = now
            if recorded:
                self.log.warning("background_tamer: isolating pid %d failed", root.pid)
            else:
                self.log.warning("background_tamer: could not record the move of pid %d; not moving it", root.pid)
            return False
        if not recorded:
            # A backend that ignores before_start: record right after the move instead.
            if not self.ctx.ledger.record_move(self.name, scope, origins, label, now):
                self.log.warning("background_tamer: could not record the move into %s; moving back", short(scope))
                for pid, _start, origin in origins:
                    cgroupfs.move_pid(pid, origin)
                self._failed[key] = now
                return False
        confirm = getattr(self.ctx.ledger, "confirm_move", None)
        if callable(confirm) and not confirm(scope):
            self.log.info("background_tamer: %s not created yet; its record is kept until it appears", short(scope))
        try:
            self.ctx.record_action(Action(
                module=self.name, target=scope, file="isolate", old=unit, new=scope,
                reason=f"{cpu:.0f}% CPU inside a windowed scope; moved {len(sub)} processes",
                ts=now, label=label[:120]))
        except Exception:  # noqa: BLE001
            self.log.exception("background_tamer: record_action failed")
        self._pending[scope] = now
        self._try_demote_pending(scope, cfg, label)
        return True

    @staticmethod
    def origins(unit: str, sub: list[int], starttimes: dict[int, int],
                cgroups: dict[int, str] | None = None) -> list[tuple[int, int, str]]:
        """(pid, starttime, current cgroup) for each pid still inside *unit*, read from
        /proc right before the move; the cgroup is where the pid goes back to later.
        A pid whose cgroup cannot be read keeps the snapshot's view (starttimes)."""
        out: list[tuple[int, int, str]] = []
        for pid in sub:
            st = procfs.read_stat(pid)
            start = st.starttime if st is not None else starttimes.get(pid)
            cg = cgroupfs.cgroup_of(pid) if st is not None else ""
            if start is None:
                continue
            if not cg:
                cg = (cgroups or {}).get(pid) or unit
            if not (cg == unit or cg.startswith(unit + "/")):
                continue    # moved elsewhere since the snapshot: not ours to move
            out.append((pid, int(start), cg))
        return out

    def _isolate_call(self, pids: list[int], label: str, before_start: Any = None) -> str | None:
        """cgroupfs.isolate_pids into ISOLATE_SLICE; never falls back to another slice.
        *before_start(scope)* writes the ledger record ahead of the move."""
        return cgroupfs.isolate_pids(pids, label, slice=ISOLATE_SLICE, before_start=before_start)

    @staticmethod
    def demote_target(scope: str, file: str) -> str | None:
        """The scope itself if it exposes *file*, else its isolation slice parent."""
        if cgroupfs.read(scope, file) is not None:
            return scope
        parent = scope.rsplit("/", 1)[0]
        if parent.endswith("/" + ISOLATE_SLICE) and cgroupfs.read(parent, file) is not None:
            return parent
        return None

    def _try_demote_pending(self, scope: str, cfg: dict[str, Any], label: str) -> None:
        if not cgroupfs.exists(scope):
            return
        target = self.demote_target(scope, "cpu.idle" if cfg["use_cpu_idle"] else "cpu.weight")
        if target is None:
            return
        if target in self._demoted or self._demote(target, cfg, "isolated heavy subtree", label):
            self._pending.pop(scope, None)

    def _adopt_pending(self, idx: SnapIndex, cfg: dict[str, Any], now: float) -> None:
        for scope, created in list(self._pending.items()):
            if now - created > PENDING_TTL:
                # Moved but never demoted: the move alone does nothing useful. Undo it.
                del self._pending[scope]
                self._unisolate(scope, "could not demote the isolated scope")
            else:
                self._try_demote_pending(scope, cfg, idx.label(scope))

    # ---------------------------------------------------------------------- advise
    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        cfg = self.cfg()
        thr = max(1.0, float(cfg["cpu_threshold"]))
        kind = args.get("kind")
        if kind == "demote":
            target = str(args["target"])
            info = idx.snap.cgroups.get(target)
            if target not in idx.units or info is None:
                return {"ok": False, "error": "that cgroup no longer exists"}
            if target in self._demoted:
                return {"ok": True, "applied": 0}
            if not self.eligible(idx, target) or info.cpu_pct < thr / 2:
                return {"ok": False, "error": "no longer a background hog"}
            ok = self._demote(target, cfg, "user applied suggestion", idx.label(target))
            return {"ok": ok} if ok else {"ok": False, "error": "could not change the cgroup"}
        if kind == "isolate":
            unit, pid, start = str(args["unit"]), int(args["pid"]), int(args["starttime"])
            if unit not in idx.units or not self._interactive_unit(idx, unit):
                return {"ok": False, "error": "that scope is gone or no longer windowed"}
            if self._protected(idx, unit) or self._excluded(idx, unit, cfg["exclude"]):
                return {"ok": False, "error": "that scope is protected"}
            for root, sub, cpu in self.subtree_candidates(idx, unit, thr / 2):
                if root.pid == pid and root.starttime == start:
                    ok = self._isolate(unit, root, sub, cpu, cfg, self.ctx.now(), self._starttimes(idx, sub),
                                       self._cgroups(idx, sub))
                    return {"ok": ok} if ok else {"ok": False, "error": "could not move the processes"}
            return {"ok": False, "error": "process is gone or no longer eligible"}
        return {"ok": False, "error": "unknown action kind"}


FEATURE = BackgroundTamer
