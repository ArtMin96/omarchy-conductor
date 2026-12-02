"""Round-2 regression tests: multi-window Ghostty focus, faster hog reaction,
config migration, Hyprland window counts, and thermal caps on an always-warm laptop."""

from __future__ import annotations

import unittest
from unittest import mock

from conductor.controllers._common import SnapIndex, index_for
from conductor.controllers.background_tamer import HOT_NEED, HOT_WINDOW, BackgroundTamer
from conductor.controllers.focus_boost import FocusBoost
from conductor.controllers.memory_guard import MemoryGuard
from conductor.controllers.thermal_guard import ThermalGuard
from conductor.core import config as configmod
from conductor.core import registry as registry_mod
from conductor.core.daemon import Daemon
from conductor.tools import cgroupfs, hyprland
from test_core_support import FakeEnv
from test_plugin_model import NODE, js
from test_govern_controllers import Scenario
from test_govern_hyprland import FakeHyprland, wait_for
from test_govern_support import GB, FakeHypr, proc, snapshot, system


class CountingHypr(FakeHypr):
    """FakeHypr that also reports how many windows each pid owns (like HyprlandWatcher)."""

    def __init__(self, windows, focused, counts) -> None:
        super().__init__(windows, focused)
        self.counts = dict(counts)

    def window_counts(self) -> dict[int, int]:
        return dict(self.counts)


class GhosttyMultiWindow(Scenario):
    """Ghostty runs all windows in ONE process (pid 100); each window's shell lives in
    its own app-ghostty-surface-transient-<pid>.scope. Hyprland reports pid 100 for both."""

    def setUp(self) -> None:
        super().setUp()
        self.surface2 = self.mkcg(self.app + "/app-ghostty-surface-transient-2.scope")
        self.ctx.hypr = CountingHypr(self.windows, 100, {100: 2, 500: 1})

    def procs(self, job_cpu: float = 0.0, **kw) -> list:   # type: ignore[override]
        base = super().procs(build_cpu=0.0, run_cpu=0.0, renderer_cpu=0.0, **kw)
        return base + [
            proc(800, 100, "bash", self.surface2, 0.0),
            proc(801, 800, "cc1", self.surface2, job_cpu, rss_mb=900),   # build in window 2
        ]

    def test_focused_ghostty_boosts_only_its_own_cgroup(self) -> None:
        f = FocusBoost(self.ctx)
        f.tick(self.snap(1000, focused=100))
        self.assertEqual(self.val(self.term, "cpu.weight"), "500")
        self.assertEqual(self.val(self.surface, "cpu.weight"), "100")    # cannot tell which
        self.assertEqual(self.val(self.surface2, "cpu.weight"), "100")   # surface is focused
        f.stop()
        self.assertEqual(len(self.ledger), 0)

    def test_surface_scopes_are_unattributed_not_windowed(self) -> None:
        idx = index_for(self.ctx, self.snap(1000, focused=100))
        self.assertIn(self.term, idx.focused_cgroups)
        for s in (self.surface, self.surface2):
            self.assertNotIn(s, idx.focused_cgroups)
            self.assertNotIn(s, idx.windowed_cgroups)
            self.assertIn(s, idx.surface_cgroups)

    def test_build_in_ghostty_surface_is_isolated_never_the_whole_surface(self) -> None:
        self.cfg["background_tamer"]["sustain_s"] = 6
        tamer, boost = BackgroundTamer(self.ctx), FocusBoost(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None) as iso:
            for ts in (1000, 1002, 1004, 1006):
                s = self.snap(ts, focused=100, job_cpu=390.0)
                boost.tick(s)
                tamer.tick(s)
            iso.assert_called_once()
            self.assertEqual(sorted(iso.call_args[0][0]), [801])     # the build, not bash 800
        for s in (self.surface, self.surface2):
            self.assertEqual(self.val(s, "cpu.weight"), "100")
            self.assertEqual(self.ledger.holders(s, "cpu.weight"), [])
        tamer.stop()
        boost.stop()

    def test_claude_burning_cpu_in_a_surface_is_never_touched(self) -> None:
        self.cfg["background_tamer"]["sustain_s"] = 6
        tamer, thermal = BackgroundTamer(self.ctx), ThermalGuard(self.ctx)
        hot = system(temp_c=99.0)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None) as iso:
            for ts in range(1000, 1040, 2):
                procs = self.procs()
                for p in procs:
                    if p.pid == 201:          # claude itself at 400%
                        p.cpu_pct = 400.0
                s = snapshot(procs, ts, hot, focused=100, windows=self.windows)
                self.ctx.t, self.ctx.last_snapshot = ts, s
                self.ctx.protector.refresh(s.procs)
                tamer.tick(s)
                thermal.tick(s)
            iso.assert_not_called()
        self.assertEqual(self.val(self.surface, "cpu.weight"), "100")
        self.assertEqual(self.val(self.surface, "cpu.max"), "max 100000")
        self.assertEqual(self.ledger.holders(self.surface, "cpu.max"), [])

    def test_memory_guard_never_squeezes_a_terminal_surface(self) -> None:
        f = MemoryGuard(self.ctx)
        press = system(psi_mem_some10=50.0)
        for ts in (1000, 1006, 1012):
            s = snapshot(self.procs(), ts, press, focused=100, windows=self.windows,
                         mem={self.surface2: 3 * GB, self.surface: 2 * GB, self.run: 2 * GB})
            self.ctx.t = ts
            self.ctx.last_snapshot = s
            self.ctx.protector.refresh(s.procs)
            f.tick(s)
        self.assertEqual(self.val(self.surface2, "memory.high"), "max")
        self.assertEqual(self.val(self.surface, "memory.high"), "max")
        self.assertNotEqual(self.val(self.run, "memory.high"), "max")   # the real background hog
        f.stop()

    def test_two_surfaces_without_window_counts_are_ambiguous_too(self) -> None:
        # Tabs/splits: one Hyprland window, two surfaces -> still not attributable.
        self.ctx.hypr = FakeHypr(self.windows, 100)
        idx = index_for(self.ctx, self.snap(1000, focused=100))
        self.assertNotIn(self.surface, idx.focused_cgroups)
        self.assertNotIn(self.surface2, idx.focused_cgroups)

    def test_single_surface_ghostty_still_boosts_its_shell(self) -> None:
        self.ctx.hypr = CountingHypr(self.windows, 100, {100: 1})
        procs = [p for p in self.procs() if p.pid not in (800, 801)]
        idx = SnapIndex(snapshot(procs, 1000, focused=100, windows=self.windows), self.windows, 100,
                        True, {100: 1})
        self.assertIn(self.surface, idx.focused_cgroups)
        self.assertEqual(idx.surface_cgroups, frozenset())

    def test_multi_window_browser_keeps_its_renderers(self) -> None:
        # Brave with two windows: same pid, but its children are renderers, not shells.
        idx = SnapIndex(self.snap(1000, focused=500), self.windows, 500, True, {500: 2, 100: 2})
        self.assertIn(self.launch, idx.focused_cgroups)
        self.assertIn(self.brave, idx.focused_cgroups)


