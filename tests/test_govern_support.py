"""Shared fakes for the test_govern_* suites (fake cgroup tree, snapshots, context)."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import unittest
from typing import Any

from conductor import paths
from conductor.core.ledger import Ledger
from conductor.core.protect import Protector
from conductor.model import CgroupInfo, ProcInfo, Snapshot, SystemInfo

GB = 1024 ** 3
MB = 1024 ** 2

DEFAULT_FILES = {
    "cpu.weight": "100", "cpu.idle": "0", "cpu.max": "max 100000",
    "memory.high": "max", "cgroup.freeze": "0", "cgroup.procs": "",
}


def config(**sections: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": True, "mode": "active",
        "focus_boost": {"enabled": True, "weight": 500},
        "background_tamer": {"enabled": True, "cpu_threshold": 120.0, "sustain_s": 15, "calm_s": 45,
                             "weight": 10, "use_cpu_idle": False, "isolate_from_windowed": True,
                             "exclude": []},
        "thermal_guard": {"enabled": True, "temp_high": 96.0, "temp_ok": 88.0, "sustain_s": 20,
                          "cap_cpus": 3.0, "power_profile_switch": False, "hot_profile": "balanced"},
        "memory_guard": {"enabled": True, "psi_some": 15.0, "avail_min_pct": 12.0, "sustain_s": 5,
                         "squeeze_ratio": 0.85, "freeze_enabled": False, "freeze_psi": 35.0,
                         "freeze_max_s": 30},
        "exit_watch": {"enabled": True, "apps": ["brave", "firefox", "code"]},
        "scheduler": {"enabled": True, "scheduler": "scx_bpfland", "scx_mode": "auto"},
        "protect": {"comms": ["Hyprland", "quickshell", "qs", "pipewire", "conductor"],
                    "units": ["session.slice"], "cgroup_globs": []},
    }
    for name, values in sections.items():
        cfg[name].update(values)
    return cfg


logging.getLogger("test.govern").setLevel(logging.ERROR)


class FakeCtx:
    def __init__(self, cfg: dict[str, Any], ledger: Ledger, mode: str = "active") -> None:
        self.config = cfg
        self.mode = mode
        self.ledger = ledger
        self.history: Any = None
        self.hypr: Any = FakeHypr(set(), None)   # connected, no windows (fail-closed needs a watcher)
        self.last_snapshot: Snapshot | None = None
        self.log = logging.getLogger("test.govern")
        self.actions: list[Any] = []
        self.notes: list[tuple[str, str, str]] = []
        self.t = 1000.0
        self.protector = Protector(cfg)

    def now(self) -> float:
        return self.t

    def is_protected(self, path: str, procs: list[ProcInfo] | None = None) -> bool:
        return self.protector.is_protected(path, procs)

    def notify(self, title: str, body: str, urgency: str = "normal") -> None:
        self.notes.append((title, body, urgency))

    def record_action(self, action: Any) -> None:
        self.actions.append(action)

    def emit_incident(self, incident: Any) -> None:
        pass


def system(**kw: Any) -> SystemInfo:
    base = dict(cpu_pct=20.0, load1=1.0, mem_total=16 * GB, mem_available=8 * GB, swap_total=16 * GB,
                swap_used=0, psi_cpu_some10=0.0, psi_mem_some10=0.0, psi_mem_full10=0.0,
                psi_io_some10=0.0, psi_io_full10=0.0, temp_c=60.0, throttle_per_s=0.0,
                freq_mhz=2000.0, power_profile="balanced")
    base.update(kw)
    return SystemInfo(**base)


def proc(pid: int, ppid: int, comm: str, cgroup: str, cpu: float = 0.0, rss_mb: int = 10,
         starttime: int | None = None) -> ProcInfo:
    unit = cgroup.rsplit("/", 1)[-1]
    unit = unit if unit.endswith((".scope", ".service")) else ""
    return ProcInfo(pid=pid, ppid=ppid, comm=comm, cmdline=[comm], cpu_pct=cpu, rss_kb=rss_mb * 1024,
                    cgroup=cgroup, unit=unit, label=comm, starttime=starttime or pid * 10)


def snapshot(procs: list[ProcInfo], ts: float, sysinfo: SystemInfo | None = None,
             focused: int | None = None, mem: dict[str, int] | None = None,
             windows: set[int] | None = None) -> Snapshot:
    """Cgroups for every proc cgroup and its ancestors; cpu/mem aggregated recursively."""
    cgs: dict[str, CgroupInfo] = {}
    for p in procs:
        path = p.cgroup
        while path and path != "/":
            info = cgs.get(path)
            if info is None:
                info = cgs[path] = CgroupInfo(path=path, name=path.rsplit("/", 1)[-1], cpu_pct=0.0,
                                              mem_current=0, mem_peak=0, psi_mem_some10=0.0,
                                              psi_cpu_some10=0.0)
            info.cpu_pct += p.cpu_pct
            info.mem_current += p.rss_kb * 1024
            info.pids.append(p.pid)
            if windows and p.pid in windows:
                info.has_window = True
            if focused is not None and p.pid == focused:
                info.focused = True
            path = path.rsplit("/", 1)[0]
    for path, value in (mem or {}).items():
        if path in cgs:
            cgs[path].mem_current = value
    return Snapshot(ts=ts, interval=2.0, system=sysinfo or system(), procs=procs, cgroups=cgs,
                    focused_pid=focused)


class FakeHypr:
    def __init__(self, windows: set[int], focused: int | None) -> None:
        self.windows = frozenset(windows)
        self.focused = focused
        self.is_fresh = True

    def fresh(self) -> bool:
        return self.is_fresh

    def window_pids(self) -> frozenset[int]:
        return self.windows

    def focused_pid(self) -> int | None:
        return self.focused

    def focused_title(self) -> str:
        return "a window"


class CgroupTestCase(unittest.TestCase):
    """Fake cgroup tree under CONDUCTOR_CGROUP_ROOT + a real Ledger in a temp runtime dir."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="conductor-govern-")
        self._env = {k: os.environ.get(k) for k in ("CONDUCTOR_CGROUP_ROOT", "CONDUCTOR_RUNTIME_DIR",
                                                    "CONDUCTOR_PROC_ROOT")}
        os.environ["CONDUCTOR_CGROUP_ROOT"] = os.path.join(self.tmp, "cg")
        # Empty fake /proc: the fake pids (100, 203, ...) must never be checked against
        # whatever real processes have those numbers.
        os.environ["CONDUCTOR_PROC_ROOT"] = os.path.join(self.tmp, "proc")
        os.makedirs(os.environ["CONDUCTOR_PROC_ROOT"], exist_ok=True)
        os.environ["CONDUCTOR_RUNTIME_DIR"] = os.path.join(self.tmp, "run")
        self.ur = paths.user_root_rel()
        self.app = self.ur + "/app.slice"
        self.bg = self.ur + "/background.slice"
        for root in (self.app, self.bg):
            self.mkcg(root)
        self.ledger = Ledger(paths.ledger_path())

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mkcg(self, rel: str, **files: str) -> str:
        d = os.path.join(paths.cgroup_root(), rel.lstrip("/"))
        os.makedirs(d, exist_ok=True)
        content = dict(DEFAULT_FILES)
        content.update({k.replace("_", "."): v for k, v in files.items()})
        for name, value in content.items():
            fp = os.path.join(d, name)
            if not os.path.exists(fp) or name in files or name.replace(".", "_") in files:
                with open(fp, "w") as f:
                    f.write(value + "\n")
        return rel

    def val(self, rel: str, name: str) -> str:
        with open(os.path.join(paths.cgroup_root(), rel.lstrip("/"), name)) as f:
            return f.read().strip()
