"""Sampler: one Snapshot per tick from /proc, /sys and cgroupfs (read-only).

Hot-path rules (SPEC 11/14): per tick read only /proc/<pid>/stat for every pid plus a
few cgroup stat files; cmdline/cwd/label are resolved once per (pid, starttime, comm,
cgroup) and cached. Every cache is keyed by live pids / live cgroups and pruned each
tick by set difference, so memory is bounded by what currently exists.
"""

from __future__ import annotations

import os
import resource
import time
from collections import deque
from typing import Callable

from conductor import paths
from conductor.model import CgroupInfo, ProcInfo, Snapshot, SystemInfo
from conductor.observe import explain
from conductor.tools import procfs, sysfs
from conductor.tools.procfs import parse_psi

MAX_PROCS = 32768          # hard cap per tick (defensive; pid_max can be 4M)
POWER_TTL = 30.0
TREE_REFRESH_TICKS = 30    # re-walk the cgroup tree at least this often
PEAK_EVERY_TICKS = 5       # memory.peak only changes upward; refresh it every N ticks
MIN_RATE_INTERVAL = 0.5    # s; shorter gaps between samples reuse the previous rates (a 10 ms
                           # clock tick over a 20 ms gap would read as 50% CPU)
SPAWN_WINDOW_TICKS = 5     # newborn-process counts are kept for this many rate samples
MAX_SPAWNS_PER_TICK = 1024
MAX_SPAWN_COMMS = 5
MAX_FDS = 4096             # cached read fds (pread at offset 0 is ~2x cheaper than open/read/close),
                           # further capped to a quarter of RLIMIT_NOFILE
LabelFn = Callable[[ProcInfo, "str | None"], str]


class _FdCache:
    """Bounded cache of read-only fds for hot files; evicted with the owning pid/cgroup."""
    __slots__ = ("fds", "cap")

    def __init__(self, cap: int) -> None:
        self.fds: dict[object, int] = {}
        self.cap = cap

    def read(self, key: object, path: str, size: int) -> bytes | None:
        fd = self.fds.get(key)
        if fd is not None:
            data = procfs.pread_bytes(fd, size)
            if data is not None:
                return data
            procfs.close_fd(fd)             # gone or recreated under the same name: reopen once
            del self.fds[key]
        if len(self.fds) >= self.cap:
            return procfs.read_bytes(path, size)
        fd = procfs.open_ro(path)
        if fd is None:
            return None
        data = procfs.pread_bytes(fd, size)
        if data is None:
            procfs.close_fd(fd)
        else:
            self.fds[key] = fd
        return data

    def drop(self, key: object) -> None:
        fd = self.fds.pop(key, None)
        if fd is not None:
            procfs.close_fd(fd)

    def retain(self, alive: Callable[[object], bool]) -> None:
        for key in [k for k in self.fds if not alive(k)]:
            self.drop(key)

    def close(self) -> None:
        for fd in self.fds.values():
            procfs.close_fd(fd)
        self.fds.clear()


class _Meta:
    """Per-(pid, starttime) cache entry."""
    __slots__ = ("starttime", "comm_raw", "comm", "cmdline", "ticks", "cpu", "proc_cg", "cgroup", "unit", "label")

    def __init__(self, starttime: int, comm_raw: bytes, cmdline: list[str]) -> None:
        self.starttime = starttime
        self.comm_raw = comm_raw
        self.comm = comm_raw.decode("utf-8", "replace")
        self.cmdline = cmdline
        self.ticks = -1                 # utime+stime at the rate baseline (-1: unseen)
        self.cpu = 0.0                  # last computed cpu %
        self.proc_cg: str | None = None  # /proc/<pid>/cgroup, read lazily once
        self.cgroup = ""
        self.unit = ""
        self.label = ""


