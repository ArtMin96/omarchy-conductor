"""On-demand detail views: per-core CPU, memory composition, GPU.

Nothing here runs per tick. The daemon calls Details.compute() only for the IPC
command 'details' (the panel asks every 1-2 s while a detail view is open, and
'conductor details <kind>' asks once). Rates (per-core usage, throttling, GPU busy
and RC6 idle) are deltas against the previous call of the same kind, so the first
call after a pause reports them as None with "warm": false.

Every cache is small and bounded: the previous per-CPU jiffies (<= 1024 CPUs), the
DRM fds of at most MAX_DRM_PIDS processes, one previous engine sample per live DRM
client (clients that disappear are dropped on the next call), and the last result
per kind. A kind not asked for STALE_S seconds forgets its caches.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping

from conductor import paths
from conductor.tools import gpu, oomd, procfs, sysfs

KINDS = ("cpu", "memory", "gpu")
MIN_INTERVAL_S = 0.4          # repeated asks within this window share one result
MIN_DELTA_S = 0.2             # shortest window a rate is computed over
STALE_S = 30.0                # forget a kind's delta caches after this long unused
FD_RESCAN_S = 8.0             # how often NEW processes are checked for DRM fds
FD_FULL_RESCAN_S = 120.0      # how often every process's fds are checked again
MAX_DRM_KNOWN = 8192          # (pid, starttime) -> DRM fds cache, negatives included
OOMD_CONF_TTL_S = 60.0
MAX_DRM_PIDS = 512
MAX_CLIENTS = 1024
TOP_N = 6
GPU_TOP_N = 8
ENGINE_ORDER = ("render", "video", "video-enhance", "copy", "compute")
_GB = 1024 ** 3

LabelSource = Callable[[], Mapping[int, str]]


def _r(v: float | None, nd: int = 1) -> float | None:
    return None if v is None else round(v, nd)


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return lo if v < lo else hi if v > hi else v


def _procs(rows: Any, n: int) -> list[dict[str, Any]]:
    """Top rows from the state dict, reduced to what the views show."""
    out: list[dict[str, Any]] = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict):
            out.append({"pid": r.get("pid"), "label": str(r.get("label") or r.get("unit") or "")[:120],
                        "cpu_pct": r.get("cpu_pct"), "rss_mb": r.get("rss_mb")})
        if len(out) >= n:
            break
    return out


class Details:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: dict[str, tuple[float, dict[str, Any]]] = {}
        self._used: dict[str, float] = {}
        # cpu
        self._cpu_prev: tuple[float, dict[int, tuple[int, int, int]]] | None = None
        self._thr_prev: tuple[float, int | None, int | None] | None = None
        # memory
        self._oomd_conf: tuple[float, dict[str, Any]] | None = None
        # gpu
        self._card: tuple[str, dict[str, str]] | None = None
        self._rc6_prev: tuple[float, int] | None = None
        self._drm_pids: dict[int, tuple[int, ...]] = {}
        self._drm_scan_at: float | None = None
        # pid -> (starttime, DRM fds); () = no DRM fd. Only new pids (or reused pids,
        # caught by starttime) have their fds walked between full rescans.
        self._drm_known: dict[int, tuple[int, tuple[int, ...]]] = {}
        self._drm_full_at: float | None = None
        self._clients: dict[tuple[str, int], tuple[float, dict[str, int]]] = {}

    # ------------------------------------------------------------------ public
    def compute(self, kind: str, state: Mapping[str, Any] | None = None,
                labels: LabelSource | None = None) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        now = self._clock()
        self.expire(now)
        hit = self._last.get(kind)
        if hit is not None and now - hit[0] < MIN_INTERVAL_S:
            return hit[1]
        st = state or {}
        if kind == "cpu":
            res = self._cpu(now, st)
        elif kind == "memory":
            res = self._memory(now, st)
        else:
            res = self._gpu(now, labels)
        self._last[kind] = (now, res)
        self._used[kind] = now
        return res

    def expire(self, now: float | None = None) -> None:
        """Drop the caches of kinds nobody asked for in STALE_S seconds."""
        now = self._clock() if now is None else now
        for kind, t in list(self._used.items()):
            if now - t <= STALE_S:
                continue
            del self._used[kind]
            self._last.pop(kind, None)
            if kind == "cpu":
                self._cpu_prev = self._thr_prev = None
            elif kind == "memory":
                self._oomd_conf = None
            else:
                self._card = self._rc6_prev = self._drm_scan_at = self._drm_full_at = None
                self._drm_pids = {}
                self._drm_known = {}
                self._clients = {}

    def cache_sizes(self) -> dict[str, int]:
        """For tests and leak checks."""
        return {"cpus": len(self._cpu_prev[1]) if self._cpu_prev else 0,
                "drm_pids": len(self._drm_pids), "clients": len(self._clients), "results": len(self._last)}

    # ------------------------------------------------------------------ cpu
    def _cpu(self, now: float, state: Mapping[str, Any]) -> dict[str, Any]:
        cur = procfs.read_per_cpu_times()
        prev = self._cpu_prev
        warm = prev is not None and now - prev[0] >= MIN_DELTA_S
        freqs = sysfs.per_cpu_freq_mhz()
        core_ids = sysfs.cpu_core_ids()
        core_temps = sysfs.coretemp_cores()
        cores: list[dict[str, Any]] = []
        tot_d = busy_d = 0
        for idx in sorted(cur):
            usage = iowait = None
            p = prev[1].get(idx) if warm and prev else None
            if p is not None:
                d_total = cur[idx][0] - p[0]
                if d_total > 0:
                    d_idle = cur[idx][1] - p[1]
                    usage = _clamp(100.0 * (d_total - d_idle) / d_total)
                    iowait = _clamp(100.0 * (cur[idx][2] - p[2]) / d_total)
                    tot_d += d_total
                    busy_d += d_total - d_idle
            core = core_ids.get(idx)
            f = freqs.get(idx)
            cores.append({"cpu": idx, "usage": _r(usage), "iowait": _r(iowait),
                          "freq_mhz": round(f) if f else None, "core": core,
                          "temp_c": core_temps.get(core) if core is not None else None})
        if warm or prev is None or now - prev[0] >= MIN_DELTA_S:
            self._cpu_prev = (now, cur)
        count, total_ms = sysfs.package_throttle_count(), sysfs.package_throttle_total_ms()
        thr_s = thr_pct = None
        tp = self._thr_prev
        if tp is not None and now - tp[0] >= MIN_DELTA_S:
            dt = now - tp[0]
            if count is not None and tp[1] is not None and count >= tp[1]:
                thr_s = (count - tp[1]) / dt
            if total_ms is not None and tp[2] is not None and total_ms >= tp[2]:
                thr_pct = _clamp(100.0 * (total_ms - tp[2]) / (dt * 1000.0))
        if tp is None or now - tp[0] >= MIN_DELTA_S:
            self._thr_prev = (now, count, total_ms)
        valid = [c["freq_mhz"] for c in cores if c["freq_mhz"]]
        system = state.get("system") if isinstance(state.get("system"), dict) else {}
        return {
            "kind": "cpu", "warm": warm,
            "usage": _r(_clamp(100.0 * busy_d / tot_d)) if tot_d > 0 else None,
            "cores": cores,
            "freq_mhz": round(sum(valid) / len(valid)) if valid else None,
            "temp_c": sysfs.read_temp_c(),
            "core_temps": [{"core": k, "temp_c": v} for k, v in sorted(core_temps.items())],
            "throttle_per_s": _r(thr_s), "throttled_pct": _r(thr_pct), "throttle_count": count,
            "load": procfs.read_loadavg_full(),
            "policy": sysfs.cpufreq_policy(),
            "power_profile": str(system.get("power_profile") or ""),
            "top": _procs(state.get("top"), TOP_N),
        }

    # ------------------------------------------------------------------ memory
    def _oomd(self, now: float) -> dict[str, Any]:
        if self._oomd_conf is None or now - self._oomd_conf[0] > OOMD_CONF_TTL_S:
            self._oomd_conf = (now, oomd.read_config())
        return self._oomd_conf[1]

    def _memory(self, now: float, state: Mapping[str, Any]) -> dict[str, Any]:
        mi = procfs.read_meminfo_all()
        total = mi.get("MemTotal", 0)
        avail = mi.get("MemAvailable", 0)
        free = mi.get("MemFree", 0)
        buffers = mi.get("Buffers", 0)
        cached = mi.get("Cached", 0) + mi.get("SReclaimable", 0)
        apps = max(0, total - free - buffers - cached)
        swap_total = mi.get("SwapTotal", 0)
        swap_used = max(0, swap_total - mi.get("SwapFree", 0))
        zram = []
        for z in sysfs.zram_devices():
            orig, compr = int(z["orig"]), int(z["compr"])
            zram.append(dict(z, ratio=_r(orig / compr, 2) if compr > 0 else None))
        zram_names = {"/dev/" + str(z["name"]) for z in zram}
        swaps = []
        for s in procfs.read_swaps():
            name = str(s["name"])
            kind = "zram" if name in zram_names or name.startswith("/dev/zram") else (
                "file" if s["type"] == "file" else "partition")
            swaps.append(dict(s, kind=kind))
        conf = self._oomd(now)
        app_psi = sysfs.cgroup_psi_all(f"{paths.user_root()}/app.slice", "memory")
        full10 = app_psi.get("full10")
        limit = float(conf["limit_pct"])
        swap_pct = 100.0 * swap_used / swap_total if swap_total else None
        return {
            "kind": "memory", "warm": True,
            "total": total, "used": max(0, total - avail), "available": avail, "free": free,
            "apps": apps, "cached": cached, "page_cache": mi.get("Cached", 0), "buffers": buffers,
            "shared": mi.get("Shmem", 0), "slab_reclaimable": mi.get("SReclaimable", 0),
            "dirty": mi.get("Dirty", 0), "swap_cached": mi.get("SwapCached", 0),
            "swap": {"total": swap_total, "used": swap_used},
            "zram": zram, "swaps": swaps,
            "psi": procfs.read_pressure_full("memory"),
            "oomd": {
                "running": oomd.running(), "watched": bool(conf["app_slice_kill"]), "cgroup": "app.slice",
                "limit_pct": limit, "duration_s": conf["duration_s"], "swap_limit_pct": conf["swap_limit_pct"],
                "pressure_full10": full10, "pressure_full60": app_psi.get("full60"),
                "headroom_pct": _r(limit - full10) if full10 is not None else None,
                "swap_used_pct": _r(swap_pct),
            },
            "top": _procs(state.get("top_mem"), TOP_N),
        }

    # ------------------------------------------------------------------ gpu
    def _pick_card(self) -> tuple[str, dict[str, str]] | None:
        if self._card is not None:
            return self._card
        cards = gpu.list_cards()
        best = None
        for c in cards:
            if gpu.card_freqs(c):           # an i915-style GT: the one with clocks
                best = c
                break
        best = best or (cards[0] if cards else None)
        if best is None:
            return None
        vendor, device = gpu.card_pci(best)
        info = {"card": best.rsplit("/", 1)[-1], "driver": gpu.card_driver(best),
                "pci": f"{vendor}:{device}" if vendor else "", "pdev": gpu.card_pdev(best),
                "name": gpu.pci_name(vendor, device)}
        self._card = (best, info)
        return self._card

    def _scan_drm(self, now: float) -> None:
        """Find processes holding /dev/dri fds. Incremental: a pid already checked (same
        starttime) keeps its cached answer; only new pids have their fd table walked,
        except on a full rescan every FD_FULL_RESCAN_S."""
        full = self._drm_full_at is None or now - self._drm_full_at >= FD_FULL_RESCAN_S
        found: dict[int, tuple[int, ...]] = {}
        known: dict[int, tuple[int, tuple[int, ...]]] = {}
        for pid in procfs.list_pids():
            prev = self._drm_known.get(pid)
            if not full and prev is not None and not prev[1]:
                # Known without DRM fds: not even its stat is read (a reused pid that
                # opens the GPU is found by the next full rescan).
                if len(known) < MAX_DRM_KNOWN:
                    known[pid] = prev
                continue
            st = procfs.read_stat(pid)
            if st is not None and st.kthread:
                continue
            start = st.starttime if st is not None else -1
            if not full and prev is not None and prev[0] == start:
                fds = prev[1]
            else:
                fds = tuple(gpu.drm_fds(pid)[:64])
            if len(known) < MAX_DRM_KNOWN:
                known[pid] = (start, fds)
            if fds and len(found) < MAX_DRM_PIDS:
                found[pid] = fds
        self._drm_known = known
        self._drm_pids = found
        self._drm_scan_at = now
        if full:
            self._drm_full_at = now

    def _gpu(self, now: float, labels: LabelSource | None) -> dict[str, Any]:
        picked = self._pick_card()
        if picked is None:
            return {"kind": "gpu", "warm": False, "available": False, "sources": {"freq": False, "rc6": False, "fdinfo": False}}
        card, info = picked
        freqs = gpu.card_freqs(card)
        rc6 = gpu.card_rc6_ms(card)
        rc6_pct = None
        rp = self._rc6_prev
        if rc6 is not None and rp is not None and now - rp[0] >= MIN_DELTA_S and rc6 >= rp[1]:
            rc6_pct = _clamp(100.0 * (rc6 - rp[1]) / ((now - rp[0]) * 1000.0))
        if rc6 is not None and (rp is None or now - rp[0] >= MIN_DELTA_S):
            self._rc6_prev = (now, rc6)
        if self._drm_scan_at is None or now - self._drm_scan_at >= FD_RESCAN_S:
            self._scan_drm(now)
        clients: dict[tuple[str, int], tuple[int, gpu.DrmClient]] = {}
        for pid, fds in list(self._drm_pids.items()):
            seen = False
            for fd in fds:
                c = gpu.parse_fdinfo(gpu.read_fdinfo(pid, fd))
                if c is None:
                    continue
                seen = True
                if info["pdev"] and c.pdev and c.pdev != info["pdev"]:
                    continue
                key = (c.pdev, c.client_id)
                if key not in clients and len(clients) < MAX_CLIENTS:
                    clients[key] = (pid, c)
            if not seen:
                self._drm_pids.pop(pid, None)     # exited or closed its GPU fds
                k = self._drm_known.get(pid)
                if k is not None:
                    self._drm_known[pid] = (k[0], ())
        engine_tot: dict[str, float] = {}
        per_pid: dict[int, dict[str, Any]] = {}
        new_prev: dict[tuple[str, int], tuple[float, dict[str, int]]] = {}
        warm = False
        for key, (pid, c) in clients.items():
            prev = self._clients.get(key)
            row = per_pid.setdefault(pid, {"engines": {}, "resident": 0, "clients": 0})
            row["resident"] += c.resident
            row["clients"] += 1
            if prev is not None and now - prev[0] >= MIN_DELTA_S:
                warm = True
                dt_ns = (now - prev[0]) * 1e9
                for eng, ns in c.engines.items():
                    d = ns - prev[1].get(eng, ns)
                    if d < 0:
                        continue
                    pct = 100.0 * d / dt_ns / c.capacity.get(eng, 1)
                    engine_tot[eng] = engine_tot.get(eng, 0.0) + pct
                    row["engines"][eng] = row["engines"].get(eng, 0.0) + pct
                new_prev[key] = (now, dict(c.engines))
            elif prev is not None:
                new_prev[key] = prev               # too soon: keep the older sample
            else:
                new_prev[key] = (now, dict(c.engines))
            for eng in c.engines:
                engine_tot.setdefault(eng, 0.0)
        self._clients = new_prev
        names = labels() if labels is not None else {}
        groups: dict[str, dict[str, Any]] = {}
        for pid, row in per_pid.items():
            label = str(names.get(pid) or procfs.read_comm(pid) or pid)[:120]
            g = groups.setdefault(label, {"label": label, "pid": pid, "engines": {}, "resident": 0, "clients": 0})
            g["resident"] += row["resident"]
            g["clients"] += row["clients"]
            for eng, pct in row["engines"].items():
                g["engines"][eng] = g["engines"].get(eng, 0.0) + pct
        procs = []
        for g in groups.values():
            engs = {e: _r(_clamp(v)) for e, v in g["engines"].items()}
            busy = max(engs.values()) if (warm and engs) else (0.0 if warm else None)
            procs.append({"pid": g["pid"], "label": g["label"], "busy_pct": busy, "engines": engs,
                          "mem_mb": _r(g["resident"] / (1024 * 1024)), "clients": g["clients"]})
        procs.sort(key=lambda p: (-(p["busy_pct"] or 0.0), -(p["mem_mb"] or 0.0), p["label"]))
        order = {e: i for i, e in enumerate(ENGINE_ORDER)}
        engines = [{"name": e, "busy_pct": _r(_clamp(v)) if warm else None}
                   for e, v in sorted(engine_tot.items(), key=lambda kv: (order.get(kv[0], 99), kv[0]))]
        busy_vals = [e["busy_pct"] for e in engines if e["busy_pct"] is not None]
        return {
            "kind": "gpu", "warm": warm or (not clients and rc6_pct is not None), "available": True,
            **info,
            "freq": freqs,
            "rc6_pct": _r(rc6_pct),
            "busy_pct": max(busy_vals) if busy_vals else (0.0 if warm else None),
            "engines": engines,
            "clients": len(clients),
            "procs": procs[:GPU_TOP_N],
            "sources": {"freq": bool(freqs), "rc6": rc6 is not None, "fdinfo": bool(clients)},
        }
