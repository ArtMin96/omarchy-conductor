"""Build and briefly run the native probe/load plus memhog/churn (no scopes)."""
import os
import sys
import unittest

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bench")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import json  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

GCC = shutil.which("gcc")


def run_json(argv, timeout=30):
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return cp.returncode, json.loads(cp.stdout.strip().splitlines()[-1])


@unittest.skipUnless(GCC, "gcc not available")
class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        flags = ["-O2", "-Wall", "-Wextra", "-Werror", "-std=c11"]
        cls.probe = os.path.join(cls.tmp.name, "probe")
        cls.load = os.path.join(cls.tmp.name, "load")
        subprocess.run([GCC, *flags, "-o", cls.probe, os.path.join(BENCH, "probe.c")], check=True)
        subprocess.run([GCC, *flags, "-pthread", "-o", cls.load, os.path.join(BENCH, "load.c")], check=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_probe_frame_mode(self) -> None:
        rc, out = run_json([self.probe, "--duration", "0.5", "--work-us", "500"])
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(out["frames"], 25)
        self.assertLessEqual(out["wake_us"]["p50"], out["wake_us"]["p99"])
        self.assertGreater(out["frame_us"]["p50"], 0)
        self.assertGreaterEqual(out["miss_pct"], 0)

    def test_probe_wake_and_calibrate(self) -> None:
        rc, out = run_json([self.probe, "--mode", "wake", "--duration", "0.3"])
        self.assertEqual(rc, 0)
        self.assertNotIn("frame_us", out)
        rc, cal = run_json([self.probe, "--mode", "calibrate", "--work-us", "100"])
        self.assertGreater(cal["work_iters"], 0)

    def test_probe_rejects_bad_args(self) -> None:
        for args in (["--duration", "0"], ["--duration", "99999"], ["--mode", "x"],
                     ["--work-us", "20000"], ["--bogus", "1"]):
            cp = subprocess.run([self.probe, *args], capture_output=True, timeout=10, check=False)
            self.assertEqual(cp.returncode, 2, args)

    def test_probe_sigterm_prints_summary(self) -> None:
        p = subprocess.Popen([self.probe, "--duration", "30"], stdout=subprocess.PIPE, text=True)
        import time
        time.sleep(0.3)
        p.terminate()
        out, _ = p.communicate(timeout=10)
        self.assertTrue(json.loads(out)["interrupted"])

    def test_load(self) -> None:
        rc, out = run_json([self.load, "--threads", "2", "--duration", "0.3"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["threads"], 2)
        self.assertGreater(out["units_per_s"], 0)
        cp = subprocess.run([self.load, "--threads", "0"], capture_output=True, timeout=10, check=False)
        self.assertEqual(cp.returncode, 2)


class ScriptTests(unittest.TestCase):
    def test_memhog_small(self) -> None:
        sys.path.insert(0, BENCH)
        from benchlib.tools.host import Host
        avail = Host().mem_available_bytes() or 0
        if avail < (3072 + 512) * (1 << 20):
            self.skipTest("not enough MemAvailable above the 3 GiB floor")
        rc, out = run_json(["/usr/bin/python3", "-I", os.path.join(BENCH, "memhog.py"),
                            "--target-mb", "32", "--step-mb", "16", "--hold", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["allocated_mb"], 32)
        self.assertEqual(out["steps"], 2)
        self.assertIsNone(out["aborted"])

    def test_churn_small(self) -> None:
        rc, out = run_json(["/usr/bin/python3", "-I", os.path.join(BENCH, "churn.py"),
                            "--count", "5", "--duration", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["spawned"], 5)
        self.assertEqual(out["failed"], 0)


if __name__ == "__main__":
    unittest.main()
