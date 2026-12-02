"""Tests for bench/benchlib/tools/host.py and monitor.py against fixture trees."""
import os
import sys
import unittest

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bench")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

from benchlib.monitor import RunMonitor  # noqa: E402
from benchlib.tools.host import Host, parse_psi, parse_stat_cpu_ticks  # noqa: E402

LOAD_CG = "/user.slice/user-1000.slice/user@1000.service/app.slice/bench-load-0123abcd.scope"


def fixture_host() -> Host:
    return Host(proc_root=os.path.join(FIX, "proc"), sys_root=os.path.join(FIX, "sys"),
                cgroup_root=os.path.join(FIX, "cgroup"))


class HostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.h = fixture_host()

    def test_meminfo_and_psi(self) -> None:
        self.assertEqual(self.h.mem_available_bytes(), 6973860 * 1024)
        self.assertEqual(self.h.psi_avg10("memory"), 12.5)
        self.assertEqual(self.h.psi_avg10("memory", "full"), 4.25)
        self.assertEqual(self.h.psi_avg10("cpu"), 7.1)
        with self.assertRaises(ValueError):
            self.h.psi("../etc")

    def test_parse_psi_ignores_garbage(self) -> None:
        self.assertEqual(parse_psi("junk\nsome avg10=x avg60=1.0\n"), {"some": {"avg60": 1.0}})

    def test_cpu_times(self) -> None:
        busy, total = self.h.cpu_times()
        self.assertEqual(total, 1000)
        self.assertEqual(busy, 150)

    def test_temp_prefers_pkg_zone(self) -> None:
        self.assertEqual(self.h.temp_c(), 95.0)     # acpitz 105 C is ignored

    def test_throttle_and_freq(self) -> None:
        self.assertEqual(self.h.throttle_count(), 73313)
        self.assertAlmostEqual(self.h.freq_mhz(), 2500.0)

    def test_pid_readers_handle_parens_in_comm(self) -> None:
        self.assertEqual(self.h.pid_cpu_ticks(4242), 300)
        self.assertEqual(self.h.pid_rss_bytes(4242), 3000 * self.h.page_size)
        self.assertEqual(self.h.pid_cgroup(4242), LOAD_CG)
        self.assertIsNone(self.h.pid_cpu_ticks(99999))
        self.assertIsNone(parse_stat_cpu_ticks("garbage"))

    def test_cgroup_reads(self) -> None:
        self.assertEqual(self.h.cgroup_cpu_usec(LOAD_CG), 5000000)
        self.assertEqual(self.h.cgroup_mem_current(LOAD_CG), 314572800)
        vals = self.h.cgroup_watch_values(LOAD_CG)
        self.assertEqual(vals["cpu.weight"], "10")
        self.assertNotIn("cpu.idle", vals)

    def test_cgroup_path_traversal_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.h.cgroup_read("/../proc", "meminfo")


class MonitorTests(unittest.TestCase):
    def test_sample_aggregates_and_watch(self) -> None:
        mon = RunMonitor(fixture_host(), abort_temp=100.0)
        mon.watch("load", LOAD_CG)
        mon.watch("ignored", None)
        mon._throttle0 = 0
        for i in range(3):
            mon.sample_once(now=float(i))
        res = mon.result()
        self.assertEqual(res["psi_mem_some"]["max"], 12.5)
        self.assertEqual(res["temp_c"]["n"], 3)
        self.assertEqual(res["cgroup_values"]["load"]["cpu.weight"], ["10"])
        self.assertNotIn("ignored", res["cgroup_values"])
        self.assertIsNone(res["thermal_abort"])

    def test_thermal_abort_needs_continuous_heat(self) -> None:
        mon = RunMonitor(fixture_host(), abort_temp=100.0, abort_s=10.0)
        mon._check_thermal(101.0, 0.0)
        mon._check_thermal(99.0, 5.0)        # dip resets the timer
        mon._check_thermal(101.0, 6.0)
        mon._check_thermal(101.0, 15.0)
        self.assertFalse(mon.abort.is_set())
        mon._check_thermal(100.0, 16.5)
        self.assertTrue(mon.abort.is_set())
        self.assertIn("100", mon.abort_reason)

    def test_start_stop_thread(self) -> None:
        mon = RunMonitor(fixture_host(), interval=0.01).start()
        import time
        time.sleep(0.05)
        res = mon.stop()
        self.assertGreater(res["psi_cpu_some"]["n"], 0)
        self.assertIsNone(mon._thread)


if __name__ == "__main__":
    unittest.main()
