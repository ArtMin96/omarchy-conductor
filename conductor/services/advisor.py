"""Advisor service: explains what is wasting CPU/memory and offers safe fixes (SPEC 10).

Read-only except for apply(), which runs one of a fixed allowlist of operations the
advisor itself attached to a suggestion it currently shows (stop a lerd-vite user
unit, switch the power profile to balanced). Nothing from IPC args or config is ever
turned into a command: an apply request only names a suggestion id.

Per-tick work is O(cgroups) bookkeeping; rules are evaluated every EVAL_EVERY_S and
history queries are rate-limited further. All state is bounded.
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Any

from conductor.features.base import Feature
from conductor.model import Snapshot, Suggestion
from conductor.observe.attribution import unit_rows
from conductor.observe.explain import SEP
from conductor.tools import procfs

EVAL_EVERY_S = 10.0
HISTORY_EVERY_S = 600.0       # cgroup peaks from history
INCIDENTS_EVERY_S = 60.0
SCX_EVERY_S = 3600.0
HOLD_S = 60.0                 # a raised suggestion stays at least this long (no flapping)
APPLY_COOLDOWN_S = 3600.0

VITE_RE = re.compile(r"^lerd-vite-[A-Za-z0-9_.@-]+\.service$")
VITE_IDLE_AGE_S = 2 * 3600.0
VITE_IDLE_CPU = 1.0           # % of one core, averaged over the observed window (<= 2 h)
VITE_MIN_OBS_S = 15 * 60.0
VITE_CHECKPOINT_S = 300.0
VITE_MANY = 4
AGENT_USAGE_CPU = 150.0
MEM_PEAK_BYTES = 6 << 30
SWAP_FRACTION = 0.5
RECURRING_N = 3
SHORT_LIVED_CPU = 100.0       # unexplained unit CPU (% of one core) worth a suggestion
SHORT_LIVED_HITS = 3          # ...in this many of the last 4 samples
MAX_UNITS = 64
MAX_PEAKS = 64
MAX_SUGGESTIONS = 40
POWER_TARGETS = frozenset({"balanced", "power-saver"})


class _UnitCpu:
    """Accumulated CPU seconds of one unit with 5-minute checkpoints (<= 2.5 h kept)."""
    __slots__ = ("cum", "points")

    def __init__(self, now: float) -> None:
        self.cum = 0.0
        self.points: deque[tuple[float, float]] = deque([(now, 0.0)], maxlen=31)

    def add(self, now: float, cpu_s: float) -> None:
        self.cum += cpu_s
        if now - self.points[-1][0] >= VITE_CHECKPOINT_S:
            self.points.append((now, self.cum))

    def avg_pct(self, now: float, window_s: float) -> tuple[float, float]:
        """(avg % of one core, observed seconds) over the last window_s."""
        start_ts, start_cum = self.points[0]
        for ts, cum in self.points:
            if now - ts <= window_s:
                start_ts, start_cum = ts, cum
                break
        obs = now - start_ts
        return ((self.cum - start_cum) / obs * 100.0 if obs > 0 else 0.0), obs


def _project(label: str, fallback: str) -> str:
    if SEP in label:
        return label.split(SEP, 1)[1].split(" (", 1)[0]
    return fallback


def _gb(n: float) -> str:
    return f"{n / (1 << 30):.1f} GB"


class Advisor(Feature):
    name = "advisor"
    governs = False

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._units: dict[str, _UnitCpu] = {}
        self._agent_hot: deque[bool] = deque(maxlen=4)
        self._short_hits: dict[str, deque[bool]] = {}          # unit path -> last 4 samples
        self._short_rows: dict[str, dict] = {}                  # unit path -> latest row
        self._throttle_hot: deque[bool] = deque(maxlen=4)
        self._peaks: dict[str, tuple[int, float, str]] = {}   # path -> (peak bytes, ts, label)
        self._suggestions: dict[str, Suggestion] = {}
        self._ops: dict[str, tuple[str, str]] = {}            # id -> allowlisted operation
        self._last_true: dict[str, float] = {}
        self._cooldown: dict[str, float] = {}
        self._recurring: list[tuple[str, str, int]] = []
        self._scx_missing = False
        self._last_eval = self._last_hist = self._last_inc = self._last_scx = 0.0
        self._clock = time.monotonic

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._check_scx(self._clock())

    def stop(self) -> None:
        for d in (self._units, self._peaks, self._suggestions, self._ops, self._last_true, self._cooldown,
                  self._short_hits, self._short_rows):
            d.clear()
        self._recurring = []

    def _check_scx(self, now: float) -> None:
        self._last_scx = now
        try:
            from conductor.tools import scx   # file checks only, no subprocess
            self._scx_missing = not scx.available()
        except Exception:
            self._scx_missing = False

    # ------------------------------------------------------------------ tick
    def tick(self, snap: Snapshot) -> None:
        now = self._clock()
        live: set[str] = set()
        for cg in snap.cgroups.values():
            if cg.pids and VITE_RE.match(cg.name):
                live.add(cg.path)
                u = self._units.get(cg.path)
                if u is None:
                    if len(self._units) >= MAX_UNITS:
                        continue
                    u = self._units[cg.path] = _UnitCpu(now)
                u.add(now, cg.cpu_pct / 100.0 * snap.interval)
        for gone in self._units.keys() - live:
            del self._units[gone]
        self._track_short_lived(snap)
        agent_cpu = sum(p.cpu_pct for p in snap.procs if p.label.startswith("Omarchy Agents"))
        self._agent_hot.append(agent_cpu > AGENT_USAGE_CPU)
        s = snap.system
        temp_high = self._temp_high()
        self._throttle_hot.append(s.throttle_per_s > 1.0 or (s.temp_c is not None and s.temp_c >= temp_high))
        if now - self._last_eval >= EVAL_EVERY_S:
            self._last_eval = now
            self._evaluate(snap, now, agent_cpu)

    def _track_short_lived(self, snap: Snapshot) -> None:
        """Per sample: units whose cgroup CPU is mostly not explained by live processes."""
        rows = {r["path"]: r for r in unit_rows(snap, min_cpu=SHORT_LIVED_CPU, limit=10)
                if r["short_lived"] and r["unattributed_pct"] >= SHORT_LIVED_CPU}
        for path in list(self._short_hits):
            if path not in rows:
                self._short_hits[path].append(False)
                if not any(self._short_hits[path]):
                    del self._short_hits[path]
                    self._short_rows.pop(path, None)
        for path, row in rows.items():
            if path not in self._short_hits and len(self._short_hits) >= MAX_UNITS:
                continue
            self._short_hits.setdefault(path, deque(maxlen=4)).append(True)
            self._short_rows[path] = row

    def _rule_short_lived(self, add: Any) -> None:
        for path, hits in self._short_hits.items():
            row = self._short_rows.get(path)
            if row is None or sum(hits) < SHORT_LIVED_HITS:
                continue
            who = ", ".join(list(row["spawned"])[:3]) or "child"
            add(Suggestion(
                f"short-lived:{row['name']}", "warning", row["label"],
                f"{row['name']} uses {row['cpu_pct']:.0f}% CPU, but its live processes account for only "
                f"{row['proc_cpu_pct']:.0f}%. The rest comes from {who} processes that start and exit "
                "between samples, so top/htop and the Top CPU list never show them. Something in this unit "
                "(a script, timer or bar widget polling in a loop) keeps spawning them: find and slow down "
                f"that loop. Check with: systemd-cgtop -1 --depth=4 | head, or "
                f"systemctl {'--user ' if '/user.slice/' in path else ''}status {row['name']}"))

    def _temp_high(self) -> float:
        tg = self.ctx.config.get("thermal_guard", {})
        try:
            return float(tg.get("temp_high", 96.0)) if isinstance(tg, dict) else 96.0
        except (TypeError, ValueError):
            return 96.0

    # ------------------------------------------------------------------ rules
    def _evaluate(self, snap: Snapshot, now: float, agent_cpu: float) -> None:
        found: dict[str, tuple[Suggestion, tuple[str, str] | None]] = {}

        def add(sug: Suggestion, op: tuple[str, str] | None = None) -> None:
            if len(found) < MAX_SUGGESTIONS:
                found[sug.id] = (sug, op)

        by_pid = {p.pid: p for p in snap.procs}
        self._rule_vite(snap, now, by_pid, add)
        s = snap.system
        if s.power_profile == "performance" and sum(self._throttle_hot) >= 3:
            sid = "power-performance-throttling"
            temp = f"{s.temp_c:.0f}°C" if s.temp_c is not None else "hot"
            add(Suggestion(sid, "warning", "CPU is throttling in Performance mode",
                           f"The CPU is {temp} and thermally throttling ({s.throttle_per_s:.0f} events/s) while the "
                           "power profile is 'performance'. 'balanced' lowers boost clocks, usually the same real "
                           "speed when throttled, with less heat and fan noise.",
                           {"cmd": "advisor.apply", "args": {"id": sid}, "label": "Switch to Balanced"}),
                ("power", "balanced"))
        if sum(self._agent_hot) >= 3:
            add(Suggestion("agent-usage-cpu", "warning", "Omarchy Agents widget is burning CPU",
                           f"omarchy-agent-usage-* collectors use {agent_cpu:.0f}% CPU combined. This is Omarchy "
                           "bug #18973, fixed in Omarchy 4.6: run omarchy-update, or remove the Agents widget "
                           "from the bar until then."))
        self._rule_chronic_heat(snap, add)
        self._rule_peaks(snap, now, by_pid, add)
        if s.swap_total > 0 and s.swap_used > s.swap_total * SWAP_FRACTION:
            add(Suggestion("swap-high", "warning", "Swap is more than half full",
                           f"{_gb(s.swap_used)} of {_gb(s.swap_total)} swap in use: the system is short on RAM "
                           "and will feel sluggish. Close or stop the biggest idle apps (see Top memory)."))
        if now - self._last_scx >= SCX_EVERY_S:
            self._check_scx(now)
        if self._scx_missing:
            add(Suggestion("scx-missing", "info", "sched_ext schedulers not installed",
                           "Optional: a sched_ext scheduler (scx_bpfland) keeps the desktop responsive under load. "
                           "Install with: sudo pacman -S scx-scheds scx-tools, then enable the Scheduler module."))
        self._rule_short_lived(add)
        self._rule_recurring(now, add)
        self._commit(found, now)

    def _rule_chronic_heat(self, snap: Snapshot, add: Any) -> None:
        """One standing suggestion for a cooling problem (instead of an endless incident)."""
        heat = getattr(self.ctx, "heat", None)
        if heat is None or not getattr(heat, "chronic", False):
            return
        since = getattr(heat, "run_since", None)
        mins = max(0, int((snap.ts - since) / 60)) if since else 0
        t = snap.system.temp_c
        temp = f"{t:.0f}°C" if t is not None else "very hot"
        idle = bool(getattr(heat, "idle_hot", False))
        title = "Cooling problem: CPU is hot even at idle" if idle else "Cooling problem: CPU stays hot"
        add(Suggestion(
            "thermal-chronic", "warning", title,
            f"The CPU has been at or near {temp} for {mins} min"
            + (", even while the system was nearly idle" if idle else "")
            + ". That points to the cooling hardware (dust in the fan or heatsink, dried thermal paste, "
              "blocked vents, a fan that does not spin up) rather than to one app. Conductor records this "
              "once as chronic heat instead of an endless incident and only limits real CPU hogs. "
              "Clean the fan/heatsink or have the cooling serviced; if this temperature is normal for this "
              f"machine, raise thermal_guard.temp_high (now {self._temp_high():g}°C)."))

    def _rule_vite(self, snap: Snapshot, now: float, by_pid: dict, add: Any) -> None:
        vite_cgs = [c for c in snap.cgroups.values() if c.pids and VITE_RE.match(c.name)]
        uptime = procfs.read_uptime()
        names: list[str] = []
        for cg in vite_cgs:
            procs = [by_pid[p] for p in cg.pids if p in by_pid]
            main = max(procs, key=lambda p: p.rss_kb, default=None)
            project = _project(main.label, cg.name[len("lerd-vite-"):-len(".service")]) if main else cg.name
            names.append(project)
            u = self._units.get(cg.path)
            if u is None or not procs or uptime <= 0:
                continue
            age = uptime - min(p.starttime for p in procs) / procfs.CLK_TCK
            avg, obs = u.avg_pct(now, VITE_IDLE_AGE_S)
            if age >= VITE_IDLE_AGE_S and obs >= VITE_MIN_OBS_S and avg < VITE_IDLE_CPU:
                sid = f"vite-idle:{cg.name}"
                add(Suggestion(sid, "info", f"Idle dev server: {project}",
                               f"{cg.name} has run for {age / 3600:.0f} h and averaged {avg:.1f}% CPU over the "
                               f"last {obs / 60:.0f} min while holding {cg.mem_current / 1048576:.0f} MB. "
                               "Stop it; lerd starts it again when you need it.",
                               {"cmd": "advisor.apply", "args": {"id": sid}, "label": "Stop it"}),
                    ("stop_unit", cg.name))
        # Vite servers outside lerd units count too (one per cgroup).
        seen = {c.path for c in vite_cgs}
        for p in snap.procs:
            if p.label.startswith("Vite dev server") and p.cgroup not in seen:
                seen.add(p.cgroup)
                names.append(_project(p.label, p.unit or p.comm))
        if len(names) >= VITE_MANY:
            mem = sum(c.mem_current for c in vite_cgs)
            add(Suggestion("vite-many", "warning", f"{len(names)} Vite dev servers running",
                           f"{', '.join(sorted(names)[:8])}. Together they hold {mem / 1048576:.0f} MB and wake "
                           "the CPU for file watching. Stop the ones you are not working on."))

    def _rule_peaks(self, snap: Snapshot, now: float, by_pid: dict, add: Any) -> None:
        wall = time.time()
        for cg in snap.cgroups.values():
            if cg.mem_peak >= MEM_PEAK_BYTES and cg.name.endswith((".scope", ".service")) \
                    and "/user.slice/" in cg.path and not cg.name.startswith("user@"):
                procs = [by_pid[p] for p in cg.pids if p in by_pid]
                main = max(procs, key=lambda p: p.rss_kb, default=None)
                self._peaks[cg.path] = (cg.mem_peak, wall, main.label if main else cg.name)
        hist = getattr(self.ctx, "history", None)
        if hist is not None and now - self._last_hist >= HISTORY_EVERY_S:
            self._last_hist = now
            try:
                for row in hist.cgroup_peaks(86400.0, MEM_PEAK_BYTES):
                    path = row["path"]
                    if "/user.slice/" in path and path not in self._peaks:
                        self._peaks[path] = (int(row["peak"]), float(row["ts"]), path.rpartition("/")[2])
            except Exception:
                self.ctx.log.debug("advisor: history peaks query failed", exc_info=True)
        for path in [p for p, v in self._peaks.items() if wall - v[1] > 86400.0]:
            del self._peaks[path]
        while len(self._peaks) > MAX_PEAKS:
            del self._peaks[min(self._peaks, key=lambda k: self._peaks[k][1])]
        groups: dict[str, int] = {}
        for path, (peak, _, label) in self._peaks.items():
            key = label.split(" (", 1)[0][:80] or path.rpartition("/")[2]
            groups[key] = max(groups.get(key, 0), peak)
        for key, peak in sorted(groups.items(), key=lambda kv: -kv[1])[:3]:
            cap = max(2, int(peak / (1 << 30) * 0.6))
            add(Suggestion(f"mem-peak:{key}", "warning", f"{key} peaked at {_gb(peak)}",
                           f"{key} reached {_gb(peak)} of memory in the last 24 h. Run it in the background slice "
                           f"with a soft cap so it cannot push the desktop into swap: systemd-run --user --scope "
                           f"--slice=background.slice -p MemoryHigh={cap}G <command>"))

    def _rule_recurring(self, now: float, add: Any) -> None:
        hist = getattr(self.ctx, "history", None)
        if hist is not None and now - self._last_inc >= INCIDENTS_EVERY_S:
            self._last_inc = now
            counts: dict[tuple[str, str], int] = {}
            try:
                for inc in hist.incidents(86400.0):
                    if inc.get("culprit"):
                        k = (str(inc.get("kind")), str(inc["culprit"])[:80])
                        counts[k] = counts.get(k, 0) + 1
            except Exception:
                self.ctx.log.debug("advisor: incidents query failed", exc_info=True)
                counts = {}
            self._recurring = sorted(((k, c, n) for (k, c), n in counts.items() if n >= RECURRING_N),
                                     key=lambda t: -t[2])[:5]
        for kind, culprit, n in self._recurring:
            add(Suggestion(f"recurring:{kind}:{culprit}", "warning", f"{culprit}: {n} {kind} incidents today",
                           f"{culprit} was the top contributor in {n} {kind} incidents in the last 24 h. "
                           "Consider stopping it when idle or limiting it (see Top / History)."))

    def _commit(self, found: dict[str, tuple[Suggestion, tuple[str, str] | None]], now: float) -> None:
        for sid, (sug, op) in found.items():
            self._last_true[sid] = now
            self._suggestions[sid] = sug          # refresh text with the latest numbers
            if op is not None:
                self._ops[sid] = op
        for sid in [k for k, t in self._last_true.items() if now - t >= HOLD_S]:
            del self._last_true[sid]
            self._suggestions.pop(sid, None)
            self._ops.pop(sid, None)
        for sid in [k for k, until in self._cooldown.items() if until <= now]:
            del self._cooldown[sid]

    # ------------------------------------------------------------------ UI / IPC
    def _dismissed(self, sid: str) -> bool:
        hist = getattr(self.ctx, "history", None)
        fn = getattr(hist, "is_dismissed", None)
        try:
            return bool(fn(sid)) if callable(fn) else False
        except Exception:
            return False

    def suggestions(self) -> list[Suggestion]:
        now = self._clock()
        return [s for sid, s in self._suggestions.items()
                if self._cooldown.get(sid, 0.0) <= now and not self._dismissed(sid)]

    def status(self) -> dict[str, Any]:
        n = len(self.suggestions())
        return {"active": n > 0, "text": f"{n} suggestion{'s' if n != 1 else ''}" if n else "Nothing to suggest"}

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if cmd == "apply":
            return self.apply(args.get("id") if isinstance(args, dict) else None)
        if cmd == "list":
            return {"ok": True, "suggestions": [vars(s).copy() for s in self.suggestions()]}
        return None

    def apply(self, sid: Any) -> dict[str, Any]:
        """Run the allowlisted operation bound to a currently shown suggestion."""
        if not isinstance(sid, str) or not sid or len(sid) > 300:
            return {"ok": False, "error": "invalid suggestion id"}
        op = self._ops.get(sid)
        if op is None or sid not in self._suggestions or self._cooldown.get(sid, 0.0) > self._clock():
            return {"ok": False, "error": "no such actionable suggestion (it may have expired)"}
        kind, arg = op
        ok = False
        if kind == "stop_unit" and VITE_RE.match(arg):
            from conductor.tools import systemd
            ok = bool(systemd.stop_unit(arg))
            msg = f"stopped {arg}" if ok else f"could not stop {arg}"
        elif kind == "power" and arg in POWER_TARGETS:
            from conductor.tools import power
            ok = bool(power.set_profile(arg))
            msg = f"power profile set to {arg}" if ok else "powerprofilesctl failed"
        else:
            return {"ok": False, "error": "operation not allowed"}
        self.ctx.log.info("advisor apply %s: %s", sid, msg)
        if ok:
            self._cooldown[sid] = self._clock() + APPLY_COOLDOWN_S
            self._suggestions.pop(sid, None)
            self._ops.pop(sid, None)
            self._last_true.pop(sid, None)
        return {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg}


FEATURE = Advisor
