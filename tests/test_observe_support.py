"""Shared helpers for test_observe_* (no tests here): a fake /proc, /sys and cgroupfs."""

from __future__ import annotations

import os
import tempfile
import time
from contextlib import contextmanager
from typing import Iterator

from conductor.model import CgroupInfo, ProcInfo, Snapshot, SystemInfo

UID = os.getuid()
USER_REL = f"/user.slice/user-{UID}.slice/user@{UID}.service"
APP_REL = USER_REL + "/app.slice"


def _w(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class FakeSystem:
    """A throwaway directory tree mimicking /proc, /sys and /sys/fs/cgroup."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conductor-observe-")
        self.root = self._tmp.name
        self.proc = os.path.join(self.root, "proc")
        self.sys = os.path.join(self.root, "sys")
        self.cg = os.path.join(self.root, "cgroup")
        os.makedirs(self.proc)
        self.set_cpu_times(1000, 800)
        self.set_meminfo(16 << 30, 8 << 30, 8 << 30, 6 << 30)
        _w(f"{self.proc}/loadavg", "1.50 1.20 1.00 2/300 12345\n")
        _w(f"{self.proc}/uptime", "10000.00 50000.00\n")
        for r in ("cpu", "memory", "io"):
            self.set_psi(r, 0.0, 0.0)
        self.add_cgroup(USER_REL)
        self.add_cgroup(APP_REL)
        self.add_cgroup("/system.slice")

    def cleanup(self) -> None:
        self._tmp.cleanup()

    @contextmanager
    def env(self) -> Iterator["FakeSystem"]:
        keys = {"CONDUCTOR_PROC_ROOT": self.proc, "CONDUCTOR_SYS_ROOT": self.sys,
                "CONDUCTOR_CGROUP_ROOT": self.cg}
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update(keys)
        try:
            yield self
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    # ---------------------------------------------------------------- /proc
    def set_cpu_times(self, total: int, idle: int) -> None:
        busy = total - idle
        _w(f"{self.proc}/stat", f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 1 0 0 1 0 0 0 0 0 0\nbtime 1\n")

    def set_meminfo(self, total: int, avail: int, swap_total: int, swap_free: int) -> None:
        _w(f"{self.proc}/meminfo", f"MemTotal: {total // 1024} kB\nMemFree: 1 kB\nMemAvailable: {avail // 1024} kB\n"
           f"SwapTotal: {swap_total // 1024} kB\nSwapFree: {swap_free // 1024} kB\n")

    def set_psi(self, resource: str, some: float, full: float) -> None:
        _w(f"{self.proc}/pressure/{resource}",
           f"some avg10={some:.2f} avg60=0.00 avg300=0.00 total=1\nfull avg10={full:.2f} avg60=0.00 avg300=0.00 total=1\n")

    def add_proc(self, pid: int, comm: str, argv: list[str], ticks: int = 0, starttime: int = 100,
                 rss_pages: int = 256, cgroup: str = APP_REL + "/app-x.scope", ppid: int = 1,
                 cwd: str | None = None, kthread: bool = False) -> None:
        d = f"{self.proc}/{pid}"
        os.makedirs(d, exist_ok=True)
        self.set_proc_stat(pid, comm, ticks, starttime, rss_pages, ppid, kthread)
        with open(f"{d}/cmdline", "wb") as f:
            f.write(b"".join(a.encode() + b"\0" for a in argv))
        _w(f"{d}/comm", comm + "\n")
        _w(f"{d}/cgroup", f"0::{cgroup}\n")
        if cwd is not None:
            if os.path.lexists(f"{d}/cwd"):
                os.unlink(f"{d}/cwd")
            os.symlink(cwd, f"{d}/cwd")
        if cgroup.startswith(USER_REL):
            self.add_cgroup(cgroup)
            procs = self.cgroup_procs(cgroup)
            if pid not in procs:
                self.set_cgroup_procs(cgroup, procs + [pid])

    def set_proc_stat(self, pid: int, comm: str, ticks: int, starttime: int = 100, rss_pages: int = 256,
                      ppid: int = 1, kthread: bool = False) -> None:
        flags = 0x00200000 if kthread else 0x400000
        utime, stime = ticks // 2, ticks - ticks // 2
        fields = ["S", str(ppid), "1", "1", "0", "-1", str(flags), "0", "0", "0", "0", str(utime), str(stime),
                  "0", "0", "20", "0", "1", "0", str(starttime), "1000000", str(rss_pages)] + ["0"] * 30
        _w(f"{self.proc}/{pid}/stat", f"{pid} ({comm}) " + " ".join(fields) + "\n")

    def remove_proc(self, pid: int) -> None:
        d = f"{self.proc}/{pid}"
        cg = ""
        try:
            with open(f"{d}/cgroup") as f:
                cg = f.read().strip()[3:]
        except OSError:
            pass
        for name in os.listdir(d):
            os.unlink(f"{d}/{name}")
        os.rmdir(d)
        if cg.startswith(USER_REL) and os.path.isdir(self.cg + cg):
            self.set_cgroup_procs(cg, [p for p in self.cgroup_procs(cg) if p != pid])

    # ---------------------------------------------------------------- cgroups
    def add_cgroup(self, rel: str, usage_usec: int = 0, mem: int = 1 << 20, peak: int = 2 << 20) -> str:
        d = self.cg + rel
        parent = rel.rpartition("/")[0]
        if parent and not os.path.isdir(self.cg + parent):
            self.add_cgroup(parent)          # real cgroupfs dirs always carry their files
        if not os.path.isdir(d):
            os.makedirs(d)
            self.set_cgroup(rel, usage_usec, mem, peak)
            _w(f"{d}/cgroup.procs", "")
            _w(f"{d}/memory.pressure", "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
            _w(f"{d}/cpu.pressure", "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        self._update_desc()
        return d

    def _update_desc(self) -> None:
        root = self.cg + USER_REL
        n = sum(len([x for x in dirs]) for _, dirs, _ in os.walk(root)) if os.path.isdir(root) else 0
        if os.path.isdir(root):
            _w(f"{root}/cgroup.stat", f"nr_descendants {n}\nnr_dying_descendants 0\n")

    def remove_cgroup(self, rel: str) -> None:
        d = self.cg + rel
        for name in os.listdir(d):
            os.unlink(f"{d}/{name}")
        os.rmdir(d)
        self._update_desc()

    def set_cgroup(self, rel: str, usage_usec: int, mem: int | None = None, peak: int | None = None,
                   psi_mem: float | None = None) -> None:
        d = self.cg + rel
        _w(f"{d}/cpu.stat", f"usage_usec {usage_usec}\nuser_usec {usage_usec}\nsystem_usec 0\n")
        if mem is not None:
            _w(f"{d}/memory.current", f"{mem}\n")
        if peak is not None:
            _w(f"{d}/memory.peak", f"{peak}\n")
        if psi_mem is not None:
            _w(f"{d}/memory.pressure", f"some avg10={psi_mem:.2f} avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")

    def cgroup_procs(self, rel: str) -> list[int]:
        with open(self.cg + rel + "/cgroup.procs") as f:
            return [int(x) for x in f.read().split()]

    def set_cgroup_procs(self, rel: str, pids: list[int]) -> None:
        _w(self.cg + rel + "/cgroup.procs", "".join(f"{p}\n" for p in pids))

    # ---------------------------------------------------------------- /sys
    def add_thermal_zone(self, idx: int, kind: str, milli_c: int) -> None:
        d = f"{self.sys}/class/thermal/thermal_zone{idx}"
        _w(f"{d}/type", kind + "\n")
        _w(f"{d}/temp", f"{milli_c}\n")

    def add_coretemp(self, milli_c: int) -> None:
        d = f"{self.sys}/class/hwmon/hwmon3"
        _w(f"{d}/name", "coretemp\n")
        _w(f"{d}/temp1_label", "Package id 0\n")
        _w(f"{d}/temp1_input", f"{milli_c}\n")

    def set_throttle(self, count: int) -> None:
        _w(f"{self.sys}/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count", f"{count}\n")

    def set_freq(self, khz: list[int]) -> None:
        for i, k in enumerate(khz):
            _w(f"{self.sys}/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq", f"{k}\n")

    def set_platform_profile(self, value: str) -> None:
        _w(f"{self.sys}/firmware/acpi/platform_profile", value + "\n")


def make_system(**kw) -> SystemInfo:
    base = dict(cpu_pct=10.0, load1=1.0, mem_total=16 << 30, mem_available=8 << 30, swap_total=8 << 30,
                swap_used=0, psi_cpu_some10=0.0, psi_mem_some10=0.0, psi_mem_full10=0.0, psi_io_some10=0.0,
                psi_io_full10=0.0, temp_c=60.0, throttle_per_s=0.0, freq_mhz=2000.0, power_profile="balanced")
    base.update(kw)
    return SystemInfo(**base)


def make_proc(pid: int, label: str, cpu: float = 0.0, rss_kb: int = 1024, cgroup: str = APP_REL + "/app-x.scope",
              starttime: int = 100, comm: str = "x") -> ProcInfo:
    unit = cgroup.rsplit("/", 1)[-1]
    return ProcInfo(pid, 1, comm, [comm], cpu, rss_kb, cgroup, unit, label, starttime)


def make_cgroup(path: str, cpu: float = 0.0, mem: int = 1 << 20, peak: int = 1 << 20, pids: list[int] | None = None,
                psi_mem: float = 0.0) -> CgroupInfo:
    return CgroupInfo(path, path.rsplit("/", 1)[-1], cpu, mem, peak, psi_mem, 0.0, list(pids or []))


def make_snap(ts: float | None = None, interval: float = 2.0, procs: list[ProcInfo] | None = None,
              cgroups: list[CgroupInfo] | None = None, **system) -> Snapshot:
    return Snapshot(ts if ts is not None else time.time(), interval, make_system(**system), list(procs or []),
                    {c.path: c for c in (cgroups or [])})
