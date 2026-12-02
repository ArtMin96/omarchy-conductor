"""Regression tests for the final-audit fixes H1/H2: background_tamer isolation honors
every protect rule, isolates only true jobs, and every move is reversible."""

from __future__ import annotations

import json
import os
import threading
import unittest
from unittest import mock

from conductor import paths
from conductor.controllers._common import index_for
from conductor.controllers.background_tamer import BackgroundTamer
from conductor.core.ledger import Ledger
from conductor.tools import cgroupfs
from test_govern_controllers import Scenario
from test_govern_support import proc, snapshot


def write_stat(pid: int, ppid: int, comm: str, starttime: int) -> None:
    """A fake /proc/<pid>/stat under CONDUCTOR_PROC_ROOT (fields 3..52)."""
    d = os.path.join(paths.proc_root(), str(pid))
    os.makedirs(d, exist_ok=True)
    f = ["S", str(ppid)] + ["0"] * 50
    f[19] = str(starttime)          # field 22
    f[21] = "100"                   # field 24 (rss pages)
    with open(os.path.join(d, "stat"), "w") as fh:
        fh.write(f"{pid} ({comm}) " + " ".join(f) + "\n")


class IsolationBase(Scenario):
    """The Scenario tree (ghostty + claude + make build in a surface scope, Brave with
    renderers in its launch scope) with sustain 6 s so three samples are enough."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg["background_tamer"]["sustain_s"] = 6
        self.iso_slice = self.app + "/app-conductor.slice"
        self.scope = self.iso_slice + "/conductor-isolated-203-1.scope"
        self.calls: list[tuple[list[int], str]] = []

    def fake_isolate(self, pids, label, slice="background.slice", before_start=None):
        self.calls.append((sorted(pids), label))
        if before_start is not None and not before_start(self.scope):
            return None     # write-ahead record failed: nothing is moved
        self.mkcg(self.iso_slice)
        self.mkcg(self.scope, cgroup_procs="\n".join(str(p) for p in sorted(pids)))
        return self.scope

    def run_ticks(self, f: BackgroundTamer, ts=(1000, 1002, 1004, 1006), **kw) -> None:
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.fake_isolate):
            for t in ts:
                f.tick(self.snap(t, **kw))


class ProtectHonored(IsolationBase):
    """H1: isolation goes through every protect rule."""

    def assert_never_isolated(self, focused: int = 100) -> None:
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, ts=range(1000, 1040, 2), focused=focused)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.ledger.moves(), [])

    def test_cgroup_glob_star_protects_everything(self) -> None:
        self.cfg["protect"]["cgroup_globs"] = ["*"]
        self.ctx.protector.configure(self.cfg)
        self.assert_never_isolated()

    def test_protected_unit_name(self) -> None:
        self.cfg["protect"]["units"] = ["app-ghostty-surface-transient-1.scope"]
        self.ctx.protector.configure(self.cfg)
        self.assert_never_isolated()

    def test_never_touch_pattern_on_unit_name(self) -> None:
        self.cfg["protect"]["user_patterns"] = ["surface-transient"]
        self.ctx.protector.configure(self.cfg)
        self.assert_never_isolated()

    def test_never_touch_pattern_on_a_subtree_process(self) -> None:
        self.cfg["protect"]["user_patterns"] = ["cc1"]
        self.ctx.protector.configure(self.cfg)
        self.assert_never_isolated()

    def test_protected_comm_in_the_scope(self) -> None:
        self.cfg["protect"]["comms"] = list(self.cfg["protect"]["comms"]) + ["make"]
        self.ctx.protector.configure(self.cfg)
        self.assert_never_isolated()

    def test_advise_apply_refuses_a_protected_scope(self) -> None:
        self.ctx.mode = "advise"
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, focused=100)
        sugg = [s for s in f.suggestions() if s.action["args"].get("kind") == "isolate"]
        self.assertEqual(len(sugg), 1)
        self.cfg["protect"]["cgroup_globs"] = ["*"]
        self.ctx.protector.configure(self.cfg)
        s = self.snap(1008, focused=100)
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.fake_isolate) as iso:
            out = f.apply_suggestion(index_for(self.ctx, s), sugg[0].action["args"])
            iso.assert_not_called()
        self.assertFalse(out["ok"])


class OnlyTrueJobs(IsolationBase):
    """H2: only subtrees whose root's parent is a shell/terminal/agent/editor."""

    def test_brave_zygote_and_renderers_never_isolated(self) -> None:
        # Brave owns a window (500) and is focused; its zygote is a child of the main
        # process, its renderers children of the zygote; all heavy, in the launch scope.
        def procs(**kw):
            base = [p for p in Scenario.procs(self, renderer_cpu=0.0, build_cpu=0.0, **kw)
                    if p.pid != 501]
            z = proc(510, 500, "brave", self.launch, 5.0)
            z.cmdline = ["/opt/brave/brave", "--type=zygote"]
            r1 = proc(511, 510, "brave", self.launch, 150.0, rss_mb=900)
            r1.cmdline = ["/opt/brave/brave", "--type=renderer"]
            r2 = proc(512, 510, "brave", self.launch, 150.0)
            r2.cmdline = ["/opt/brave/brave", "--type=gpu-process"]
            return base + [z, r1, r2]
        self.procs = procs   # type: ignore[method-assign]
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, ts=range(1000, 1030, 2), focused=500)
        self.assertEqual(self.calls, [])
        idx = index_for(self.ctx, self.snap(1040, focused=500))
        self.assertEqual(f.subtree_candidates(idx, self.launch, 120.0), [])

    def test_child_of_windowed_app_without_type_flag_never_isolated(self) -> None:
        # Not a JOB_PARENTS child, and its chain reaches a windowed non-terminal app.
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, ts=range(1000, 1030, 2), focused=100, renderer_cpu=300.0, build_cpu=0.0)
        self.assertEqual(self.calls, [])
        idx = index_for(self.ctx, self.snap(1040, focused=100, renderer_cpu=300.0))
        self.assertEqual(f.subtree_candidates(idx, self.launch, 120.0), [])

    def test_vscode_terminal_job_never_isolated(self) -> None:
        code_scope = self.mkcg(self.app + "/app-code.scope")
        def procs(**kw):
            return Scenario.procs(self, build_cpu=0.0, **kw) + [
                proc(900, 1, "code", code_scope, 2.0),
                proc(901, 900, "code", code_scope, 1.0),     # pty host
                proc(902, 901, "bash", code_scope, 0.0),
                proc(903, 902, "make", code_scope, 300.0),
            ]
        self.procs = procs   # type: ignore[method-assign]
        self.windows.add(900)
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, ts=range(1000, 1030, 2), focused=900)
        self.assertEqual(self.calls, [])

    def test_electron_helper_inside_a_terminal_job_is_not_moved(self) -> None:
        def procs(**kw):
            base = Scenario.procs(self, build_cpu=0.0, **kw)
            app = proc(250, 202, "electron", self.surface, 1.0)
            helper = proc(251, 250, "electron", self.surface, 300.0)
            helper.cmdline = ["electron", "--type=renderer"]
            return base + [app, helper]
        self.procs = procs   # type: ignore[method-assign]
        f = BackgroundTamer(self.ctx)
        self.run_ticks(f, ts=range(1000, 1030, 2), focused=100)
        self.assertEqual(self.calls, [])

    def test_orphan_and_non_job_parent_never_isolated(self) -> None:
        def procs(**kw):
            base = Scenario.procs(self, build_cpu=0.0, **kw)
            return base + [proc(260, 1, "node", self.surface, 300.0),          # orphan
                           proc(261, 206, "node", self.surface, 300.0)]        # child of lerd
        self.procs = procs   # type: ignore[method-assign]
        f = BackgroundTamer(self.ctx)
        idx = index_for(self.ctx, self.snap(1000, focused=100))
        got = [r.pid for r, _, _ in f.subtree_candidates(idx, self.surface, 120.0)]
        self.assertNotIn(260, got)
        self.assertNotIn(261, got)
        # 206 (child of claude) holds the heavy 261: the job is lerd's subtree
        self.assertEqual(got, [206])

    def test_focused_process_never_in_a_job(self) -> None:
        f = BackgroundTamer(self.ctx)
        # the make build is focused itself (e.g. it opened a window that has focus)
        self.windows.add(204)
        self.run_ticks(f, ts=range(1000, 1030, 2), focused=204)
        self.assertEqual(self.calls, [])

    def test_shell_spawned_by_a_build_stays_inside_the_job(self) -> None:
        def procs(**kw):
            return Scenario.procs(self, **kw) + [proc(207, 203, "sh", self.surface, 0.0),
                                                 proc(208, 207, "cc1", self.surface, 50.0)]
        self.procs = procs   # type: ignore[method-assign]
        f = BackgroundTamer(self.ctx)
        idx = index_for(self.ctx, self.snap(1000, focused=100))
        got = [(r.pid, sub) for r, sub, _ in f.subtree_candidates(idx, self.surface, 120.0)]
        self.assertEqual(got, [(203, [203, 204, 205, 207, 208])])


