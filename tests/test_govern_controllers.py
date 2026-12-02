"""Controller behaviour on a fake cgroup tree with the real Ledger and Protector."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from conductor import paths
from conductor.controllers.background_tamer import BackgroundTamer
from conductor.controllers.focus_boost import FocusBoost
from conductor.controllers.memory_guard import MemoryGuard
from conductor.controllers.scheduler import Scheduler
from conductor.controllers.thermal_guard import ThermalGuard
from conductor.tools import cgroupfs, scx
from test_govern_support import GB, MB, CgroupTestCase, FakeCtx, FakeHypr, config, proc, snapshot, system


class Scenario(CgroupTestCase):
    """ghostty terminal running claude + a make build, a run-*.scope build, a vite service,
    Brave (main in its own scope, renderers in the launch scope), quickshell (protected)
    and a docker service outside the manageable roots."""

    def setUp(self) -> None:
        super().setUp()
        a = self.app
        self.term = self.mkcg(a + "/app-com.mitchellh.ghostty.scope")
        self.surface = self.mkcg(a + "/app-ghostty-surface-transient-1.scope")
        self.run = self.mkcg(a + "/run-p1.scope")
        self.vite = self.mkcg(a + "/lerd-vite-foo.service")
        self.brave = self.mkcg(a + "/app-org.chromium.Chromium-500.scope")
        self.gslice = self.mkcg(a + "/app-graphical.slice")
        self.launch = self.mkcg(a + "/app-graphical.slice/app-Hyprland-launch-1.scope")
        self.qs = self.mkcg(a + "/app-qs.scope")
        self.docker = "/system.slice/docker.service"
        self.cfg = config()
        self.ctx = FakeCtx(self.cfg, self.ledger)
        self.windows = {100, 500}
        self.ctx.hypr = FakeHypr(self.windows, 500)

    def procs(self, run_cpu: float = 200.0, build_cpu: float = 125.0, renderer_cpu: float = 200.0,
              qs_cpu: float = 300.0, vite_cpu: float = 1.0) -> list:
        return [
            proc(100, 1, "ghostty", self.term, 2.0),
            proc(200, 100, "bash", self.surface, 0.0),
            proc(201, 200, "claude", self.surface, 5.0, rss_mb=400),
            proc(202, 201, "bash", self.surface, 0.0),
            proc(203, 202, "make", self.surface, 1.0),
            proc(204, 203, "cc1", self.surface, build_cpu),
            proc(205, 203, "cc1", self.surface, build_cpu),
            proc(206, 201, "lerd", self.surface, 0.5),
            proc(300, 1, "java", self.run, run_cpu, rss_mb=2048),
            proc(400, 1, "node-MainThread", self.vite, vite_cpu, rss_mb=600),
            proc(500, 1, "brave", self.brave, 10.0, rss_mb=500),
            proc(501, 500, "brave", self.launch, renderer_cpu, rss_mb=900),
            proc(600, 1, "qs", self.qs, qs_cpu),
            proc(700, 1, "llama-server", self.docker, 400.0, rss_mb=4096),
        ]

    def snap(self, ts: float, focused: int = 500, **kw) -> object:
        sysinfo = kw.pop("sysinfo", None)
        s = snapshot(self.procs(**kw), ts, sysinfo, focused=focused, windows=self.windows)
        self.ctx.t = ts
        self.ctx.last_snapshot = s
        self.ctx.protector.refresh(s.procs)
        self.ctx.hypr.focused = focused
        return s


# ------------------------------------------------------------------------------------------
class TestBackgroundTamer(Scenario):
    def test_demotes_only_sustained_windowless_hog(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1005))   # 3 of 4 samples rule
            f.tick(self.snap(1010))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")  # not sustained yet
            f.tick(self.snap(1016))
        self.assertEqual(self.val(self.run, "cpu.weight"), "10")
        for untouched in (self.launch, self.brave, self.qs, self.surface, self.term, self.vite):
            self.assertEqual(self.val(untouched, "cpu.weight"), "100", untouched)
        self.assertTrue(any(a.target == self.run and a.file == "cpu.weight" for a in self.ctx.actions))

    def test_calm_revert_and_stop(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1010))   # 3 of 4 samples rule
            f.tick(self.snap(1020))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            f.tick(self.snap(1030, run_cpu=70.0))       # between thr/2 and thr: stays
            f.tick(self.snap(1080, run_cpu=70.0))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            f.tick(self.snap(1090, run_cpu=10.0))
            f.tick(self.snap(1120, run_cpu=10.0))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")  # 30s calm < 45s
            f.tick(self.snap(1136, run_cpu=10.0))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")
            f.tick(self.snap(1200))
            f.tick(self.snap(1210))   # 3 of 4 samples rule
            f.tick(self.snap(1220))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
        f.stop()
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        self.assertEqual(len(self.ledger), 0)

    def test_cpu_idle_variant_and_never_raises_weight(self) -> None:
        self.cfg["background_tamer"]["use_cpu_idle"] = True
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1010))   # 3 of 4 samples rule
            f.tick(self.snap(1020))
        self.assertEqual(self.val(self.run, "cpu.idle"), "1")
        f.stop()
        self.assertEqual(self.val(self.run, "cpu.idle"), "0")
        self.cfg["background_tamer"]["use_cpu_idle"] = False
        self.mkcg(self.run, cpu_weight="5")
        f2 = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f2.tick(self.snap(2000))
            f2.tick(self.snap(2010))   # 3 of 4 samples rule
            f2.tick(self.snap(2020))
        self.assertEqual(self.val(self.run, "cpu.weight"), "5")

    def _isolate_into(self, scope_has_cpu: bool):
        iso_slice = self.app + "/app-conductor.slice"
        new_scope = iso_slice + "/conductor-isolated-203-1.scope"
        calls = []

        def fake_isolate(pids, label, slice="background.slice", before_start=None):
            calls.append((sorted(pids), label, slice))
            if before_start is not None and not before_start(new_scope):
                return None
            self.mkcg(iso_slice)
            self.mkcg(new_scope)
            if not scope_has_cpu:   # cpu controller not enabled below the slice
                for name in ("cpu.weight", "cpu.idle", "cpu.max"):
                    os.unlink(os.path.join(paths.cgroup_root(), new_scope.lstrip("/"), name))
            return new_scope

        return iso_slice, new_scope, calls, fake_isolate

    def test_isolates_heavy_child_subtree_only(self) -> None:
        f = BackgroundTamer(self.ctx)
        iso_slice, new_scope, calls, fake = self._isolate_into(scope_has_cpu=True)
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=fake):
            f.tick(self.snap(1000, focused=100))
            f.tick(self.snap(1008, focused=100))   # 3 of 4 samples rule
            f.tick(self.snap(1016, focused=100))
        self.assertEqual(calls, [([203, 204, 205], "make", "app-conductor.slice")])
        self.assertEqual(self.val(new_scope, "cpu.weight"), "10")
        self.assertEqual(self.val(iso_slice, "cpu.weight"), "100")
        self.assertEqual(self.val(self.surface, "cpu.weight"), "100")
        self.assertTrue(any(a.file == "isolate" for a in self.ctx.actions))
        f.stop()
        self.assertEqual(self.val(new_scope, "cpu.weight"), "100")

    def test_isolation_demotes_slice_when_scope_lacks_cpu_controller(self) -> None:
        f = BackgroundTamer(self.ctx)
        iso_slice, new_scope, calls, fake = self._isolate_into(scope_has_cpu=False)
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=fake):
            f.tick(self.snap(1000, focused=100))
            f.tick(self.snap(1008, focused=100))   # 3 of 4 samples rule
            f.tick(self.snap(1016, focused=100))
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.val(iso_slice, "cpu.weight"), "10")
            # moved processes now live in the isolated scope: calm => slice released
            procs = [p for p in self.procs(build_cpu=1.0)]
            for p in procs:
                if p.pid in (203, 204, 205):
                    p.cgroup = new_scope
            for t in (1020, 1070):
                s = snapshot(procs, t, focused=100, windows=self.windows)
                self.ctx.t = t
                self.ctx.protector.refresh(s.procs)
                f.tick(s)
        self.assertEqual(self.val(iso_slice, "cpu.weight"), "100")
        self.assertEqual(self.ledger.holders(iso_slice, "cpu.weight"), [])

    def test_subtree_candidates_never_pick_shell_claude_or_window(self) -> None:
        f = BackgroundTamer(self.ctx)
        from conductor.controllers._common import index_for
        idx = index_for(self.ctx, self.snap(1000, build_cpu=0.0))
        self.assertEqual(f.subtree_candidates(idx, self.surface, 120.0), [])  # cpu too low
        # claude itself burning CPU: nothing movable (claude + shells are barriers)
        procs = self.procs(build_cpu=0.0)
        for p in procs:
            if p.pid == 201:
                p.cpu_pct = 400.0
        from test_govern_support import snapshot as mk
        s = mk(procs, 1001, focused=100, windows=self.windows)
        idx = index_for(self.ctx, s)
        self.assertEqual(f.subtree_candidates(idx, self.surface, 120.0), [])
        # an MCP child of claude may be moved; claude/bash never
        for p in procs:
            if p.pid == 206:
                p.cpu_pct = 300.0
        s = mk(procs, 1002, focused=100, windows=self.windows)
        got = [(r.pid, sub) for r, sub, _ in f.subtree_candidates(index_for(self.ctx, s), self.surface, 120.0)]
        self.assertEqual(got, [(206, [206])])

    def test_advise_suggests_then_apply_and_monitor_noop(self) -> None:
        self.ctx.mode = "advise"
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids") as iso:
            f.tick(self.snap(1000, focused=100))
            f.tick(self.snap(1010, focused=100))   # 3 of 4 samples rule
            f.tick(self.snap(1020, focused=100))
            iso.assert_not_called()
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        sugg = {s.id: s for s in f.suggestions()}
        sid = f"background_tamer:demote:{self.run}"
        self.assertIn(sid, sugg)
        self.assertEqual(sugg[sid].action["cmd"], "background_tamer.apply")
        self.assertTrue(any(s.action["args"]["kind"] == "isolate" for s in sugg.values()))
        res = f.handle("apply", sugg[sid].action["args"])
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.val(self.run, "cpu.weight"), "10")
        bad = f.handle("apply", {"kind": "demote", "target": self.qs})
        self.assertFalse(bad["ok"])
        self.assertFalse(f.handle("apply", {"kind": "demote", "target": self.docker})["ok"])
        # leaving advise reverts
        self.ctx.mode = "monitor"
        f.tick(self.snap(1030))
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        f.tick(self.snap(1100))
        self.assertEqual(f.suggestions(), [])
        self.assertFalse(f.handle("apply", sugg[sid].action["args"])["ok"])

    def test_mode_change_from_active_reverts(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1010))   # 3 of 4 samples rule
            f.tick(self.snap(1020))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            self.ctx.mode = "advise"
            f.tick(self.snap(1022))
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")

    def test_state_is_bounded(self) -> None:
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            self.assertIn(self.run, f._hot)
            procs = [p for p in self.procs() if p.pid != 300]
            s = snapshot(procs, 1002, focused=500, windows=self.windows)
            self.ctx.protector.refresh(s.procs)
            f.tick(s)
        self.assertNotIn(self.run, f._hot)


    def test_shared_hold_releases_only_own_entry(self) -> None:
        tamer, boost = BackgroundTamer(self.ctx), FocusBoost(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            tamer.tick(self.snap(1000))
            tamer.tick(self.snap(1010))   # 3 of 4 samples rule
            tamer.tick(self.snap(1020))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            self.windows.add(300)                       # the hog gets a window and focus
            s = self.snap(1022, focused=300)
            boost.tick(s)
            self.assertEqual(self.val(self.run, "cpu.weight"), "500")
            tamer.tick(s)                               # tamer lets go of its hold only
            self.assertEqual(self.ledger.holders(self.run, "cpu.weight"), ["focus_boost"])
            self.assertEqual(self.val(self.run, "cpu.weight"), "500")
            boost.tick(self.snap(1024, focused=500))
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        self.assertEqual(len(self.ledger.holders(self.run, "cpu.weight")), 0)


# ------------------------------------------------------------------------------------------
class TestFocusBoost(Scenario):
    def test_boosts_focused_tree_and_reverts_on_change(self) -> None:
        f = FocusBoost(self.ctx)
        f.start()
        f.tick(self.snap(1000, focused=500))
        self.assertEqual(self.val(self.brave, "cpu.weight"), "500")
        self.assertEqual(self.val(self.launch, "cpu.weight"), "500")   # renderer = descendant
        self.assertEqual(self.val(self.gslice, "cpu.weight"), "500")   # ancestor below app.slice
        self.assertEqual(self.val(self.app, "cpu.weight"), "100")      # never app.slice itself
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        f.tick(self.snap(1002, focused=100))
        self.assertEqual(self.val(self.brave, "cpu.weight"), "100")
        self.assertEqual(self.val(self.gslice, "cpu.weight"), "100")
        self.assertEqual(self.val(self.term, "cpu.weight"), "500")
        self.assertEqual(self.val(self.surface, "cpu.weight"), "500")
        f.stop()
        self.assertEqual(self.val(self.term, "cpu.weight"), "100")
        self.assertEqual(len(self.ledger), 0)

    def test_never_lowers_and_skips_protected(self) -> None:
        self.mkcg(self.brave, cpu_weight="1000")
        self.windows.add(600)
        f = FocusBoost(self.ctx)
        f.tick(self.snap(1000, focused=500))
        self.assertEqual(self.val(self.brave, "cpu.weight"), "1000")
        f.tick(self.snap(1002, focused=600))     # quickshell is protected
        self.assertEqual(self.val(self.qs, "cpu.weight"), "100")

    def test_advise_and_monitor(self) -> None:
        self.ctx.mode = "monitor"
        f = FocusBoost(self.ctx)
        f.tick(self.snap(1000))
        self.assertEqual(self.val(self.brave, "cpu.weight"), "100")
        self.assertEqual(f.suggestions(), [])
        self.ctx.mode = "advise"
        f.tick(self.snap(1002))
        [s] = f.suggestions()
        self.assertEqual(s.action["cmd"], "focus_boost.apply")
        self.assertEqual(self.val(self.brave, "cpu.weight"), "100")
        self.assertTrue(f.handle("apply", s.action["args"])["ok"])
        self.assertEqual(self.val(self.brave, "cpu.weight"), "500")
        f.tick(self.snap(1004, focused=100))     # focus moved: user-applied boost reverted
        self.assertEqual(self.val(self.brave, "cpu.weight"), "100")
        self.assertFalse(f.handle("apply", s.action["args"])["ok"])  # stale: not focused


# ------------------------------------------------------------------------------------------
class TestThermalGuard(Scenario):
    def hot(self, temp: float):
        return system(temp_c=temp)

    def test_caps_background_hogs_during_episode(self) -> None:
        f = ThermalGuard(self.ctx)
        f.start()
        f.tick(self.snap(1000, sysinfo=self.hot(98)))
        f.tick(self.snap(1010, sysinfo=self.hot(98)))
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")
        f.tick(self.snap(1021, sysinfo=self.hot(98)))
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")
        self.assertEqual(self.val(self.launch, "cpu.max"), "max 100000")   # windowed (Brave)
        self.assertEqual(self.val(self.qs, "cpu.max"), "max 100000")       # protected
        self.assertEqual(len(self.ctx.notes), 1)
        f.tick(self.snap(1030, sysinfo=self.hot(85)))
        f.tick(self.snap(1080, sysinfo=self.hot(85)))
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")
        f.tick(self.snap(1091, sysinfo=self.hot(85)))
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")
        self.assertEqual(len(self.ctx.notes), 1)

    def test_throttle_trigger_profile_switch_and_restore(self) -> None:
        self.cfg["thermal_guard"]["power_profile_switch"] = True
        state = {"p": "performance"}
        with mock.patch("conductor.tools.power.get", side_effect=lambda: state["p"]), \
             mock.patch("conductor.tools.power.set_profile",
                        side_effect=lambda n: state.update(p=n) or True) as setp:
            f = ThermalGuard(self.ctx)
            hot = system(temp_c=None, throttle_per_s=80.0)
            f.tick(self.snap(1000, sysinfo=hot))
            f.tick(self.snap(1025, sysinfo=hot))
            self.assertEqual(state["p"], "balanced")
            f.stop()
            self.assertEqual(state["p"], "performance")
            self.assertEqual([c.args[0] for c in setp.call_args_list], ["balanced", "performance"])
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")

    def test_advise_suggestion_apply(self) -> None:
        self.ctx.mode = "advise"
        f = ThermalGuard(self.ctx)
        f.tick(self.snap(1000, sysinfo=self.hot(99)))
        f.tick(self.snap(1021, sysinfo=self.hot(99)))
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")
        ids = [s.id for s in f.suggestions()]
        self.assertIn(f"thermal_guard:cap:{self.run}", ids)
        self.assertEqual(f.handle("apply", {"target": self.run}), {"ok": True})
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")
        self.assertFalse(f.handle("apply", {"target": self.qs})["ok"])


# ------------------------------------------------------------------------------------------
class TestMemoryGuard(Scenario):
    def press(self, psi: float):
        return system(psi_mem_some10=psi)

    def mem(self, ts: float, psi: float, cg_psi: float | None = None) -> object:
        """System PSI psi; every cgroup's own PSI cg_psi (default: the same, i.e. global pressure)."""
        s = self.snap(ts, sysinfo=self.press(psi))
        for cg in s.cgroups.values():
            cg.psi_mem_some10 = psi if cg_psi is None else cg_psi
        return s

    def test_squeezes_largest_eligible_then_releases(self) -> None:
        f = MemoryGuard(self.ctx)
        f.start()
        f.tick(self.mem(1000, 20))
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        f.tick(self.mem(1005, 20))
        self.assertEqual(self.val(self.run, "memory.high"), str(int(2048 * MB * 0.85) // 4096 * 4096))
        self.assertEqual(self.val(self.launch, "memory.high"), "max")    # windowed Brave renderers
        self.assertEqual(self.val(self.surface, "memory.high"), "max")
        f.tick(self.mem(1007, 20))
        self.assertEqual(self.val(self.vite, "memory.high"), "max")      # one per sustain_s
        f.tick(self.mem(1010, 20))
        self.assertEqual(self.val(self.vite, "memory.high"), str(int(600 * MB * 0.85) // 4096 * 4096))
        self.assertEqual(len(self.ctx.notes), 1)
        f.tick(self.mem(1012, 5))
        f.tick(self.mem(1040, 5))
        self.assertNotEqual(self.val(self.run, "memory.high"), "max")
        f.tick(self.mem(1043, 5))       # relaxed for 30 s: released gradually, oldest first
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        self.assertNotEqual(self.val(self.vite, "memory.high"), "max")
        f.tick(self.mem(1048, 5))
        self.assertNotEqual(self.val(self.vite, "memory.high"), "max")
        f.tick(self.mem(1053, 5))
        self.assertEqual(self.val(self.vite, "memory.high"), "max")
        self.assertEqual(len(self.ledger), 0)

    def test_low_available_memory_triggers_and_floor(self) -> None:
        self.cfg["memory_guard"]["squeeze_ratio"] = 0.3
        f = MemoryGuard(self.ctx)
        low = system(mem_available=1 * GB)
        procs_snap = lambda ts: self.snap(ts, sysinfo=low, run_cpu=0.0, vite_cpu=0.0)  # noqa: E731
        f.tick(procs_snap(1000))
        f.tick(procs_snap(1006))
        self.assertEqual(self.val(self.run, "memory.high"), str(int(2048 * MB * 0.3) // 4096 * 4096))
        f.tick(procs_snap(1012))
        self.assertEqual(self.val(self.vite, "memory.high"), str(256 * MB))  # floor

    def test_freeze_always_thaws(self) -> None:
        self.cfg["memory_guard"].update(freeze_enabled=True, freeze_max_s=10)
        f = MemoryGuard(self.ctx)
        f.tick(self.mem(1000, 40))
        f.tick(self.mem(1005, 40))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "1")
        self.assertEqual(len(f._timers), 1)
        self.assertEqual(self.ctx.notes[-1][2], "critical")
        f.tick(self.mem(1010, 40))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "1")
        f.tick(self.mem(1015, 40))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")   # freeze_max_s reached
        self.assertEqual(f._timers, {})
        f.tick(self.mem(1020, 40))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")   # cooldown: no refreeze
        f.stop()

    def test_stop_and_backstop_thaw(self) -> None:
        self.cfg["memory_guard"].update(freeze_enabled=True, freeze_max_s=60)
        f = MemoryGuard(self.ctx)
        f.tick(self.mem(1000, 50))
        f.tick(self.mem(1005, 50))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "1")
        f._backstop_thaw(self.run)                                   # timer path
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")
        self.mkcg(self.run, cgroup_freeze="1")
        f.stop()                                                     # stop path
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        self.assertEqual(f._timers, {})

    def test_advise_only_suggests(self) -> None:
        self.ctx.mode = "advise"
        f = MemoryGuard(self.ctx)
        f.tick(self.mem(1000, 30))
        f.tick(self.mem(1006, 30))
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        [s] = f.suggestions()
        self.assertEqual(s.action, {"cmd": "memory_guard.apply", "args": {"target": self.run},
                                    "label": "Limit memory"})
        self.assertEqual(f.handle("apply", s.action["args"]), {"ok": True})
        self.assertNotEqual(self.val(self.run, "memory.high"), "max")
        self.assertFalse(f.handle("apply", {"target": self.launch})["ok"])
        self.assertIsNone(f.handle("rm -rf", {}))


# ------------------------------------------------------------------------------------------
class TestScheduler(Scenario):
    def test_missing_scx_is_noop(self) -> None:
        with mock.patch.object(scx, "available", return_value=False), \
             mock.patch.object(scx, "start") as start:
            f = Scheduler(self.ctx)
            f.start()
            f.tick(self.snap(1000))
            start.assert_not_called()
        self.assertIn("pacman -S scx-scheds scx-tools", f.status()["text"])

    def test_start_and_stop_only_what_we_started(self) -> None:
        with mock.patch.object(scx, "available", return_value=True), \
             mock.patch.object(scx, "get", return_value=scx.ScxState(False, None, None, "")), \
             mock.patch.object(scx, "start", return_value=(True, "started")) as start, \
             mock.patch.object(scx, "stop", return_value=(True, "")) as stop:
            f = Scheduler(self.ctx)
            f.start()
            f.tick(self.snap(1000))
            f.tick(self.snap(1001))   # 3 of 4 samples rule
            f.tick(self.snap(1002))
            start.assert_called_once_with("bpfland", "auto")
            self.assertTrue(f.status()["active"])
            f.stop()
            stop.assert_called_once()
        with mock.patch.object(scx, "available", return_value=True), \
             mock.patch.object(scx, "get", return_value=scx.ScxState(True, "lavd", "auto", "")), \
             mock.patch.object(scx, "start") as start, mock.patch.object(scx, "switch") as sw, \
             mock.patch.object(scx, "stop") as stop:
            f = Scheduler(self.ctx)
            f.tick(self.snap(1000))
            f.stop()
            start.assert_not_called()
            sw.assert_not_called()
            stop.assert_not_called()
        self.assertIn("not managed", f._text)

    def test_advise(self) -> None:
        self.ctx.mode = "advise"
        with mock.patch.object(scx, "available", return_value=True), \
             mock.patch.object(scx, "start") as start:
            f = Scheduler(self.ctx)
            f.tick(self.snap(1000))
            start.assert_not_called()
            [s] = f.suggestions()
            self.assertEqual(s.action["args"], {"sched": "bpfland", "mode": "auto"})


class TestTerminalLaunchedScope(Scenario):
    """A job started from the focused terminal into its own scope (systemd-run --scope)
    is not part of the window: never boosted, and demoted like any background hog."""

    def setUp(self) -> None:
        super().setUp()
        self.job = self.mkcg(self.app + "/conductor-it-hog.scope")

    def job_snap(self, ts: float) -> object:
        procs = self.procs(build_cpu=0.0, run_cpu=0.0, renderer_cpu=0.0)
        procs += [proc(210, 202, "sh", self.job, 0.0), proc(211, 210, "sh", self.job, 390.0)]
        s = snapshot(procs, ts, focused=100, windows=self.windows)
        self.ctx.t = ts
        self.ctx.last_snapshot = s
        self.ctx.protector.refresh(s.procs)
        self.ctx.hypr.focused = 100
        return s

    def test_index_excludes_job_scope_from_focus_and_windows(self) -> None:
        from conductor.controllers._common import SnapIndex
        idx = SnapIndex(self.job_snap(1000), self.windows, 100)
        self.assertIn(self.surface, idx.focused_cgroups)          # claude's scope: still the app
        self.assertNotIn(self.job, idx.focused_cgroups)
        self.assertNotIn(self.job, idx.windowed_cgroups)
        self.assertIn(self.launch, SnapIndex(self.job_snap(1000), self.windows, 500).focused_cgroups)  # Brave renderers

    def test_focus_boost_skips_and_tamer_demotes_job(self) -> None:
        fb, tamer = FocusBoost(self.ctx), BackgroundTamer(self.ctx)
        fb.start()
        tamer.start()
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            for t in (1000, 1010, 1016):
                s = self.job_snap(t)
                fb.tick(s)
                tamer.tick(s)
        self.assertEqual(self.val(self.surface, "cpu.weight"), "500")
        self.assertEqual(self.val(self.job, "cpu.weight"), "10")
        fb.stop()
        tamer.stop()
        self.assertEqual(self.val(self.job, "cpu.weight"), "100")
        self.assertEqual(self.val(self.surface, "cpu.weight"), "100")


if __name__ == "__main__":
    unittest.main()
