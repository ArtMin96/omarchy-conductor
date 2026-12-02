"""Background sampler for one benchmark run.

Samples system PSI, memory, temperature, throttle counter, frequency and CPU
utilisation every 'interval' seconds, plus the Conductor-governed files of the
scopes under test. Keeps only running aggregates (O(1) memory per metric) and a
bounded set of distinct values per watched cgroup file. Raises the 'abort'
event when the package temperature stays >= abort_temp for abort_s seconds.
"""
from __future__ import annotations

import threading
import time

from .stats import Agg
from .tools.host import Host

MAX_DISTINCT_VALUES = 16


class RunMonitor:
    def __init__(self, host: Host, interval: float = 0.5, abort_temp: float = 100.0,
                 abort_s: float = 10.0) -> None:
        self.host = host
        self.interval = interval
        self.abort_temp = abort_temp
        self.abort_s = abort_s
        self.abort = threading.Event()
        self.abort_reason: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._watch: dict[str, str] = {}               # label -> cgroup rel path
        self._seen: dict[str, dict[str, list[str]]] = {}
        self._aggs: dict[str, Agg] = {k: Agg() for k in (
            "psi_cpu_some", "psi_mem_some", "psi_mem_full", "psi_io_some", "temp_c",
            "freq_mhz", "cpu_pct", "mem_available_mb")}
        self._hot_since: float | None = None
        self._t0 = 0.0
        self._t1 = 0.0
        self._throttle0: int | None = None
        self._throttle1: int | None = None

    def watch(self, label: str, cgroup_rel: str | None) -> None:
        if cgroup_rel:
            with self._lock:
                self._watch[label] = cgroup_rel
                self._seen.setdefault(label, {})

    def start(self) -> "RunMonitor":
        self._t0 = time.monotonic()
        self._throttle0 = self.host.throttle_count()
        self._thread = threading.Thread(target=self._loop, name="bench-monitor", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> dict:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        self._t1 = time.monotonic()
        self._throttle1 = self.host.throttle_count()
        return self.result()

    def _loop(self) -> None:
        prev_cpu = self.host.cpu_times()
        while not self._stop.wait(self.interval):
            cpu = self.host.cpu_times()
            if prev_cpu and cpu and cpu[1] > prev_cpu[1]:
                self._aggs["cpu_pct"].add(100.0 * (cpu[0] - prev_cpu[0]) / (cpu[1] - prev_cpu[1]))
            prev_cpu = cpu
            self.sample_once()

    def sample_once(self, now: float | None = None) -> None:
        """One sample (public for tests)."""
        now = time.monotonic() if now is None else now
        h = self.host
        a = self._aggs
        cpu, mem, io = h.psi("cpu"), h.psi("memory"), h.psi("io")
        a["psi_cpu_some"].add(cpu.get("some", {}).get("avg10"))
        a["psi_mem_some"].add(mem.get("some", {}).get("avg10"))
        a["psi_mem_full"].add(mem.get("full", {}).get("avg10"))
        a["psi_io_some"].add(io.get("some", {}).get("avg10"))
        avail = h.mem_available_bytes()
        a["mem_available_mb"].add(None if avail is None else avail / 2**20)
        a["freq_mhz"].add(h.freq_mhz())
        temp = h.temp_c()
        a["temp_c"].add(temp)
        self._check_thermal(temp, now)
        with self._lock:
            watched = list(self._watch.items())
        for label, rel in watched:
            seen = self._seen[label]
            for name, val in h.cgroup_watch_values(rel).items():
                vals = seen.setdefault(name, [])
                if val not in vals and len(vals) < MAX_DISTINCT_VALUES:
                    vals.append(val)

    def _check_thermal(self, temp: float | None, now: float) -> None:
        if temp is not None and temp >= self.abort_temp:
            if self._hot_since is None:
                self._hot_since = now
            elif now - self._hot_since >= self.abort_s and not self.abort.is_set():
                self.abort_reason = f"temperature >= {self.abort_temp:.0f}C for {self.abort_s:.0f}s"
                self.abort.set()
        else:
            self._hot_since = None

    def result(self) -> dict:
        elapsed = max(1e-9, (self._t1 or time.monotonic()) - self._t0)
        throttle = None
        if self._throttle0 is not None and self._throttle1 is not None:
            throttle = max(0, self._throttle1 - self._throttle0) / elapsed
        out = {k: v.as_dict() for k, v in self._aggs.items()}
        out["throttle_per_s"] = throttle
        out["elapsed_s"] = elapsed
        out["cgroup_values"] = {k: dict(v) for k, v in self._seen.items()}
        out["thermal_abort"] = self.abort_reason
        return out
