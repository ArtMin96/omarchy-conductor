"""Regression tests for the static audit fixes (H1-H2, M1-M7, cheap LOWs).

Fake cgroup trees, fake /proc, temp runtime dirs and fake Hyprland/systemctl only:
nothing here touches the live daemon, real cgroups or the real session.
"""

from __future__ import annotations

import errno
import glob
import json
import logging
import os
import socket
import stat
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from conductor import cli, paths
from conductor.controllers import _common
from conductor.controllers.background_tamer import BackgroundTamer
from conductor.controllers.memory_guard import MAX_SQUEEZE_S, MemoryGuard
from conductor.controllers.thermal_guard import ThermalGuard
from conductor.core import config as configmod
from conductor.core import daemon as daemon_mod
from conductor.core import instance, ipc
from conductor.core import registry as registry_mod
from conductor.core.daemon import Daemon
from conductor.core.ledger import MIN_MEMORY_HIGH, Ledger
from conductor.model import Action, Incident
from conductor.observe import heat as heatmod
from conductor.observe.history import History
from conductor.observe.incidents import CHRONIC_CULPRIT, IncidentDetector
from conductor.services import advisor as adv
from conductor.services import exit_watch
from conductor.tools import _exec, hyprland, journal, power, systemd
from test_core_support import APP, FakeEnv
from test_govern_controllers import Scenario
from test_govern_hyprland import FakeHyprland, wait_for
from test_govern_support import MB, snapshot, system
from test_plugin_install import Sandbox
from test_plugin_model import NODE, js

HOT = system(temp_c=98.0)


def _no_features(name: str):
    raise ImportError("features are not under test here")


