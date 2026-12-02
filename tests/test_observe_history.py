"""observe.history: schema, inserts, queries, retention, permissions, cost."""

from __future__ import annotations

import os
import statistics
import stat
import tempfile
import time
import unittest

from conductor.model import Action, Incident
from conductor.observe import history as history_mod
from conductor.observe.history import History
from test_observe_support import APP_REL, make_cgroup, make_proc, make_snap


class HistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "state", "history.db")
        self.h = History(self.path)

    def tearDown(self) -> None:
        self.h.close()
        self.tmp.cleanup()

    def tick(self, ts: float, procs=None, cgroups=None, **system) -> None:
        self.h.add_tick(make_snap(ts=ts, procs=procs or [], cgroups=cgroups or [], **system), 15)

    def test_permissions(self) -> None:
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.path)).st_mode), 0o700)
        self.tick(time.time())
        for suffix in ("-wal", "-shm"):
            if os.path.exists(self.path + suffix):
                self.assertEqual(stat.S_IMODE(os.stat(self.path + suffix).st_mode) & 0o077, 0)

    def test_existing_loose_file_is_tightened(self) -> None:
        self.h.close()
        os.chmod(self.path, 0o644)
        self.h = History(self.path)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_top_aggregates_by_label(self) -> None:
        now = time.time()
        for i in range(10):
            procs = [make_proc(1, "Vite dev server · site", cpu=50.0, rss_kb=200_000),
                     make_proc(2, "Brave renderer", cpu=10.0, rss_kb=300_000),
                     make_proc(3, "Brave renderer", cpu=20.0, rss_kb=100_000),
                     make_proc(4, "idle thing", cpu=0.0, rss_kb=900_000)]
            self.tick(now - 100 + i * 2, procs)
        top = self.h.top(3600, 10)
        by = {r["label"]: r for r in top}
        self.assertEqual(top[0]["label"], "Vite dev server · site")
        self.assertAlmostEqual(by["Vite dev server · site"]["avg_cpu"], 50.0, places=1)
        self.assertAlmostEqual(by["Brave renderer"]["avg_cpu"], 30.0, places=1)   # summed per tick
        self.assertEqual(by["Brave renderer"]["procs"], 2)
        self.assertAlmostEqual(by["Vite dev server · site"]["seconds"], 20.0)
        self.assertEqual(by["idle thing"]["seconds"], 0.0)                         # only memory rows
        self.assertAlmostEqual(by["idle thing"]["max_rss_mb"], 878.9, places=1)
        self.assertEqual(self.h.top(since=3600, limit=1)[0]["label"], "Vite dev server · site")  # daemon alias
        self.assertEqual(self.h.top(1, 10), [])

    def test_at_window(self) -> None:
        base = time.time() - 1000
        for i in range(60):
            cgs = [make_cgroup(APP_REL + "/run-p1.scope", cpu=150.0, mem=5 << 30, peak=7 << 30)]
            self.tick(base + i * 2, [make_proc(9, "just build", cpu=150.0)], cgs, cpu_pct=80.0 + i % 3, temp_c=97.0)
        r = self.h.at(base + 60, 40)
        self.assertGreater(r["system"]["samples"], 15)
        self.assertEqual(r["system"]["temp_max"], 97.0)
        self.assertEqual(r["top"][0]["label"], "just build")
        self.assertEqual(r["cgroups"][0]["path"], APP_REL + "/run-p1.scope")
        self.assertLessEqual(len(r["samples"]), 120)
        self.assertEqual(self.h.at(base - 10_000, 10)["system"], {})

    def test_incidents_actions_exits(self) -> None:
        now = time.time()
        inc = Incident(None, "cpu", now - 50, None, 95.0, "tsc", {"top": [{"label": "tsc"}]})
        iid = self.h.add_incident(inc)
        self.assertEqual(inc.id, iid)
        inc.end, inc.peak = now - 5, 99.0
        self.h.update_incident(inc)
        rows = self.h.incidents(3600)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["peak"], rows[0]["end"], rows[0]["details"]["top"][0]["label"]), (99.0, now - 5, "tsc"))
        self.h.add_action(Action("background_tamer", APP_REL + "/run-p1.scope", "cpu.weight", "100", "10",
                                 "hog", now - 20, "just build"))
        acts = self.h.actions(3600)
        self.assertEqual((acts[0]["module"], acts[0]["new"], acts[0]["label"]), ("background_tamer", "10", "just build"))
        self.h.add_exit({"ts": now - 1, "app": "brave", "oom": True, "weird": {1, 2}})
        ex = self.h.exits(3600)
        self.assertEqual((ex[0]["app"], ex[0]["oom"]), ("brave", True))
        self.assertIn("incidents", self.h.at(now - 30, 60))

    def test_dismiss(self) -> None:
        self.assertFalse(self.h.is_dismissed("vite-many"))
        self.assertTrue(self.h.dismiss("vite-many", 1))
        self.assertTrue(self.h.is_dismissed("vite-many"))
        self.assertFalse(self.h.dismiss("", 1))
        self.assertFalse(self.h.dismiss("x" * 1000, 1))
        self.assertTrue(self.h.dismiss("gone", 0))
        self.assertFalse(self.h.is_dismissed("gone"))
        self.h.close()
        self.h = History(self.path)                      # persisted
        self.assertTrue(self.h.is_dismissed("vite-many"))

    def test_prune_retention_and_throttle(self) -> None:
        old, now = time.time() - 10 * 86400, time.time()
        self.tick(old, [make_proc(1, "ancient label", cpu=50.0)])
        self.tick(now, [make_proc(2, "fresh", cpu=50.0)])
        self.h.add_action(Action("m", "t", "cpu.weight", "1", "2", "r", old))
        self.assertGreater(self.h.prune(7), 0)
        self.assertEqual([r["label"] for r in self.h.top(None, 10)], ["fresh"])
        self.assertEqual(self.h.actions(None), [])
        n = self.h._db.execute("SELECT COUNT(*) FROM strings WHERE s = 'ancient label'").fetchone()[0]
        self.assertEqual(n, 0)                                         # orphaned strings collected
        self.tick(old, [make_proc(1, "ancient", cpu=50.0)])
        self.assertEqual(self.h.prune(7), 0)                           # throttled: once per hour
        self.assertGreater(self.h.prune(7, force=True), 0)
        self.tick(now + 2, [make_proc(2, "fresh", cpu=50.0)])         # string cache still valid
        self.assertEqual(self.h.top(None, 10)[0]["label"], "fresh")

    def test_rss_rows_only_every_nth_tick(self) -> None:
        now = time.time()
        for i in range(history_mod.RSS_EVERY_TICKS * 2):
            self.tick(now + i, [make_proc(1, "big idle", cpu=0.0, rss_kb=5_000_000)])
        n = self.h._db.execute("SELECT COUNT(*) FROM proc_samples").fetchone()[0]
        self.assertEqual(n, 2)

    def test_closed_is_safe(self) -> None:
        self.h.close()
        self.h.close()
        self.assertTrue(self.h.closed)
        with self.assertRaises(Exception):
            self.tick(time.time())

    def test_add_tick_cost(self) -> None:
        procs = [make_proc(i, f"label {i % 40}", cpu=float(i % 50), rss_kb=1000 * i,
                           cgroup=APP_REL + f"/app-{i % 30}.scope") for i in range(300)]
        cgs = [make_cgroup(APP_REL + f"/app-{i}.scope", cpu=float(i * 3), mem=i << 24, peak=i << 25) for i in range(110)]
        times = []
        base = time.time() - 2000
        for i in range(200):
            snap = make_snap(ts=base + i * 2, procs=procs, cgroups=cgs)
            t0 = time.perf_counter()
            self.h.add_tick(snap, 15)
            times.append(time.perf_counter() - t0)
        med = statistics.median(times) * 1000
        print(f"\n[bench] History.add_tick: median {med:.3f} ms, max {max(times) * 1000:.3f} ms")
        self.assertLess(med, 3.0)


if __name__ == "__main__":
    unittest.main()
