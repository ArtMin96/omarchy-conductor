"""Benchmark scenarios (the 'controllers' of the suite).

Each scenario decides what to run and what to measure; all OS access goes
through benchlib.tools. Contention scenarios (S0, S1, S3, S4) share one run
engine; S5 (daemon overhead) and S6 (soak/leak) measure the daemon itself.
"""
from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from . import workloads as wl
from .monitor import RunMonitor
from .stats import Agg, linear_slope, median
from .tools import journal
from .tools.conductor import ConductorCLI
from .tools.host import Host
from .tools.scopes import InheritedProcess, ScopedProcess

GiB = 1 << 30
MiB = 1 << 20
PAIRED = ("S0", "S1", "S1W", "S3", "S4", "S7")   # OFF vs ON comparisons
ALL = ("S0", "S1", "S1W", "S2", "S3", "S4", "S5", "S6", "S7")
TITLES = {
    "S0": "Idle baseline (probe alone)",
    "S1": "CPU contention: load (nproc threads) + probe",
    "S1W": "CPU contention, probe in its own windowless bench scope (not the focused app)",
    "S2": "Load inside a windowed app scope (not automated)",
    "S3": "Memory pressure: memhog + probe",
    "S4": "Thermal: sustained load",
    "S5": "Daemon overhead (CPU, RSS)",
    "S6": "Soak / leak test with process + scope churn",
    "S7": "Build while browsing: real parallel gcc build (make -jN stand-in) + probe",
}
S2_NOTE = ("Skipped: needs a real, unfocused Hyprland window whose scope also contains "
           "the hog. Launching one would steal focus on the live desktop and the "
           "terminal's window process may not live in a bench scope (ghostty is "
           "single-instance). Cover isolate_from_windowed with the controller unit tests.")
SOAK_SAMPLE_S = 10.0
MAX_SOAK_SAMPLES = 2000


@dataclass
class Options:
    duration: float = 60.0
    warmup: float = 20.0
    reps: int = 3
    threads: int = 0                    # 0 = nproc
    settle: float = 3.0
    cooldown_temp: float = 90.0
    cooldown_max: float = 60.0
    abort_temp: float = 100.0
    abort_s: float = 10.0
    mem_target_mb: int = 0              # 0 = MemAvailable - mem_headroom_mb
    mem_headroom_mb: int = 3584
    mem_floor_mb: int = 3072
    overhead_window: float = 120.0
    soak_minutes: float = 10.0
    soak_warmup: float = 120.0
    soak_procs: int = 1000
    soak_scopes: int = 50
    soak_mode: str = "active"
    private_daemon: bool = False
    allow_private_active: bool = False
    work_iters: int = 0
    repo_root: str = ""
    probe_placement: str = "focused"    # focused: inherit the launcher's (terminal) cgroup; scope: bench scope
    build_jobs: int = 0                 # 0 = nproc


@dataclass
class BenchContext:
    host: Host
    opts: Options
    conductor: ConductorCLI | None      # None => --no-conductor
    log: Callable[[str], None] = print
    stop_requested: Callable[[], bool] = lambda: False
    notes: list[str] = field(default_factory=list)

    def warmup_for(self, duration: float) -> float:
        return min(self.opts.warmup, duration / 3.0)


# ---------------------------------------------------------------------------
# Contention scenarios
# ---------------------------------------------------------------------------
def contention_workloads(ctx: BenchContext, sid: str) -> tuple[list[wl.Workload], str | None]:
    """Workloads for a paired scenario, or ([], reason) when it cannot run safely."""
    o = ctx.opts
    d = o.duration
    probe = wl.probe(d, warmup=ctx.warmup_for(d), work_iters=o.work_iters or None)
    tail = d + 15.0                     # background outlives the probe; stopped explicitly
    if sid == "S0":
        return [probe], None
    if sid in ("S1", "S1W", "S4"):
        return [wl.load(tail, o.threads or None), probe], None
    if sid == "S7":
        return [wl.buildjob(tail, o.build_jobs or None), probe], None
    if sid == "S3":
        avail = ctx.host.mem_available_bytes()
        if avail is None:
            return [], "MemAvailable unreadable"
        room_mb = (avail - o.mem_headroom_mb * MiB) // MiB
        target = min(room_mb, o.mem_target_mb) if o.mem_target_mb else room_mb
        if target < 128:
            return [], f"not enough free memory (room {room_mb} MB above headroom)"
        return [wl.memhog(int(target), hold=tail, floor_mb=o.mem_floor_mb), probe], None
    raise ValueError(sid)