class GhosttyFocusedSurface(GhosttyMultiWindow):
    """Which Ghostty surface is focused? The one whose pty saw input last (< 60 s)."""

    def atimes(self, mapping):
        return lambda pid: mapping.get(pid)

    def test_recent_input_marks_that_surface_focused(self) -> None:
        s = self.snap(1000, focused=100)
        idx = SnapIndex(s, self.windows, 100, True, {100: 2}, self.atimes({200: 990.0, 800: 900.0}), now=1000.0)
        self.assertEqual(idx.focused_surface, 200)
        self.assertIn(self.surface, idx.focused_cgroups)
        self.assertNotIn(self.surface2, idx.focused_cgroups)
        self.assertNotIn(self.surface, idx.surface_cgroups)
        self.assertIn(self.surface2, idx.surface_cgroups)

    def test_tie_stale_or_unreadable_means_no_surface(self) -> None:
        s = self.snap(1000, focused=100)
        for m in ({200: 990.0, 800: 990.0},          # focus switch stamps both: tie
                  {200: 900.0, 800: 880.0},          # older than 60 s
                  {}):                                # no pty / unreadable
            idx = SnapIndex(s, self.windows, 100, True, {100: 2}, self.atimes(m), now=1000.0)
            self.assertIsNone(idx.focused_surface, m)
            self.assertNotIn(self.surface, idx.focused_cgroups)

    def test_focus_boost_boosts_only_the_typed_in_surface(self) -> None:
        f = FocusBoost(self.ctx)
        with mock.patch("conductor.controllers._common.procfs.tty_atime",
                        side_effect=lambda pid: {800: 999.0, 200: 950.0}.get(pid)), \
                mock.patch("conductor.controllers._common.time.time", return_value=1000.0):
            f.tick(self.snap(1000, focused=100))
        self.assertEqual(self.val(self.term, "cpu.weight"), "500")
        self.assertEqual(self.val(self.surface2, "cpu.weight"), "500")
        self.assertEqual(self.val(self.surface, "cpu.weight"), "100")
        f.stop()

    def test_tty_atime_reads_only_real_ptys(self) -> None:
        import os
        from conductor.tools import procfs
        root = os.environ["CONDUCTOR_PROC_ROOT"]
        os.makedirs(os.path.join(root, "4242", "fd"), exist_ok=True)
        os.symlink("/dev/null", os.path.join(root, "4242", "fd", "0"))
        self.assertIsNone(procfs.tty_atime(4242))
        self.assertIsNone(procfs.tty_atime(4343))                  # no such pid
        pts = sorted(n for n in os.listdir("/dev/pts") if n.isdigit()) if os.path.isdir("/dev/pts") else []
        if pts:
            os.makedirs(os.path.join(root, "4444", "fd"), exist_ok=True)
            os.symlink("/dev/pts/" + pts[0], os.path.join(root, "4444", "fd", "0"))
            self.assertIsInstance(procfs.tty_atime(4444), float)


