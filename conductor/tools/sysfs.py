"""/sys readers: thermal zones, throttle counters, cpufreq, platform_profile, and the
read-only cgroup v2 statistics the sampler needs every tick.

Read-only. Cgroup *writes* live exclusively in tools.cgroupfs (behind the Ledger);
the cgroup readers here are the allocation-light hot-path counterparts of
cgroupfs.read*/list_cgroups and take absolute directories to avoid re-joining paths.
Discovery results (which thermal zone, which cpufreq files) are cached with a small
fixed size and refreshed when a read fails.
"""

from __future__ import annotations

import os

from conductor import paths
from conductor.tools.procfs import parse_psi, read_bytes

MAX_CGROUPS = 4096   # hard cap on cgroups walked per tick
MAX_DEPTH = 16

_temp_files: tuple[str, ...] | None = None
_freq_files: tuple[str, ...] | None = None
_disc_root: str | None = None


def _reset_if_root_changed() -> str:
    global _temp_files, _freq_files, _disc_root
    root = paths.sys_root()
    if root != _disc_root:
        _temp_files = _freq_files = None
        _disc_root = root
    return root


def _read_int(path: str) -> int | None:
    data = read_bytes(path, 64)
    if not data:
        return None
    try:
        return int(data)
    except ValueError:
        return None


# --------------------------------------------------------------------------- thermal
def _discover_temp_files(root: str) -> tuple[str, ...]:
    """x86_pkg_temp thermal zones, else the coretemp 'Package id' hwmon inputs."""
    found: list[str] = []
    tz = f"{root}/class/thermal"
    try:
        names = sorted(os.listdir(tz))
    except OSError:
        names = []
    for n in names:
        if n.startswith("thermal_zone"):
            t = read_bytes(f"{tz}/{n}/type", 64)
            if t and t.strip() == b"x86_pkg_temp":
                found.append(f"{tz}/{n}/temp")
    if found:
        return tuple(found)
    hw = f"{root}/class/hwmon"
    try:
        names = sorted(os.listdir(hw))
    except OSError:
        names = []
    for n in names:
        name = read_bytes(f"{hw}/{n}/name", 64)
        if not name or name.strip() != b"coretemp":
            continue
        for i in range(1, 4):
            label = read_bytes(f"{hw}/{n}/temp{i}_label", 64)
            if label and label.startswith(b"Package"):
                found.append(f"{hw}/{n}/temp{i}_input")
    return tuple(found)


def read_temp_c() -> float | None:
    """Max CPU package temperature in C (None if no sensor)."""
    global _temp_files
    root = _reset_if_root_changed()
    if _temp_files is None:
        _temp_files = _discover_temp_files(root)
    best: int | None = None
    for f in _temp_files:
        v = _read_int(f)
        if v is None:
            _temp_files = None  # sensor vanished (e.g. module reload): rediscover next time
            continue
        if best is None or v > best:
            best = v
    return None if best is None else best / 1000.0


# --------------------------------------------------------------------------- throttle / freq / profile
def package_throttle_count() -> int | None:
    """cpu0 package_throttle_count (monotonic counter), None if unsupported."""
    root = _reset_if_root_changed()
    return _read_int(f"{root}/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count")


def _discover_freq_files(root: str) -> tuple[str, ...]:
    base = f"{root}/devices/system/cpu"
    try:
        cpus = [n for n in os.listdir(base) if n.startswith("cpu") and n[3:].isdigit()]
    except OSError:
        return ()
    cpus.sort(key=lambda n: int(n[3:]))
    files = [f"{base}/{c}/cpufreq/scaling_cur_freq" for c in cpus[:1024]]
    return tuple(f for f in files if os.path.exists(f))


def mean_freq_mhz() -> float:
    """Mean scaling_cur_freq over online CPUs (0.0 if unavailable)."""
    global _freq_files
    root = _reset_if_root_changed()
    if _freq_files is None:
        _freq_files = _discover_freq_files(root)
    total = n = 0
    for f in _freq_files:
        v = _read_int(f)
        if v is not None:
            total += v
            n += 1
    return total / n / 1000.0 if n else 0.0


def platform_profile() -> str:
    """/sys/firmware/acpi/platform_profile ("" when the firmware has none)."""
    data = read_bytes(f"{_reset_if_root_changed()}/firmware/acpi/platform_profile", 64)
    return data.strip().decode("ascii", "replace") if data else ""