class Reversible(IsolationBase):
    """Every isolation is recorded with the original cgroups and undone."""

    def setUp(self) -> None:
        super().setUp()
        for pid, ppid, comm in ((203, 202, "make"), (204, 203, "cc1"), (205, 203, "cc1"),
                                (202, 201, "bash"), (201, 200, "claude"), (200, 100, "bash")):
            write_stat(pid, ppid, comm, pid * 10)
        self.moved: list[tuple[int, str]] = []
        real = cgroupfs.move_pid

        def spy(pid, path_rel):
            self.moved.append((pid, path_rel))
            return real(pid, path_rel)
        self.spy = mock.patch.object(cgroupfs, "move_pid", side_effect=spy)
        self.spy.start()
        self.addCleanup(self.spy.stop)

    def procs(self, **kw):   # type: ignore[override]
        kw.setdefault("run_cpu", 0.0)      # no unrelated unit demotion in the ledger
        return Scenario.procs(self, **kw)

    def isolate(self) -> BackgroundTamer:
        f = BackgroundTamer(self.ctx)
        f.start()
        self.run_ticks(f, focused=100)
        self.assertEqual(self.calls, [([203, 204, 205], "make")])
        moves = self.ledger.moves("background_tamer")
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0]["scope"], self.scope)
        self.assertEqual(moves[0]["pids"][0], [203, 2030, self.surface])   # root first
        self.assertEqual(sorted(p[0] for p in moves[0]["pids"]), [203, 204, 205])
        self.assertEqual(self.val(self.scope, "cpu.weight"), "10")
        return f

    def moved_back(self) -> list[int]:
        return sorted(pid for pid, dst in self.moved if dst == self.surface)

    def in_scope_snap(self, ts: float, cpu: float):
        procs = self.procs(build_cpu=cpu)
        for p in procs:
            if p.pid in (203, 204, 205):
                p.cgroup = self.scope
        s = snapshot(procs, ts, focused=100, windows=self.windows)
        self.ctx.t = ts
        self.ctx.last_snapshot = s
        self.ctx.protector.refresh(s.procs)
        return s

    def test_ledger_file_records_moves_0600(self) -> None:
        self.isolate()
        with open(paths.ledger_path()) as fh:
            data = json.load(fh)
        self.assertEqual(data["moves"][0]["scope"], self.scope)
        self.assertEqual(os.stat(paths.ledger_path()).st_mode & 0o777, 0o600)

    def test_calm_moves_back(self) -> None:
        f = self.isolate()
        f.tick(self.in_scope_snap(1010, 1.0))
        f.tick(self.in_scope_snap(1030, 1.0))
        self.assertEqual(self.moved_back(), [])          # 20 s calm < 45 s
        f.tick(self.in_scope_snap(1056, 1.0))
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(self.ledger.moves(), [])
        self.assertEqual(self.val(self.scope, "cpu.weight"), "100")
        self.assertEqual(len(self.ledger), 0)

    def test_stop_mode_change_and_disable_move_back(self) -> None:
        f = self.isolate()
        f.stop()                                          # feature disabled / daemon stop
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(len(self.ledger), 0)
        self.moved.clear()
        self.calls.clear()
        f = self.isolate()
        self.ctx.mode = "monitor"                          # mode change
        f.tick(self.in_scope_snap(1010, 300.0))
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(len(self.ledger), 0)

    def test_isolate_from_windowed_off_moves_back(self) -> None:
        f = self.isolate()
        self.cfg["background_tamer"]["isolate_from_windowed"] = False
        f.tick(self.in_scope_snap(1010, 300.0))
        self.assertEqual(self.moved_back(), [203, 204, 205])

    def test_protecting_the_job_moves_it_back(self) -> None:
        f = self.isolate()
        self.cfg["protect"]["user_patterns"] = ["cc1"]
        self.ctx.protector.configure(self.cfg)
        f.tick(self.in_scope_snap(1010, 300.0))
        self.assertEqual(self.moved_back(), [203, 204, 205])

    def test_revert_all_target_and_module(self) -> None:
        for how in ("all", "target", "module"):
            self.moved.clear()
            self.calls.clear()
            self.isolate()
            n = {"all": lambda: self.ledger.revert_all(),
                 "target": lambda: self.ledger.revert(self.scope),
                 "module": lambda: self.ledger.revert_module("background_tamer")}[how]()
            self.assertGreaterEqual(n, 1, how)
            self.assertEqual(self.moved_back(), [203, 204, 205], how)
            self.assertEqual(len(self.ledger), 0, how)

    def test_crash_recovery_from_ledger_json(self) -> None:
        self.isolate()
        led = Ledger(paths.ledger_path())          # a fresh daemon after a crash
        self.assertEqual(len(led), 2)               # cpu.weight hold + the move
        led.revert_all()
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertFalse(os.path.exists(paths.ledger_path()))

    def test_late_child_follows_ancestor_and_reused_pid_guard(self) -> None:
        self.isolate()
        write_stat(209, 204, "as", 9999)              # forked after the move
        write_stat(205, 204, "cc1", 7777)             # pid 205 reused (other starttime)
        self.mkcg(self.scope, cgroup_procs="203\n204\n205\n209\n310")   # 310: no /proc entry
        self.ledger.revert_all()
        self.assertEqual(self.moved_back(), [203, 204, 205, 209])
        self.assertNotIn(310, [p for p, _ in self.moved])

    def test_missing_origin_is_left_and_logged(self) -> None:
        self.isolate()
        import shutil
        shutil.rmtree(os.path.join(paths.cgroup_root(), self.surface.lstrip("/")))
        with self.assertLogs("conductor.ledger", "WARNING"):
            self.ledger.revert_all()
        self.assertEqual(len(self.ledger), 0)        # record dropped, processes left in place

    def test_move_pid_refuses_unmanaged_and_symlinks(self) -> None:
        self.assertEqual(cgroupfs.move_pid(1234, "/system.slice/x.service")[0], False)
        self.assertEqual(cgroupfs.move_pid(1, self.surface)[0], False)
        self.assertEqual(cgroupfs.move_pid(1234, self.surface + "/../../x")[0], False)
        link = os.path.join(paths.cgroup_root(), self.app.lstrip("/"), "evil.scope")
        os.symlink("/tmp", link)
        self.assertEqual(cgroupfs.move_pid(1234, self.app + "/evil.scope")[0], False)

    def test_tampered_moves_in_ledger_are_ignored(self) -> None:
        bad = {"version": 1, "entries": [], "moves": [
            {"module": "x", "scope": "/system.slice/conductor-isolated-1.scope", "pids": [[5, 1, self.surface]]},
            {"module": "x", "scope": self.app + "/evil.scope", "pids": [[5, 1, self.surface]]},
            {"module": "x", "scope": self.scope, "pids": [[5, 1, "/system.slice/sshd.service"], [1, 1, self.surface]]},
            {"module": "x", "scope": self.scope, "pids": "nope"},
        ]}
        os.makedirs(os.path.dirname(paths.ledger_path()), exist_ok=True)
        with open(paths.ledger_path(), "w") as fh:
            json.dump(bad, fh)
        os.chmod(paths.ledger_path(), 0o600)
        self.assertEqual(len(Ledger(paths.ledger_path())), 0)


