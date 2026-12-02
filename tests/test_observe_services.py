"""services.recorder and services.advisor with a fake DaemonContext."""

from __future__ import annotations

import copy
import logging
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from conductor.core.config import DEFAULTS
from conductor.services import advisor as adv
from conductor.services.recorder import Recorder
from conductor.tools import procfs
from test_observe_support import APP_REL, make_cgroup, make_proc, make_snap

HZ = procfs.CLK_TCK


class FakeCtx:
    def __init__(self) -> None:
        self.config = copy.deepcopy(DEFAULTS)
        self.mode = "advise"
        self.history = None
        self.hypr = None
        self.log = logging.getLogger("test.observe")
        self.emitted: list = []

    def emit_incident(self, inc) -> None:
        self.emitted.append(inc)


class RecorderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"CONDUCTOR_STATE_DIR": os.path.join(self.tmp.name, "st")})
        self.env.start()
        self.ctx = FakeCtx()
        self.rec = Recorder(self.ctx)

    def tearDown(self) -> None:
        self.rec.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_lifecycle_records_and_detects(self) -> None:
        self.rec.start()
        self.assertIs(self.ctx.history, self.rec.history)
        t0 = time.time() - 100
        for i in range(6):
            self.rec.tick(make_snap(ts=t0 + i * 2, cpu_pct=97.0, procs=[make_proc(5, "tsc --watch", cpu=300.0)]))
        self.assertEqual(len(self.ctx.emitted), 1)
        inc = self.ctx.emitted[0]
        self.assertEqual((inc.kind, inc.culprit), ("cpu", "tsc --watch"))
        self.assertIsNotNone(inc.id)
        self.assertEqual(self.ctx.history.top(3600, 5)[0]["label"], "tsc --watch")
        self.assertTrue(self.rec.status()["active"])
        db_path = self.rec.history.path
        self.rec.stop()
        self.assertIsNone(self.ctx.history)
        self.assertIsNotNone(inc.end)                        # closed on stop
        with sqlite3.connect(db_path) as db:
            (end,) = db.execute('SELECT "end" FROM incidents WHERE id = ?', (inc.id,)).fetchone()
        self.assertEqual(end, inc.end)
        self.assertFalse(self.rec.status()["active"])
        self.rec.stop()                                      # idempotent

    def test_focused_title_from_hypr(self) -> None:
        self.ctx.hypr = mock.Mock()
        self.ctx.hypr.focused_title.return_value = "nvim - main.py"
        self.rec.start()
        for i in range(3):
            self.rec.tick(make_snap(ts=time.time() + i * 2, temp_c=99.0))
        self.assertEqual(self.ctx.emitted[0].details["focused"], "nvim - main.py")


class Clock:
    def __init__(self) -> None:
        self.t = 10_000.0

    def __call__(self) -> float:
        return self.t


VITE = APP_REL + "/lerd-vite-acme-acme-test-site-{}.service"


def vite_snap(n_units: int, cpu: float, age_s: float, uptime: float, **system):
    procs, cgs = [], []
    start = int((uptime - age_s) * HZ)
    for i in range(n_units):
        path = VITE.format(i)
        pid = 100 + i
        procs.append(make_proc(pid, f"Vite dev server · acme.test-site-{i} (lerd-vite-…service)", cpu=cpu,
                               rss_kb=150_000, cgroup=path, starttime=start))
        cgs.append(make_cgroup(path, cpu=cpu, mem=150 << 20, pids=[pid]))
    return make_snap(interval=2.0, procs=procs, cgroups=cgs, **system)


class AdvisorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ctx = FakeCtx()
        self.a = adv.Advisor(self.ctx)
        self.clock = Clock()
        self.a._clock = self.clock
        self.uptime = 5 * 3600.0
        self.p_up = mock.patch.object(procfs, "read_uptime", side_effect=lambda: self.uptime)
        self.p_up.start()
        self.p_scx = mock.patch("conductor.tools.scx.available", return_value=True)
        self.p_scx.start()
        self.a.start()

    def tearDown(self) -> None:
        self.p_up.stop()
        self.p_scx.stop()
        self.a.stop()

    def run_for(self, seconds: float, make) -> None:
        for _ in range(int(seconds / 2)):
            self.clock.t += 2.0
            self.uptime += 2.0
            self.a.tick(make())

    def ids(self) -> set[str]:
        return {s.id for s in self.a.suggestions()}

    def test_idle_vite_suggested_with_stop_action_and_apply(self) -> None:
        self.run_for(20 * 60, lambda: vite_snap(1, 0.2, 3 * 3600, self.uptime))
        sid = "vite-idle:lerd-vite-acme-acme-test-site-0.service"
        self.assertIn(sid, self.ids())
        sug = next(s for s in self.a.suggestions() if s.id == sid)
        self.assertEqual(sug.action, {"cmd": "advisor.apply", "args": {"id": sid}, "label": "Stop it"})
        self.assertIn("acme.test-site-0", sug.title)
        with mock.patch("conductor.tools.systemd.stop_unit", return_value=True) as stop:
            res = self.a.handle("apply", {"id": sid})
        stop.assert_called_once_with("lerd-vite-acme-acme-test-site-0.service")
        self.assertTrue(res["ok"])
        self.assertNotIn(sid, self.ids())
        with mock.patch("conductor.tools.systemd.stop_unit", return_value=True) as stop:
            self.assertFalse(self.a.handle("apply", {"id": sid})["ok"])     # gone + cooldown
        stop.assert_not_called()

    def test_busy_or_young_vite_not_idle(self) -> None:
        self.run_for(20 * 60, lambda: vite_snap(1, 5.0, 3 * 3600, self.uptime))
        self.assertFalse(any(i.startswith("vite-idle") for i in self.ids()))
        self.run_for(20 * 60, lambda: vite_snap(1, 0.0, 600, self.uptime))
        self.assertFalse(any(i.startswith("vite-idle") for i in self.ids()))

    def test_apply_rejects_unknown_and_non_allowlisted(self) -> None:
        with mock.patch("conductor.tools.systemd.stop_unit") as stop, \
                mock.patch("conductor.tools.power.set_profile") as setp:
            for bad in (None, 5, "", "x" * 400, "nope", "vite-many"):
                self.assertFalse(self.a.handle("apply", {"id": bad})["ok"])
            self.a._suggestions["evil"] = mock.Mock()
            self.a._ops["evil"] = ("stop_unit", "dbus-broker.service")      # not a lerd-vite unit
            self.assertEqual(self.a.apply("evil")["error"], "operation not allowed")
            self.a._ops["evil"] = ("power", "performance")                  # not a cooling target
            self.assertEqual(self.a.apply("evil")["error"], "operation not allowed")
            self.a._ops["evil"] = ("shell", "rm -rf /")
            self.assertEqual(self.a.apply("evil")["error"], "operation not allowed")
        stop.assert_not_called()
        setp.assert_not_called()
        self.assertIsNone(self.a.handle("bogus", {}))

    def test_many_vite_servers(self) -> None:
        self.run_for(12, lambda: vite_snap(4, 1.0, 60, self.uptime))
        sug = next(s for s in self.a.suggestions() if s.id == "vite-many")
        self.assertEqual(sug.severity, "warning")
        self.assertIn("4 Vite dev servers", sug.title)
        self.assertIsNone(sug.action)

    def test_performance_while_throttling_and_apply(self) -> None:
        self.run_for(12, lambda: make_snap(power_profile="performance", throttle_per_s=80.0, temp_c=99.0))
        sid = "power-performance-throttling"
        self.assertIn(sid, self.ids())
        with mock.patch("conductor.tools.power.set_profile", return_value=True) as setp:
            self.assertTrue(self.a.handle("apply", {"id": sid})["ok"])
        setp.assert_called_once_with("balanced")

    def test_no_power_suggestion_when_cool_or_balanced(self) -> None:
        self.run_for(12, lambda: make_snap(power_profile="performance", throttle_per_s=0.0, temp_c=70.0))
        self.run_for(12, lambda: make_snap(power_profile="balanced", throttle_per_s=90.0, temp_c=99.0))
        self.assertNotIn("power-performance-throttling", self.ids())

    def test_agent_usage_swap_and_mem_peak(self) -> None:
        procs = [make_proc(1, "Omarchy Agents collector (claude)", cpu=90.0),
                 make_proc(2, "Omarchy Agents collector (codex)", cpu=80.0),
                 make_proc(3, "Gradle daemon", rss_kb=7_000_000, cgroup=APP_REL + "/run-p1-i2.scope")]
        cgs = [make_cgroup(APP_REL + "/run-p1-i2.scope", mem=7 << 30, peak=9 << 30, pids=[3]),
               make_cgroup(APP_REL, mem=12 << 30, peak=14 << 30, pids=[1, 2, 3])]       # slices are ignored
        self.run_for(12, lambda: make_snap(procs=procs, cgroups=cgs, swap_total=8 << 30, swap_used=5 << 30))
        ids = self.ids()
        self.assertIn("agent-usage-cpu", ids)
        self.assertIn("swap-high", ids)
        self.assertIn("mem-peak:Gradle daemon", ids)
        self.assertEqual(len([i for i in ids if i.startswith("mem-peak")]), 1)
        body = next(s.body for s in self.a.suggestions() if s.id == "agent-usage-cpu")
        self.assertIn("#18973", body)

    def test_recurring_incidents_and_dismissed(self) -> None:
        hist = mock.Mock()
        hist.incidents.return_value = [{"kind": "cpu", "culprit": "tsc --watch"}] * 3 + [{"kind": "cpu", "culprit": "x"}]
        hist.cgroup_peaks.return_value = []
        hist.is_dismissed.side_effect = lambda sid: sid == "swap-high"
        self.ctx.history = hist
        self.run_for(12, lambda: make_snap(swap_total=8 << 30, swap_used=6 << 30))
        ids = self.ids()
        self.assertIn("recurring:cpu:tsc --watch", ids)
        self.assertNotIn("recurring:cpu:x", ids)
        self.assertNotIn("swap-high", ids)                       # dismissed in history

    def test_scx_missing_info(self) -> None:
        with mock.patch("conductor.tools.scx.available", return_value=False):
            self.a.start()
            self.run_for(12, make_snap)
        sug = next(s for s in self.a.suggestions() if s.id == "scx-missing")
        self.assertEqual(sug.severity, "info")

    def test_suggestions_held_then_expire(self) -> None:
        self.run_for(12, lambda: make_snap(swap_total=8 << 30, swap_used=6 << 30))
        self.assertIn("swap-high", self.ids())
        self.run_for(30, make_snap)
        self.assertIn("swap-high", self.ids())                   # held against flapping
        self.run_for(60, make_snap)
        self.assertNotIn("swap-high", self.ids())
        self.assertTrue(self.a.status()["text"])

    def test_state_bounded(self) -> None:
        self.run_for(12, lambda: vite_snap(adv.MAX_UNITS + 20, 0.0, 60, self.uptime))
        self.assertLessEqual(len(self.a._units), adv.MAX_UNITS)
        self.assertLessEqual(len(self.a._suggestions), adv.MAX_SUGGESTIONS)
        self.run_for(12, make_snap)
        self.assertEqual(len(self.a._units), 0)                  # units evicted when gone
        self.a.stop()
        self.assertEqual(self.a._suggestions, {})


if __name__ == "__main__":
    unittest.main()