# --------------------------------------------------------------------------- cgroup stats (read-only)
def walk_cgroups(root_abs: str, recursive: bool = True) -> list[str]:
    """root_abs plus descendant cgroup dirs (absolute, depth-first, no symlinks).

    recursive=False returns only root_abs's direct children (root excluded).
    """
    out: list[str] = [root_abs] if recursive else []
    stack: list[tuple[str, int]] = [(root_abs, 0)]
    while stack:
        d, depth = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        out.append(e.path)
                        if recursive and depth + 1 < MAX_DEPTH:
                            stack.append((e.path, depth + 1))
                        if len(out) >= MAX_CGROUPS:
                            return out
        except OSError:
            continue
    return out


def walk_cgroup_tree(root_abs: str) -> list[tuple[str, bool]]:
    """[(abs dir, has_child_cgroups)] for root_abs and all descendants (pre-order)."""
    out: list[tuple[str, bool]] = []
    stack: list[tuple[str, int]] = [(root_abs, 0)]
    while stack and len(out) < MAX_CGROUPS:
        d, depth = stack.pop()
        children: list[str] = []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        children.append(e.path)
        except OSError:
            continue
        out.append((d, bool(children)))
        if depth + 1 < MAX_DEPTH:
            stack.extend((c, depth + 1) for c in reversed(children))
    return out


def cgroup_nr_descendants(cg_abs: str) -> int | None:
    """nr_descendants from cgroup.stat (cheap change detector for the tree)."""
    data = read_bytes(f"{cg_abs}/cgroup.stat", 256)
    if not data:
        return None
    for line in data.split(b"\n"):
        if line.startswith(b"nr_descendants "):
            try:
                return int(line[15:])
            except ValueError:
                return None
    return None


def cgroup_memory_current(cg_abs: str) -> int | None:
    return _read_int(f"{cg_abs}/memory.current")


def cgroup_memory_peak(cg_abs: str) -> int:
    return _read_int(f"{cg_abs}/memory.peak") or 0


def parse_procs(data: bytes | None) -> list[int]:
    if not data:
        return []
    try:
        return [int(x) for x in data.split()]
    except ValueError:
        return []


def cgroup_procs(cg_abs: str) -> list[int]:
    """Process ids directly in this cgroup."""
    data = read_bytes(f"{cg_abs}/cgroup.procs", 65536)
    if not data:
        return []
    try:
        return [int(x) for x in data.split()]
    except ValueError:
        return []


def parse_int(data: bytes | None) -> int | None:
    if not data:
        return None
    try:
        return int(data)
    except ValueError:
        return None


def parse_usage_usec(data: bytes | None) -> int | None:
    """usage_usec from the first line of cpu.stat content."""
    if not data or not data.startswith(b"usage_usec "):
        return None
    try:
        return int(data[11:data.index(b"\n")])
    except ValueError:
        return None


def cgroup_usage_usec(cg_abs: str) -> int | None:
    """usage_usec (first line of cpu.stat)."""
    data = read_bytes(f"{cg_abs}/cpu.stat", 128)
    if not data or not data.startswith(b"usage_usec "):
        return None
    try:
        return int(data[11:data.index(b"\n")])
    except ValueError:
        return None


def cgroup_memory(cg_abs: str) -> tuple[int, int]:
    """(memory.current, memory.peak) in bytes; 0 for missing files."""
    return _read_int(f"{cg_abs}/memory.current") or 0, _read_int(f"{cg_abs}/memory.peak") or 0


def cgroup_psi(cg_abs: str, resource: str) -> float:
    """'some avg10' of <cpu|memory|io>.pressure of a cgroup."""
    return parse_psi(read_bytes(f"{cg_abs}/{resource}.pressure", 256))[0]


# --------------------------------------------------------------------------- on-demand detail readers
# Used only by observe.details (detail views, 'conductor details'); never per tick.
MAX_ZRAM = 16


def _read_text(path: str, size: int = 256) -> str:
    data = read_bytes(path, size)
    return data.strip().decode("utf-8", "replace") if data else ""


def _cpu_dirs(root: str) -> list[tuple[int, str]]:
    base = f"{root}/devices/system/cpu"
    try:
        names = [n for n in os.listdir(base) if n.startswith("cpu") and n[3:].isdigit()]
    except OSError:
        return []
    return sorted(((int(n[3:]), f"{base}/{n}") for n in names))[:1024]


