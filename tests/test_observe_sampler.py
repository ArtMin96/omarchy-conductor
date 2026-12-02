"""observe.sampler: rates, caching, eviction, cgroup aggregation, real-machine benchmark."""

from __future__ import annotations

import os
import statistics
import time
import unittest

from conductor.observe import sampler as sampler_mod
from conductor.observe.sampler import Sampler, choose_interval
from conductor.tools import procfs
from test_observe_support import APP_REL, USER_REL, FakeSystem, make_snap

HZ = procfs.CLK_TCK


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class SamplerFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fs = FakeSystem()
        self.ctx = self.fs.env()
        self.ctx.__enter__()
        self.mono = Clock(1000.0)
        self.boot = Clock(500.0)      # seconds since boot
        self.labels: list[int] = []

        def label_fn(p, cwd):  # counts calls: labels must be cached
            self.labels.append(p.pid)
            return f"L{p.pid}:{p.comm}"
        self.s = Sampler(label_fn=label_fn, clock=self.mono, boot_clock=self.boot)

    def tearDown(self) -> None:
        self.s.close()
        self.ctx.__exit__(None, None, None)
        self.fs.cleanup()

    def advance(self, dt: float) -> None:
        self.mono.t += dt
        self.boot.t += dt

    def by_pid(self, snap):
        return {p.pid: p for p in snap.procs}

    def test_cpu_delta_and_sleeping_process_is_zero(self) -> None:
        self.fs.add_proc(10, "busy", ["busy"], ticks=1000, starttime=100)
        self.fs.add_proc(11, "sleepy", ["sleepy"], ticks=5000, starttime=100)
        first = self.by_pid(self.s.sample())
        self.assertEqual(first[10].cpu_pct, 0.0)   # no baseline yet
        self.assertEqual(first[11].cpu_pct, 0.0)
        self.advance(2.0)
        self.fs.set_proc_stat(10, "busy", 1000 + 2 * HZ)   # 2 s of CPU in 2 s => 100 %
        snap = self.by_pid(self.s.sample())
        self.assertAlmostEqual(snap[10].cpu_pct, 100.0, places=3)
        self.assertEqual(snap[11].cpu_pct, 0.0)            # sleeping: no ticks => 0 %

    def test_quick_resample_never_spikes(self) -> None:
        """Regression: a second call 10 ms later must not turn 1 tick into ~100 %."""
        self.fs.add_proc(11, "sleepy", ["sleepy"], ticks=5000, starttime=100)
        self.s.sample()
        self.advance(2.0)
        self.s.sample()
        self.advance(0.01)
        self.fs.set_proc_stat(11, "sleepy", 5001)          # one clock tick
        snap = self.by_pid(self.s.sample())
        self.assertEqual(snap[11].cpu_pct, 0.0)            # previous rate reused
        self.assertAlmostEqual(snap[11].cpu_pct, 0.0)
        self.advance(2.0)
        snap = self.by_pid(self.s.sample())                # tick spread over 2.01 s
        self.assertLess(snap[11].cpu_pct, 1.0)

    def test_new_process_born_since_last_sample_counts_all_its_cpu(self) -> None:
        self.s.sample()
        self.advance(2.0)
        born = int((self.boot.t - 1.0) * HZ)              # started 1 s ago
        self.fs.add_proc(20, "new", ["new"], ticks=HZ // 2, starttime=born)
        snap = self.by_pid(self.s.sample())
        self.assertAlmostEqual(snap[20].cpu_pct, 25.0, places=3)   # 0.5 s over a 2 s interval

    def test_first_sight_of_old_process_is_zero(self) -> None:
        self.s.sample()
        self.advance(2.0)
        self.fs.add_proc(21, "old", ["old"], ticks=10 * HZ, starttime=1)
        self.assertEqual(self.by_pid(self.s.sample())[21].cpu_pct, 0.0)

    def test_pid_reuse_resets_baseline_and_label(self) -> None:
        self.fs.add_proc(30, "first", ["first"], ticks=10 * HZ, starttime=100)
        self.s.sample()
        self.advance(2.0)
        # Rewritten in place: a real /proc fd of the dead process would fail and be reopened
        # (covered by test_fd_cache_reopens_when_read_fails); here the content changes.
        self.fs.add_proc(30, "second", ["second"], ticks=5, starttime=150)   # old start => no baseline
        snap = self.by_pid(self.s.sample())
        self.assertEqual(snap[30].cpu_pct, 0.0)
        self.assertEqual(snap[30].label, "L30:second")

    def test_labels_cached_and_dead_pids_evicted(self) -> None:
        for pid in range(100, 110):
            self.fs.add_proc(pid, "p", ["p"], ticks=1)
        self.s.sample()
        self.assertEqual(len(self.labels), 10)
        for _ in range(3):
            self.advance(2.0)
            self.s.sample()
        self.assertEqual(len(self.labels), 10)              # once per (pid, starttime)
        for pid in range(100, 108):
            self.fs.remove_proc(pid)
        self.advance(2.0)
        self.s.sample()
        sizes = self.s.cache_sizes()
        self.assertEqual(sizes["procs"], 2)
        self.assertLessEqual(sizes["fds"], 2 + 6 * sizes["cgroups"])

    def test_churn_keeps_caches_bounded(self) -> None:
        for round_ in range(20):
            for i in range(30):
                self.fs.add_proc(1000 + round_ * 30 + i, "c", ["c"], ticks=i, cgroup=APP_REL + f"/run-{round_}.scope")
            self.advance(2.0)
            self.s.sample()
            for i in range(30):
                self.fs.remove_proc(1000 + round_ * 30 + i)
            self.fs.remove_cgroup(APP_REL + f"/run-{round_}.scope")
        self.advance(2.0)
        self.s.sample()
        sizes = self.s.cache_sizes()
        self.assertEqual(sizes["procs"], 0)
        self.assertLessEqual(sizes["cgroups"], 4)
        self.assertLessEqual(sizes["fds"], 30)

    def test_fd_cache_reopens_when_read_fails(self) -> None:
        from unittest import mock
        self.fs.add_proc(31, "a", ["a"])
        cache = sampler_mod._FdCache(8)
        path = f"{self.fs.proc}/31/stat"
        self.assertTrue(cache.read(31, path, 1024).startswith(b"31 (a)"))
        old_fd = cache.fds[31]
        real = procfs.pread_bytes
        calls = []

        def flaky(fd, size):    # the first read through the cached fd fails (process gone)
            calls.append(fd)
            return None if len(calls) == 1 else real(fd, size)
        with mock.patch.object(procfs, "pread_bytes", side_effect=flaky):
            self.assertTrue(cache.read(31, path, 1024).startswith(b"31 (a)"))
        self.assertEqual(len(calls), 2)                    # failed read, then a fresh open + read
        self.assertIn(31, cache.fds)
        del old_fd
        cache.close()
        self.assertEqual(cache.fds, {})
        tiny = sampler_mod._FdCache(0)                     # over budget: plain reads, no fds kept
        self.assertTrue(tiny.read(31, path, 1024))
        self.assertEqual(tiny.fds, {})

    def test_kernel_threads_excluded(self) -> None:
        self.fs.add_proc(2, "kthreadd", [], kthread=True, cgroup="/")
        self.fs.add_proc(40, "user", ["user"])
        pids = {p.pid for p in self.s.sample().procs}
        self.assertEqual(pids, {40})

    def test_cgroups_recursive_pids_cpu_and_system_slice(self) -> None:
        a = APP_REL + "/lerd-vite-site.service"
        b = APP_REL + "/app-graphical.slice/app-x.scope"
        self.fs.add_proc(50, "node", ["node"], cgroup=a)
        self.fs.add_proc(51, "bun", ["bun"], cgroup=a)
        self.fs.add_proc(52, "x", ["x"], cgroup=b)
        self.fs.add_proc(60, "dockerd", ["dockerd"], cgroup="/system.slice/docker.service")
        self.fs.add_cgroup("/system.slice/docker.service")
        self.fs.add_cgroup("/system.slice/boot.mount")            # no processes: not reported
        self.fs.set_cgroup(a, 1_000_000, mem=300 << 20, peak=400 << 20)
        self.s.sample()
        self.advance(2.0)
        self.fs.set_cgroup(a, 2_000_000)                          # 1 s CPU in 2 s => 50 %
        snap = self.s.sample()
        cg = snap.cgroups
        self.assertAlmostEqual(cg[a].cpu_pct, 50.0, places=3)
        self.assertEqual(cg[a].mem_current, 300 << 20)
        self.assertEqual(sorted(cg[a].pids), [50, 51])
        self.assertEqual(sorted(cg[APP_REL].pids), [50, 51, 52])
        self.assertEqual(sorted(cg[USER_REL].pids), [50, 51, 52])
        self.assertEqual(cg[APP_REL + "/app-graphical.slice"].pids, [52])
        self.assertEqual(cg["/system.slice/docker.service"].pids, [60])
        self.assertNotIn("/system.slice/boot.mount", cg)
        p = self.by_pid(snap)
        self.assertEqual(p[50].unit, "lerd-vite-site.service")
        self.assertEqual(p[60].cgroup, "/system.slice/docker.service")

    def test_moved_process_gets_new_cgroup_and_label(self) -> None:
        a, b = APP_REL + "/app-term.scope", "/background.slice/conductor-isolated-1.scope"
        self.fs.add_proc(70, "make", ["make"], cgroup=a)
        self.assertEqual(self.by_pid(self.s.sample())[70].unit, "app-term.scope")
        self.fs.set_cgroup_procs(a, [])
        self.fs.add_cgroup(USER_REL + b)
        self.fs.set_cgroup_procs(USER_REL + b, [70])
        self.advance(2.0)
        p = self.by_pid(self.s.sample())[70]
        self.assertEqual(p.cgroup, USER_REL + b)
        self.assertEqual(p.unit, "conductor-isolated-1.scope")
        self.assertEqual(self.labels.count(70), 2)

    def test_system_info(self) -> None:
        self.fs.add_thermal_zone(0, "x86_pkg_temp", 97000)
        self.fs.set_throttle(100)
        self.fs.set_platform_profile("performance")
        self.fs.set_cpu_times(1000, 800)
        self.s.sample()
        self.advance(2.0)
        self.fs.set_cpu_times(2000, 1300)     # 1000 jiffies, 500 idle => 50 %
        self.fs.set_throttle(300)             # 200 in 2 s
        self.fs.set_psi("memory", 7.5, 1.0)
        s = self.s.sample().system
        self.assertAlmostEqual(s.cpu_pct, 50.0)
        self.assertAlmostEqual(s.throttle_per_s, 100.0)
        self.assertAlmostEqual(s.temp_c, 97.0)
        self.assertEqual(s.power_profile, "performance")
        self.assertEqual(s.psi_mem_some10, 7.5)
        self.assertEqual(s.swap_used, 2 << 30)

    def test_choose_interval(self) -> None:
        self.assertEqual(choose_interval(make_snap(cpu_pct=50.0), 2.0, 5.0), 2.0)
        self.assertEqual(choose_interval(make_snap(cpu_pct=10.0, psi_mem_some10=6.0), 2.0, 5.0), 2.0)
        self.assertEqual(choose_interval(make_snap(cpu_pct=10.0), 2.0, 5.0), 5.0)


@unittest.skipUnless(os.path.exists("/proc/self/stat") and not os.environ.get("CONDUCTOR_PROC_ROOT"),
                     "needs a real /proc")
class SamplerRealMachineBenchmark(unittest.TestCase):
    """Micro-benchmark on the live machine (read-only). Prints ms per sample."""

    def test_sample_cost(self) -> None:
        s = Sampler()
        try:
            t0 = time.perf_counter()
            s.sample()
            first = time.perf_counter() - t0
            walls, cpus = [], []
            for _ in range(15):
                time.sleep(sampler_mod.MIN_RATE_INTERVAL + 0.05)
                w0, c0 = time.perf_counter(), time.process_time()
                snap = s.sample()
                walls.append(time.perf_counter() - w0)
                cpus.append(time.process_time() - c0)
            wall_ms, cpu_ms = statistics.median(walls) * 1000, statistics.median(cpus) * 1000
            print(f"\n[bench] Sampler.sample(): first {first * 1000:.1f} ms, steady median {wall_ms:.2f} ms wall /"
                  f" {cpu_ms:.2f} ms cpu, {len(snap.procs)} procs, {len(snap.cgroups)} cgroups, {s.cache_sizes()}")
            self.assertLess(cpu_ms, 40.0)       # target < 15 ms; generous bound for a loaded, hot laptop
            self.assertTrue(all(0.0 <= p.cpu_pct < 100.0 * (os.cpu_count() or 1) + 1 for p in snap.procs))
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
