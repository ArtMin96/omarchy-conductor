"""Ledger + cgroupfs write safety against a fake cgroup tree."""

from __future__ import annotations

import json
import os
import stat
import unittest

from conductor import paths
from conductor.core.ledger import Ledger
from conductor.model import Action
from conductor.tools import cgroupfs
from test_core_support import APP, BG, SESSION, USER_REL, FakeEnv


def act(module: str, target: str, file: str, new: str) -> Action:
    return Action(module=module, target=target, file=file, old="", new=new, reason="test", ts=0.0)


class LedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.scope = self.env.mkcg(APP + "/run-p1.scope")
        self.ledger = Ledger(paths.ledger_path())

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_apply_and_revert(self) -> None:
        a = act("background_tamer", self.scope, "cpu.weight", "10")
        self.assertTrue(self.ledger.apply(a))
        self.assertEqual(a.old, "100")
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "10")
        self.assertEqual(len(self.ledger.active()), 1)
        self.assertEqual(self.ledger.revert(self.scope), 1)
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100")
        self.assertEqual(self.ledger.active(), [])
        self.assertFalse(os.path.exists(paths.ledger_path()), "empty ledger removes its file")

    def test_idempotent_apply_does_not_rewrite(self) -> None:
        self.assertTrue(self.ledger.apply(act("m", self.scope, "cpu.weight", "10")))
        self.env.setf(self.scope, "cpu.weight", "10")
        mtime = os.stat(paths.ledger_path()).st_mtime_ns
        self.assertTrue(self.ledger.apply(act("m", self.scope, "cpu.weight", "10")))
        self.assertEqual(os.stat(paths.ledger_path()).st_mtime_ns, mtime)

    def test_owner_stack_restores_original_only_when_last_owner_leaves(self) -> None:
        self.assertTrue(self.ledger.apply(act("focus_boost", self.scope, "cpu.weight", "500")))
        self.assertTrue(self.ledger.apply(act("background_tamer", self.scope, "cpu.weight", "10")))
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "10")       # last writer wins
        self.assertEqual(self.ledger.holders(self.scope, "cpu.weight"), ["focus_boost", "background_tamer"])
        self.assertEqual(self.ledger.original(self.scope, "cpu.weight"), "100")
        self.assertEqual(self.ledger.revert_module("background_tamer"), 1)
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "500")      # next owner's value
        self.assertEqual(self.ledger.revert_module("focus_boost"), 1)
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100")      # original

    def test_revert_lower_owner_keeps_top_value(self) -> None:
        self.ledger.apply(act("a", self.scope, "cpu.weight", "500"))
        self.ledger.apply(act("b", self.scope, "cpu.weight", "10"))
        self.ledger.revert_module("a")
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "10")
        self.ledger.revert_module("b")
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100")

    def test_revert_all_multiple_files(self) -> None:
        other = self.env.mkcg(BG + "/x.scope")
        self.ledger.apply(act("thermal_guard", self.scope, "cpu.max", "300000 100000"))
        self.ledger.apply(act("memory_guard", other, "memory.high", str(512 * 1024 * 1024)))
        self.ledger.apply(act("memory_guard", other, "cgroup.freeze", "1"))
        self.assertEqual(self.ledger.revert_all(), 3)
        self.assertEqual(self.env.readf(self.scope, "cpu.max"), "max 100000")
        self.assertEqual(self.env.readf(other, "memory.high"), "max")
        self.assertEqual(self.env.readf(other, "cgroup.freeze"), "0")

    def test_crash_recovery_from_file(self) -> None:
        self.ledger.apply(act("background_tamer", self.scope, "cpu.weight", "10"))
        st = os.stat(paths.ledger_path())
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        # Simulate a crash: a brand-new Ledger reads the file and can revert.
        fresh = Ledger(paths.ledger_path())
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh.revert_all(), 1)
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100")

    def test_corrupt_or_foreign_ledger_file_is_ignored(self) -> None:
        os.makedirs(paths.runtime_dir(), exist_ok=True)
        with open(paths.ledger_path(), "w") as f:
            f.write("{not json")
        self.assertEqual(len(Ledger(paths.ledger_path())), 0)
        with open(paths.ledger_path(), "w") as f:
            json.dump({"entries": [{"target": self.scope, "file": "cgroup.procs", "original": "1", "stack": []},
                                   {"target": self.scope, "file": "cpu.weight", "original": "99999", "stack": []}]}, f)
        self.assertEqual(len(Ledger(paths.ledger_path())), 0, "non-allowlisted file / invalid original dropped")

    def test_refuses_outside_manageable_roots(self) -> None:
        for target in (SESSION, USER_REL, APP, BG, "/system.slice", "/"):
            self.assertFalse(self.ledger.apply(act("m", target, "cpu.weight", "10")), target)
        self.assertEqual(self.env.readf(SESSION, "cpu.weight"), "100")
        self.assertEqual(self.env.readf(APP, "cpu.weight"), "100")

    def test_refuses_dotdot_and_symlinks(self) -> None:
        self.assertFalse(self.ledger.apply(act("m", APP + "/../session.slice", "cpu.weight", "10")))
        self.assertFalse(self.ledger.apply(act("m", APP + "/run-p1.scope/../../session.slice", "cpu.weight", "10")))
        os.symlink(self.env.path(SESSION), self.env.path(APP + "/evil.scope"))
        self.assertFalse(self.ledger.apply(act("m", APP + "/evil.scope", "cpu.weight", "10")))
        self.assertEqual(self.env.readf(SESSION, "cpu.weight"), "100")
        # symlinked *file* inside a real scope
        d = self.env.mkcg(APP + "/f.scope")
        os.unlink(self.env.path(d, "cpu.weight"))
        os.symlink(self.env.path(SESSION, "cpu.weight"), self.env.path(d, "cpu.weight"))
        self.assertFalse(cgroupfs.write(d, "cpu.weight", "10"))
        self.assertEqual(self.env.readf(SESSION, "cpu.weight"), "100")

    def test_refuses_missing_target_and_bad_values_and_files(self) -> None:
        self.assertFalse(self.ledger.apply(act("m", APP + "/gone.scope", "cpu.weight", "10")))
        for file, value in (("cpu.weight", "0"), ("cpu.weight", "10001"), ("cpu.weight", "abc"),
                            ("cpu.weight", "10\n20"), ("cpu.idle", "2"), ("cpu.max", "10 100000"),
                            ("cpu.max", "max 0"), ("memory.high", "-1"), ("memory.high", "1G"),
                            ("cgroup.freeze", "yes"), ("cgroup.procs", "1"), ("memory.max", "1"),
                            ("cgroup.subtree_control", "+cpu"), ("../cpu.weight", "10")):
            self.assertFalse(self.ledger.apply(act("m", self.scope, file, value)), (file, value))
        self.assertEqual(len(self.ledger), 0)

    def test_prune_missing(self) -> None:
        gone = self.env.mkcg(APP + "/gone.scope")
        self.ledger.apply(act("m", gone, "cpu.weight", "10"))
        import shutil
        shutil.rmtree(self.env.path(gone))
        self.ledger.prune_missing()
        self.assertEqual(len(self.ledger), 0)

    def test_revert_of_vanished_cgroup_forgets_entry(self) -> None:
        gone = self.env.mkcg(APP + "/gone.scope")
        self.ledger.apply(act("m", gone, "cpu.weight", "10"))
        import shutil
        shutil.rmtree(self.env.path(gone))
        self.assertEqual(self.ledger.revert_module("m"), 1)
        self.assertEqual(len(self.ledger), 0)

    def test_apply_never_raises(self) -> None:
        bad = Action(module="m", target=None, file="cpu.weight", old="", new="10", reason="", ts=0)  # type: ignore[arg-type]
        self.assertFalse(self.ledger.apply(bad))


class CgroupfsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_paths_and_listing(self) -> None:
        s1 = self.env.mkcg(APP + "/a.scope", procs=[11, 12])
        self.env.mkcg(APP + "/a.scope/sub", procs=[13])
        self.assertIn(s1, cgroupfs.list_cgroups(APP))
        self.assertEqual(sorted(cgroupfs.pids(s1)), [11, 12, 13])
        self.assertEqual(cgroupfs.pids(s1, recursive=False), [11, 12])
        self.assertTrue(cgroupfs.is_under(s1, APP))
        self.assertFalse(cgroupfs.is_under(APP + "x/a", APP))
        self.assertTrue(cgroupfs.is_manageable(s1))
        self.assertFalse(cgroupfs.is_manageable(APP))
        self.assertIsNone(cgroupfs.normalize("/a/../b"))
        self.assertIsNone(cgroupfs.read(APP + "/..", "cpu.weight"))

    def test_symlinked_dirs_not_listed(self) -> None:
        os.symlink(self.env.path(SESSION), self.env.path(APP + "/link"))
        self.assertNotIn(APP + "/link", cgroupfs.list_cgroups(APP))

    def test_parse_psi_and_usage(self) -> None:
        psi = cgroupfs.parse_psi("some avg10=1.50 avg60=0.20 avg300=0.00 total=123\n"
                                 "full avg10=0.10 avg60=0.00 avg300=0.00 total=5\n")
        self.assertEqual(psi["some"]["avg10"], 1.5)
        self.assertEqual(psi["full"]["total"], 5.0)
        s = self.env.mkcg(APP + "/b.scope", cpu__stat="usage_usec 4242\nuser_usec 1\n")
        self.assertEqual(cgroupfs.read_cpu_usage_usec(s), 4242)

    def test_cgroup_of(self) -> None:
        os.makedirs(os.path.join(self.env.proc, "77"))
        with open(os.path.join(self.env.proc, "77", "cgroup"), "w") as f:
            f.write("0::" + APP + "/x.scope\n")
        self.assertEqual(cgroupfs.cgroup_of(77), APP + "/x.scope")
        self.assertEqual(cgroupfs.cgroup_of(78), "")

    def test_isolate_pids_uses_systemd_and_validates(self) -> None:
        calls = []

        def fake_start(name, pids, slice_, desc, cpu_weight=None):
            calls.append((name, pids, slice_, desc, cpu_weight))
            return True
        rel = cgroupfs.isolate_pids([300, 301, 1, 0], "gradle\x1b[31m build", _start=fake_start)
        self.assertTrue(rel.startswith(BG + "/conductor-isolated-300-"))
        name, pids, slice_, desc, weight = calls[0]
        self.assertEqual(pids, [300, 301])
        self.assertEqual(slice_, "background.slice")
        self.assertEqual(weight, 100)   # makes systemd delegate cpu to the new scope
        self.assertNotIn("\x1b", desc)
        self.assertIsNone(cgroupfs.isolate_pids([1], "x", _start=fake_start))

    def test_isolate_pids_custom_slice_nests_under_app_slice(self) -> None:
        calls = []

        def fake_start(name, pids, slice_, desc, cpu_weight=None):
            calls.append(slice_)
            return True
        rel = cgroupfs.isolate_pids([300], "x", slice="app-conductor.slice", _start=fake_start)
        self.assertTrue(rel.startswith(APP + "/app-conductor.slice/conductor-isolated-300-"), rel)
        self.assertEqual(calls, ["app-conductor.slice"])
        # a slice outside the manageable roots (or a malformed name) is refused
        self.assertIsNone(cgroupfs.isolate_pids([300], "x", slice="session.slice", _start=fake_start))
        self.assertIsNone(cgroupfs.isolate_pids([300], "x", slice="../x.slice", _start=fake_start))
        self.assertEqual(len(calls), 1)

    def test_release_drops_only_one_modules_hold(self) -> None:
        led = Ledger(paths.ledger_path())
        t = self.env.mkcg(APP + "/a.scope")
        self.assertTrue(led.apply(act("focus_boost", t, "cpu.weight", "500")))
        self.assertTrue(led.apply(act("background_tamer", t, "cpu.weight", "10")))
        self.assertEqual(led.release(t, "cpu.weight", "background_tamer"), 1)
        self.assertEqual(led.holders(t, "cpu.weight"), ["focus_boost"])
        self.assertEqual(self.env.readf(t, "cpu.weight"), "500")
        self.assertEqual(led.release(t, "cpu.weight", "nobody"), 0)
        self.assertEqual(led.release(t, "cpu.weight", "focus_boost"), 1)
        self.assertEqual(self.env.readf(t, "cpu.weight"), "100")
        self.assertEqual(len(led), 0)
        self.assertEqual(led.release("/../etc", "cpu.weight", "x"), 0)


if __name__ == "__main__":
    unittest.main()