def run_contention(ctx: BenchContext, sid: str, condition: str, rep: int) -> dict:
    """Run one OFF/ON/none repetition of a contention scenario."""
    result: dict = {"scenario": sid, "condition": condition, "rep": rep,
                    "start_epoch": time.time(), "aborted": None, "cgroups": {}}
    loads, skip = contention_workloads(ctx, sid)
    if skip:
        result["aborted"] = f"skipped: {skip}"
        return result
    host = ctx.host
    mon = RunMonitor(host, abort_temp=ctx.opts.abort_temp, abort_s=ctx.opts.abort_s)
    procs: list[tuple[wl.Workload, ScopedProcess]] = []
    t0 = time.monotonic()
    primary: ScopedProcess | None = None
    try:
        mon.start()
        inherit = ctx.opts.probe_placement == "focused" and sid != "S1W"
        result["probe_placement"] = "focused-terminal-cgroup" if inherit else "bench-scope"
        for w in sorted(loads, key=lambda w: w.primary):   # background first, probe last
            cls = InheritedProcess if (w.primary and inherit) else ScopedProcess
            sp = cls(w.name, w.argv).start()
            procs.append((w, sp))
            cg = sp.cgroup(host)
            result["cgroups"][w.name] = cg
            mon.watch(w.name, cg)
            if w.primary:
                primary = sp
        hard_deadline = t0 + ctx.opts.duration + 30.0
        anc = ancestors(primary.pid) if primary is not None and primary.pid else set()
        focus = {"samples": 0, "probe_in_focused_app": 0, "classes": {}}
        next_focus = time.monotonic()
        while primary is not None:
            if time.monotonic() >= next_focus:
                next_focus += 5.0
                fpid, fcls = focused_window()
                focus["samples"] += 1
                focus["classes"][fcls] = focus["classes"].get(fcls, 0) + 1
                if fpid and fpid in anc:
                    focus["probe_in_focused_app"] += 1
            if primary.wait(0.5) is not None:
                break
            if mon.abort.is_set():
                result["aborted"] = mon.abort_reason
                break
            if ctx.stop_requested():
                result["aborted"] = "interrupted"
                break
            if time.monotonic() > hard_deadline:
                result["aborted"] = "timeout"
                break
    finally:
        for _, sp in sorted(procs, key=lambda p: not p[0].primary):  # probe first
            sp.stop()
        result["metrics"] = mon.stop()
        result["focus"] = locals().get("focus")
    result["elapsed_s"] = time.monotonic() - t0
    result["governed"] = governed_changes(result["metrics"]["cgroup_values"])
    for w, sp in procs:
        result[w.name] = wl.parse_json_output(sp.stdout)
    oom = journal.oom_events(result["start_epoch"])
    result["oom"] = oom
    result["oom_kills"] = len(oom["oomd"]) + len(oom["kernel"])
    if ctx.conductor is not None:
        acts = ctx.conductor.actions(result["elapsed_s"] + ctx.opts.settle + 2,
                                     not_before=result["start_epoch"] - 1)
        result["actions"] = acts
        result["actions_count"] = len(acts)
    result["effect"] = classify_effects(result)
    return result


DEMOTING = ("background_tamer", "thermal_guard", "memory_guard")


