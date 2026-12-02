"""exit_watch: root tracking, exit records, journal only on exits, bounded caches."""

from __future__ import annotations

import unittest
from unittest import mock

from conductor.services.exit_watch import ExitWatch
from conductor.tools import journal
from test_govern_support import CgroupTestCase, FakeCtx, FakeHypr, config, proc, snapshot, system


class FakeHistory:
    def __init__(self) -> None:
        self.exits: list[dict] = []

    def add_exit(self, rec: dict) -> None:
        self.exits.append(rec)


class TestExitWatch(CgroupTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ctx = FakeCtx(config(), self.ledger)
        self.ctx.history = FakeHistory()
        self.ctx.hypr = FakeHypr({500}, 500)
        self.launch = self.app + "/app-graphical.slice/app-Hyprland-launch-1.scope"
        self.own = self.app + "/app-org.chromium.Chromium-500.scope"

    def procs(self, brave: bool = True, extra: list | None = None) -> list:
        ps = [proc(10, 1, "bash", self.app + "/app-term.scope", 1.0)]
        if brave:
            ps += [proc(500, 1, "brave", self.own, 5.0, rss_mb=800),
                   proc(501, 500, "brave", self.launch, 50.0, rss_mb=1200),
                   proc(502, 501, "brave", self.launch, 10.0, rss_mb=300)]
        return ps + (extra or [])

    def test_records_exit_with_evidence_once(self) -> None:
        f = ExitWatch(self.ctx)
        f.start()
        with mock.patch.object(journal, "oom_evidence",
                               return_value=["systemd-oomd killed app-brave.scope"]) as ev:
            f.tick(snapshot(self.procs(), 1000, system(psi_mem_some10=40.0), focused=500))
            f.tick(snapshot(self.procs(), 1040, system(psi_mem_some10=60.0), focused=500))
            ev.assert_not_called()                              # no exits => no journalctl
            f.tick(snapshot(self.procs(brave=False), 1042, system(), focused=None))
            ev.assert_called_once()
            f.tick(snapshot(self.procs(brave=False), 1044, system(), focused=None))
            ev.assert_called_once()
        [rec] = self.ctx.history.exits
        self.assertEqual(rec["app"], "brave")
        self.assertEqual(rec["pid"], 500)
        self.assertEqual(rec["system"]["psi_mem_some10"], 60.0)   # state right BEFORE the exit
        self.assertTrue(rec["abnormal"])
        self.assertEqual(rec["focused"]["pid"], 500)
        self.assertLessEqual(len(rec["top"]), 5)
        self.assertEqual(self.ctx.notes[0][2], "critical")
        self.assertEqual(f.handle("list", {})["exits"], [rec])

    def test_renderers_not_roots_and_short_lived_ignored(self) -> None:
        f = ExitWatch(self.ctx)
        with mock.patch.object(journal, "oom_evidence", return_value=[]) as ev:
            f.tick(snapshot(self.procs(), 1000, system()))
            self.assertEqual(len(f._tracked), 1)
            # a renderer dying is not an app exit
            ps = [p for p in self.procs() if p.pid != 502]
            f.tick(snapshot(ps, 1050, system()))
            ev.assert_not_called()
            # short-lived 'code --version' is not recorded
            code = proc(900, 10, "code", self.app + "/app-term.scope", 1.0)
            f.tick(snapshot(self.procs(extra=[code]), 1052, system()))
            f.tick(snapshot(self.procs(), 1054, system()))
        self.assertEqual(self.ctx.history.exits, [])
        self.assertEqual(self.ctx.notes, [])

    def test_caches_bounded_and_pid_reuse(self) -> None:
        f = ExitWatch(self.ctx)
        with mock.patch.object(journal, "oom_evidence", return_value=[]):
            for i in range(50):
                churn = [proc(2000 + i, 10, f"tool{i}", self.app + "/app-term.scope")]
                f.tick(snapshot(self.procs(extra=churn), 1000 + i, system()))
        self.assertLessEqual(len(f._match), 6)
        # same pid, different starttime => a different process (new root)
        f.tick(snapshot(self.procs(), 1100, system()))
        ps = self.procs()
        ps[1].starttime = 999999
        with mock.patch.object(journal, "oom_evidence", return_value=[]):
            f.tick(snapshot(ps, 1200, system()))
        self.assertEqual(len(self.ctx.history.exits), 1)
        self.assertEqual(self.ctx.notes, [])          # no oom evidence => no notification

    def test_config_apps_validated(self) -> None:
        self.ctx.config["exit_watch"]["apps"] = ["brave", "../evil", "", "Firefox", 5]
        f = ExitWatch(self.ctx)
        self.assertEqual(f._cfg_apps(), ("5", "brave", "firefox"))


if __name__ == "__main__":
    unittest.main()