# ===================================================================== H2: single instance
class InstanceLockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.hog = self.env.mkcg(APP + "/hog.scope")
        self.patch = mock.patch.object(registry_mod, "load_class", side_effect=_no_features)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()

    def _live_ledger(self) -> str:
        """A ledger a live daemon would hold: cpu.weight 100 -> 10 on hog.scope."""
        led = Ledger(paths.ledger_path())
        self.assertTrue(led.apply(Action(module="background_tamer", target=self.hog, file="cpu.weight",
                                         old="", new="10", reason="t", ts=1.0)))
        return paths.ledger_path()

    def lock_path(self) -> str:
        return os.path.join(paths.runtime_dir(), "conductor.lock")

    def test_second_daemon_exits_without_touching_the_ledger(self) -> None:
        path = self._live_ledger()
        live = instance.InstanceLock(self.lock_path()).acquire()
        try:
            d = Daemon(use_hyprland=False)
            self.assertEqual(len(d.ledger), 0)           # not even read before the lock
            with mock.patch.object(daemon_mod, "_LOCK_WAIT_S", 0.1):
                self.assertEqual(d.run(), instance.EXIT_LOCKED)
        finally:
            live.release()
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.env.readf(self.hog, "cpu.weight"), "10")
        self.assertFalse(os.path.exists(paths.socket_path()))

    def test_revert_ledger_only_refuses_while_a_daemon_holds_the_lock(self) -> None:
        path = self._live_ledger()
        live = instance.InstanceLock(self.lock_path()).acquire()
        try:
            with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr"):
                cli.main(["revert", "--ledger-only"])
            self.assertNotEqual(cm.exception.code, 0)
            self.assertEqual(instance.held_by_other(self.lock_path()), os.getpid())
        finally:
            live.release()
        self.assertEqual(self.env.readf(self.hog, "cpu.weight"), "10")
        self.assertTrue(os.path.exists(path))
        # Lock free (daemon gone): the same command reverts.
        with self.assertRaises(SystemExit) as cm, mock.patch("sys.stdout"):
            cli.main(["revert", "--ledger-only", "--json"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(self.env.readf(self.hog, "cpu.weight"), "100")
        self.assertIsNone(instance.held_by_other(self.lock_path()))

    def test_lock_is_exclusive_and_dies_with_release(self) -> None:
        a = instance.InstanceLock(self.lock_path()).acquire()
        with self.assertRaises(instance.LockBusy):
            instance.InstanceLock(self.lock_path()).acquire(wait_s=0.05)
        a.release()
        instance.InstanceLock(self.lock_path()).acquire().release()
        self.assertEqual(stat.S_IMODE(os.stat(self.lock_path()).st_mode), 0o600)

    def test_ipc_never_unlinks_a_socket_whose_probe_timed_out(self) -> None:
        os.makedirs(paths.runtime_dir(), mode=0o700, exist_ok=True)
        path = paths.socket_path()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        try:
            server = ipc.IPCServer(path)
            with mock.patch.object(socket.socket, "connect", side_effect=socket.timeout()):
                with self.assertRaises(RuntimeError):
                    server._claim_path()
            self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
        finally:
            s.close()

    def test_unit_ignores_refusal_and_does_not_restart_on_lock_exit(self) -> None:
        unit = (Path(__file__).resolve().parent.parent / "systemd" / "conductor.service").read_text()
        self.assertIn("ExecStopPost=-%h/.local/bin/conductor revert --ledger-only", unit)
        self.assertIn(f"RestartPreventExitStatus={instance.EXIT_LOCKED}", unit)


# ===================================================================== H1: Hyprland freshness
class HyprlandFreshnessTest(unittest.TestCase):
    def test_fresh_tracks_connection(self) -> None:
        hy = FakeHyprland()
        w = hyprland.HyprlandWatcher(sock_dir=hy.dir)
        try:
            self.assertFalse(w.fresh())
            w.start()
            self.assertTrue(wait_for(w.fresh))
            hy.close()            # Hyprland goes away
            self.assertTrue(wait_for(lambda: not w.fresh(), timeout=8.0))
        finally:
            w.stop()
            hy.close()

    def test_failed_clients_refresh_is_stale(self) -> None:
        w = hyprland.HyprlandWatcher(sock_dir="/nonexistent")
        w.connected = True
        w._thread = mock.Mock(is_alive=lambda: True)
        w._focus_ok = True
        with mock.patch.object(hyprland, "request_json", return_value=None):
            w._refresh_clients("/nonexistent")
        self.assertFalse(w.fresh())

    def test_socket_vanishing_between_glob_and_stat(self) -> None:
        with tempfile.TemporaryDirectory() as rt:
            real = os.path.join(rt, "hypr", "b", ".socket2.sock")
            os.makedirs(os.path.dirname(real))
            open(real, "w").close()
            gone = os.path.join(rt, "hypr", "a", ".socket2.sock")
            env = {"XDG_RUNTIME_DIR": rt, "HYPRLAND_INSTANCE_SIGNATURE": ""}
            with mock.patch.dict(os.environ, env), mock.patch.object(glob, "glob", return_value=[gone, real]):
                self.assertEqual(hyprland.socket_dir(), os.path.dirname(real))

    def test_listener_thread_survives_errors(self) -> None:
        w = hyprland.HyprlandWatcher(sock_dir="/nonexistent")
        calls = []

        def boom(_d: str) -> bool:
            calls.append(1)
            raise RuntimeError("socket gone")

        with mock.patch.object(w, "_listen", side_effect=boom), mock.patch.object(hyprland, "_BACKOFF_MIN", 0.01), \
                mock.patch.object(hyprland.log, "exception"):
            w.start()
            self.assertTrue(wait_for(lambda: len(calls) >= 2))
            self.assertTrue(w._thread is not None and w._thread.is_alive())
            w.stop()

    def test_windows_fresh_helper(self) -> None:
        self.assertFalse(_common.windows_fresh(types.SimpleNamespace(hypr=None)))
        self.assertFalse(_common.windows_fresh(types.SimpleNamespace(hypr=mock.Mock(fresh=lambda: False))))
        self.assertTrue(_common.windows_fresh(types.SimpleNamespace(hypr=mock.Mock(fresh=lambda: True))))


class FailClosedTest(Scenario):
    def stale(self) -> None:
        self.ctx.hypr.is_fresh = False

    def test_tamer_starts_nothing_without_window_data(self) -> None:
        self.stale()
        f = BackgroundTamer(self.ctx)
        with mock.patch("conductor.tools.cgroupfs.isolate_pids") as iso:
            f.tick(self.snap(1000))
            f.tick(self.snap(1008))   # 3 of 4 samples rule
            f.tick(self.snap(1016))
            f.tick(self.snap(1040))
            iso.assert_not_called()
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")
        self.assertIn("paused", f.status()["text"])

    def test_no_watcher_at_all_is_stale(self) -> None:
        f = BackgroundTamer(self.ctx)
        s1, s2 = self.snap(1000), self.snap(1016)
        self.ctx.hypr = None
        with mock.patch("conductor.tools.cgroupfs.isolate_pids", return_value=None):
            self.ctx.t = 1000
            f.tick(s1)
            self.ctx.t = 1016
            f.tick(s2)
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")

    def test_existing_holds_are_kept_then_reverted(self) -> None:
        f = BackgroundTamer(self.ctx)
        with mock.patch("conductor.tools.cgroupfs.isolate_pids", return_value=None):
            f.tick(self.snap(1000))
            f.tick(self.snap(1008))   # 3 of 4 samples rule
            f.tick(self.snap(1016))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")
            self.stale()
            f.tick(self.snap(1020))
            self.assertEqual(self.val(self.run, "cpu.weight"), "10")      # kept
            f.tick(self.snap(1030, run_cpu=10.0))
            f.tick(self.snap(1080, run_cpu=10.0))
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")         # reverting still works

    def test_memory_guard_no_squeeze_or_freeze(self) -> None:
        self.stale()
        self.cfg["memory_guard"]["freeze_enabled"] = True
        f = MemoryGuard(self.ctx)
        for ts in (1000, 1005, 1010, 1015):
            f.tick(self.snap(ts, sysinfo=system(psi_mem_some10=50.0)))
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")
        f.stop()

    def test_thermal_no_cap(self) -> None:
        self.stale()
        f = ThermalGuard(self.ctx)
        f.tick(self.snap(1000, sysinfo=HOT))
        f.tick(self.snap(1021, sysinfo=HOT))
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")

    def test_user_apply_refused_when_stale(self) -> None:
        self.ctx.mode = "advise"
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch("conductor.tools.cgroupfs.isolate_pids") as iso:
            f.tick(self.snap(1000))
            f.tick(self.snap(1010))   # 3 of 4 samples rule
            f.tick(self.snap(1020))
            sid = f"background_tamer:demote:{self.run}"
            sug = {s.id: s for s in f.suggestions()}[sid]
            self.stale()
            res = f.handle("apply", sug.action["args"])
            iso.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")


# ===================================================================== M3: focus releases holds
class FocusReleaseTest(Scenario):
    def test_focus_thaws_and_unsqueezes(self) -> None:
        self.cfg["memory_guard"].update(freeze_enabled=True, freeze_max_s=30)
        f = MemoryGuard(self.ctx)
        sysinfo = system(psi_mem_some10=40.0)
        f.tick(self.snap(1000, sysinfo=sysinfo))
        f.tick(self.snap(1005, sysinfo=sysinfo))
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "1")
        f.on_focus(self.snap(1006, focused=300, sysinfo=sysinfo))    # user clicks the frozen app
        self.assertEqual(self.val(self.run, "cgroup.freeze"), "0")
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        f.stop()

    def test_focus_uncaps_and_undemotes(self) -> None:
        t = ThermalGuard(self.ctx)
        b = BackgroundTamer(self.ctx)
        with mock.patch("conductor.tools.cgroupfs.isolate_pids", return_value=None):
            for ts in (1000, 1016, 1021):
                t.tick(self.snap(ts, sysinfo=HOT))
                b.tick(self.snap(ts, sysinfo=HOT))
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")
        self.assertEqual(self.val(self.run, "cpu.weight"), "10")
        s = self.snap(1022, focused=300, sysinfo=HOT)
        t.on_focus(s)
        b.on_focus(s)
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")
        self.assertEqual(self.val(self.run, "cpu.weight"), "100")

    def test_daemon_focus_tick_runs_the_release_pass(self) -> None:
        env = FakeEnv()
        try:
            with mock.patch.object(registry_mod, "load_class", side_effect=_no_features):
                d = Daemon(use_hyprland=False)
                d.ctx.last_snapshot = self.snap(1000)
                d.registry.focus = mock.Mock()
                d._focus_tick()
                d.registry.focus.assert_called_once()
        finally:
            env.cleanup()


# ===================================================================== M1: thermal on a chronically hot laptop
class ThermalChronicTest(Scenario):
    def test_cap_released_per_cgroup_when_calm_even_while_hot(self) -> None:
        f = ThermalGuard(self.ctx)
        f.tick(self.snap(1000, sysinfo=HOT))
        f.tick(self.snap(1021, sysinfo=HOT))
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")
        f.tick(self.snap(1030, sysinfo=HOT, run_cpu=10.0))
        f.tick(self.snap(1055, sysinfo=HOT, run_cpu=10.0))
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")   # 25 s calm < 30 s
        f.tick(self.snap(1061, sysinfo=HOT, run_cpu=10.0))
        self.assertEqual(self.val(self.run, "cpu.max"), "max 100000")
        self.assertTrue(f._episode)                                         # still hot
        f.tick(self.snap(1065, sysinfo=HOT, run_cpu=200.0))                 # hogs again -> capped again
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")

    def test_demoted_but_idle_cgroup_is_not_capped(self) -> None:
        self.assertTrue(self.ledger.apply(Action(module="background_tamer", target=self.vite, file="cpu.weight",
                                                 old="", new="10", reason="t", ts=1.0)))
        f = ThermalGuard(self.ctx)
        f.tick(self.snap(1000, sysinfo=HOT))
        f.tick(self.snap(1021, sysinfo=HOT))
        self.assertEqual(self.val(self.vite, "cpu.max"), "max 100000")
        self.assertEqual(self.val(self.run, "cpu.max"), "300000 100000")

    def test_chronic_restores_power_profile(self) -> None:
        self.cfg["thermal_guard"]["power_profile_switch"] = True
        state = {"p": "performance"}
        tracker = heatmod.HeatTracker()
        self.ctx.heat = tracker
        f = ThermalGuard(self.ctx)
        with mock.patch.object(power, "get", side_effect=lambda: state["p"]), \
                mock.patch.object(power, "set_profile", side_effect=lambda p: state.update(p=p) or True):
            for ts in range(1000, 1000 + int(heatmod.CHRONIC_S) + 30, 10):
                s = self.snap(ts, sysinfo=HOT)
                tracker.feed(s, 96.0, 88.0)
                f.tick(s)
                if ts == 1030:
                    self.assertEqual(state["p"], "balanced")    # acute episode: switched
        self.assertTrue(tracker.chronic)
        self.assertEqual(state["p"], "performance")             # chronic: handed back
        self.assertTrue(f.status()["text"].startswith("chronic heat"))


class HeatTrackerTest(unittest.TestCase):
    def feed(self, tracker: heatmod.HeatTracker, ts: float, temp: float, cpu: float = 5.0) -> str:
        return tracker.feed(snapshot([], ts, system(temp_c=temp, cpu_pct=cpu)), 96.0, 88.0)

    def test_hot_run_turns_chronic_and_ends_after_real_cooling(self) -> None:
        t = heatmod.HeatTracker()
        self.assertEqual(self.feed(t, 0, 70), "ok")
        self.assertEqual(self.feed(t, 10, 98), "hot")
        for ts in range(20, 600, 10):
            self.feed(t, ts, 95 if ts % 30 else 99)   # hovers around temp_high: still one run
        self.assertEqual(self.feed(t, 620, 98), "chronic")
        self.assertTrue(t.idle_hot)
        self.assertEqual(t.to_dict()["state"], "chronic")
        self.assertEqual(self.feed(t, 700, 85), "chronic")     # cooling must last COOL_S
        self.assertEqual(self.feed(t, 700 + heatmod.COOL_S, 85), "ok")
        self.assertFalse(t.chronic)

    def test_busy_heat_is_not_idle_hot(self) -> None:
        t = heatmod.HeatTracker()
        for ts in range(0, 700, 10):
            self.feed(t, ts, 98, cpu=90.0)
        self.assertTrue(t.chronic)
        self.assertFalse(t.idle_hot)


class ChronicIncidentTest(unittest.TestCase):
    def snap(self, ts: float, temp: float = 98.0):
        return snapshot([], ts, system(temp_c=temp))

    def test_open_incident_is_closed_once_as_chronic(self) -> None:
        det = IncidentDetector(temp_high=96.0)
        evs = [e for ts in (0, 2, 4) for e in det.feed(self.snap(ts))]
        self.assertEqual([e.event for e in evs], ["open"])
        evs = det.feed(self.snap(6), chronic_since=0.0)
        self.assertEqual([e.event for e in evs], ["close"])
        inc = evs[0].incident
        self.assertTrue(inc.details["chronic"])
        self.assertEqual(inc.culprit, CHRONIC_CULPRIT)
        self.assertEqual(inc.end, 6)
        for ts in range(8, 200, 2):
            self.assertEqual(det.feed(self.snap(ts), chronic_since=0.0), [])   # no endless incident
        self.assertFalse([i for i in det.open_incidents() if i.kind == "thermal"])

    def test_chronic_without_open_incident_records_one_closed_row(self) -> None:
        det = IncidentDetector(temp_high=96.0)
        evs = det.feed(self.snap(700), chronic_since=100.0)
        self.assertEqual([e.event for e in evs], ["open", "close"])
        self.assertEqual(evs[0].incident.start, 100.0)
        self.assertIsNotNone(evs[0].incident.end)

    def test_advisor_suggests_cooling_problem(self) -> None:
        tracker = heatmod.HeatTracker()
        for ts in range(0, 700, 10):
            tracker.feed(snapshot([], ts, system(temp_c=98.0, cpu_pct=3.0)), 96.0, 88.0)
        ctx = types.SimpleNamespace(config=configmod.validate({}), log=logging.getLogger("t"),
                                    history=None, heat=tracker)
        a = adv.Advisor(ctx)
        a.tick(snapshot([], 700, system(temp_c=98.0, cpu_pct=3.0)))
        sug = {s.id: s for s in a.suggestions()}
        self.assertIn("thermal-chronic", sug)
        self.assertEqual(sug["thermal-chronic"].title, "Cooling problem: CPU is hot even at idle")

    def test_state_carries_heat(self) -> None:
        from conductor.core.state import StateBuilder
        st = StateBuilder().build(ts=1.0, enabled=True, mode="active", modules={}, snap=None, actions=[],
                                  suggestions=[], incidents=[], heat={"state": "chronic", "since": 1.0,
                                                                     "idle_hot": True, "peak_c": 99.0})
        self.assertEqual(st["heat"]["state"], "chronic")


@unittest.skipUnless(NODE, "node not available")
class PluginChronicToneTest(unittest.TestCase):
    def test_chronic_heat_is_a_warning_not_critical(self) -> None:
        base = js("emptyState()")
        base.update(enabled=True, mode="active")
        base["heat"] = {"state": "chronic", "idle_hot": True}
        self.assertEqual(js("tone(normalizeState(__args[0]), true, true)", base), "chronic")
        base["incidents"] = [{"kind": "thermal", "start": 1, "end": None, "peak": 99, "culprit": "x",
                              "details": {"chronic": True}}]
        self.assertEqual(js("tone(normalizeState(__args[0]), true, true)", base), "chronic")
        base["incidents"][0]["details"] = {}
        self.assertEqual(js("tone(normalizeState(__args[0]), true, true)", base), "critical")

    def test_valid_id_allows_systemd_escapes(self) -> None:
        self.assertTrue(js("validId(__args[0])", "memory_guard:squeeze:/u/app.slice/app-flatpak\\x2dfoo.scope"))
        self.assertFalse(js("validId(__args[0])", "-rf"))
        self.assertTrue(js("oversized(__args[0])", "x" * 300000))


# ===================================================================== M2: memory_guard ratchet
class MemoryRatchetTest(Scenario):
    def mem(self, ts: float, psi: float, cg_psi: float):
        s = self.snap(ts, sysinfo=system(psi_mem_some10=psi))
        for cg in s.cgroups.values():
            cg.psi_mem_some10 = cg_psi
        return s

    def test_own_squeeze_stalls_do_not_ratchet(self) -> None:
        f = MemoryGuard(self.ctx)
        f.tick(self.mem(1000, 20, 20))
        f.tick(self.mem(1005, 20, 20))
        self.assertNotEqual(self.val(self.run, "memory.high"), "max")
        # System PSI stays high only because of the squeezed cgroup's own reclaim.
        for ts in range(1010, 1040, 5):
            f.tick(self.mem(ts, 20, 0))
            self.assertEqual(self.val(self.vite, "memory.high"), "max")
        f.tick(self.mem(1041, 20, 0))
        self.assertEqual(self.val(self.run, "memory.high"), "max")       # released, not stuck
        self.assertEqual(len(self.ledger), 0)

    def test_squeeze_lifetime_is_capped(self) -> None:
        f = MemoryGuard(self.ctx)
        f.tick(self.mem(1000, 20, 20))
        f.tick(self.mem(1005, 20, 20))
        self.assertNotEqual(self.val(self.run, "memory.high"), "max")
        f.tick(self.mem(1005 + MAX_SQUEEZE_S + 1, 20, 20))
        self.assertEqual(self.val(self.run, "memory.high"), "max")
        self.assertIn(self.run, f._cooldown)
        f.stop()


# ===================================================================== M4/M5/M7: config
class ConfigSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.patch = mock.patch.object(registry_mod, "load_class", side_effect=_no_features)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()

    def daemon(self) -> Daemon:
        d = Daemon(use_hyprland=False)
        d.ctx._notifier = mock.Mock(return_value=True)
        return d

    def test_parse_error_at_startup_means_monitor_and_no_rewrite(self) -> None:
        broken = 'mode = "monitor"\nenabled = = true\n'
        Path(paths.config_file()).write_text(broken)
        d = self.daemon()
        self.assertEqual(d.ctx.mode, "monitor")
        self.assertIn("monitor", d._config_problem)
        res = d.dispatch("master", {"on": False})
        self.assertFalse(res["persisted"])
        self.assertFalse(d.ctx.config["enabled"])                   # applied in memory anyway
        self.assertEqual(Path(paths.config_file()).read_text(), broken)   # user's file untouched

    def test_invalid_mode_or_enabled_value_means_monitor(self) -> None:
        for raw in ({"mode": "monitr"}, {"enabled": "perhaps"}):
            problems: list[str] = []
            self.assertEqual(configmod.validate(raw, problems)["mode"], "monitor")
            self.assertTrue(problems)
        Path(paths.config_file()).write_text('mode = "monitr"\n')
        d = self.daemon()
        self.assertEqual(d.ctx.mode, "monitor")
        self.assertTrue(d._config_problem)

    def test_switches_work_when_the_config_cannot_be_written(self) -> None:
        d = self.daemon()
        with mock.patch.object(configmod, "save", side_effect=OSError(errno.EROFS, "Read-only file system")):
            res = d.dispatch("master", {"on": False})
            self.assertFalse(d.ctx.config["enabled"])
            self.assertFalse(res["persisted"])
            self.assertIn("could not save", res["warning"])
            res = d.dispatch("mode", {"mode": "monitor"})
            self.assertEqual(d.ctx.mode, "monitor")

    def test_save_writes_through_symlink_and_keeps_original(self) -> None:
        real_dir = os.path.join(self.env.base, "dotfiles")
        os.makedirs(real_dir)
        real = os.path.join(real_dir, "config.toml")
        Path(real).write_text('# my notes\nmode = "advise"\n')
        link = paths.config_file()
        os.symlink(real, link)
        cfg = configmod.set_key(configmod.load(link), "mode", "monitor")
        configmod.save(cfg, link)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(configmod.load(real)["mode"], "monitor")
        self.assertIn("# my notes", Path(real + ".orig").read_text())
        configmod.save(cfg, link)                                  # backup only once
        self.assertIn("# my notes", Path(real + ".orig").read_text())

    def test_suggestion_apply_cannot_reach_core_commands(self) -> None:
        d = self.daemon()
        for cmd, args in (("mode", {"mode": "active"}), ("toggle", {"module": "advisor", "on": True}),
                          ("config.set", {"key": "mode", "value": "active"})):
            with self.assertRaises(ValueError):
                d.dispatch(cmd, args, from_apply=True)

    def test_top_is_bounded_by_default(self) -> None:
        d = self.daemon()
        d.ctx.history = mock.Mock()
        d.dispatch("top", {})
        self.assertEqual(d.ctx.history.top.call_args.kwargs["since"], 86400.0)
        d.dispatch("top", {"since": 10 * 86400.0})
        self.assertEqual(d.ctx.history.top.call_args.kwargs["since"], 7 * 86400.0)


# ===================================================================== LOWs
class IPCRobustnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.server = ipc.IPCServer(paths.socket_path(), read_timeout=0.5)
        self.server.start()
        self.clients: list[socket.socket] = []

    def tearDown(self) -> None:
        for c in self.clients:
            c.close()
        self.server.stop()
        self.env.cleanup()

    def connect(self) -> socket.socket:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(paths.socket_path())
        self.clients.append(c)
        return c

    def test_emfile_pauses_accept_instead_of_spinning(self) -> None:
        with mock.patch.object(socket.socket, "accept", side_effect=OSError(errno.EMFILE, "Too many open files")):
            self.connect()
            self.assertTrue(wait_for(lambda: self.server._accept_paused_until > 0))
        self.assertTrue(wait_for(lambda: len(self.server._conns) >= 1, timeout=4.0))   # resumed

    def test_exception_in_accept_does_not_kill_the_thread(self) -> None:
        with mock.patch.object(ipc, "peer_ok", side_effect=RuntimeError("boom")), \
                mock.patch.object(ipc.log, "exception"):
            self.connect()
            time.sleep(0.2)
        self.assertTrue(self.server._thread is not None and self.server._thread.is_alive())
        self.connect()
        self.assertTrue(wait_for(lambda: len(self.server._conns) >= 1))


class SmallFixesTest(unittest.TestCase):
    def test_journal_pattern_is_word_bounded(self) -> None:
        for noise in ("zoom: joined room 4", "bloom filter rebuilt", "roomba"):
            self.assertIsNone(journal._RE.search(noise), noise)
        for real in ("Out of memory: Killed process 4242 (brave)", "systemd-oomd[812]: Killed /x.scope",
                     "brave invoked oom-killer", "kernel: oom_kill_process"):
            self.assertIsNotNone(journal._RE.search(real), real)

    def test_exit_evidence_must_name_the_app(self) -> None:
        t = exit_watch._Track(app="code", pid=4242, starttime=1, scope="/u/app.slice/app-code-1.scope",
                              first_seen=0.0, last_seen=1.0)
        self.assertTrue(exit_watch._mentions(t, "Out of memory: Killed process 4242 (code)"))
        self.assertTrue(exit_watch._mentions(t, "systemd-oomd: Killed /u/app.slice/app-code-1.scope"))
        self.assertFalse(exit_watch._mentions(t, "Out of memory: Killed process 777 (unicode-helper)"))
        self.assertFalse(exit_watch._mentions(t, "2026-12-02T14:42:42 oom-kill: process 99"))

    def test_systemd_run_uses_hardened_exec(self) -> None:
        with mock.patch.object(_exec, "run", return_value=None) as run:
            self.assertIsNone(systemd.run(["systemctl", "--user", "is-active", "x.service"], timeout=2))
        run.assert_called_once_with(["systemctl", "--user", "is-active", "x.service"], timeout=2)

    def test_dangling_incidents_closed(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            h = History(os.path.join(d, "h.db"))
            try:
                h.add_incident(Incident(None, "cpu", 100.0, None, 95.0, "x", {}))
                self.assertEqual(h.close_dangling_incidents(), 1)
                row = h.incidents(None)[0]
                self.assertEqual(row["end"], 100.0)
            finally:
                h.close()


class LedgerSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.cg = self.env.mkcg(APP + "/x.scope")
        self.led = Ledger(paths.ledger_path())

    def tearDown(self) -> None:
        self.env.cleanup()

    def act(self, file: str, new: str, module: str = "memory_guard") -> Action:
        return Action(module=module, target=self.cg, file=file, old="", new=new, reason="t", ts=1.0)

    def test_memory_high_floor(self) -> None:
        self.assertFalse(self.led.apply(self.act("memory.high", "0")))
        self.assertFalse(self.led.apply(self.act("memory.high", str(MIN_MEMORY_HIGH - 4096))))
        self.assertTrue(self.led.apply(self.act("memory.high", str(MIN_MEMORY_HIGH))))

    def test_tampered_tiny_original_restores_max(self) -> None:
        self.env.setf(self.cg, "memory.high", str(512 * MB))
        os.makedirs(paths.runtime_dir(), mode=0o700, exist_ok=True)
        Path(paths.ledger_path()).write_text(json.dumps({"version": 1, "entries": [
            {"target": self.cg, "file": "memory.high", "original": "0",
             "stack": [{"module": "memory_guard", "target": self.cg, "file": "memory.high", "new": str(512 * MB)}]}]}))
        led = Ledger(paths.ledger_path())
        led.revert_all()
        self.assertEqual(self.env.readf(self.cg, "memory.high"), "max")

    def test_external_change_is_not_clobbered(self) -> None:
        self.assertTrue(self.led.apply(self.act("cpu.weight", "10", "background_tamer")))
        self.env.setf(self.cg, "cpu.weight", "250")               # systemctl set-property meanwhile
        self.led.release(self.cg, "cpu.weight", "background_tamer")
        self.assertEqual(self.env.readf(self.cg, "cpu.weight"), "250")
        self.assertEqual(len(self.led), 0)
        self.assertTrue(self.led.apply(self.act("cpu.max", "300000 100000", "thermal_guard")))
        self.led.release(self.cg, "cpu.max", "thermal_guard")     # unchanged -> restored
        self.assertEqual(self.env.readf(self.cg, "cpu.max"), "max 100000")


class NegativeCacheAndPidReuseTest(Scenario):
    def test_failed_apply_is_not_retried_every_tick(self) -> None:
        f = BackgroundTamer(self.ctx)
        missing = self.app + "/later.scope"
        with mock.patch.object(self.ledger, "apply", wraps=self.ledger.apply) as apply:
            self.assertFalse(f.apply_change(missing, "cpu.weight", "10", "r"))
            self.mkcg(missing)
            self.assertFalse(f.apply_change(missing, "cpu.weight", "10", "r"))
            self.assertEqual(apply.call_count, 1)
            self.ctx.t += 121
            self.assertTrue(f.apply_change(missing, "cpu.weight", "10", "r"))

    def _stat(self, pid: int, starttime: int) -> None:
        d = os.path.join(paths.proc_root(), str(pid))
        os.makedirs(d, exist_ok=True)
        fields = ["0"] * 30
        fields[0], fields[1], fields[19] = "S", "1", str(starttime)
        Path(d, "stat").write_text(f"{pid} (x) " + " ".join(fields) + "\n")

    def test_reused_pids_are_not_moved(self) -> None:
        root = next(p for p in self.procs() if p.pid == 203)
        times = {203: 2030, 204: 2040, 205: 2050}
        self._stat(203, 2030)
        self._stat(204, 9999)          # reused by an unrelated process since the snapshot
        self.assertEqual(BackgroundTamer.verify_pids(root, [203, 204, 205], times), [203, 205])
        self._stat(203, 1)             # the root itself was reused: abort
        self.assertIsNone(BackgroundTamer.verify_pids(root, [203, 204, 205], times))


class InstallerSwapTest(unittest.TestCase):
    def test_running_daemon_is_stopped_before_the_package_swap(self) -> None:
        sb = Sandbox()
        self.addCleanup(sb.close)
        (sb.bin / "systemctl").write_text('#!/bin/sh\necho "systemctl $*" >> "$FAKE_LOG"\nexit 0\n')
        res = sb.run("install.sh")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = [c for c in sb.log.read_text().splitlines() if c.startswith("systemctl") and "is-active" not in c]
        stop = calls.index("systemctl --user stop conductor.service")
        self.assertTrue(any(c.endswith(("start conductor.service", "restart conductor.service"))
                            for c in calls[stop + 1:]), calls)


if __name__ == "__main__":
    unittest.main()