def _is_demoting_value(file: str, val: str) -> bool:
    if file == "cpu.weight":
        return val.isdigit() and int(val) < 100
    if file in ("cpu.max", "memory.high"):
        return not val.startswith("max")
    return file in ("cpu.idle", "cgroup.freeze") and val == "1"


def classify_effects(result: dict) -> dict:
    """Who Conductor touched during the run: the probe (must never be demoted), the
    background load (should be), and anything else on the machine."""
    cgs = {k: v for k, v in (result.get("cgroups") or {}).items() if v}
    probe_cg = cgs.get("probe")
    bg = {k: v for k, v in cgs.items() if k != "probe"}
    t0 = result.get("start_epoch") or 0.0
    out: dict = {"probe_demoted": False, "probe_boosted": False, "load_demoted": False,
                 "load_first_action_s": None, "probe_actions": [], "load_actions": [], "other_actions": []}
    for a in result.get("actions") or []:
        tgt = str(a.get("target", ""))
        mod = str(a.get("module", ""))
        brief = f"{mod} {tgt.rsplit('/', 1)[-1]} {a.get('file')} {a.get('old')}->{a.get('new')}"
        if probe_cg and (tgt == probe_cg or probe_cg.startswith(tgt.rstrip("/") + "/")):
            out["probe_actions"].append(brief)
            if mod in DEMOTING:
                out["probe_demoted"] = True
            elif mod == "focus_boost":
                out["probe_boosted"] = True
        elif any(tgt == cg or cg.startswith(tgt.rstrip("/") + "/") for cg in bg.values()) or "conductor-isolated" in tgt:
            out["load_actions"].append(brief)
            if mod in DEMOTING:
                out["load_demoted"] = True
                ts = a.get("ts")
                if isinstance(ts, (int, float)):
                    d = ts - t0
                    if out["load_first_action_s"] is None or d < out["load_first_action_s"]:
                        out["load_first_action_s"] = round(d, 1)
        else:
            out["other_actions"].append(brief)
    vals = (result.get("metrics") or {}).get("cgroup_values") or {}
    for f, seen in (vals.get("probe") or {}).items():
        if any(_is_demoting_value(f, v) for v in seen):
            out["probe_demoted"] = True
        if f == "cpu.weight" and any(v.isdigit() and int(v) > 100 for v in seen):
            out["probe_boosted"] = True
    for name, files in vals.items():
        if name == "probe":
            continue
        for f, seen in files.items():
            if any(_is_demoting_value(f, v) for v in seen):
                out["load_demoted"] = True
    out["probe_weight_values"] = (vals.get("probe") or {}).get("cpu.weight")
    out["load_values"] = {n: {f: v for f, v in fs.items() if f in ("cpu.weight", "cpu.max", "memory.high")}
                          for n, fs in vals.items() if n != "probe"}
    return out


def ancestors(pid: int, limit: int = 64) -> set[int]:
    """pid's ancestor pids (from /proc), excluding pid itself."""
    out: set[int] = set()
    cur = pid
    for _ in range(limit):
        try:
            with open(f"/proc/{cur}/stat", encoding="utf-8") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if ppid <= 1:
            break
        out.add(ppid)
        cur = ppid
    return out


def focused_window() -> tuple[int | None, str]:
    import json as _json
    from .tools import proc as _proc
    rc, out = _proc.run(["hyprctl", "activewindow", "-j"], timeout=3)
    try:
        d = _json.loads(out) if rc == 0 else {}
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        return None, "?"
    return (int(d["pid"]) if isinstance(d.get("pid"), int) else None), str(d.get("class") or "none")


def governed_changes(cgroup_values: dict[str, dict[str, list[str]]]) -> dict:
    """Files whose value changed during the run (evidence that Conductor acted)."""
    return {name: {f: vals for f, vals in files.items() if len(vals) > 1}
            for name, files in cgroup_values.items()
            if any(len(vals) > 1 for vals in files.values())}


