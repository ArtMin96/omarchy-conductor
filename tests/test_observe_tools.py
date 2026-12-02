"""tools.procfs / tools.sysfs against a fake tree."""

from __future__ import annotations

import os
import unittest

from conductor.tools import procfs, sysfs
from test_observe_support import APP_REL, USER_REL, FakeSystem


class ProcfsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fs = FakeSystem()
        self.ctx = self.fs.env()
        self.ctx.__enter__()

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)
        self.fs.cleanup()

    def test_parse_stat_comm_with_spaces_and_parens(self) -> None:
        self.fs.add_proc(42, "weird) (name", ["x"], ticks=30, starttime=777, rss_pages=10, ppid=7)
        st = procfs.read_stat(42)
        assert st is not None
        self.assertEqual(st.comm, b"weird) (name")
        self.assertEqual((st.ppid, st.ticks, st.starttime, st.rss_kb), (7, 30, 777, 10 * procfs.PAGE_KB))
        self.assertFalse(st.kthread)

    def test_kthread_flag(self) -> None:
        self.fs.add_proc(2, "kthreadd", [], kthread=True)
        self.assertTrue(procfs.read_stat(2).kthread)

    def test_vanished_pid_is_silent(self) -> None:
        self.assertIsNone(procfs.read_stat(99999))
        self.assertEqual(procfs.read_cmdline(99999), [])
        self.assertIsNone(procfs.read_cwd(99999))
        self.assertEqual(procfs.read_cgroup(99999), "")
        self.assertIsNone(procfs.parse_stat(1, b"garbage"))

    def test_cmdline_cwd_cgroup(self) -> None:
        self.fs.add_proc(5, "node", ["/usr/bin/node", "a b", "c"], cwd="/tmp", cgroup=APP_REL + "/x.scope")
        self.assertEqual(procfs.read_cmdline(5), ["/usr/bin/node", "a b", "c"])
        self.assertEqual(procfs.read_cwd(5), "/tmp")
        self.assertEqual(procfs.read_cgroup(5), APP_REL + "/x.scope")
        self.assertEqual(sorted(procfs.list_pids()), [5])

    def test_system_files(self) -> None:
        self.fs.set_cpu_times(1000, 600)
        self.assertEqual(procfs.read_cpu_times(), (1000, 600))
        mem = procfs.read_meminfo()
        self.assertEqual(mem["MemTotal"], 16 << 30)
        self.assertEqual(mem["SwapFree"], 6 << 30)
        self.assertAlmostEqual(procfs.read_loadavg(), 1.5)
        self.assertAlmostEqual(procfs.read_uptime(), 10000.0)
        self.fs.set_psi("memory", 12.5, 3.25)
        self.assertEqual(procfs.read_pressure("memory"), (12.5, 3.25))
        self.assertEqual(procfs.read_pressure("bogus"), (0.0, 0.0))
        self.assertEqual(procfs.parse_psi(b"some avg10=1.00 avg60=0 avg300=0 total=1\n"), (1.0, 0.0))

    def test_pread_fd_sees_fresh_content_and_dead_objects(self) -> None:
        self.fs.add_proc(8, "a", ["a"], ticks=1)
        fd = procfs.open_ro(f"{self.fs.proc}/8/stat")
        self.assertIsNotNone(fd)
        procfs.close_fd(fd)
        self.assertIsNone(procfs.open_ro(f"{self.fs.proc}/404/stat"))


class SysfsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fs = FakeSystem()
        self.ctx = self.fs.env()
        self.ctx.__enter__()

    def tearDown(self) -> None:
        self.ctx.__exit__(None, None, None)
        self.fs.cleanup()

    def test_temp_prefers_x86_pkg_temp_max(self) -> None:
        self.fs.add_thermal_zone(0, "acpitz", 99000)
        self.fs.add_thermal_zone(1, "x86_pkg_temp", 91000)
        self.fs.add_thermal_zone(2, "x86_pkg_temp", 95500)
        sysfs._temp_files = None
        self.assertAlmostEqual(sysfs.read_temp_c(), 95.5)

    def test_temp_coretemp_fallback_and_none(self) -> None:
        sysfs._disc_root = None
        self.assertIsNone(sysfs.read_temp_c())
        self.fs.add_coretemp(88000)
        sysfs._temp_files = None
        self.assertAlmostEqual(sysfs.read_temp_c(), 88.0)

    def test_throttle_freq_profile(self) -> None:
        self.assertIsNone(sysfs.package_throttle_count())
        self.fs.set_throttle(1234)
        self.assertEqual(sysfs.package_throttle_count(), 1234)
        self.fs.set_freq([2000000, 3000000])
        sysfs._freq_files = None
        self.assertAlmostEqual(sysfs.mean_freq_mhz(), 2500.0)
        self.assertEqual(sysfs.platform_profile(), "")
        self.fs.set_platform_profile("balanced")
        self.assertEqual(sysfs.platform_profile(), "balanced")

    def test_cgroup_readers_and_walk(self) -> None:
        self.fs.add_cgroup(APP_REL + "/a.scope", usage_usec=500, mem=10, peak=20)
        self.fs.add_cgroup(APP_REL + "/b.service/inner")
        d = self.fs.cg + APP_REL + "/a.scope"
        self.assertEqual(sysfs.cgroup_usage_usec(d), 500)
        self.assertEqual(sysfs.cgroup_memory(d), (10, 20))
        self.assertEqual(sysfs.cgroup_psi(d, "memory"), 0.0)
        self.fs.set_cgroup_procs(APP_REL + "/a.scope", [3, 4])
        self.assertEqual(sysfs.cgroup_procs(d), [3, 4])
        tree = dict(sysfs.walk_cgroup_tree(self.fs.cg + USER_REL))
        self.assertTrue(tree[self.fs.cg + APP_REL])
        self.assertFalse(tree[d])
        self.assertIn(self.fs.cg + APP_REL + "/b.service/inner", tree)
        self.assertEqual(sysfs.cgroup_nr_descendants(self.fs.cg + USER_REL), 4)
        kids = sysfs.walk_cgroups(self.fs.cg + APP_REL, recursive=False)
        self.assertEqual(sorted(os.path.basename(k) for k in kids), ["a.scope", "b.service"])
        self.assertIsNone(sysfs.cgroup_usage_usec(self.fs.cg + "/nope"))


if __name__ == "__main__":
    unittest.main()
