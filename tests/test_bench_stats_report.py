"""Tests for bench stats, report aggregation/verdicts and soak evaluation."""
import os
import sys
import unittest

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bench")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

from benchlib import report  # noqa: E402
from benchlib.scenarios import governed_changes, soak_verdict  # noqa: E402
from benchlib.stats import Agg, dig, linear_slope, median, pct_change, percentile, spread  # noqa: E402


def run(sid, cond, p99, miss=0.0, psi=0.0, kills=0, aborted=None, rep=1):
    return {"scenario": sid, "condition": cond, "rep": rep, "aborted": aborted,
            "probe": {"wake_us": {"p50": 50.0, "p99": p99}, "miss_pct": miss},
            "metrics": {"psi_mem_some": {"max": psi}}, "oom_kills": kills}


class StatsTests(unittest.TestCase):
    def test_percentile_and_median(self) -> None:
        self.assertIsNone(percentile([], 50))
        self.assertEqual(median([3, 1, 2]), 2)
        self.assertEqual(percentile([0, 10], 25), 2.5)
        self.assertEqual(percentile([5], 99), 5)

    def test_spread_skips_none(self) -> None:
        self.assertEqual(spread([1, None, 3]), {"median": 2.0, "min": 1.0, "max": 3.0, "n": 2})
        self.assertEqual(spread([None])["n"], 0)

    def test_pct_change_and_dig(self) -> None:
        self.assertEqual(pct_change(100, 70), -30.0)
        self.assertIsNone(pct_change(0, 1))
        self.assertEqual(dig({"a": {"b": 2}}, "a.b"), 2.0)
        self.assertIsNone(dig({"a": {"b": "x"}}, "a.b"))
        self.assertIsNone(dig({"a": None}, "a.b"))

    def test_slope_and_agg(self) -> None:
        self.assertAlmostEqual(linear_slope([0, 1, 2], [1, 3, 5]), 2.0)
        self.assertIsNone(linear_slope([1], [1]))
        a = Agg()
        for v in (1, None, 3):
            a.add(v)
        self.assertEqual(a.as_dict(), {"avg": 2.0, "min": 1, "max": 3, "n": 2})


class ReportTests(unittest.TestCase):
    def test_s1_pass_on_p99_gain(self) -> None:
        runs = [run("S1", "off", 1000), run("S1", "on", 600),
                run("S1", "off", 1100, rep=2), run("S1", "on", 650, rep=2)]
        v = report.evaluate(report.summarize(runs), None, None)
        self.assertEqual(v[0]["status"], "PASS")

    def test_s1_pass_on_fewer_misses_else_fail(self) -> None:
        s = report.summarize([run("S1", "off", 1000, miss=5.0), run("S1", "on", 950, miss=1.0)])
        self.assertEqual(report.evaluate(s, None, None)[0]["status"], "PASS")
        s = report.summarize([run("S1", "off", 1000, miss=1.0), run("S1", "on", 950, miss=1.0)])
        self.assertEqual(report.evaluate(s, None, None)[0]["status"], "FAIL")

    def test_aborted_runs_excluded(self) -> None:
        s = report.summarize([run("S1", "off", 1000), run("S1", "on", 100, aborted="hot"),
                              run("S1", "on", 2000)])
        self.assertEqual(s["S1"]["on"]["probe.wake_us.p99"]["median"], 2000)
        self.assertEqual(s["S1"]["on"]["_runs"], {"valid": 1, "total": 2})

    def test_s1_na_without_on(self) -> None:
        s = report.summarize([run("S1", "none", 1000)])
        self.assertEqual(report.evaluate(s, None, None)[0]["status"], "N/A")

    def test_s3_rules(self) -> None:
        ok = report.summarize([run("S3", "off", 1, psi=20), run("S3", "on", 1, psi=20.5)])
        self.assertEqual(report.evaluate(ok, None, None)[0]["status"], "PASS")
        kill = report.summarize([run("S3", "off", 1, psi=20), run("S3", "on", 1, psi=5, kills=1)])
        self.assertEqual(report.evaluate(kill, None, None)[0]["status"], "FAIL")
        worse = report.summarize([run("S3", "off", 1, psi=10), run("S3", "on", 1, psi=15)])
        self.assertEqual(report.evaluate(worse, None, None)[0]["status"], "FAIL")

    def test_s5_and_s6(self) -> None:
        good = {"cells": [{"mode": "monitor", "loaded": False, "cpu_pct": 0.4, "rss_mb": {"max": 30}}]}
        bad = {"cells": [{"mode": "active", "loaded": True, "cpu_pct": 2.0, "rss_mb": {"max": 30}}]}
        self.assertEqual(report.evaluate({}, good, None)[0]["status"], "PASS")
        self.assertEqual(report.evaluate({}, bad, None)[0]["status"], "FAIL")
        self.assertEqual(report.evaluate({}, None, {"pass": True, "growth_mb": 1})[0]["status"], "PASS")
        self.assertEqual(report.evaluate({}, None, {"pass": None})[0]["status"], "N/A")

    def test_render_contains_tables(self) -> None:
        runs = [run("S1", "off", 1000), run("S1", "on", 600)]
        runs[1]["governed"] = {"load": {"cpu.weight": ["100", "10"]}}
        res = {"meta": {"started": "now", "scenarios": ["S1", "S2"]}, "runs": runs,
               "overhead": {"daemon": "private", "cells": [
                   {"mode": "monitor", "loaded": False, "cpu_pct": 0.3, "cgroup_cpu_pct": 0.3,
                    "rss_mb": {"avg": 20.0, "max": 21.0}}]},
               "soak": {"daemon": "private", "pass": True, "growth_mb": 0.5}, "notes": ["n1"]}
        res["summary"] = report.summarize(runs)
        res["verdicts"] = report.evaluate(res["summary"], res["overhead"], res["soak"])
        md = report.render(res)
        self.assertIn("| probe wake p99 (us) | 1000.0 | 600.0 | -40.0% |", md)
        self.assertIn("load cpu.weight: 100 -> 10", md)
        self.assertIn("## S2", md)
        self.assertIn("## S5", md)
        self.assertIn("## S6", md)


class SoakTests(unittest.TestCase):
    def test_flat_rss_passes(self) -> None:
        samples = [(t, 30.0 + (0.5 if t < 120 else 0.0)) for t in range(0, 600, 10)]
        v = soak_verdict(samples, warmup=120)
        self.assertTrue(v["pass"])
        self.assertAlmostEqual(v["growth_mb"], 0.0)

    def test_leak_fails(self) -> None:
        samples = [(t, 30.0 + t / 60.0) for t in range(0, 600, 10)]   # 1 MB/min
        v = soak_verdict(samples, warmup=120)
        self.assertFalse(v["pass"])
        self.assertAlmostEqual(v["slope_mb_per_h"], 60.0, places=3)

    def test_too_few_samples(self) -> None:
        self.assertIsNone(soak_verdict([(0, 1.0), (200, 1.0)], warmup=120)["pass"])

    def test_governed_changes(self) -> None:
        vals = {"load": {"cpu.weight": ["100", "10"], "cpu.max": ["max 100000"]},
                "probe": {"cpu.weight": ["100"]}}
        self.assertEqual(governed_changes(vals), {"load": {"cpu.weight": ["100", "10"]}})


if __name__ == "__main__":
    unittest.main()