class _MovesBase(IsolationBase):
    """Fake /proc stats for the job and a spy on move_pid."""

    def setUp(self) -> None:
        super().setUp()
        for pid, ppid, comm in ((203, 202, "make"), (204, 203, "cc1"), (205, 203, "cc1"),
                                (202, 201, "bash"), (201, 200, "claude"), (200, 100, "bash")):
            write_stat(pid, ppid, comm, pid * 10)
        for pid in (203, 204, 205):     # alive in the surface scope until listed in the new one
            with open(os.path.join(paths.proc_root(), str(pid), "cgroup"), "w") as fh:
                fh.write(f"0::{self.surface}\n")
        self.moved: list[tuple[int, str]] = []
        real = cgroupfs.move_pid

        def spy(pid, path_rel):
            self.moved.append((pid, path_rel))
            return real(pid, path_rel)
        p = mock.patch.object(cgroupfs, "move_pid", side_effect=spy)
        p.start()
        self.addCleanup(p.stop)
        self.timers: list[threading.Timer] = []
        self.addCleanup(lambda: [t.cancel() for t in self.timers])

    def procs(self, **kw):   # type: ignore[override]
        kw.setdefault("run_cpu", 0.0)
        return Scenario.procs(self, **kw)

    def moved_back(self) -> list[int]:
        return sorted(pid for pid, dst in self.moved if dst == self.surface)


