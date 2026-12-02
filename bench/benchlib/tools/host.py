"""Read-only access to /proc, /sys and cgroupfs for benchmark measurements.

Every root is injectable so tests can point the reader at fixture trees.
File handles are always closed (with-statements); discovered sensor paths are
cached once per Host instance (bounded: a handful of paths).
"""
from __future__ import annotations

import glob
import os

PSI_RESOURCES = ("cpu", "memory", "io")
WATCH_FILES = ("cpu.weight", "cpu.max", "cpu.idle", "memory.high", "cgroup.freeze")


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def parse_psi(text: str) -> dict[str, dict[str, float]]:
    """Parse a PSI file ('some avg10=.. avg60=.. avg300=.. total=..' lines)."""
    out: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        vals: dict[str, float] = {}
        for kv in parts[1:]:
            key, _, val = kv.partition("=")
            try:
                vals[key] = float(val)
            except ValueError:
                continue
        out[parts[0]] = vals
    return out


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse /proc/meminfo into {key: kB}."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields:
            try:
                out[key.strip()] = int(fields[0])
            except ValueError:
                continue
    return out


def parse_stat_cpu_ticks(text: str) -> int | None:
    """utime+stime (fields 14,15) from a /proc/<pid>/stat line; comm may contain spaces."""
    _, sep, tail = text.rpartition(")")
    if not sep:
        return None
    fields = tail.split()
    try:
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None


class Host:
    """Read-only view of the machine (or of a fixture tree)."""

    def __init__(self, proc_root: str = "/proc", sys_root: str = "/sys",
                 cgroup_root: str = "/sys/fs/cgroup") -> None:
        self.proc_root = proc_root
        self.sys_root = sys_root
        self.cgroup_root = cgroup_root
        self.clk_tck = os.sysconf("SC_CLK_TCK")
        self.page_size = os.sysconf("SC_PAGE_SIZE")
        self._temp_paths: list[str] | None = None
        self._freq_paths: list[str] | None = None

    # ---- system-wide -------------------------------------------------------
    def meminfo(self) -> dict[str, int]:
        return parse_meminfo(_read(f"{self.proc_root}/meminfo") or "")

    def mem_available_bytes(self) -> int | None:
        kb = self.meminfo().get("MemAvailable")
        return None if kb is None else kb * 1024

    def psi(self, resource: str) -> dict[str, dict[str, float]]:
        if resource not in PSI_RESOURCES:
            raise ValueError(resource)
        return parse_psi(_read(f"{self.proc_root}/pressure/{resource}") or "")

    def psi_avg10(self, resource: str, kind: str = "some") -> float | None:
        return self.psi(resource).get(kind, {}).get("avg10")

    def cpu_times(self) -> tuple[int, int] | None:
        """(busy, total) jiffies from the aggregate 'cpu' line of /proc/stat."""
        text = _read(f"{self.proc_root}/stat") or ""
        line = text.split("\n", 1)[0].split()
        if not line or line[0] != "cpu":
            return None
        try:
            vals = [int(v) for v in line[1:9]]
        except ValueError:
            return None
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return total - idle, total

    def _discover_temp_paths(self) -> list[str]:
        paths = []
        for zone in sorted(glob.glob(f"{self.sys_root}/class/thermal/thermal_zone*")):
            if (_read(f"{zone}/type") or "").strip() == "x86_pkg_temp":
                paths.append(f"{zone}/temp")
        if not paths:
            for hw in sorted(glob.glob(f"{self.sys_root}/class/hwmon/hwmon*")):
                if (_read(f"{hw}/name") or "").strip() == "coretemp":
                    paths.append(f"{hw}/temp1_input")
        return paths

    def temp_c(self) -> float | None:
        """Max CPU package temperature in C (x86_pkg_temp, else coretemp)."""
        if self._temp_paths is None:
            self._temp_paths = self._discover_temp_paths()
        best: float | None = None
        for path in self._temp_paths:
            raw = (_read(path) or "").strip()
            if raw.lstrip("-").isdigit():
                val = int(raw) / 1000.0
                best = val if best is None else max(best, val)
        return best

    def throttle_count(self) -> int | None:
        raw = (_read(f"{self.sys_root}/devices/system/cpu/cpu0/thermal_throttle/"
                     "package_throttle_count") or "").strip()
        return int(raw) if raw.isdigit() else None

    def freq_mhz(self) -> float | None:
        if self._freq_paths is None:
            self._freq_paths = sorted(glob.glob(
                f"{self.sys_root}/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))
        vals = []
        for path in self._freq_paths:
            raw = (_read(path) or "").strip()
            if raw.isdigit():
                vals.append(int(raw) / 1000.0)
        return sum(vals) / len(vals) if vals else None

    # ---- per process -------------------------------------------------------
    def pid_cpu_ticks(self, pid: int) -> int | None:
        text = _read(f"{self.proc_root}/{int(pid)}/stat")
        return None if text is None else parse_stat_cpu_ticks(text)

    def pid_rss_bytes(self, pid: int) -> int | None:
        text = _read(f"{self.proc_root}/{int(pid)}/statm")
        try:
            return int(text.split()[1]) * self.page_size if text else None
        except (IndexError, ValueError):
            return None

    def pid_alive(self, pid: int) -> bool:
        return os.path.exists(f"{self.proc_root}/{int(pid)}/stat")

    def pid_cgroup(self, pid: int) -> str | None:
        """cgroup v2 path relative to the cgroup root ('/user.slice/...')."""
        for line in (_read(f"{self.proc_root}/{int(pid)}/cgroup") or "").splitlines():
            if line.startswith("0::"):
                return line[3:].strip()
        return None

    # ---- cgroups (read only) ----------------------------------------------
    def cgroup_path(self, rel: str) -> str:
        """Absolute path of a cgroup; refuses traversal outside the cgroup root."""
        full = os.path.normpath(os.path.join(self.cgroup_root, rel.lstrip("/")))
        root = os.path.normpath(self.cgroup_root)
        if full != root and not full.startswith(root + os.sep):
            raise ValueError(f"cgroup path escapes root: {rel!r}")
        return full

    def cgroup_read(self, rel: str, name: str) -> str | None:
        text = _read(os.path.join(self.cgroup_path(rel), name))
        return None if text is None else text.strip()

    def cgroup_cpu_usec(self, rel: str) -> int | None:
        for line in (self.cgroup_read(rel, "cpu.stat") or "").splitlines():
            key, _, val = line.partition(" ")
            if key == "usage_usec" and val.strip().isdigit():
                return int(val)
        return None

    def cgroup_mem_current(self, rel: str) -> int | None:
        raw = self.cgroup_read(rel, "memory.current")
        return int(raw) if raw and raw.isdigit() else None

    def cgroup_watch_values(self, rel: str) -> dict[str, str]:
        """Current values of the files Conductor may govern (missing ones omitted)."""
        out = {}
        for name in WATCH_FILES:
            val = self.cgroup_read(rel, name)
            if val is not None:
                out[name] = val
        return out
