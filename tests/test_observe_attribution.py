"""Unit-level CPU attribution: hogs made of short-lived children (cgroup cpu.stat)."""

from __future__ import annotations

import unittest
from unittest import mock

from conductor.observe import attribution
from conductor.observe.incidents import IncidentDetector
from conductor.observe.sampler import Sampler
from conductor.services import advisor as adv
from conductor.tools import procfs
from test_observe_sampler import Clock as MonoClock
from test_observe_services import Clock, FakeCtx
from test_observe_support import APP_REL, USER_REL, FakeSystem, make_cgroup, make_proc, make_snap

HZ = procfs.CLK_TCK
WM = USER_REL + "/session.slice/wayland-wm@hyprland.desktop.service"


def wm_snap(cg_cpu: float = 280.0, live_cpu: float = 5.0, spawned=None, cpu_pct: float = 95.0):
    procs = [make_proc(10, "Hyprland", cpu=live_cpu, cgroup=WM, comm="Hyprland"),
             make_proc(20, "Brave", cpu=60.0, cgroup=APP_REL + "/app-brave.scope", comm="brave")]
    wm = make_cgroup(WM, cpu=cg_cpu, pids=[10])
    wm.spawned = dict(spawned if spawned is not None else {"jq": 40, "sh": 3})
    cgs = [make_cgroup(USER_REL, cpu=cg_cpu + 60, pids=[10, 20]),
           make_cgroup(USER_REL + "/session.slice", cpu=cg_cpu, pids=[10]), wm,
           make_cgroup(APP_REL + "/app-brave.scope", cpu=60.0, pids=[20])]
    return make_snap(procs=procs, cgroups=cgs, cpu_pct=cpu_pct)


class AttributionTest(unittest.TestCase):
    def test_short_lived_children_are_attributed_to_their_unit(self) -> None:
        rows = attribution.unit_rows(wm_snap())
        self.assertEqual(rows[0]["name"], "wayland-wm@hyprland.desktop.service")
        self.assertTrue(rows[0]["short_lived"])
        self.assertAlmostEqual(rows[0]["unattributed_pct"], 275.0)
        self.assertEqual(rows[0]["label"],
                         "wayland-wm@hyprland.desktop.service: 280% CPU from short-lived jq, sh processes")
        # user@.service and slices are never reported (they would double count)
        self.assertNotIn(USER_REL, [r["path"] for r in rows])

    def test_unit_explained_by_live_processes_is_not_short_lived(self) -> None:
        rows = attribution.unit_rows(wm_snap(cg_cpu=280.0, live_cpu=270.0))
        self.assertFalse(rows[0]["short_lived"])
        self.assertEqual(rows[0]["label"], "wayland-wm@hyprland.desktop.service: 280% CPU (Hyprland)")

    def test_unknown_children_still_named_generically(self) -> None:
        rows = attribution.unit_rows(wm_snap(spawned={}))
        self.assertIn("short-lived child processes", rows[0]["label"])

    def test_incident_culprit_is_the_unit(self) -> None:
        det = IncidentDetector()
        events = []
        for i in range(3):
            events += det.feed(wm_snap())
        opened = [e for e in events if e.event == "open" and e.incident.kind == "cpu"]
        self.assertEqual(len(opened), 1)
        inc = opened[0].incident
        self.assertTrue(inc.culprit.startswith("wayland-wm@hyprland.desktop.service: 280% CPU from short-lived jq"))
        self.assertEqual(inc.details["units"][0]["name"], "wayland-wm@hyprland.desktop.service")

    def test_incident_culprit_stays_process_when_it_dominates(self) -> None:
        det = IncidentDetector()
        events = []
        for _ in range(3):
            events += det.feed(wm_snap(cg_cpu=40.0, live_cpu=1.0))   # unit hidden cpu 39 < Brave 60
        inc = next(e.incident for e in events if e.event == "open" and e.incident.kind == "cpu")
        self.assertEqual(inc.culprit, "Brave")


class AdvisorShortLivedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ctx = FakeCtx()
        self.a = adv.Advisor(self.ctx)
        self.clock = Clock()
        self.a._clock = self.clock
        p = mock.patch("conductor.tools.scx.available", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.a.start()
        self.addCleanup(self.a.stop)

    def run_for(self, n: int, make) -> None:
        for _ in range(n):
            self.clock.t += 2.0
            self.a.tick(make())

    def test_sustained_short_lived_hog_suggested(self) -> None:
        self.run_for(8, wm_snap)
        sug = next(s for s in self.a.suggestions() if s.id.startswith("short-lived:"))
        self.assertEqual(sug.id, "short-lived:wayland-wm@hyprland.desktop.service")
        self.assertEqual(sug.title, "wayland-wm@hyprland.desktop.service: 280% CPU from short-lived jq, sh processes")
        self.assertIsNone(sug.action)            # advice only, nothing to apply
        self.assertIn("systemctl --user status wayland-wm@hyprland.desktop.service", sug.body)

    def test_brief_spike_not_suggested_and_state_bounded(self) -> None:
        self.run_for(1, wm_snap)
        self.run_for(8, lambda: wm_snap(cg_cpu=5.0))
        self.assertFalse(any(s.id.startswith("short-lived:") for s in self.a.suggestions()))
        self.assertEqual(self.a._short_hits, {})


class SamplerSpawnTest(unittest.TestCase):
    def test_newborn_processes_counted_per_cgroup_and_ancestors(self) -> None:
        fs = FakeSystem()
        self.addCleanup(fs.cleanup)
        ctx = fs.env()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        mono, boot = MonoClock(1000.0), MonoClock(500.0)
        s = Sampler(label_fn=lambda p, cwd: p.comm, clock=mono, boot_clock=boot)
        self.addCleanup(s.close)
        fs.add_proc(10, "Hyprland", ["Hyprland"], cgroup=WM, starttime=100)
        s.sample()
        for i in range(3):
            mono.t += 2.0
            boot.t += 2.0
            born = int((boot.t - 0.5) * HZ)
            fs.add_proc(100 + i, "jq", ["jq", "."], cgroup=WM, starttime=born, ticks=5)
            snap = s.sample()
            fs.remove_proc(100 + i)
        self.assertEqual(snap.cgroups[WM].spawned, {"jq": 3})
        self.assertEqual(snap.cgroups[USER_REL].spawned, {"jq": 3})
        self.assertEqual(snap.cgroups[APP_REL].spawned, {})
        for _ in range(6):                     # window slides: old newborns are forgotten
            mono.t += 2.0
            boot.t += 2.0
            snap = s.sample()
        self.assertEqual(snap.cgroups[WM].spawned, {})


if __name__ == "__main__":
    unittest.main()
