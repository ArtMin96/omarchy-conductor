"""/proc readers (read-only, allocation-light, hot-path safe).

Every function resolves its location through conductor.paths.proc_root() so tests can
point it at a fixture tree. Processes vanish at any moment: every per-pid reader
returns None (or an empty value) instead of raising.
"""

from __future__ import annotations

import os
import stat
from typing import NamedTuple

from conductor import paths

CLK_TCK: int = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE_KB: int = (os.sysconf("SC_PAGE_SIZE") // 1024) if hasattr(os, "sysconf") else 4
PF_KTHREAD = 0x00200000
_GONE = OSError  # FileNotFoundError, ProcessLookupError, PermissionError, ...
MAX_CMDLINE = 8192          # bytes kept of /proc/<pid>/cmdline
MAX_ARGS = 64               # argv entries kept
PTS_MAJOR_MIN, PTS_MAJOR_MAX = 136, 143     # UNIX98 pty slaves (Documentation/admin-guide/devices.txt)


class PidStat(NamedTuple):
    """The fields of /proc/<pid>/stat the sampler needs."""
    pid: int
    ppid: int
    comm: bytes             # raw; decode only when needed
    ticks: int              # utime + stime (clock ticks)
    starttime: int          # field 22, clock ticks since boot
    rss_kb: int
    kthread: bool


def read_bytes(path: str, size: int = 4096) -> bytes | None:
    """One read(2) of a small kernel file; None if missing/unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except _GONE:
        return None
    try:
        return os.read(fd, size)
    except _GONE:
        return None
    finally:
        os.close(fd)


def open_ro(path: str) -> int | None:
    """Open a kernel file for repeated pread() (O_CLOEXEC; never inherited)."""
    try:
        return os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except _GONE:
        return None


def pread_bytes(fd: int, size: int = 4096) -> bytes | None:
    """Fresh content of an fd from open_ro() (may be b""); None when the object is
    gone (a /proc/<pid> fd of an exited process never aliases a reused pid)."""
    try:
        return os.pread(fd, size, 0)
    except _GONE:
        return None


def close_fd(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def list_pids() -> list[int]:
    """All tgids currently in /proc."""
    try:
        names = os.listdir(paths.proc_root())
    except OSError:
        return []
    return [int(n) for n in names if n.isdigit()]


def parse_stat(pid: int, data: bytes) -> PidStat | None:
    """Parse /proc/<pid>/stat content (comm may contain spaces and parentheses)."""
    lp = data.find(b"(")
    rp = data.rfind(b")")
    if lp < 0 or rp < lp:
        return None
    f = data[rp + 2:].split()
    try:
        # f[0] is field 3 (state): field N -> f[N - 3]
        return PidStat(pid, int(f[1]), data[lp + 1:rp], int(f[11]) + int(f[12]),
                       int(f[19]), int(f[21]) * PAGE_KB, bool(int(f[6]) & PF_KTHREAD))
    except (IndexError, ValueError):
        return None


def read_stat(pid: int, root: str | None = None) -> PidStat | None:
    data = read_bytes(f"{root or paths.proc_root()}/{pid}/stat", 1024)
    return parse_stat(pid, data) if data else None


def read_cmdline(pid: int) -> list[str]:
    """argv (bounded); [] for kernel threads, zombies and vanished pids."""
    data = read_bytes(f"{paths.proc_root()}/{pid}/cmdline", MAX_CMDLINE)
    if not data:
        return []
    parts = data.rstrip(b"\0").split(b"\0", MAX_ARGS)[:MAX_ARGS]
    return [p.decode("utf-8", "replace") for p in parts]


def read_comm(pid: int) -> str:
    data = read_bytes(f"{paths.proc_root()}/{pid}/comm", 64)
    return data.strip().decode("utf-8", "replace") if data else ""


def read_cwd(pid: int) -> str | None:
    """Working directory (None if not permitted / gone). Only for display + labels."""
    try:
        return os.readlink(f"{paths.proc_root()}/{pid}/cwd")
    except _GONE:
        return None


def tty_atime(pid: int) -> float | None:
    """atime of the pseudo-terminal on pid's stdin (/dev/pts/N), or None.

    The kernel updates it when the terminal's reader consumes input (8 s
    granularity); 'w' shows the same value as IDLE. Read-only: one stat().

    stat() on /proc/<pid>/fd/0 follows the magic link to the pid's OWN open file, so
    a process in a container or another devpts instance (podman, flatpak) is never
    confused with the host pty of the same number (no path round-trip)."""
    try:
        st = os.stat(f"{paths.proc_root()}/{pid}/fd/0")
    except (OSError, ValueError):
        return None
    if not stat.S_ISCHR(st.st_mode) or not PTS_MAJOR_MIN <= os.major(st.st_rdev) <= PTS_MAJOR_MAX:
        return None
    return st.st_atime


def parse_cgroup(data: bytes | None) -> str:
    """'0::/a/b' line of /proc/<pid>/cgroup -> '/a/b' ('' if absent)."""
    if not data:
        return ""
    for line in data.split(b"\n"):
        if line.startswith(b"0::"):
            return line[3:].strip().decode("utf-8", "replace")
    return ""


def read_cgroup(pid: int) -> str:
    return parse_cgroup(read_bytes(f"{paths.proc_root()}/{pid}/cgroup", 4096))


def read_cpu_times() -> tuple[int, int] | None:
    """(total, idle+iowait) jiffies from the aggregate line of /proc/stat."""
    data = read_bytes(f"{paths.proc_root()}/stat", 512)
    if not data or not data.startswith(b"cpu "):
        return None
    try:
        v = [int(x) for x in data[4:data.index(b"\n")].split()]
    except ValueError:
        return None
    # user nice system idle iowait irq softirq steal (guest* already in user/nice)
    total = sum(v[:8])
    return total, v[3] + (v[4] if len(v) > 4 else 0)


def read_meminfo() -> dict[str, int]:
    """MemTotal/MemAvailable/SwapTotal/SwapFree in bytes (missing keys absent)."""
    data = read_bytes(f"{paths.proc_root()}/meminfo", 8192)
    out: dict[str, int] = {}
    if not data:
        return out
    for line in data.split(b"\n"):
        key, _, rest = line.partition(b":")
        if key in (b"MemTotal", b"MemAvailable", b"SwapTotal", b"SwapFree"):
            try:
                out[key.decode()] = int(rest.split()[0]) * 1024
            except (IndexError, ValueError):
                pass
    return out


def read_loadavg() -> float:
    data = read_bytes(f"{paths.proc_root()}/loadavg", 128)
    try:
        return float(data.split()[0]) if data else 0.0
    except (IndexError, ValueError):
        return 0.0


def read_uptime() -> float:
    data = read_bytes(f"{paths.proc_root()}/uptime", 128)
    try:
        return float(data.split()[0]) if data else 0.0
    except (IndexError, ValueError):
        return 0.0


def parse_psi(data: bytes | None) -> tuple[float, float]:
    """(some avg10, full avg10) of a pressure file; zeros when absent."""
    some = full = 0.0
    if not data:
        return some, full
    for line in data.split(b"\n"):
        if line.startswith(b"some avg10="):
            some = _psi_avg10(line)
        elif line.startswith(b"full avg10="):
            full = _psi_avg10(line)
    return some, full


def _psi_avg10(line: bytes) -> float:
    try:
        return float(line[11:line.index(b" ", 11)])
    except ValueError:
        return 0.0


def read_pressure(resource: str) -> tuple[float, float]:
    """System PSI (/proc/pressure/<cpu|memory|io>) -> (some avg10, full avg10)."""
    if resource not in ("cpu", "memory", "io"):
        return 0.0, 0.0
    return parse_psi(read_bytes(f"{paths.proc_root()}/pressure/{resource}", 512))


# --------------------------------------------------------------------------- on-demand detail readers
# Used only by observe.details (the panel's CPU/Memory detail views and
# 'conductor details'); never on the per-tick path.
MAX_CPUS = 1024
MAX_SWAPS = 32


def parse_per_cpu(data: bytes | None) -> dict[int, tuple[int, int, int]]:
    """/proc/stat content -> {cpu index: (total, idle+iowait, iowait)} jiffies."""
    out: dict[int, tuple[int, int, int]] = {}
    if not data:
        return out
    for line in data.split(b"\n"):
        if not line.startswith(b"cpu") or line.startswith(b"cpu "):
            if out:          # the cpuN lines are contiguous; stop after them
                break
            continue
        name, _, rest = line.partition(b" ")
        idx = name[3:]
        if not idx.isdigit():
            continue
        try:
            v = [int(x) for x in rest.split()]
        except ValueError:
            continue
        if len(v) < 4:
            continue
        iowait = v[4] if len(v) > 4 else 0
        out[int(idx)] = (sum(v[:8]), v[3] + iowait, iowait)
        if len(out) >= MAX_CPUS:
            break
    return out


def read_per_cpu_times() -> dict[int, tuple[int, int, int]]:
    """Per-CPU (total, idle+iowait, iowait) jiffies from /proc/stat."""
    return parse_per_cpu(read_bytes(f"{paths.proc_root()}/stat", 65536))


def parse_meminfo_all(data: bytes | None) -> dict[str, int]:
    """Every /proc/meminfo field, in bytes for kB fields (HugePages_* stay counts)."""
    out: dict[str, int] = {}
    if not data:
        return out
    for line in data.split(b"\n")[:128]:
        key, _, rest = line.partition(b":")
        parts = rest.split()
        if not key or not parts:
            continue
        try:
            n = int(parts[0])
        except ValueError:
            continue
        out[key.decode("ascii", "replace")] = n * 1024 if len(parts) > 1 and parts[1] == b"kB" else n
    return out


def read_meminfo_all() -> dict[str, int]:
    return parse_meminfo_all(read_bytes(f"{paths.proc_root()}/meminfo", 16384))


def parse_loadavg(data: bytes | None) -> dict[str, float | int] | None:
    """'0.52 0.61 0.70 3/1489 12345' -> load1/5/15, running, total tasks."""
    if not data:
        return None
    f = data.split()
    try:
        run, _, tot = f[3].partition(b"/")
        return {"load1": float(f[0]), "load5": float(f[1]), "load15": float(f[2]),
                "running": int(run), "tasks": int(tot)}
    except (IndexError, ValueError):
        return None


def read_loadavg_full() -> dict[str, float | int] | None:
    return parse_loadavg(read_bytes(f"{paths.proc_root()}/loadavg", 128))


def parse_swaps(data: bytes | None) -> list[dict[str, object]]:
    """/proc/swaps -> [{name, type, size, used, priority}] (bytes), bounded."""
    out: list[dict[str, object]] = []
    if not data:
        return out
    for line in data.split(b"\n")[1:]:
        f = line.split()
        if len(f) < 5:
            continue
        try:
            out.append({"name": f[0].decode("utf-8", "replace").replace("\\040", " "),
                        "type": f[1].decode("ascii", "replace"),
                        "size": int(f[2]) * 1024, "used": int(f[3]) * 1024, "priority": int(f[4])})
        except ValueError:
            continue
        if len(out) >= MAX_SWAPS:
            break
    return out


def read_swaps() -> list[dict[str, object]]:
    return parse_swaps(read_bytes(f"{paths.proc_root()}/swaps", 8192))


def parse_psi_full(data: bytes | None) -> dict[str, float]:
    """All averages of a pressure file: some10/some60/some300/full10/full60/full300."""
    out: dict[str, float] = {}
    if not data:
        return out
    for line in data.split(b"\n"):
        kind, _, rest = line.partition(b" ")
        if kind not in (b"some", b"full"):
            continue
        for kv in rest.split():
            k, _, v = kv.partition(b"=")
            if k in (b"avg10", b"avg60", b"avg300"):
                try:
                    out[kind.decode() + k[3:].decode()] = float(v)
                except ValueError:
                    pass
    return out


def read_pressure_full(resource: str) -> dict[str, float]:
    if resource not in ("cpu", "memory", "io"):
        return {}
    return parse_psi_full(read_bytes(f"{paths.proc_root()}/pressure/{resource}", 512))