class NeverTouch(Scenario):
    def pin(self, *patterns: str) -> None:
        self.cfg["protect"]["user_patterns"] = list(patterns)
        self.ctx.protector.configure(self.cfg)

    def test_patterns_match_label_comm_or_unit_case_insensitively(self) -> None:
        from conductor.core.protect import normalize_patterns
        self.assertEqual(normalize_patterns(["  Claude Code ", "x", "claude code", 5]), ("claude code",))
        s = self.snap(1000)
        self.pin("JAVA")
        self.assertTrue(self.ctx.protector.is_protected(self.run, s.procs))        # comm
        self.pin("lerd-vite")
        self.assertTrue(self.ctx.protector.is_protected(self.vite, s.procs))       # unit name
        self.pin("x")
        self.assertFalse(self.ctx.protector.is_protected(self.run, s.procs))       # too short: ignored

    def test_pinning_releases_a_demotion_and_blocks_new_ones(self) -> None:
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            for ts in (1000, 1008, 1016):
                f.tick(self.snap(ts))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            self.pin("java")
            f.tick(self.snap(1018))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")
            for ts in (1020, 1030, 1040, 1050):
                f.tick(self.snap(ts))
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")

    def test_pinned_job_inside_a_terminal_is_not_isolated(self) -> None:
        self.pin("cc1")
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None) as iso:
            for ts in (1000, 1008, 1016):
                f.tick(self.snap(ts, focused=100, run_cpu=0.0))
            iso.assert_not_called()


class NeverTouchDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.patch = mock.patch.object(registry_mod, "load_class",
                                       side_effect=lambda n: (_ for _ in ()).throw(ImportError(n)))
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()

    def test_protect_add_remove_list_persist_and_publish(self) -> None:
        d = Daemon(use_hyprland=False)
        out = d.dispatch("protect.add", {"pattern": " Claude Code "})
        self.assertEqual(out["patterns"], ["Claude Code"])
        d.dispatch("protect.add", {"pattern": "claude code"})              # duplicate: no-op
        self.assertEqual(d.dispatch("protect.list", {}), {"patterns": ["Claude Code"]})
        self.assertEqual(d._state["protect"], {"user_patterns": ["Claude Code"]})
        self.assertIn("claude code", d.protector.user_patterns)
        self.assertEqual(configmod.load()["protect"]["user_patterns"], ["Claude Code"])
        for bad in ("x", "", "a" * 200, None):
            with self.assertRaises(ValueError):
                d.dispatch("protect.add", {"pattern": bad})
        d.dispatch("protect.remove", {"pattern": "CLAUDE CODE"})
        self.assertEqual(d.dispatch("protect.list", {}), {"patterns": []})
        with self.assertRaises(LookupError):
            d.dispatch("protect.remove", {"pattern": "brave"})

    def test_cli_parses_protect(self) -> None:
        from conductor import cli
        a = cli.build_parser().parse_args(["protect", "add", "Claude Code"])
        self.assertEqual((a.action, a.pattern), ("add", "Claude Code"))
        self.assertIsNone(cli.build_parser().parse_args(["protect", "list"]).pattern)


