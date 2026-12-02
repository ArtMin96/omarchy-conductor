"""Orchestration: conditions, interleaving, cool-down, safety cleanup, output files.

The user's original Conductor state is captured first and restored in a
finally block; every bench-* scope is stopped on the way out.
"""
from __future__ import annotations

import json
import os
import platform
import signal
import socket
import time
from collections.abc import Callable

from . import report, scenarios as sc
from . import workloads as wl
from .tools import proc, scopes
from .tools.conductor import ConductorCLI, InstalledDaemon, PrivateDaemon, ServiceControl, installed_daemon_pid
from .tools.host import Host

CONDITIONS_PAIRED = ("off", "on")


def ensure_built(log: Callable[[str], None]) -> bool:
    if wl.binaries_present():
        return True
    log("building probe/load ...")
    rc, out = proc.run(["sh", os.path.join(wl.BENCH_DIR, "build.sh")], timeout=120)
    if rc != 0:
        log(out)
    return wl.binaries_present()


def calibrate(work_us: float = 2000.0) -> int:
    rc, out = proc.run(wl.calibrate_argv(work_us), timeout=30)
    data = wl.parse_json_output(out) if rc == 0 else None
    return int(data["work_iters"]) if data and data.get("work_iters") else 0


def cooldown(host: Host, opts: sc.Options, stop: Callable[[], bool]) -> float:
    """Wait at least 'settle' s, then until temp < cooldown_temp or cooldown_max. Returns waited s."""
    t0 = time.monotonic()
    time.sleep(opts.settle)
    while time.monotonic() - t0 < opts.cooldown_max and not stop():
        temp = host.temp_c()
        if temp is None or temp < opts.cooldown_temp:
            break
        time.sleep(1.0)
    return time.monotonic() - t0


def set_condition(cli: ConductorCLI | None, cond: str) -> bool:
    if cli is None or cond == "none":
        return True
    if cond == "off":
        return cli.set_master(False)
    return cli.apply_state(True, "active")


GOVERNED_FILES = ("cpu.weight", "cpu.max", "cpu.idle", "memory.high", "cgroup.freeze")


def cgroup_snapshot(root: str | None = None) -> dict[str, str]:
    """{'<rel path>:<file>': value} for the user manager's app/background/session slices
    (bench-* cgroups excluded). Read-only."""
    uid = os.getuid()
    base = root or f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"
    out: dict[str, str] = {}
    for sl in ("app.slice", "background.slice", "session.slice"):
        top = os.path.join(base, sl)
        for dirpath, dirnames, _ in os.walk(top):
            dirnames[:] = [d for d in dirnames if not d.startswith("bench-")]
            rel = dirpath[len(base):]
            for f in GOVERNED_FILES:
                try:
                    with open(os.path.join(dirpath, f), encoding="utf-8") as fh:
                        out[f"{rel}:{f}"] = fh.read().strip()
                except OSError:
                    pass
    return out


