"""Protector, state builder, registry lifecycle/fail-safe, daemon command dispatch."""

from __future__ import annotations

import time
import unittest
from typing import Any
from unittest import mock

from conductor import paths
from conductor.core import registry as registry_mod
from conductor.core.daemon import Daemon, DaemonContext
from conductor.core.ledger import Ledger
from conductor.core.protect import Protector
from conductor.core.state import StateBuilder, describe_action, top_mem
from conductor.core import config as configmod
from conductor.features.base import Feature
from conductor.model import Action, CgroupInfo, Incident, ProcInfo, Snapshot, Suggestion, SystemInfo
from test_core_support import APP, BG, SESSION, FakeEnv


def proc(pid: int, comm: str, cgroup: str, cpu: float = 0.0, rss_kb: int = 1024, label: str = "") -> ProcInfo:
    return ProcInfo(pid=pid, ppid=1, comm=comm, cmdline=[comm], cpu_pct=cpu, rss_kb=rss_kb,
                    cgroup=cgroup, unit=cgroup.rsplit("/", 1)[-1], label=label)


def snapshot(procs: list[ProcInfo] | None = None) -> Snapshot:
    sysinfo = SystemInfo(cpu_pct=10.0, load1=0.5, mem_total=16 * 1024 ** 3, mem_available=8 * 1024 ** 3,
                         swap_total=0, swap_used=0, psi_cpu_some10=0.0, psi_mem_some10=0.0, psi_mem_full10=0.0,
                         psi_io_some10=0.0, psi_io_full10=0.0, temp_c=70.0, throttle_per_s=0.0,
                         freq_mhz=2000.0, power_profile="balanced")
    return Snapshot(ts=time.time(), interval=2.0, system=sysinfo, procs=procs or [], cgroups={})


class ProtectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_rules(self) -> None:
        p = Protector(configmod.DEFAULTS)
        p._own = BG + "/conductor-self.scope"
        procs = [proc(10, "pipewire", APP + "/pw.scope/sub"), proc(11, "node", APP + "/vite.scope")]
        p.refresh(procs)
        self.assertTrue(p.is_protected(APP + "/pw.scope", procs))       # contains protected comm
        self.assertFalse(p.is_protected(APP + "/vite.scope", procs))
        self.assertTrue(p.is_protected(APP, procs))                    # manageable root itself
        self.assertTrue(p.is_protected(SESSION + "/x.scope", procs))   # outside manageable
        self.assertTrue(p.is_protected(BG + "/conductor-self.scope"))  # own cgroup
        self.assertTrue(p.is_protected(APP + "/../session.slice"))
        cfg = configmod.set_key(configmod.DEFAULTS, "protect.cgroup_globs", ["*/keep-*.scope"])
        p.configure(cfg)
        self.assertTrue(p.is_protected(APP + "/keep-me.scope", []))
        # a different procs list is scanned on demand
        self.assertTrue(p.is_protected(APP + "/vite.scope", [proc(12, "Hyprland", APP + "/vite.scope")]))