class FastReaction(Scenario):
    def cfg6(self) -> None:
        self.cfg["background_tamer"]["sustain_s"] = 6

    def test_defaults_are_6s_and_3_of_4(self) -> None:
        self.assertEqual(BackgroundTamer.DEFAULTS["sustain_s"], 6.0)
        self.assertEqual(configmod.DEFAULTS["background_tamer"]["sustain_s"], 6)
        self.assertEqual((HOT_NEED, HOT_WINDOW), (3, 4))

    def test_demoted_on_third_hot_sample_at_2s(self) -> None:
        self.cfg6()
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1002))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")
            f.tick(self.snap(1004))     # covers (998, 1004] = 6 s
        self.assertEqual(self.val(self.run, "cpu.weight"), "10")

    def test_one_dip_is_tolerated(self) -> None:
        self.cfg6()
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1002, run_cpu=60.0))       # dip below threshold
            f.tick(self.snap(1004))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")
            f.tick(self.snap(1006))
        self.assertEqual(self.val(self.run, "cpu.weight"), "10")

    def test_two_dips_or_a_cold_latest_sample_do_not_demote(self) -> None:
        self.cfg6()
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            for ts, cpu in ((1000, 200.0), (1002, 60.0), (1004, 200.0), (1006, 60.0), (1008, 200.0)):
                f.tick(self.snap(ts, run_cpu=cpu))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")
            f2 = BackgroundTamer(self.ctx)
            for ts, cpu in ((2000, 200.0), (2002, 200.0), (2004, 10.0)):
                f2.tick(self.snap(ts, run_cpu=cpu))
            self.assertEqual(self.val(self.run, "cpu.weight"), "100")   # stopped before the 3rd

    def test_state_drops_after_the_hog_cools(self) -> None:
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            self.assertTrue(f.wants_fast())
            for ts in (1002, 1004, 1006, 1008):
                f.tick(self.snap(ts, run_cpu=1.0, build_cpu=0.0))
        self.assertNotIn(self.run, f._hot)
        self.assertFalse(f.wants_fast())

    def test_subtree_isolation_also_uses_3_of_4(self) -> None:
        self.cfg6()
        f = BackgroundTamer(self.ctx)
        with mock.patch.object(cgroupfs, "isolate_pids", return_value=None) as iso:
            f.tick(self.snap(1000, focused=100, run_cpu=0.0))
            f.tick(self.snap(1002, focused=100, run_cpu=0.0, build_cpu=10.0))   # dip
            f.tick(self.snap(1004, focused=100, run_cpu=0.0))
            iso.assert_not_called()
            f.tick(self.snap(1006, focused=100, run_cpu=0.0))
            iso.assert_called_once()


class FastIntervalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.patch = mock.patch.object(registry_mod, "load_class",
                                       side_effect=lambda n: (_ for _ in ()).throw(ImportError(n)))
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()

    def test_daemon_uses_busy_interval_while_a_hog_is_watched(self) -> None:
        d = Daemon(use_hyprland=False)
        d.ctx.last_snapshot = snapshot([], 1000, system(cpu_pct=15.0))   # one hog on 8 CPUs
        d.registry.wants_fast = mock.Mock(return_value=False)
        self.assertEqual(d._interval(), 5.0)
        d.registry.wants_fast.return_value = True
        self.assertEqual(d._interval(), 2.0)

    def test_registry_asks_running_governing_features_only(self) -> None:
        d = Daemon(use_hyprland=False)
        reg = d.registry
        slot = reg.slots["background_tamer"]
        inst = mock.Mock()
        inst.wants_fast.return_value = True
        slot.cls, slot.instance, slot.running = BackgroundTamer, inst, True
        d.ctx.mode = "active"
        self.assertTrue(reg.wants_fast())
        d.ctx.mode = "monitor"
        self.assertFalse(reg.wants_fast())
        d.ctx.mode = "active"
        inst.wants_fast.side_effect = RuntimeError("boom")
        self.assertFalse(reg.wants_fast())


class ConfigMigrationTest(unittest.TestCase):
    def test_v1_file_with_old_default_gets_new_default(self) -> None:
        cfg = configmod.validate({"background_tamer": {"sustain_s": 15}})
        self.assertEqual(cfg["background_tamer"]["sustain_s"], 6)
        self.assertEqual(cfg["config_version"], configmod.CONFIG_VERSION)

    def test_user_choice_is_kept(self) -> None:
        self.assertEqual(configmod.validate({"background_tamer": {"sustain_s": 20}})["background_tamer"]["sustain_s"], 20)
        v2 = configmod.validate({"config_version": 2, "background_tamer": {"sustain_s": 15}})
        self.assertEqual(v2["background_tamer"]["sustain_s"], 15)

    def test_round_trip_is_stable(self) -> None:
        once = configmod.validate({"background_tamer": {"sustain_s": 15}})
        import tomllib
        again = configmod.validate(tomllib.loads(configmod.dumps(once)))
        self.assertEqual(once, again)
        self.assertIn("config_version = 2", configmod.dumps(once))


