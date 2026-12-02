"""Real-machine integration test for background_tamer isolation (final audit H1/H2).

Starts its OWN transient scope (zz-conductor-itest-*.scope in app.slice) holding a fake
terminal (a python process named "foot") whose bash child runs a CPU hog. The tamer sees
a snapshot of ONLY these processes, so nothing else on the machine can be touched. It
checks the real systemd isolation, the ledger record, the demotion, and that the hog is
moved back to its original scope (calm, and crash recovery via ledger.json), after
which systemd collects the empty isolated scope.

Skipped without a systemd user session with a delegated app.slice (CI, containers).
Set CONDUCTOR_SKIP_INTEGRATION=1 to skip it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from conductor import paths
from conductor.controllers._common import index_for
from conductor.controllers.background_tamer import BackgroundTamer
from conductor.core.ledger import Ledger
from conductor.model import ProcInfo
from conductor.tools import cgroupfs, procfs
from test_govern_support import FakeCtx, FakeHypr, config, snapshot

TERM = r"""
import os, subprocess, sys, time
with open("/proc/self/comm", "w") as f:
    f.write("foot")
hog = "import os\nos.nice(19)\nwhile True: pass\n"
p = subprocess.Popen(["bash", "-c", 'python3 -I -c "$1"; true', "bash", hog])
print(p.pid, flush=True)
time.sleep(600)
"""


def _usable() -> str | None:
    if os.environ.get("CONDUCTOR_SKIP_INTEGRATION"):
        return "CONDUCTOR_SKIP_INTEGRATION set"
    for tool in ("systemd-run", "systemctl", "busctl", "bash"):
        if shutil.which(tool) is None:
            return f"{tool} not found"
    for var in ("CONDUCTOR_CGROUP_ROOT", "CONDUCTOR_PROC_ROOT"):
        if os.environ.get(var):
            return f"{var} is set"
    app = os.path.join(paths.cgroup_root(), paths.manageable_roots_rel()[0].lstrip("/"))
    if not os.access(os.path.join(app, "cgroup.procs"), os.W_OK):
        return "app.slice is not delegated to this user"
    return None


def _pid_info(pid: int, cpu: float) -> ProcInfo | None:
    st = procfs.read_stat(pid)
    if st is None:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        argv = []
    cg = cgroupfs.cgroup_of(pid)
    unit = cg.rsplit("/", 1)[-1]
    return ProcInfo(pid=pid, ppid=st.ppid, comm=st.comm.decode(errors="replace"), cmdline=argv,
                    cpu_pct=cpu, rss_kb=st.rss_kb, cgroup=cg,
                    unit=unit if unit.endswith((".scope", ".service")) else "", label="",
                    starttime=st.starttime)


@unittest.skipIf(_usable() is not None, _usable() or "")
class RealIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="conductor-itest-")
        self._env = os.environ.get("CONDUCTOR_RUNTIME_DIR")
        os.environ["CONDUCTOR_RUNTIME_DIR"] = self.tmp
        self.unit = f"zz-conductor-itest-{os.getpid()}-{uuid.uuid4().hex[:6]}.scope"
        self.term = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={self.unit}",
             "--slice=app.slice", sys.executable, "-I", "-c", TERM],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._cleanup)
        self.bash = int(self.term.stdout.readline().strip())
        self.hog = None
        for _ in range(50):
            kids = self._children(self.bash)
            if kids:
                self.hog = kids[0]
                break
            time.sleep(0.1)
        self.assertIsNotNone(self.hog, "the hog did not start")
        self.scope_cg = cgroupfs.cgroup_of(self.term.pid)
        self.assertTrue(self.scope_cg.endswith("/app.slice/" + self.unit), self.scope_cg)
        self.cfg = config(background_tamer={"cpu_threshold": 50.0, "sustain_s": 2, "calm_s": 2})
        self.ledger = Ledger(paths.ledger_path())
        self.ctx = FakeCtx(self.cfg, self.ledger)
        self.ctx.hypr = FakeHypr({self.term.pid}, self.term.pid)   # the "terminal" window, focused
        self.ticks: dict[int, int] = {}
        self.isolated: list[str] = []

    @staticmethod
    def _children(pid: int) -> list[int]:
        try:
            with open(f"/proc/{pid}/task/{pid}/children") as f:
                return [int(x) for x in f.read().split()]
        except OSError:
            return []

    def _cleanup(self) -> None:
        # Only our own processes and units: the hog, our scope, any scope we isolated into.
        for pid in (self.hog, self.bash):
            if pid:
                try:
                    os.kill(pid, signal.SIGCONT)
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        subprocess.run(["systemctl", "--user", "stop", self.unit], capture_output=True)
        for scope in self.isolated:
            name = scope.rsplit("/", 1)[-1]
            if cgroupfs.exists(scope):
                subprocess.run(["systemctl", "--user", "stop", name], capture_output=True)
        try:
            self.term.kill()
        except OSError:
            pass
        self.term.wait(timeout=10)
        if self.term.stdout is not None:
            self.term.stdout.close()
        if self._env is None:
            os.environ.pop("CONDUCTOR_RUNTIME_DIR", None)
        else:
            os.environ["CONDUCTOR_RUNTIME_DIR"] = self._env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def snap(self):
        """Snapshot of our three processes only; CPU% from real /proc tick deltas."""
        hz = os.sysconf("SC_CLK_TCK")
        now = time.time()
        procs = []
        for pid in (self.term.pid, self.bash, self.hog):
            st = procfs.read_stat(pid)
            if st is None:
                continue
            prev = self.ticks.get(pid)
            self.ticks[pid] = st.ticks
            cpu = 0.0 if prev is None else (st.ticks - prev) * 100.0 / hz / max(0.1, now - self.last)
            info = _pid_info(pid, cpu)
            if info is not None:
                procs.append(info)
        self.last = now
        s = snapshot(procs, now, focused=self.term.pid, windows={self.term.pid})
        s.interval = 1.0
        self.ctx.t = now
        self.ctx.last_snapshot = s
        self.ctx.protector.refresh(s.procs)
        return s

    def isolate_once(self, f: BackgroundTamer) -> str:
        self.last = time.time()
        self.snap()
        for _ in range(8):
            time.sleep(1.0)
            f.tick(self.snap())
            if self.ledger.moves():
                break
        moves = self.ledger.moves("background_tamer")
        self.assertEqual(len(moves), 1, "the hog was not isolated")
        scope = moves[0]["scope"]
        self.isolated.append(scope)
        for _ in range(50):          # StartTransientUnit is asynchronous: wait for the job
            if cgroupfs.cgroup_of(self.hog) == scope:
                break
            time.sleep(0.1)
        for _ in range(4):           # the demotion lands on the next ticks once the scope exists
            if not f._pending:
                break
            time.sleep(1.0)
            f.tick(self.snap())
        self.assertTrue(scope.startswith(paths.manageable_roots_rel()[0] + "/app-conductor.slice/conductor-isolated-"))
        self.assertEqual(cgroupfs.cgroup_of(self.hog), scope)
        self.assertEqual(moves[0]["pids"][0][:2], [self.hog, procfs.read_stat(self.hog).starttime])
        self.assertEqual(moves[0]["pids"][0][2], self.scope_cg)
        # the fake terminal and its shell were never moved
        self.assertEqual(cgroupfs.cgroup_of(self.term.pid), self.scope_cg)
        self.assertEqual(cgroupfs.cgroup_of(self.bash), self.scope_cg)
        target = scope if cgroupfs.read(scope, "cpu.weight") is not None else scope.rsplit("/", 1)[0]
        self.assertEqual(cgroupfs.read(target, "cpu.weight"), "10")
        self.note(f"terminal pid {self.term.pid} comm={_pid_info(self.term.pid, 0).comm} bash {self.bash} hog {self.hog}")
        self.note(f"hog moved: {self.scope_cg} -> {cgroupfs.cgroup_of(self.hog)}")
        self.note(f"terminal+bash stay in: {cgroupfs.cgroup_of(self.term.pid)} / {cgroupfs.cgroup_of(self.bash)}")
        self.note(f"{target}/cpu.weight = {cgroupfs.read(target, 'cpu.weight')}")
        self.note(f"ledger moves: {self.ledger.moves()}")
        return scope

    @staticmethod
    def note(msg: str) -> None:
        """Evidence lines on stderr when CONDUCTOR_ITEST_LOG is set."""
        if os.environ.get("CONDUCTOR_ITEST_LOG"):
            sys.stderr.write(f"[itest {time.strftime('%H:%M:%S')}] {msg}\n")

    def wait_gone(self, scope: str) -> None:
        for _ in range(50):
            if not cgroupfs.exists(scope):
                self.note(f"isolated scope collected by systemd: {scope}")
                return
            time.sleep(0.1)
        self.fail(f"{scope} was not collected by systemd")

    def test_isolate_then_move_back_on_calm_and_crash_recovery(self) -> None:
        f = BackgroundTamer(self.ctx)
        f.start()
        scope = self.isolate_once(f)
        # 1. Calm: pause the hog (it stays alive); after calm_s it goes back.
        os.kill(self.hog, signal.SIGSTOP)
        for _ in range(6):
            time.sleep(1.0)
            f.tick(self.snap())
            if not self.ledger.moves():
                break
        self.assertEqual(self.ledger.moves(), [])
        self.assertEqual(cgroupfs.cgroup_of(self.hog), self.scope_cg)
        self.note(f"calm: hog back in {cgroupfs.cgroup_of(self.hog)}")
        self.wait_gone(scope)
        # 2. Crash recovery: isolate again, drop the daemon state, a new Ledger reverts.
        os.kill(self.hog, signal.SIGCONT)
        self.ticks.clear()
        f2 = BackgroundTamer(self.ctx)
        f2.start()
        scope2 = self.isolate_once(f2)
        recovered = Ledger(paths.ledger_path())
        self.assertGreaterEqual(len(recovered), 2)       # the cpu.weight hold + the move
        self.note(f"crash recovery: new Ledger loaded {len(recovered)} record(s) from ledger.json")
        recovered.revert_all()
        self.assertEqual(cgroupfs.cgroup_of(self.hog), self.scope_cg)
        self.note(f"crash recovery: hog back in {cgroupfs.cgroup_of(self.hog)}")
        self.wait_gone(scope2)
        self.assertFalse(os.path.exists(paths.ledger_path()))


    def test_stop_right_after_isolation_moves_back(self) -> None:
        """R1: stop (feature stop + revert_all, as Daemon._shutdown does) in the same
        breath as the isolating tick, with a prune in between: the hog must be back in
        its origin scope and the isolated scope collected."""
        f = BackgroundTamer(self.ctx)
        f.start()
        self.last = time.time()
        self.snap()
        for _ in range(8):
            time.sleep(1.0)
            f.tick(self.snap())
            if self.ledger.moves():
                break
        moves = self.ledger.moves("background_tamer")
        self.assertEqual(len(moves), 1, "the hog was not isolated")
        scope = moves[0]["scope"]
        self.isolated.append(scope)
        self.ledger.prune_missing()
        self.assertEqual(len(self.ledger.moves()), 1, "prune dropped a fresh move record")
        f.stop()
        self.ledger.revert_all()
        self.assertEqual(cgroupfs.cgroup_of(self.hog), self.scope_cg)
        self.note(f"stop right after isolation: hog back in {cgroupfs.cgroup_of(self.hog)}")
        self.wait_gone(scope)
        self.assertFalse(os.path.exists(paths.ledger_path()))


if __name__ == "__main__":
    unittest.main()