class StateTest(unittest.TestCase):
    def test_build(self) -> None:
        procs = [proc(i, "chrome", APP + "/b.scope", cpu=float(i), rss_kb=1000 * i, label="Brave") for i in range(1, 12)]
        procs.append(proc(99, "java", APP + "/g.scope", cpu=50.0, rss_kb=10, label="Gradle"))
        b = StateBuilder()
        snap = snapshot(procs)
        b.push_sample(snap)
        b.push_sample(snap)   # same ts: not double-counted
        a = Action("background_tamer", APP + "/g.scope", "cpu.weight", "100", "10", "hog", time.time(), "Gradle")
        st = b.build(ts=time.time(), enabled=True, mode="active",
                     modules={"recorder": {"enabled": True, "active": True, "text": "ok"}}, snap=snap,
                     actions=[a], suggestions=[Suggestion("s1", "info", "t", "b")],
                     incidents=[Incident(1, "cpu", 1.0, None, 95.0, "Gradle")])
        self.assertEqual(len(st["top"]), 8)
        self.assertEqual(st["top"][0]["pid"], 99)
        self.assertEqual([r["label"] for r in st["top_mem"]], ["Brave", "Gradle"])
        self.assertEqual(st["interventions"][0]["what"], "CPU share lowered to 10")
        self.assertEqual(st["spark"]["cpu"], [10.0])
        self.assertEqual(st["system"]["mem_pct"], 50.0)
        self.assertEqual(st["suggestions"][0]["id"], "s1")
        for key in ("ts", "version", "enabled", "mode", "modules", "system", "top", "top_mem",
                    "interventions", "suggestions", "incidents", "spark"):
            self.assertIn(key, st)
        off = b.build(ts=1.0, enabled=False, mode="active", modules={}, snap=snap, actions=[], suggestions=[],
                      incidents=[])
        self.assertEqual(off["system"], {})
        self.assertEqual(off["top"], [])

    def test_actions_24h_tally(self) -> None:
        from conductor.core.state import ActionTally
        t = ActionTally()
        now = 1_000_000.0 * 3600
        t.add("focus_boost", now - 60)
        t.add("focus_boost", now - 120)
        t.add("background_tamer", now - 3600 * 5)
        t.add("memory_guard", now - 3600 * 30)   # older than a day: not counted
        self.assertEqual(t.counts(now), {"total": 3, "by_module": {"focus_boost": 2, "background_tamer": 1}})
        self.assertLessEqual(len(t._buckets), 24)   # old buckets are pruned
        t.seed([{"ts": now - 10, "module": "thermal_guard"}, {"ts": "bad"}])
        self.assertEqual(t.counts(now), {"total": 1, "by_module": {"thermal_guard": 1}})
        st = StateBuilder().build(ts=now, enabled=True, mode="active", modules={}, snap=None, actions=[],
                                  suggestions=[], incidents=[], actions_24h=t.counts(now))
        self.assertEqual(st["actions_24h"]["total"], 1)
        default = StateBuilder().build(ts=now, enabled=True, mode="active", modules={}, snap=None, actions=[],
                                       suggestions=[], incidents=[])
        self.assertEqual(default["actions_24h"], {"total": 0, "by_module": {}})

    def test_spark_bounded(self) -> None:
        b = StateBuilder()
        for i in range(200):
            s = snapshot()
            s.ts = float(i)
            b.push_sample(s)
        self.assertEqual(len(b.spark_cpu), 60)

    def test_describe(self) -> None:
        mk = lambda f, old, new: Action("m", "t", f, old, new, "", 0.0)  # noqa: E731
        self.assertEqual(describe_action(mk("cpu.max", "max 100000", "300000 100000")), "CPU capped to 3.0 cores")
        self.assertEqual(describe_action(mk("memory.high", "max", str(512 * 1024 * 1024))), "Memory soft limit 512 MB")
        self.assertEqual(describe_action(mk("cgroup.freeze", "0", "1")), "Frozen")
        self.assertEqual(describe_action(mk("cpu.weight", "100", "500")), "CPU share raised to 500")

    def test_top_mem_groups(self) -> None:
        rows = top_mem([proc(1, "a", "x", rss_kb=2048, label="A"), proc(2, "a", "x", rss_kb=4096, label="A")])
        self.assertEqual(rows, [{"pid": 2, "label": "A", "cpu_pct": 0.0, "rss_mb": 6.0, "unit": "x"}])


