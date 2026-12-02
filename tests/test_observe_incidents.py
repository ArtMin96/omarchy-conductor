"""observe.incidents: 3-of-4 rule, merging, details."""

from __future__ import annotations

import unittest

from conductor.observe.incidents import IncidentDetector, top_labels
from test_observe_support import APP_REL, make_cgroup, make_proc, make_snap


def snap(ts: float, cpu: float = 10.0, **kw):
    procs = [make_proc(1, "tsc --watch", cpu=180.0, rss_kb=500_000),
             make_proc(2, "Brave renderer", cpu=40.0, rss_kb=300_000),
             make_proc(3, "Brave renderer", cpu=30.0, rss_kb=300_000)]
    return make_snap(ts=ts, procs=procs, cgroups=[make_cgroup(APP_REL + "/run-1.scope", cpu=180.0)], cpu_pct=cpu, **kw)


class IncidentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.titles = ["Brave - GitHub"]
        self.d = IncidentDetector(temp_high=96.0, title_fn=lambda: self.titles[0])

    def feed(self, ts: float, **kw):
        return self.d.feed(snap(ts, **kw))

    def test_three_of_four_opens(self) -> None:
        self.assertEqual(self.feed(0, cpu=95), [])
        self.assertEqual(self.feed(2, cpu=10), [])
        self.assertEqual(self.feed(4, cpu=95), [])
        ev = self.feed(6, cpu=96)
        self.assertEqual([e.event for e in ev], ["open"])
        inc = ev[0].incident
        self.assertEqual((inc.kind, inc.start, inc.end), ("cpu", 0, None))
        self.assertEqual(inc.culprit, "tsc --watch")
        self.assertEqual(inc.details["focused"], "Brave - GitHub")
        self.assertEqual(inc.details["top"][1], {"label": "Brave renderer", "cpu_pct": 70.0, "rss_mb": 585.9, "procs": 2})
        self.assertEqual(inc.details["cgroups"][0]["name"], "run-1.scope")

    def test_two_of_four_does_not_open(self) -> None:
        for i, cpu in enumerate([95, 10, 95, 10, 95, 10, 95, 10]):
            self.assertEqual(self.feed(i * 2, cpu=cpu), [])

    def test_merge_gaps_under_60s_and_close_after(self) -> None:
        for t in (0, 2, 4):
            self.feed(t, cpu=99)
        self.assertEqual(len(self.d.open_incidents()), 1)
        for t in range(6, 50, 2):                 # 44 s calm: still the same incident
            self.assertEqual(self.feed(t, cpu=10), [])
        self.feed(50, cpu=99)                     # recurs: merged
        for t in range(52, 130, 2):
            ev = self.feed(t, cpu=10)
            if ev:
                break
        self.assertEqual(ev[0].event, "close")
        self.assertEqual(ev[0].incident.end, 50)
        self.assertEqual(ev[0].incident.start, 0)
        self.assertEqual(self.d.open_incidents(), [])

    def test_peak_update_rate_limited(self) -> None:
        for t in (0, 2, 4):
            self.feed(t, cpu=91)
        ev = self.feed(6, cpu=99)                 # only 2 s after open: peak kept, no event
        self.assertEqual(ev, [])
        self.assertEqual(self.d.open_incidents()[0].peak, 99)
        ev = self.feed(12, cpu=100)
        self.assertEqual([e.event for e in ev], ["update"])

    def test_kinds_and_thresholds(self) -> None:
        events = []
        for t in (0, 2, 4):
            events += self.feed(t, psi_mem_some10=12.0, psi_io_full10=11.0, temp_c=97.0)
        self.assertEqual(sorted(e.incident.kind for e in events), ["io", "memory", "thermal"])
        mem = next(e.incident for e in events if e.incident.kind == "memory")
        self.assertEqual(mem.culprit, "Brave renderer")          # by memory for memory incidents
        d2 = IncidentDetector(temp_high=99.0)
        self.assertEqual([e for t in (0, 2, 4) for e in d2.feed(snap(t, temp_c=97.0))], [])
        d2.configure(temp_high=90.0)
        self.assertEqual(len([e for t in (6, 8, 10) for e in d2.feed(snap(t, temp_c=97.0))]), 1)

    def test_none_temperature_and_close_all(self) -> None:
        for t in (0, 2, 4):
            self.feed(t, cpu=99, temp_c=None)
        ev = self.d.close_all(10)
        self.assertEqual([e.event for e in ev], ["close"])
        self.assertEqual(ev[0].incident.end, 4)
        self.assertEqual(self.d.close_all(11), [])

    def test_title_fn_failure_falls_back_to_focused_label(self) -> None:
        def boom():
            raise RuntimeError("socket gone")
        d = IncidentDetector(title_fn=boom)
        evs = []
        for t in (0, 2, 4):
            s = snap(t, cpu=99)
            s.focused_pid = 2
            evs += d.feed(s)
        self.assertEqual(evs[0].incident.details["focused"], "Brave renderer")

    def test_top_labels(self) -> None:
        procs = [make_proc(i, "a" if i % 2 else "b", cpu=1.0, rss_kb=1024) for i in range(10)]
        self.assertEqual(len(top_labels(procs, n=5)), 2)


if __name__ == "__main__":
    unittest.main()