# ---------------------------------------------------------------------------
# S5: daemon overhead
# ---------------------------------------------------------------------------
def measure_daemon(host: Host, pid: int, window: float, stop: Callable[[], bool],
                   sample_every: float = 5.0) -> dict:
    """CPU% (of one core) and RSS of a daemon pid (and its cgroup) over window seconds."""
    cg = host.pid_cgroup(pid)
    if cg and not dedicated_cgroup(cg):
        cg = None                     # shared cgroup: its totals would not be the daemon's
    ticks0, us0, t0 = host.pid_cpu_ticks(pid), host.cgroup_cpu_usec(cg) if cg else None, time.monotonic()
    rss = Agg()
    cg_mem = Agg()
    end = t0 + window
    while time.monotonic() < end and not stop():
        r = host.pid_rss_bytes(pid)
        if r is None:
            return {"error": "daemon exited during measurement"}
        rss.add(r / MiB)
        if cg:
            m = host.cgroup_mem_current(cg)
            cg_mem.add(None if m is None else m / MiB)
        time.sleep(min(sample_every, max(0.0, end - time.monotonic())))
    ticks1, us1 = host.pid_cpu_ticks(pid), host.cgroup_cpu_usec(cg) if cg else None
    elapsed = time.monotonic() - t0
    out = {"window_s": elapsed, "pid": pid, "cgroup": cg,
           "rss_mb": rss.as_dict(), "cgroup_mem_mb": cg_mem.as_dict(),
           "cpu_pct": None, "cgroup_cpu_pct": None}
    if ticks0 is not None and ticks1 is not None and elapsed > 0:
        out["cpu_pct"] = 100.0 * (ticks1 - ticks0) / host.clk_tck / elapsed
    if us0 is not None and us1 is not None and elapsed > 0:
        out["cgroup_cpu_pct"] = 100.0 * (us1 - us0) / 1e6 / elapsed
    return out


def dedicated_cgroup(rel: str) -> bool:
    """True for cgroups that contain only the daemon (service unit or private bench scope)."""
    base = rel.rsplit("/", 1)[-1]
    return base == "conductor.service" or base.startswith("bench-daemon-")


def run_overhead(ctx: BenchContext, daemon, modes: list[str]) -> dict:
    """S5: daemon CPU/RSS per mode, idle and under S1-style load."""
    host = ctx.host
    cells = []
    for mode in modes:
        if ctx.stop_requested():
            break
        if not daemon.cli.apply_state(True, mode):
            cells.append({"mode": mode, "error": "could not set mode"})
            continue
        time.sleep(ctx.opts.settle)
        for loaded in (False, True):
            if ctx.stop_requested():
                break
            pid = daemon.pid()
            if not pid:
                cells.append({"mode": mode, "loaded": loaded, "error": "daemon not running"})
                continue
            load_sp = None
            mon = RunMonitor(host, abort_temp=ctx.opts.abort_temp, abort_s=ctx.opts.abort_s)
            try:
                mon.start()
                if loaded:
                    w = wl.load(ctx.opts.overhead_window + 20, ctx.opts.threads or None)
                    load_sp = ScopedProcess(w.name, w.argv).start()
                time.sleep(min(5.0, ctx.opts.overhead_window / 4))
                cell = measure_daemon(host, pid, ctx.opts.overhead_window,
                                      lambda: ctx.stop_requested() or mon.abort.is_set())
            finally:
                if load_sp:
                    load_sp.stop()
                metrics = mon.stop()
            cell.update({"mode": mode, "loaded": loaded, "temp_c_avg": metrics["temp_c"]["avg"],
                         "aborted": metrics["thermal_abort"]})
            ctx.log(f"  S5 {mode:7s} {'load' if loaded else 'idle'}: cpu={_fmt(cell.get('cpu_pct'))}% "
                    f"rss={_fmt(cell.get('rss_mb', {}).get('max'))}MB")
            cells.append(cell)
    return {"daemon": daemon.kind, "cells": cells}