class FakeGov(Feature):
    name = "background_tamer"
    governs = True
    fail = False
    started = 0
    stopped = 0

    def start(self) -> None:
        type(self).started += 1

    def stop(self) -> None:
        type(self).stopped += 1

    def tick(self, snap: Snapshot) -> None:
        if type(self).fail:
            raise RuntimeError("boom")
        self.ctx.ledger.apply(Action(self.name, APP + "/hog.scope", "cpu.weight", "", "10", "hog", 0.0))

    def status(self) -> dict[str, Any]:
        return {"active": True, "text": "taming"}

    def suggestions(self) -> list[Suggestion]:
        return [Suggestion("would", "info", "would tame", "", {"cmd": "background_tamer.apply", "args": {}},
                           module=self.name)]

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        return {"handled": cmd} if cmd == "apply" else None


class FakeSvc(Feature):
    name = "advisor"

    def suggestions(self) -> list[Suggestion]:
        return [Suggestion("idle", "warning", "idle server", "", {"cmd": "advisor.stop", "args": {"u": 1}}),
                Suggestion("evil", "warning", "x", "", {"cmd": "revert", "args": {}}),
                Suggestion("noact", "info", "x", "")]

    def handle(self, cmd: str, args: dict[str, Any]) -> dict[str, Any] | None:
        return {"stopped": args} if cmd == "stop" else None


def fake_loader(name: str) -> type[Feature]:
    if name == "background_tamer":
        return FakeGov
    if name == "advisor":
        return FakeSvc
    raise ImportError(f"no module {name}")


class RuntimeBase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.env.mkcg(APP + "/hog.scope")
        FakeGov.fail, FakeGov.started, FakeGov.stopped = False, 0, 0
        self.patch = mock.patch.object(registry_mod, "load_class", side_effect=fake_loader)
        self.patch.start()
        self.notify = mock.Mock(return_value=True)

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()


class RegistryTest(RuntimeBase):
    def make(self, cfg: dict[str, Any] | None = None) -> tuple[DaemonContext, registry_mod.Registry]:
        cfg = cfg or configmod.validate({})
        ctx = DaemonContext(cfg, Ledger(paths.ledger_path()), Protector(cfg), notifier=self.notify)
        return ctx, registry_mod.Registry(ctx)

    def test_unavailable_features_do_not_crash(self) -> None:
        ctx, reg = self.make()
        reg.sync()
        st = reg.statuses()
        self.assertTrue(st["background_tamer"]["running"])
        self.assertFalse(st["recorder"]["available"])
        self.assertIn("unavailable", st["recorder"]["text"])

    def test_fail_safe_disables_after_three_errors_and_reverts(self) -> None:
        ctx, reg = self.make()
        reg.sync()
        reg.tick(snapshot())
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "10")
        FakeGov.fail = True
        for _ in range(3):
            reg.tick(snapshot())
        self.assertFalse(reg.slots["background_tamer"].running)
        self.assertIn("disabled after 3 errors", reg.statuses()["background_tamer"]["text"])
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "100")
        self.notify.assert_called()
        reg.sync()   # stays off until reset
        self.assertFalse(reg.slots["background_tamer"].running)
        reg.reset_failure("background_tamer")
        reg.sync()
        self.assertTrue(reg.slots["background_tamer"].running)

    def test_monitor_mode_skips_governing_ticks(self) -> None:
        ctx, reg = self.make()
        ctx.mode = "monitor"
        reg.sync()
        reg.tick(snapshot())
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "100")
        self.assertEqual(reg.suggestions()[0].id, "idle")   # no governing suggestions outside advise
        ctx.mode = "advise"
        self.assertIn("would", [s.id for s in reg.suggestions()])

    def test_master_off_stops_everything(self) -> None:
        ctx, reg = self.make()
        reg.sync()
        ctx.config = configmod.set_key(ctx.config, "enabled", False)
        reg.sync()
        self.assertFalse(any(s.running for s in reg.slots.values()))