def _fd_budget() -> int:
    try:
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (OSError, ValueError):
        soft = 1024
    if soft == resource.RLIM_INFINITY or soft <= 0:
        soft = 1 << 20
    return max(0, min(MAX_FDS, soft // 4))


def choose_interval(snap: Snapshot, busy_s: float, idle_s: float) -> float:
    """SPEC 11: busy (system cpu > 40% or any PSI > 5) => busy interval, else idle."""
    s = snap.system
    busy = s.cpu_pct > 40.0 or max(s.psi_cpu_some10, s.psi_mem_some10, s.psi_io_some10) > 5.0
    return busy_s if busy else idle_s


class Sampler:
    """Stateful sampler; call sample() once per tick from a single thread."""

    def __init__(self, label_fn: LabelFn | None = None, clock: Callable[[], float] = time.monotonic,
                 boot_clock: Callable[[], float] | None = None) -> None:
        self._label_fn: LabelFn = label_fn or explain.label_for
        self._clock = clock
        self._boot_clock = boot_clock or (lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
        self._meta: dict[int, _Meta] = {}
        self._cg_usage: dict[str, tuple[int, float]] = {}   # rel -> (usage_usec baseline, last cpu %)
        self._cg_peak: dict[str, int] = {}
        self._tree: list[tuple[str, str, bool]] = []   # (rel, abs, has_children) under user_root
        self._tree_key: tuple[str, int | None] = ("", None)
        self._tree_age = 0
        self._tree_dirty = True
        self._tick = 0
        self._kthreads: set[int] = set()     # kernel threads: skipped, set rebuilt every refresh
        self._last_mono = 0.0
        self._last_boot_ticks = 0           # CLOCK_BOOTTIME at last sample, in clock ticks
        self._last_cpu: tuple[int, int] | None = None
        self._last_throttle: int | None = None
        self._sys_rates = (0.0, 0.0)            # last (cpu %, throttle/s)
        self._last_call = 0.0
        fd_cap = _fd_budget()
        self._stat_fds = _FdCache(fd_cap // 2)       # pid -> /proc/<pid>/stat
        self._cg_fds = _FdCache(fd_cap // 2)         # (rel, file no.) -> cgroup file
        self._power = ("", 0.0)             # (profile, monotonic ts)
        # per rate sample: {cgroup rel: {comm: newborn count}}; bounded deque
        self._spawns: deque[dict[str, dict[str, int]]] = deque(maxlen=SPAWN_WINDOW_TICKS)

    # ------------------------------------------------------------------ public
    def sample(self) -> Snapshot:
        """Rates (cpu %, throttle/s) are deltas over the time since the last *rate*
        sample; calls closer than MIN_RATE_INTERVAL report the previous rates and keep
        the old baselines, so quick extra calls can never produce spikes."""
        mono = self._clock()
        rate_interval = mono - self._last_mono if self._last_mono else 0.0
        advance = not self._last_mono or rate_interval >= MIN_RATE_INTERVAL
        boot_ticks = int(self._boot_clock() * procfs.CLK_TCK)
        cg_root = paths.cgroup_root().rstrip("/")
        user_rel, own_pids = self._read_user_tree(cg_root)
        procs = self._sample_procs(rate_interval, advance, own_pids)
        cgroups = self._sample_cgroups(cg_root, user_rel, own_pids, procs, rate_interval, advance)
        system = self._sample_system(rate_interval, advance)
        interval = mono - self._last_call if self._last_call else 0.0
        self._last_call = mono
        if advance:
            self._last_mono = mono
            self._last_boot_ticks = boot_ticks
        self._tick += 1
        return Snapshot(ts=time.time(), interval=interval, system=system, procs=procs, cgroups=cgroups)

    def close(self) -> None:
        """Release cached fds (idempotent; the sampler stays usable)."""
        self._stat_fds.close()
        self._cg_fds.close()

    def cache_sizes(self) -> dict[str, int]:
        """For leak tests/benchmarks."""
        return {"procs": len(self._meta), "cgroups": len(self._cg_usage), "peaks": len(self._cg_peak),
                "tree": len(self._tree), "git": len(explain._git_cache),
                "fds": len(self._stat_fds.fds) + len(self._cg_fds.fds), "kthreads": len(self._kthreads)}

    # ------------------------------------------------------------------ cgroup tree
    def _read_user_tree(self, cg_root: str) -> tuple[list[str], dict[str, list[int]]]:
        """Every cgroup under user_root (incl. itself) with the pids directly in it.

        The directory walk is cached and redone only when nr_descendants changes, a
        cgroup vanished, or every TREE_REFRESH_TICKS ticks. Only leaf cgroups can hold
        processes in cgroup v2, so only their cgroup.procs is read.
        """
        user_abs = paths.user_root().rstrip("/")
        key = (user_abs, sysfs.cgroup_nr_descendants(user_abs))
        self._tree_age += 1
        if self._tree_dirty or key != self._tree_key or self._tree_age >= TREE_REFRESH_TICKS:
            n = len(cg_root)
            self._tree = [(d[n:], d, kids) for d, kids in sysfs.walk_cgroup_tree(user_abs)] \
                if os.path.isdir(user_abs) else []
            self._tree_key, self._tree_age, self._tree_dirty = key, 0, False
        rels: list[str] = []
        own: dict[str, list[int]] = {}
        cg_read = self._cg_fds.read
        for rel, d, has_children in self._tree:
            rels.append(rel)
            own[rel] = [] if has_children else sysfs.parse_procs(cg_read((rel, 2), d + "/cgroup.procs", 65536))
        return rels, own

    # ------------------------------------------------------------------ processes
    def _sample_procs(self, interval: float, advance: bool, own_pids: dict[str, list[int]]) -> list[ProcInfo]:
        pid_cg: dict[int, str] = {p: rel for rel, pl in own_pids.items() for p in pl}
        root = paths.proc_root()
        meta = self._meta
        scale = 100.0 / (procfs.CLK_TCK * interval) if interval > 0 and advance else 0.0
        last_boot = self._last_boot_ticks
        label_fn = self._label_fn
        stat_read, parse_stat = self._stat_fds.read, procfs.parse_stat
        out: list[ProcInfo] = []
        seen: set[int] = set()
        born: dict[str, dict[str, int]] = {}   # cgroup -> comm -> newborns this interval
        n_born = 0
        # Kernel threads are never reported; remember them instead of re-reading their
        # stat every tick. PIDs are allocated sequentially, so reuse of a remembered pid
        # by a user process before the periodic rebuild is practically impossible.
        kthreads = self._kthreads
        if self._tick % TREE_REFRESH_TICKS == 0 or len(kthreads) > MAX_PROCS:
            kthreads.clear()
        for pid in procfs.list_pids()[:MAX_PROCS]:
            if pid in kthreads:
                continue
            data = stat_read(pid, f"{root}/{pid}/stat", 1024)
            st = parse_stat(pid, data) if data else None
            if st is None:
                continue
            if st.kthread:
                kthreads.add(pid)
                self._stat_fds.drop(pid)
                continue
            m = meta.get(pid)
            if m is None or m.starttime != st.starttime or m.comm_raw != st.comm:
                old = m if m is not None and m.starttime == st.starttime else None
                m = _Meta(st.starttime, st.comm, procfs.read_cmdline(pid))
                if old is not None:          # same process, exec/rename: keep the CPU baseline
                    m.ticks, m.cpu = old.ticks, old.cpu
                meta[pid] = m
            seen.add(pid)
            cg = pid_cg.get(pid)
            if cg is None:
                if m.proc_cg is None:
                    m.proc_cg = procfs.read_cgroup(pid)
                cg = m.proc_cg
            if cg != m.cgroup or not m.label:
                m.cgroup = cg
                m.unit = explain.unit_of(cg)
                tmp = ProcInfo(pid, st.ppid, m.comm, m.cmdline, 0.0, st.rss_kb, cg, m.unit, "", st.starttime)
                m.label = label_fn(tmp, procfs.read_cwd(pid))
            if advance:
                if m.ticks >= 0:
                    delta = st.ticks - m.ticks
                elif last_boot and st.starttime >= last_boot:
                    delta = st.ticks   # born since the baseline: all its CPU is in this interval
                    if n_born < MAX_SPAWNS_PER_TICK:
                        n_born += 1
                        c = born.setdefault(cg, {})
                        c[m.comm] = c.get(m.comm, 0) + 1
                else:
                    delta = 0          # first sight of an old process: no baseline yet
                m.ticks = st.ticks
                m.cpu = max(delta, 0) * scale
            elif m.ticks < 0:
                m.ticks = st.ticks     # new during a short gap: baseline only
            out.append(ProcInfo(pid, st.ppid, m.comm, m.cmdline, m.cpu,
                                st.rss_kb, cg, m.unit, m.label, st.starttime))
        if advance:
            self._spawns.append(born)
        if len(meta) != len(seen):
            for dead in meta.keys() - seen:
                del meta[dead]
        if len(self._stat_fds.fds) != len(seen):
            self._stat_fds.retain(seen.__contains__)
        return out

    # ------------------------------------------------------------------ cgroups
    def _sample_cgroups(self, cg_root: str, user_rel: list[str], own_pids: dict[str, list[int]],
                        procs: list[ProcInfo], interval: float, advance: bool) -> dict[str, CgroupInfo]:
        # Recursive pid aggregation: deepest first, each cgroup feeds its parent.
        agg: dict[str, list[int]] = {rel: list(own_pids[rel]) for rel in user_rel}
        for rel in sorted(user_rel, key=lambda r: r.count("/"), reverse=True):
            parent = rel.rpartition("/")[0]
            if parent in agg and agg[rel]:
                agg[parent].extend(agg[rel])
        # First-level system.slice children (report only): pids from per-proc cgroups.
        sys_abs = f"{cg_root}/system.slice"
        sys_children = sysfs.walk_cgroups(sys_abs, recursive=False) if os.path.isdir(sys_abs) else []
        if sys_children:
            prefix = "/system.slice/"
            plen = len(prefix)
            sys_pids: dict[str, list[int]] = {}
            for p in procs:
                if p.cgroup.startswith(prefix):
                    child = prefix + p.cgroup[plen:].split("/", 1)[0]
                    sys_pids.setdefault(child, []).append(p.pid)
            for d in sys_children:
                rel = d[len(cg_root):]
                if rel in sys_pids:          # skip mounts/sockets/empty units
                    agg[rel] = sys_pids[rel]
        usage_prev, peaks = self._cg_usage, self._cg_peak
        refresh_peaks = self._tick % PEAK_EVERY_TICKS == 0
        scale = 100.0 / (interval * 1e6) if interval > 0 else 0.0
        manageable = tuple(r + "/" for r in paths.manageable_roots_rel())
        cg_read = self._cg_fds.read
        out: dict[str, CgroupInfo] = {}
        for rel, pids in agg.items():
            d = cg_root + rel
            usage = sysfs.parse_usage_usec(cg_read((rel, 0), d + "/cpu.stat", 128))
            cur = sysfs.parse_int(cg_read((rel, 1), d + "/memory.current", 64))
            if usage is None and cur is None:
                self._tree_dirty = True       # vanished mid-tick: re-walk next time
                continue
            cpu = 0.0
            if usage is not None:
                prev = usage_prev.get(rel)
                if prev is None:
                    usage_prev[rel] = (usage, 0.0)
                elif advance:
                    cpu = (usage - prev[0]) * scale if usage >= prev[0] else 0.0
                    usage_prev[rel] = (usage, cpu)
                else:
                    cpu = prev[1]
            peak = peaks.get(rel)
            if peak is None or refresh_peaks:
                peak = peaks[rel] = sysfs.parse_int(cg_read((rel, 3), d + "/memory.peak", 64)) or 0
            if pids and rel.startswith(manageable):
                psi_mem = parse_psi(cg_read((rel, 4), d + "/memory.pressure", 256))[0]
                psi_cpu = parse_psi(cg_read((rel, 5), d + "/cpu.pressure", 256))[0]
            else:   # PSI only where a guard can act; empty/session/system cgroups report 0
                psi_mem = psi_cpu = 0.0
            out[rel] = CgroupInfo(rel, rel.rpartition("/")[2], cpu, cur or 0, peak, psi_mem, psi_cpu, pids)
        self._attach_spawns(out)
        changed = False
        if len(usage_prev) != len(out):
            for gone in usage_prev.keys() - out.keys():
                del usage_prev[gone]
                changed = True
        if len(peaks) != len(out):
            for gone in peaks.keys() - out.keys():
                del peaks[gone]
                changed = True
        if changed or self._tree_age == 0:
            self._cg_fds.retain(lambda k: k[0] in out)   # type: ignore[index]
        return out

    def _attach_spawns(self, out: dict[str, CgroupInfo]) -> None:
        """Sum the newborn window per cgroup and its ancestors (only cgroups that spawned)."""
        totals: dict[str, dict[str, int]] = {}
        for tick in self._spawns:
            for rel, comms in tick.items():
                node = rel
                while node:
                    if node in out:
                        t = totals.setdefault(node, {})
                        for comm, n in comms.items():
                            t[comm] = t.get(comm, 0) + n
                    node = node.rpartition("/")[0]
        for rel, comms in totals.items():
            out[rel].spawned = dict(sorted(comms.items(), key=lambda kv: -kv[1])[:MAX_SPAWN_COMMS])

    # ------------------------------------------------------------------ system
    def _sample_system(self, interval: float, advance: bool) -> SystemInfo:
        cpu_pct, rate = self._sys_rates
        if advance:
            cpu_pct, rate = 0.0, 0.0
            times = procfs.read_cpu_times()
            if times is not None:
                if self._last_cpu is not None:
                    dt = times[0] - self._last_cpu[0]
                    di = times[1] - self._last_cpu[1]
                    if dt > 0:
                        cpu_pct = max(0.0, min(100.0, 100.0 * (dt - di) / dt))
                self._last_cpu = times
            throttle = sysfs.package_throttle_count()
            if throttle is not None:
                if self._last_throttle is not None and interval > 0 and throttle >= self._last_throttle:
                    rate = (throttle - self._last_throttle) / interval
                self._last_throttle = throttle
            self._sys_rates = (cpu_pct, rate)
        mem = procfs.read_meminfo()
        psi_cpu, _ = procfs.read_pressure("cpu")
        psi_mem, psi_mem_full = procfs.read_pressure("memory")
        psi_io, psi_io_full = procfs.read_pressure("io")
        swap_total = mem.get("SwapTotal", 0)
        return SystemInfo(
            cpu_pct=cpu_pct, load1=procfs.read_loadavg(),
            mem_total=mem.get("MemTotal", 0), mem_available=mem.get("MemAvailable", 0),
            swap_total=swap_total, swap_used=max(0, swap_total - mem.get("SwapFree", swap_total)),
            psi_cpu_some10=psi_cpu, psi_mem_some10=psi_mem, psi_mem_full10=psi_mem_full,
            psi_io_some10=psi_io, psi_io_full10=psi_io_full,
            temp_c=sysfs.read_temp_c(), throttle_per_s=rate, freq_mhz=sysfs.mean_freq_mhz(),
            power_profile=self._power_profile(),
        )

    def _power_profile(self) -> str:
        """platform_profile from sysfs, else power.get_cached() (refreshed <= every 30s)."""
        profile = sysfs.platform_profile()
        if profile:
            return profile
        value, ts = self._power
        now = self._clock()
        if ts and now - ts < POWER_TTL:
            return value
        try:
            from conductor.tools import power  # engineer C's adapter; optional
            value = power.get_cached(POWER_TTL) or ""
        except Exception:  # ImportError or any adapter failure: unknown, never fatal
            value = ""
        self._power = (value, now)
        return value