class Runner:
    def __init__(self, opts: sc.Options, scenario_ids: list[str], out_dir: str,
                 cli: ConductorCLI | None, log: Callable[[str], None] = print) -> None:
        self.opts = opts
        self.ids = scenario_ids
        self.out_dir = out_dir
        self.cli = cli
        self.log = log
        self.host = Host()
        self._stop = False
        self.results: dict = {"meta": {}, "runs": [], "overhead": None, "soak": None,
                              "summary": {}, "verdicts": [], "notes": []}
        self.ctx = sc.BenchContext(self.host, opts, cli, log=log,
                                   stop_requested=lambda: self._stop)
        self.svc: ServiceControl | None = None
        self.off_baseline: dict[str, str] | None = None
        self.last_check: dict | None = None

    def use_service_toggle(self) -> None:
        """OFF = conductor.service stopped (as if not installed); ON = running, active."""
        if self.cli is not None:
            self.svc = ServiceControl(self.cli)

    def set_condition(self, cond: str) -> bool:
        if self.svc is None:
            self.last_check = None
            return set_condition(self.cli, cond)
        if cond == "off":
            chk = self.svc.stop()
            snap = cgroup_snapshot()
            if self.off_baseline is None:
                self.off_baseline = snap
                self.results["off_baseline_nondefault"] = {
                    k: v for k, v in snap.items()
                    if (k.endswith(":cpu.weight") and v != "100") or
                    (k.endswith((":cpu.max", ":memory.high")) and not v.startswith("max")) or
                    (k.endswith((":cpu.idle", ":cgroup.freeze")) and v != "0")}
            else:
                chk["diff_vs_first_off"] = {k: [self.off_baseline[k], v] for k, v in snap.items()
                                            if k in self.off_baseline and self.off_baseline[k] != v}
            chk["conductor_units_left"] = [u for u in os.listdir(
                f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice")
                if "conductor" in u]
            self.last_check = chk
            return chk["stopped"]
        ok = self.svc.start() and self.cli.apply_state(True, "active")
        st = self.cli.state()
        self.last_check = {"started": ok, "state": st}
        return ok and st == {"enabled": True, "mode": "active"}

    # ---- output ------------------------------------------------------------
    def _write(self) -> None:
        r = self.results
        r["summary"] = report.summarize(r["runs"])
        r["verdicts"] = report.evaluate(r["summary"], r["overhead"], r["soak"])
        _atomic_write(os.path.join(self.out_dir, "results.json"), json.dumps(r, indent=1, default=str))
        _atomic_write(os.path.join(self.out_dir, "report.md"), report.render(r))

    def _meta(self) -> dict:
        o = self.opts
        return {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "host": socket.gethostname(),
                "kernel": platform.release(), "nproc": os.cpu_count(), "scenarios": self.ids,
                "duration": o.duration, "warmup": round(min(o.warmup, o.duration / 3.0), 2), "reps": o.reps,
                "work_iters": o.work_iters,
                "conductor_mode": "not toggled (--no-conductor)" if self.cli is None else "OFF vs ON (active)",
                "options": vars(o)}

    # ---- main --------------------------------------------------------------
    def request_stop(self, *_: object) -> None:
        self._stop = True

    def run(self) -> dict:
        os.makedirs(self.out_dir, mode=0o700, exist_ok=True)
        original = None
        old_term = signal.signal(signal.SIGTERM, self.request_stop)
        try:
            if self.cli is not None:
                original = self.cli.state()
                if original is None:
                    raise RuntimeError("conductor daemon unreachable: install it or pass --no-conductor")
                self.results["meta_original_state"] = original
            if not ensure_built(self.log):
                raise RuntimeError("probe/load binaries missing and build failed")
            if not self.opts.work_iters:
                self.opts.work_iters = calibrate()
            self.results["meta"] = self._meta()
            self._write()
            for sid in self.ids:
                if self._stop:
                    break
                self.log(f"== {sid}: {sc.TITLES[sid]}")
                if sid in sc.PAIRED:
                    self._paired(sid)
                elif sid in ("S5", "S6"):
                    self._with_daemon(sid)
                # S2 is documented in the report (scenarios.S2_NOTE), never run.
                self._write()
        except KeyboardInterrupt:
            self._stop = True
            self.results["notes"].append("interrupted by user")
        finally:
            leftovers = scopes.stop_all_bench_scopes()
            if leftovers:
                self.results["notes"].append(f"cleanup stopped leftover scopes: {', '.join(leftovers)}")
            if self.svc is not None:
                started = self.svc.start()
                ok = started and self.cli.apply_state(True, "active")
                self.results["notes"].append(
                    f"restored conductor.service running={self.svc.is_active()} state={self.cli.state()}"
                    + ("" if ok else " (FAILED - check 'systemctl --user status conductor')"))
            elif self.cli is not None and original is not None:
                ok = self.cli.apply_state(original["enabled"], original["mode"])
                self.results["notes"].append(
                    f"restored conductor state enabled={original['enabled']} mode={original['mode']}"
                    + ("" if ok else " (FAILED - check 'conductor status')"))
            signal.signal(signal.SIGTERM, old_term)
            self._write()
        return self.results

    def _paired(self, sid: str) -> None:
        conds = CONDITIONS_PAIRED if self.cli is not None else ("none",)
        for rep in range(1, self.opts.reps + 1):
            order = conds if rep % 2 == 1 else tuple(reversed(conds))   # ABBA: no order bias
            for cond in order:
                if self._stop:
                    return
                if not self.set_condition(cond):
                    self.results["notes"].append(f"{sid} rep {rep}: could not set condition {cond} "
                                                 f"({self.last_check})")
                    continue
                check = self.last_check
                waited = cooldown(self.host, self.opts, lambda: self._stop)
                res = sc.run_contention(self.ctx, sid, cond, rep)
                if res.get("aborted") and "temperature" in str(res["aborted"]) and not self._stop:
                    self.results["runs"].append(dict(res, retried=True))
                    self.log(f"  {sid} {cond} rep {rep}: {res['aborted']}; cooling and retrying once")
                    waited += cooldown(self.host, self.opts, lambda: self._stop)
                    res = sc.run_contention(self.ctx, sid, cond, rep)
                res["cooldown_s"] = waited
                res["condition_check"] = check
                res["daemon_running"] = self.svc.is_active() if self.svc else None
                self.results["runs"].append(res)
                p = res.get("probe") or {}
                self.log(f"  {sid} {cond:4s} rep {rep}: p99 wake {p.get('wake_us', {}).get('p99', '-')} us, "
                         f"miss {p.get('miss_pct', '-')}%, load {(res.get('load') or {}).get('units_per_s', '-')} u/s"
                         + (f", build {(res.get('build') or {}).get('compiles_per_s', '-')} c/s" if res.get("build") else "")
                         + f", temp {(res.get('metrics') or {}).get('temp_c', {}).get('avg')}"
                         + f", eff probe_demoted={(res.get('effect') or {}).get('probe_demoted')} "
                           f"probe_boosted={(res.get('effect') or {}).get('probe_boosted')} "
                           f"load_demoted={(res.get('effect') or {}).get('load_demoted')} "
                           f"other={len((res.get('effect') or {}).get('other_actions') or [])}"
                         + (f", ABORTED: {res['aborted']}" if res.get("aborted") else ""))
                self._write()

    def _pick_daemon(self):
        o = self.opts
        if not o.private_daemon and self.cli is not None and installed_daemon_pid():
            return InstalledDaemon(self.cli)
        if not PrivateDaemon.available(o.repo_root):
            return None
        d = PrivateDaemon(o.repo_root, mode="monitor", allow_active=o.allow_private_active)
        if not d.start():
            d.close()
            self.results["notes"].append("private daemon failed to start")
            return None
        return d

    def _with_daemon(self, sid: str) -> None:
        if self.svc is not None and not self.svc.is_active():
            self.set_condition("on")
        daemon = self._pick_daemon()
        if daemon is None:
            self.results["notes"].append(f"{sid}: skipped, no daemon available (installed or private)")
            return
        try:
            if sid == "S5":
                modes = ["monitor", "active"] if daemon.can_activate else ["monitor"]
                self.results["overhead"] = sc.run_overhead(self.ctx, daemon, modes)
            else:
                mode = self.opts.soak_mode if daemon.can_activate else "monitor"
                if not daemon.cli.apply_state(True, mode):
                    self.results["notes"].append(f"S6: could not set mode {mode}")
                self.results["soak"] = sc.run_soak(self.ctx, daemon)
                self.results["soak"]["mode"] = mode
        finally:
            daemon.close()


def _atomic_write(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