def per_cpu_freq_mhz() -> dict[int, float]:
    """scaling_cur_freq of every CPU that has one, in MHz."""
    out: dict[int, float] = {}
    for idx, d in _cpu_dirs(_reset_if_root_changed()):
        v = _read_int(f"{d}/cpufreq/scaling_cur_freq")
        if v is not None:
            out[idx] = v / 1000.0
    return out


def cpu_core_ids() -> dict[int, int]:
    """Logical CPU -> physical core id (topology/core_id), for SMT siblings."""
    out: dict[int, int] = {}
    for idx, d in _cpu_dirs(_reset_if_root_changed()):
        v = _read_int(f"{d}/topology/core_id")
        if v is not None:
            out[idx] = v
    return out


def coretemp_cores() -> dict[int, float]:
    """Physical core id -> temperature in C, from the coretemp hwmon 'Core N' inputs."""
    root = _reset_if_root_changed()
    hw = f"{root}/class/hwmon"
    out: dict[int, float] = {}
    try:
        names = sorted(os.listdir(hw))
    except OSError:
        return out
    for n in names[:64]:
        if _read_text(f"{hw}/{n}/name", 64) != "coretemp":
            continue
        for i in range(1, 130):
            label = _read_text(f"{hw}/{n}/temp{i}_label", 64)
            if not label:
                if i > 2:
                    break
                continue
            if label.startswith("Core "):
                v = _read_int(f"{hw}/{n}/temp{i}_input")
                core = label[5:].strip()
                if v is not None and core.isdigit():
                    out[int(core)] = v / 1000.0
    return out


def package_throttle_total_ms() -> int | None:
    """cpu0 package_throttle_total_time_ms (monotonic), None if unsupported."""
    root = _reset_if_root_changed()
    return _read_int(f"{root}/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total_time_ms")


def cpufreq_policy() -> dict[str, object]:
    """cpu0's frequency policy: driver, governor, energy preference, min/max/base MHz."""
    root = _reset_if_root_changed()
    d = f"{root}/devices/system/cpu/cpu0/cpufreq"
    out: dict[str, object] = {}
    for key, name in (("driver", "scaling_driver"), ("governor", "scaling_governor"),
                      ("epp", "energy_performance_preference")):
        v = _read_text(f"{d}/{name}", 128)
        if v:
            out[key] = v
    for key, name in (("min_mhz", "cpuinfo_min_freq"), ("max_mhz", "cpuinfo_max_freq"),
                      ("base_mhz", "base_frequency")):
        v = _read_int(f"{d}/{name}")
        if v is not None:
            out[key] = v / 1000.0
    return out


def cgroup_psi_all(cg_abs: str, resource: str) -> dict[str, float]:
    """All averages (some10/some60/.../full300) of <cpu|memory|io>.pressure of a cgroup."""
    from conductor.tools.procfs import parse_psi_full
    if resource not in ("cpu", "memory", "io"):
        return {}
    return parse_psi_full(read_bytes(f"{cg_abs}/{resource}.pressure", 256))


def parse_mm_stat(data: bytes | None) -> dict[str, int] | None:
    """zram mm_stat: orig_data_size compr_data_size mem_used_total mem_limit mem_used_max ..."""
    if not data:
        return None
    f = data.split()
    try:
        return {"orig": int(f[0]), "compr": int(f[1]), "mem_used": int(f[2]),
                "mem_limit": int(f[3]), "mem_used_max": int(f[4])}
    except (IndexError, ValueError):
        return None


def zram_devices() -> list[dict[str, object]]:
    """Every initialised zram device: sizes in bytes and the active compressor."""
    root = _reset_if_root_changed()
    base = f"{root}/block"
    try:
        names = sorted(n for n in os.listdir(base) if n.startswith("zram") and n[4:].isdigit())
    except OSError:
        return []
    out: list[dict[str, object]] = []
    for n in names[:MAX_ZRAM]:
        disksize = _read_int(f"{base}/{n}/disksize") or 0
        mm = parse_mm_stat(read_bytes(f"{base}/{n}/mm_stat", 256))
        if not disksize or mm is None:
            continue
        algo = ""
        for tok in _read_text(f"{base}/{n}/comp_algorithm", 512).split():
            if tok.startswith("[") and tok.endswith("]"):
                algo = tok[1:-1]
        out.append({"name": n, "disksize": disksize, "algorithm": algo, **mm})
    return out
