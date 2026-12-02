"""Shared dataclasses (SPEC section 3). Pure data, no behaviour."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ProcInfo:
    pid: int
    ppid: int
    comm: str
    cmdline: list[str]
    cpu_pct: float          # % of ONE core over last interval (can exceed 100)
    rss_kb: int
    cgroup: str             # path relative to cgroup root, e.g. "/user.slice/.../run-p1.scope"
    unit: str               # last path component ending in .scope/.service or ""
    label: str = ""         # human explanation (filled by sampler)
    starttime: int = 0      # field 22 of /proc/pid/stat (guards PID reuse)


@dataclass
class CgroupInfo:
    path: str               # relative to cgroup root
    name: str               # basename
    cpu_pct: float          # from cpu.stat usage_usec delta, % of one core
    mem_current: int        # bytes
    mem_peak: int           # bytes (0 if memory.peak missing)
    psi_mem_some10: float
    psi_cpu_some10: float
    pids: list[int] = field(default_factory=list)  # pids in this cgroup AND descendants
    has_window: bool = False
    focused: bool = False
    # comm -> number of processes born during the last few sample intervals in this
    # cgroup (or below). Reveals CPU burned by short-lived children that per-process
    # sampling never sees alive (filled by the sampler; top 5 comms only).
    spawned: dict[str, int] = field(default_factory=dict)


@dataclass
class SystemInfo:
    cpu_pct: float          # 0..100 of whole machine
    load1: float
    mem_total: int
    mem_available: int
    swap_total: int
    swap_used: int          # bytes
    psi_cpu_some10: float
    psi_mem_some10: float
    psi_mem_full10: float
    psi_io_some10: float
    psi_io_full10: float
    temp_c: float | None
    throttle_per_s: float
    freq_mhz: float
    power_profile: str


@dataclass
class Snapshot:
    ts: float
    interval: float
    system: SystemInfo
    procs: list[ProcInfo]
    cgroups: dict[str, CgroupInfo]
    focused_pid: int | None = None


@dataclass
class Action:
    """A reversible change performed by a governing feature."""
    module: str
    target: str             # cgroup relative path
    file: str               # e.g. "cpu.weight"
    old: str
    new: str
    reason: str
    ts: float
    label: str = ""


@dataclass
class Suggestion:
    id: str                 # stable id, e.g. "vite-idle:lerd-vite-foo.service"
    severity: str           # "info" | "warning" | "critical"
    title: str
    body: str
    action: dict | None = None  # {"cmd": ipc cmd, "args": {...}, "label": "Stop it"}
    module: str = "advisor"


@dataclass
class Incident:
    id: int | None
    kind: str               # "cpu" | "memory" | "io" | "thermal"
    start: float
    end: float | None
    peak: float
    culprit: str
    details: dict = field(default_factory=dict)