class StopRace(_MovesBase):
    """R1 (re-verification): a job isolated moments before the daemon stops must still be
    moved back. StartTransientUnit only queues the job, so the scope appears a few ms
    after the call returns; the record is written BEFORE the move (write-ahead) and
    neither prune_missing nor the stop path may drop it while the scope is pending."""

    def async_isolate(self, delay: float | None):
        """Like systemd: the call returns at once, the scope shows up *delay* s later
        (None: never)."""
        def fake(pids, label, slice="background.slice", before_start=None):
            self.calls.append((sorted(pids), label))
            if before_start is not None and not before_start(self.scope):
                return None
            if delay is not None:
                t = threading.Timer(delay, lambda: (self.mkcg(self.iso_slice), self.mkcg(
                    self.scope, cgroup_procs="\n".join(str(p) for p in sorted(pids)))))
                self.timers.append(t)
                t.start()
            return self.scope
        return fake

    def isolate_async(self, delay: float | None) -> BackgroundTamer:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.async_isolate(delay)):
            for t in (1000, 1002, 1004):
                f.tick(self.snap(t, focused=100))
        self.assertEqual(self.calls, [([203, 204, 205], "make")])
        self.assertEqual(len(self.ledger.moves()), 1)
        self.assertFalse(cgroupfs.exists(self.scope))     # systemd has not created it yet
        return f

    def test_record_is_on_disk_before_the_move(self) -> None:
        seen = {}

        def fake(pids, label, slice="background.slice", before_start=None):
            self.assertTrue(before_start(self.scope))
            with open(paths.ledger_path()) as fh:
                seen["moves"] = json.load(fh)["moves"]
            seen["scope_existed"] = cgroupfs.exists(self.scope)
            return self.fake_isolate(pids, label, slice)
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=fake):
            for t in (1000, 1002, 1004):
                f.tick(self.snap(t, focused=100))
        self.assertEqual([m["scope"] for m in seen["moves"]], [self.scope])
        self.assertEqual(seen["moves"][0]["pids"][0], [203, 2030, self.surface])
        self.assertFalse(seen["scope_existed"])
        f.stop()
        self.assertEqual(self.moved_back(), [203, 204, 205])

    def test_failed_record_moves_nothing(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(self.ledger, "_save", return_value=False), \
                mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.fake_isolate):
            for t in (1000, 1002, 1004):
                f.tick(self.snap(t, focused=100))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(cgroupfs.exists(self.scope))     # systemd was never asked
        self.assertEqual(self.ledger.moves(), [])

    def test_prune_right_after_isolation_keeps_the_record(self) -> None:
        f = self.isolate_async(delay=0.3)
        self.ledger.prune_missing()                       # the old every-30-ticks prune
        self.assertEqual(len(self.ledger.moves()), 1)
        f.stop()
        self.assertEqual(self.moved_back(), [203, 204, 205])

    def test_stop_immediately_after_isolation_moves_back(self) -> None:
        f = self.isolate_async(delay=0.3)
        f.stop()                                          # Daemon._shutdown: registry.stop_all()
        self.ledger.revert_all()                          # ... then ledger.revert_all()
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(len(self.ledger), 0)
        self.assertFalse(os.path.exists(paths.ledger_path()))

    def test_scope_that_never_appears_stays_recorded_for_recovery(self) -> None:
        f = self.isolate_async(delay=None)
        with mock.patch("conductor.core.ledger.MOVE_APPEAR_WAIT_S", 0.05), \
                self.assertLogs("conductor.ledger", "WARNING"):
            f.stop()
            self.ledger.revert_all()
        with open(paths.ledger_path()) as fh:             # still in ledger.json
            self.assertEqual([m["scope"] for m in json.load(fh)["moves"]], [self.scope])
        recovered = Ledger(paths.ledger_path())           # the next start's crash recovery
        self.mkcg(self.iso_slice)
        self.mkcg(self.scope, cgroup_procs="203\n204\n205")
        recovered.revert_all()
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(len(recovered), 0)

    def test_record_of_a_collected_scope_is_still_pruned(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.fake_isolate):
            for t in (1000, 1002, 1004):
                f.tick(self.snap(t, focused=100))
        self.assertEqual(len(self.ledger.moves()), 1)    # scope seen (confirm_move)
        import shutil
        shutil.rmtree(os.path.join(paths.cgroup_root(), self.scope.lstrip("/")))
        self.ledger.prune_missing()
        self.assertEqual(self.ledger.moves(), [])