class WindowCountsTest(unittest.TestCase):
    def test_watcher_counts_windows_per_pid(self) -> None:
        hy = FakeHyprland()
        hy.clients = [{"pid": 69744, "mapped": True}, {"pid": 69744, "mapped": True},
                      {"pid": 222, "mapped": True}, {"pid": 333, "mapped": False}]
        changes: list[str] = []
        w = hyprland.HyprlandWatcher(sock_dir=hy.dir, on_change=changes.append)
        try:
            w.start()
            self.assertTrue(wait_for(lambda: w.window_counts() == {69744: 2, 222: 1}))
            self.assertEqual(w.window_pids(), frozenset({69744, 222}))
            hy.clients.pop(0)                      # one Ghostty window closed: same pid set
            hy.send("closewindow>>abc")
            self.assertTrue(wait_for(lambda: w.window_counts() == {69744: 1, 222: 1}))
        finally:
            w.stop()
            hy.close()


class ThermalWarmLaptop(Scenario):
    """Round 1: this laptop idled at 88-89 °C, so an episode never ended (temp_ok 88)
    and lerd-ui stayed capped. Caps must now be released per cgroup when calm."""

    def setUp(self) -> None:
        super().setUp()
        self.lerd_ui = self.mkcg(self.bg + "/lerd-ui.service")

    def procs(self, ui_cpu: float = 80.0, **kw) -> list:   # type: ignore[override]
        return super().procs(run_cpu=0.0, build_cpu=0.0, renderer_cpu=0.0, **kw) + [
            proc(900, 1, "lerd-ui", self.lerd_ui, ui_cpu)]

    def test_lerd_ui_released_while_the_episode_never_ends(self) -> None:
        f = ThermalGuard(self.ctx)
        f.tick(self.snap(1000, sysinfo=system(temp_c=98.0)))
        f.tick(self.snap(1021, sysinfo=system(temp_c=98.0)))
        self.assertEqual(self.val(self.lerd_ui, "cpu.max"), "300000 100000")
        warm = system(temp_c=89.0)                    # above temp_ok: never "cool"
        for ts in range(1030, 1062, 2):
            f.tick(self.snap(ts, sysinfo=warm, ui_cpu=3.0))
        self.assertTrue(f._episode)
        self.assertEqual(self.val(self.lerd_ui, "cpu.max"), "max 100000")
        self.assertEqual(self.ledger.holders(self.lerd_ui, "cpu.max"), [])



@unittest.skipUnless(NODE, "node not available")
class PinModelTest(unittest.TestCase):
    def test_pin_pattern_and_matching(self) -> None:
        self.assertEqual(js("pinPattern(__args[0])", {"label": "Claude Code · my-api"}), "Claude Code")
        self.assertEqual(js("pinPattern(__args[0])", {"label": "quickshell (wayland-wm@hyprland.desktop.service)"}),
                         "quickshell")
        self.assertEqual(js("pinPattern(__args[0])", {"label": "", "target": "/user.slice/app.slice/run-p1.scope"}),
                         "run-p1.scope")
        self.assertEqual(js("matchingPatterns(__args[0], __args[1])", ["claude code", "brave"],
                            {"label": "Claude Code · my-api"}), ["claude code"])
        self.assertTrue(js("isPinned(__args[0], __args[1])", ["lerd-vite"], {"label": "node", "unit": "lerd-vite-x.service"}))

    def test_protect_argv_rejects_option_shaped_patterns(self) -> None:
        self.assertEqual(js("protectArgv('/b', 'add', 'Claude Code')"), ["/b", "protect", "add", "Claude Code"])
        self.assertIsNone(js("protectArgv('/b', 'add', '--help')"))
        self.assertIsNone(js("protectArgv('/b', 'drop', 'Claude Code')"))
        self.assertIsNone(js("protectArgv('/b', 'add', 'x')"))

    def test_state_carries_patterns(self) -> None:
        st = js("normalizeState(__args[0])", {"protect": {"user_patterns": ["Claude Code", "-x", 3]}})
        self.assertEqual(st["protect"], {"user_patterns": ["Claude Code"]})
        self.assertEqual(js("emptyState().protect"), {"user_patterns": []})


if __name__ == "__main__":
    unittest.main()