class DaemonDispatchTest(RuntimeBase):
    def setUp(self) -> None:
        super().setUp()
        self.d = Daemon(use_hyprland=False)
        self.d.ctx._notifier = self.notify
        self.d.registry.sync()
        self.d._publish()

    def tearDown(self) -> None:
        self.d.registry.stop_all()
        self.d.ledger.revert_all()
        super().tearDown()

    def test_status_and_unknown(self) -> None:
        self.assertEqual(self.d.dispatch("status", {})["mode"], "active")
        with self.assertRaises(ValueError):
            self.d.dispatch("rm", {})
        with self.assertRaises(ValueError):
            self.d.dispatch("background_tamer.nope", {})
        self.assertEqual(self.d.dispatch("background_tamer.apply", {}), {"handled": "apply"})

    def test_mode_change_reverts_governing(self) -> None:
        self.d.registry.tick(snapshot())
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "10")
        self.d.dispatch("mode", {"mode": "advise"})
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "100")
        self.assertEqual(configmod.load()["mode"], "advise", "persisted")
        with self.assertRaises(ValueError):
            self.d.dispatch("mode", {"mode": "turbo"})

    def test_master_off_reverts_all(self) -> None:
        self.d.registry.tick(snapshot())
        self.d.dispatch("master", {"on": False})
        self.assertEqual(self.env.readf(APP + "/hog.scope", "cpu.weight"), "100")
        self.assertFalse(self.d.dispatch("status", {})["enabled"])
        with self.assertRaises(ValueError):
            self.d.dispatch("master", {"on": "yes"})

    def test_toggle_and_config_set(self) -> None:
        self.d.dispatch("toggle", {"module": "background_tamer", "on": False})
        self.assertFalse(self.d.registry.slots["background_tamer"].running)
        self.assertEqual(self.d.dispatch("config.set", {"key": "focus_boost.weight", "value": 20})["value"], 20)
        with self.assertRaises(configmod.ConfigError):
            self.d.dispatch("config.set", {"key": "protect.nope", "value": 1})
        with self.assertRaises(ValueError):
            self.d.dispatch("toggle", {"module": "../../etc", "on": True})

    def test_apply_allowlist_and_dismiss(self) -> None:
        self.assertEqual(self.d.dispatch("apply", {"id": "idle"}), {"stopped": {"u": 1}})
        with self.assertRaises(ValueError):
            self.d.dispatch("apply", {"id": "evil"})       # core 'revert' not allowed from a suggestion
        with self.assertRaises(ValueError):
            self.d.dispatch("apply", {"id": "noact"})
        with self.assertRaises(LookupError):
            self.d.dispatch("apply", {"id": "missing"})
        self.d.dispatch("dismiss", {"id": "idle", "hours": 1})
        self.assertNotIn("idle", [s["id"] for s in self.d.dispatch("status", {})["suggestions"]])

    def test_revert_and_fallback_queries(self) -> None:
        self.d.registry.tick(snapshot())
        self.assertEqual(self.d.dispatch("revert", {"module": "background_tamer"}), {"reverted": 1})
        a = Action("m", "t", "cpu.weight", "1", "2", "", time.time())
        self.d.ctx.record_action(a)
        self.assertEqual(self.d.dispatch("actions", {"since": 60}), [a])
        with self.assertRaises(LookupError):
            self.d.dispatch("top", {})
        with self.assertRaises(ValueError):
            self.d.dispatch("explain", {"pid": "1; rm"})

    def test_notify_filter_and_dedupe(self) -> None:
        ctx = self.d.ctx
        ctx.notify("t", "b", "low")
        self.notify.assert_not_called()                      # below min_severity=warning
        ctx.notify("t", "b", "normal")
        ctx.notify("t", "b", "normal")
        self.assertEqual(self.notify.call_count, 1)          # deduped
        for i in range(300):
            ctx.notify(f"t{i}", "b", "critical")
        self.assertLessEqual(len(ctx._notified), 128)

    def test_incident_updates_replace(self) -> None:
        inc = Incident(None, "cpu", 1.0, None, 90.0, "x")
        self.d.ctx.emit_incident(inc)
        self.d.ctx.emit_incident(inc)
        self.d.ctx.emit_incident(Incident(5, "memory", 2.0, None, 20.0, "y"))
        self.d.ctx.emit_incident(Incident(5, "memory", 2.0, 3.0, 30.0, "y"))
        self.assertEqual(len(self.d.ctx.recent_incidents), 2)
        self.assertEqual(self.d.ctx.recent_incidents[1].peak, 30.0)

    def test_windows_annotation(self) -> None:
        snap = snapshot()
        snap.cgroups = {APP + "/b.scope": CgroupInfo(APP + "/b.scope", "b.scope", 0, 0, 0, 0, 0, pids=[5, 6]),
                        APP + "/c.scope": CgroupInfo(APP + "/c.scope", "c.scope", 0, 0, 0, 0, 0, pids=[7])}
        self.d.ctx.hypr = mock.Mock(window_pids=lambda: frozenset({5}), focused_pid=lambda: 5)
        self.d._annotate_windows(snap)
        self.assertTrue(snap.cgroups[APP + "/b.scope"].has_window and snap.cgroups[APP + "/b.scope"].focused)
        self.assertFalse(snap.cgroups[APP + "/c.scope"].has_window)
        self.assertEqual(snap.focused_pid, 5)
        # re-annotation after a focus change moves the flag (no stale "focused")
        self.d.ctx.hypr = mock.Mock(window_pids=lambda: frozenset({5, 7}), focused_pid=lambda: 7)
        self.d._annotate_windows(snap)
        self.assertFalse(snap.cgroups[APP + "/b.scope"].focused)
        self.assertTrue(snap.cgroups[APP + "/c.scope"].focused and snap.cgroups[APP + "/c.scope"].has_window)

    def test_state_carries_memory_guard_freeze_flag(self) -> None:
        self.d._apply_config(configmod.set_key(self.d.ctx.config, "memory_guard.freeze_enabled", True))
        mods = self.d.dispatch("status", {})["modules"]
        self.assertIs(mods["memory_guard"]["freeze_enabled"], True)
        self.d._apply_config(configmod.set_key(self.d.ctx.config, "memory_guard.freeze_enabled", False))
        self.assertIs(self.d.dispatch("status", {})["modules"]["memory_guard"]["freeze_enabled"], False)
        self.assertNotIn("freeze_enabled", self.d.dispatch("status", {})["modules"]["advisor"])

    def test_focus_change_between_ticks_never_resamples(self) -> None:
        sampler = mock.Mock()
        sampler.sample.return_value = snapshot()
        self.d._sampler = sampler
        self.d.ctx.hypr = mock.Mock(window_pids=lambda: frozenset(), focused_pid=lambda: None)
        self.d._next_tick = 0.0
        self.d._iteration()                                  # scheduled tick: samples once
        self.assertEqual(sampler.sample.call_count, 1)
        self.d._last_tick = time.monotonic() - 1.0           # 1 s later, before the next tick
        self.d._next_tick = time.monotonic() + 60.0
        self.d._focus_changed = True
        with mock.patch.object(self.d.registry, "tick", wraps=self.d.registry.tick) as tick, \
                mock.patch.object(self.d, "_wait"):
            self.d._iteration()
        self.assertEqual(sampler.sample.call_count, 1, "focus change must not sample again")
        tick.assert_called_once()
        self.assertEqual(tick.call_args.kwargs.get("only"), frozenset({"focus_boost"}))
        self.assertFalse(self.d._focus_changed)

    def test_master_off_keeps_publishing(self) -> None:
        self.d.dispatch("master", {"on": False})
        with mock.patch.object(self.d.server, "broadcast") as bcast, \
                mock.patch.object(self.d, "_wait"):
            self.d._last_publish = time.monotonic() - 10.0
            self.d._iteration()
            self.assertEqual(bcast.call_count, 1)
            self.d._iteration()                              # < 5 s since: nothing new
            self.assertEqual(bcast.call_count, 1)
        self.assertFalse(self.d._state["enabled"])


if __name__ == "__main__":
    unittest.main()