class OriginNeverTouch(_MovesBase):
    """R2: a never-touch pattern for the job's ORIGINAL scope releases an isolated job."""

    def test_never_touch_on_origin_unit_moves_the_job_back(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        with mock.patch.object(cgroupfs, "isolate_pids", side_effect=self.fake_isolate):
            for t in (1000, 1002, 1004, 1006):
                f.tick(self.snap(t, focused=100))
        self.assertEqual(len(self.ledger.moves()), 1)
        self.cfg["protect"]["user_patterns"] = ["ghostty-surface"]   # matches the origin only
        self.ctx.protector.configure(self.cfg)
        procs = self.procs(build_cpu=300.0)
        for p in procs:
            if p.pid in (203, 204, 205):    # as the sampler sees them after the move
                p.cgroup = self.scope
                p.unit = self.scope.rsplit("/", 1)[-1]
        s = snapshot(procs, 1010, focused=100, windows=self.windows)
        self.assertFalse(self.ctx.is_protected(self.scope, s.procs))   # only the origin matches
        self.ctx.t = 1010
        self.ctx.last_snapshot = s
        self.ctx.protector.refresh(s.procs)
        f.tick(s)
        self.assertEqual(self.moved_back(), [203, 204, 205])
        self.assertEqual(self.ledger.moves(), [])

if __name__ == "__main__":
    unittest.main()