# ---------------------------------------------------------------------------
# S6: soak / leak
# ---------------------------------------------------------------------------
def soak_verdict(samples: list[tuple[float, float]], warmup: float, limit_mb: float = 5.0) -> dict:
    """Growth = median of last 3 samples - median of first 3 after warmup."""
    post = [(t, r) for t, r in samples if t >= warmup]
    if len(post) < 2:
        return {"growth_mb": None, "slope_mb_per_h": None, "pass": None,
                "note": "not enough post-warmup samples"}
    first = median([r for _, r in post[:3]])
    last = median([r for _, r in post[-3:]])
    growth = last - first
    slope = linear_slope([t for t, _ in post], [r for _, r in post])
    return {"baseline_mb": first, "final_mb": last, "growth_mb": growth,
            "slope_mb_per_h": None if slope is None else slope * 3600.0,
            "pass": growth < limit_mb}


def run_soak(ctx: BenchContext, daemon) -> dict:
    o = ctx.opts
    host = ctx.host
    total = o.soak_minutes * 60.0
    warmup = min(o.soak_warmup, total / 3.0)
    pid = daemon.pid()
    if not pid:
        return {"error": "daemon not running", "pass": False}
    churn = wl.churn(o.soak_procs, max(1.0, total - 5.0))
    churn_sp = ScopedProcess(churn.name, churn.argv).start()
    scopes: deque[tuple[float, ScopedProcess]] = deque()
    created = 0
    scope_gap = total / max(1, o.soak_scopes)
    samples: deque[tuple[float, float]] = deque(maxlen=MAX_SOAK_SAMPLES)
    fds: deque[tuple[float, int | None, int | None]] = deque(maxlen=MAX_SOAK_SAMPLES)
    t0 = time.monotonic()
    ticks0 = host.pid_cpu_ticks(pid)
    next_sample = t0
    next_scope = t0 + 1.0
    died = False
    try:
        while (now := time.monotonic()) < t0 + total and not ctx.stop_requested():
            if now >= next_sample:
                r = host.pid_rss_bytes(pid)
                if r is None:
                    died = True
                    break
                samples.append((now - t0, r / MiB))
                fds.append((round(now - t0, 1), _count_fds(pid), _threads(pid)))
                next_sample += SOAK_SAMPLE_S
            if created < o.soak_scopes and now >= next_scope:
                sp = ScopedProcess("soakscope", ["/usr/bin/sleep", "600"]).start()
                scopes.append((now, sp))
                created += 1
                next_scope += scope_gap
            while scopes and (now - scopes[0][0] > min(10.0, scope_gap * 0.8)):
                scopes.popleft()[1].stop(grace=2.0)
            time.sleep(0.5)
    finally:
        while scopes:
            scopes.popleft()[1].stop(grace=2.0)
        churn_sp.stop()
    ticks1 = host.pid_cpu_ticks(pid)
    elapsed = time.monotonic() - t0
    cpu_pct = (100.0 * (ticks1 - ticks0) / host.clk_tck / elapsed
               if ticks0 is not None and ticks1 is not None and elapsed > 0 else None)
    sample_list = list(samples)
    verdict = soak_verdict(sample_list, warmup)
    if died:
        verdict.update({"pass": False, "note": "daemon exited during soak"})
    return {"daemon": daemon.kind, "minutes": o.soak_minutes, "warmup_s": warmup,
            "scopes_created": created, "daemon_cpu_pct": cpu_pct, "churn": wl.parse_json_output(churn_sp.stdout),
            "samples": [[round(t, 1), round(r, 2)] for t, r in sample_list],
            "fd_thread_samples": [list(x) for x in fds],
            **verdict}


def _count_fds(pid: int) -> int | None:
    import os as _os
    try:
        return len(_os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        return None


def _threads(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("Threads:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:.2f}"

