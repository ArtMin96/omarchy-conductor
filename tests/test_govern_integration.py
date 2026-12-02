"""Real-system integration: our OWN transient scope only (systemd-run --user --scope).

Applies and reverts cpu.weight / memory.high / cgroup.freeze on that scope through the
real Ledger and controllers, then stops the scope. Skipped outside a systemd user session.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from conductor import paths
from conductor.controllers.background_tamer import ISOLATE_SLICE, BackgroundTamer
from conductor.controllers.memory_guard import MemoryGuard
from conductor.core.ledger import Ledger
from conductor.model import Action
from conductor.tools import cgroupfs
from test_govern_support import GB, MB, FakeCtx, config, proc, snapshot, system


def _usable() -> bool:
    if os.environ.get("CONDUCTOR_CGROUP_ROOT") or not shutil.which("systemd-run"):
        return False
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    app = os.path.join(paths.user_root(), "app.slice")
    return os.path.exists(os.path.join(rt, "systemd", "private")) and os.path.isdir(app)


@unittest.skipUnless(_usable(), "needs a systemd user session with cgroup delegation")
class TestOwnScope(unittest.TestCase):
    SLICE: str | None = None

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="conductor-int-")
        self._old_rt = os.environ.get("CONDUCTOR_RUNTIME_DIR")
        os.environ["CONDUCTOR_RUNTIME_DIR"] = self.tmp
        self.unit = f"conductor-test-{secrets.token_hex(4)}"
        self.slice_existed = bool(self.SLICE) and os.path.isdir(
            os.path.join(paths.user_root(), "app.slice", self.SLICE or "-"))
        slice_arg = [f"--slice={self.SLICE}"] if self.SLICE else []
        self.proc = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--quiet", *slice_arg, f"--unit={self.unit}",
             "--", "sleep", "120"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.scope = ""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            cg = cgroupfs.cgroup_of(self.proc.pid)
            if cg.endswith(f"/{self.unit}.scope"):
                self.scope = cg
                break
            time.sleep(0.05)
        if not self.scope:
            self._cleanup()
            self.skipTest("transient scope did not appear")

    def _cleanup(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        units = [f"{self.unit}.scope"]
        if self.SLICE and not self.slice_existed:
            units.append(self.SLICE)          # only a slice this test created
        for unit in units:
            subprocess.run(["systemctl", "--user", "stop", unit], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)

    def tearDown(self) -> None:
        self._cleanup()
        if self._old_rt is None:
            os.environ.pop("CONDUCTOR_RUNTIME_DIR", None)
        else:
            os.environ["CONDUCTOR_RUNTIME_DIR"] = self._old_rt
        shutil.rmtree(self.tmp, ignore_errors=True)
        if self.scope:
            end = time.monotonic() + 5
            while cgroupfs.exists(self.scope) and time.monotonic() < end:
                time.sleep(0.05)
            self.assertFalse(cgroupfs.exists(self.scope), "test scope was not cleaned up")

    def test_ledger_apply_revert_on_own_scope(self) -> None:
        self.assertTrue(cgroupfs.is_manageable(self.scope))
        ledger = Ledger(paths.ledger_path())
        w0, h0 = cgroupfs.read(self.scope, "cpu.weight"), cgroupfs.read(self.scope, "memory.high")
        mk = lambda f, v: Action(module="test", target=self.scope, file=f, old="", new=v,  # noqa: E731
                                 reason="integration test", ts=time.time())
        self.assertTrue(ledger.apply(mk("cpu.weight", "10")))
        self.assertTrue(ledger.apply(mk("memory.high", str(512 * MB))))
        self.assertEqual(cgroupfs.read(self.scope, "cpu.weight"), "10")
        self.assertEqual(cgroupfs.read(self.scope, "memory.high"), str(512 * MB))
        self.assertEqual(ledger.revert_module("test"), 2)
        self.assertEqual(cgroupfs.read(self.scope, "cpu.weight"), w0)
        self.assertEqual(cgroupfs.read(self.scope, "memory.high"), h0)
        # never outside the manageable roots
        self.assertFalse(ledger.apply(Action("test", paths.manageable_roots_rel()[0], "cpu.weight",
                                             "", "10", "x", time.time())))
        self.assertFalse(ledger.apply(Action("test", "/system.slice", "cpu.weight", "", "10", "x", time.time())))

    def test_controllers_on_own_scope(self) -> None:
        cfg = config(background_tamer={"sustain_s": 0}, memory_guard={"sustain_s": 0, "freeze_enabled": True})
        ledger = Ledger(paths.ledger_path())
        ctx = FakeCtx(cfg, ledger)
        hog = [proc(self.proc.pid, 1, "sleep", self.scope, cpu=300.0, rss_mb=1024)]
        s = snapshot(hog, time.time(), system(psi_mem_some10=50.0), mem={self.scope: GB})
        ctx.protector.refresh(s.procs)
        ctx.last_snapshot = s
        ctx.t = s.ts
        tamer, mem = BackgroundTamer(ctx), MemoryGuard(ctx)
        with mock.patch.object(cgroupfs, "isolate_pids") as iso:
            tamer.tick(s)
            iso.assert_not_called()
        mem.tick(s)
        try:
            self.assertEqual(cgroupfs.read(self.scope, "cpu.weight"), "10")
            self.assertEqual(cgroupfs.read(self.scope, "memory.high"), str(int(GB * 0.85) // 4096 * 4096))
            self.assertEqual(cgroupfs.read(self.scope, "cgroup.freeze"), "1")
        finally:
            mem.stop()
            tamer.stop()
        self.assertEqual(cgroupfs.read(self.scope, "cgroup.freeze"), "0")
        self.assertEqual(cgroupfs.read(self.scope, "memory.high"), "max")
        self.assertEqual(cgroupfs.read(self.scope, "cpu.weight"), "100")
        self.assertEqual(len(ledger), 0)



class TestIsolationSlice(TestOwnScope):
    """A scope in app.slice/app-conductor.slice (where isolate_from_windowed puts builds)
    can be demoted: on the scope if it exposes cpu.weight, otherwise on the slice."""

    SLICE = ISOLATE_SLICE

    def test_controllers_on_own_scope(self) -> None:   # covered by the parent class
        pass

    def test_ledger_apply_revert_on_own_scope(self) -> None:
        pass

    def test_demote_isolated_scope(self) -> None:
        self.assertIn(f"/app.slice/{ISOLATE_SLICE}/", self.scope)
        target = BackgroundTamer.demote_target(self.scope, "cpu.weight")
        self.assertIsNotNone(target)
        ledger = Ledger(paths.ledger_path())
        w0 = cgroupfs.read(target, "cpu.weight")
        self.assertTrue(ledger.apply(Action("background_tamer", target, "cpu.weight", "", "10",
                                            "integration test", time.time())))
        self.assertEqual(cgroupfs.read(target, "cpu.weight"), "10")
        self.assertEqual(ledger.revert_module("background_tamer"), 1)
        self.assertEqual(cgroupfs.read(target, "cpu.weight"), w0)


if __name__ == "__main__":
    unittest.main()
