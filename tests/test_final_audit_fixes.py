"""Regression tests for the final audit's medium and low findings (M1-M3, L1-L4)."""

from __future__ import annotations

import math
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from conductor import cli
from conductor.core import ipc
from conductor.core import registry as registry_mod
from conductor.core.daemon import Daemon, _num_arg
from conductor.core.ledger import Ledger
from conductor.core.protect import Protector
from conductor.model import Action
from conductor.observe import details as detailsmod
from conductor.tools import gpu, procfs
from test_core_support import APP, FakeEnv
from test_govern_support import proc, snapshot, system
from test_observe_details import FixtureTree, fdinfo
from test_plugin_details import js
from test_plugin_model import NODE

PLUGIN = Path(__file__).resolve().parent.parent / "plugin" / "artmins96.conductor"


# ---------------------------------------------------------------- M1: one stream per view
@unittest.skipUnless(NODE, "node not available")
class DetailStreamJsTest(unittest.TestCase):
    def test_stream_argv_validates_kind(self) -> None:
        self.assertEqual(js("streamArgv('/bin/conductor', 'cpu')"), ["/bin/conductor", "details", "cpu", "--stream"])
        for bad in ("disk", "--help", "cpu; rm -rf /", ""):
            self.assertIsNone(js("streamArgv('/bin/conductor', __args[0])", bad))
        self.assertIsNone(js("streamArgv('', 'cpu')"))

    def test_error_lines(self) -> None:
        self.assertTrue(js("isError(__args[0])", '{"ok":false,"data":null,"error":"daemon down"}'))
        for line in ('{"ok":true,"data":{"kind":"cpu"}}', "garbage", "", "x" * 300000):
            self.assertFalse(js("isError(__args[0])", line))


class DetailFeedQmlTest(unittest.TestCase):
    def test_one_long_lived_stream_not_a_polling_timer(self) -> None:
        src = (PLUGIN / "DetailFeed.qml").read_text()
        self.assertIn("Details.streamArgv(", src)
        self.assertIn("SplitParser", src)
        self.assertNotIn("StdioCollector", src)
        self.assertNotIn("Details.argv(", src)
        self.assertIsNone(re.search(r"repeat:\s*true", src), "no repeating timer")
        self.assertIn("proc.running = false", src)        # stopped when the view closes
        # Handlers must not read the `polling` binding: in a requestChanged handler it
        # can still hold the old value (the stream then never started on first open).
        body = src.split("readonly property bool polling", 1)[1].split("\n", 1)[1]
        code = "\n".join(line.split("//", 1)[0] for line in body.splitlines())
        self.assertNotRegex(code, r"\bpolling\b")

    def test_cli_parses_stream(self) -> None:
        a = cli.build_parser().parse_args(["details", "gpu", "--stream", "--interval", "2"])
        self.assertEqual((a.kind, a.stream, a.interval), ("gpu", True, 2.0))

    def test_interval_rejects_non_finite_zero_negative_and_huge(self) -> None:
        # 1e999 used to reach time.sleep() and crash with OverflowError (exit 1).
        for bad in ("1e999", "inf", "nan", "NaN", "-5", "0", "3601", "abc"):
            for cmd in (["details", "cpu", "--stream", "--interval", bad], ["watch", "--interval", bad]):
                with self.subTest(cmd=cmd), mock.patch("sys.stderr"), \
                        self.assertRaises(SystemExit) as cm:
                    cli.build_parser().parse_args(cmd)
                self.assertEqual(cm.exception.code, 2)
        for good, want in (("0.1", 0.1), ("3600", 3600.0), ("1.5", 1.5)):
            a = cli.build_parser().parse_args(["details", "cpu", "--stream", "--interval", good])
            self.assertEqual(a.interval, want)

    def test_stream_writes_lines_and_survives_a_down_daemon(self) -> None:
        answers = [{"ok": True, "data": {"kind": "cpu"}}, ipc.IPCError("daemon is not running"),
                   {"ok": True, "data": {"kind": "cpu", "x": 1}}]
        out: list[str] = []

        def fake_request(cmd, args, timeout=3.0):
            self.assertEqual((cmd, args), ("details", {"kind": "cpu"}))
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a

        def fake_sleep(_s):
            if not answers:
                raise BrokenPipeError

        with mock.patch.object(ipc, "request", side_effect=fake_request), \
                mock.patch.object(cli.time, "sleep", side_effect=fake_sleep), \
                mock.patch.object(cli.sys.stdout, "write", side_effect=out.append), \
                mock.patch.object(cli.sys.stdout, "flush"), \
                mock.patch.object(cli, "_silence_stdout"), \
                mock.patch.object(cli.signal, "signal"):
            self.assertEqual(cli._details_stream("cpu", 1.5), 0)
        self.assertEqual(len(out), 3)
        self.assertIn('"ok":false', out[1])
        self.assertTrue(all(line.endswith("\n") for line in out))


# ---------------------------------------------------------------- M2: incremental DRM scan
class IncrementalDrmScanTest(FixtureTree):
    def setUp(self) -> None:
        super().setUp()
        self.t = [1000.0]
        self.d = detailsmod.Details(clock=lambda: self.t[0])

    def advance(self, s: float) -> None:
        self.t[0] += s

    def test_known_pids_are_not_rescanned_until_the_full_rescan(self) -> None:
        calls: list[int] = []
        real = gpu.drm_fds

        def spy(pid):
            calls.append(pid)
            return real(pid)

        with mock.patch.object(gpu, "drm_fds", side_effect=spy):
            self.d.compute("gpu")
            first = sorted(calls)
            self.assertTrue(first)
            calls.clear()
            self.advance(detailsmod.FD_RESCAN_S + 1)
            self.d.compute("gpu")
            self.assertEqual(calls, [])                   # nothing new: no fd walk at all
            os.makedirs(self.proc / "40" / "fd", exist_ok=True)
            os.symlink("/dev/dri/renderD128", self.proc / "40" / "fd" / "5")
            self.write("proc/40/fdinfo/5", fdinfo(11, 0))
            self.advance(detailsmod.FD_RESCAN_S + 1)
            out = self.d.compute("gpu")
            self.assertEqual(calls, [40])                 # only the new pid
            self.assertEqual(out["clients"], 4)
            calls.clear()
            # pid 20 reused by another process (a different starttime): walked again
            self.write("proc/20/stat", "20 (other) S 1 " + " ".join(["0"] * 17) + " 4242 0 100 " + " ".join(["0"] * 28) + "\n")
            self.advance(detailsmod.FD_RESCAN_S + 1)
            self.d.compute("gpu")
            self.assertEqual(calls, [20])
            full_at = None
            while self.t[0] < 1000 + detailsmod.FD_FULL_RESCAN_S + 20:
                calls.clear()
                self.advance(detailsmod.FD_RESCAN_S + 1)  # < STALE_S: the kind stays warm
                self.d.compute("gpu")
                if calls:
                    self.assertEqual(sorted(calls), sorted(first + [40]))   # a full rescan
                    self.assertIsNone(full_at)
                    full_at = self.t[0]
            self.assertIsNotNone(full_at)
            self.assertGreaterEqual(full_at - 1000, detailsmod.FD_FULL_RESCAN_S)


# ---------------------------------------------------------------- M3: per-tick costs
class ProtectorMemoTest(unittest.TestCase):
    def test_is_protected_is_memoized_per_refresh(self) -> None:
        p = Protector({"protect": {"comms": ["qs"], "units": [], "cgroup_globs": []}})
        app = "/user.slice/user-1000.slice/user@1000.service/app.slice"
        procs = [proc(1, 0, "qs", app + "/a.scope"), proc(2, 0, "x", app + "/b.scope")]
        p.refresh(procs)
        with mock.patch.object(p, "_is_protected", wraps=p._is_protected) as inner:
            for _ in range(5):
                self.assertTrue(p.is_protected(app + "/a.scope", procs))
                self.assertFalse(p.is_protected(app + "/b.scope"))
            self.assertEqual(inner.call_count, 2)
            procs2 = [proc(2, 0, "qs", app + "/b.scope")]
            p.refresh(procs2)                               # a new tick forgets the memo
            self.assertTrue(p.is_protected(app + "/b.scope", procs2))
            p.configure({"protect": {"comms": [], "units": [], "cgroup_globs": ["*"]}})
            self.assertTrue(p.is_protected(app + "/c.scope"))


class DaemonCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.patch = mock.patch.object(registry_mod, "load_class",
                                       side_effect=lambda n: (_ for _ in ()).throw(ImportError(n)))
        self.patch.start()
        self.d = Daemon(use_hyprland=False)

    def tearDown(self) -> None:
        self.patch.stop()
        self.env.cleanup()


class BusyIntervalTest(DaemonCase):
    def test_io_pressure_alone_is_not_busy(self) -> None:
        self.d.registry.wants_fast = mock.Mock(return_value=False)
        self.d.ctx.last_snapshot = snapshot([], 1000, system(cpu_pct=10.0, psi_io_some10=4.9))
        self.assertEqual(self.d._interval(), 5.0)
        self.d.ctx.last_snapshot = snapshot([], 1000, system(cpu_pct=10.0, psi_io_some10=40.0))
        self.assertEqual(self.d._interval(), 5.0)
        self.d.ctx.last_snapshot = snapshot([], 1000, system(cpu_pct=10.0, psi_mem_some10=6.0))
        self.assertEqual(self.d._interval(), 2.0)


# ---------------------------------------------------------------- L1: non-finite numbers
class NonFiniteTest(DaemonCase):
    def test_num_arg_rejects_nan_and_infinity(self) -> None:
        for bad in (math.inf, -math.inf, math.nan):
            with self.assertRaises(ValueError):
                _num_arg({"x": bad}, "x", None)
        self.assertEqual(_num_arg({"x": 3}, "x", None), 3.0)

    def test_commands_reject_them(self) -> None:
        with self.assertRaises(ValueError):
            self.d.dispatch("top", {"limit": math.inf})
        with self.assertRaises(ValueError):
            self.d.dispatch("history", {"at": math.nan})

    def test_encode_is_strict_json(self) -> None:
        line = ipc.encode({"ok": True, "data": {"a": math.nan, "b": [math.inf, 1.5]}})
        self.assertNotIn(b"NaN", line)
        self.assertNotIn(b"Infinity", line)
        self.assertIn(b'"a":null', line)
        self.assertIn(b"[null,1.5]", line)


# ---------------------------------------------------------------- L2: conductor reload
class ReloadTest(DaemonCase):
    def test_reload_command_exists(self) -> None:
        self.assertEqual(cli.build_parser().parse_args(["reload"]).cmd, "reload")
        out = self.d.dispatch("reload", {})
        self.assertTrue(out["reloaded"])


# ---------------------------------------------------------------- L3: revert selectors
class RevertSelectorTest(DaemonCase):
    def test_bad_target_never_reverts_everything(self) -> None:
        scope = self.env.mkcg(APP + "/run-p1.scope")
        self.assertTrue(self.d.ledger.apply(Action("background_tamer", scope, "cpu.weight", "", "10", "t", 0.0)))
        for args in ({"target": 5}, {"target": None}, {"target": ""}, {"target": "  "},
                     {"module": 3}, {"module": ""}, {"target": scope, "file": 7}):
            with self.assertRaises(ValueError, msg=args):
                self.d.dispatch("revert", args)
            self.assertEqual(self.env.readf(scope, "cpu.weight"), "10", args)
        self.assertEqual(self.d.dispatch("revert", {"target": scope})["reverted"], 1)
        self.assertEqual(self.env.readf(scope, "cpu.weight"), "100")


# ---------------------------------------------------------------- L4: tty_atime
class TtyAtimeTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self.root = tempfile.mkdtemp(prefix="conductor-tty-")
        self._old = os.environ.get("CONDUCTOR_PROC_ROOT")
        os.environ["CONDUCTOR_PROC_ROOT"] = self.root

    def tearDown(self) -> None:
        import shutil
        if self._old is None:
            os.environ.pop("CONDUCTOR_PROC_ROOT", None)
        else:
            os.environ["CONDUCTOR_PROC_ROOT"] = self._old
        shutil.rmtree(self.root, ignore_errors=True)

    def link(self, pid: int, target: str) -> None:
        os.makedirs(os.path.join(self.root, str(pid), "fd"), exist_ok=True)
        os.symlink(target, os.path.join(self.root, str(pid), "fd", "0"))

    def test_stats_the_open_file_never_a_path_in_our_namespace(self) -> None:
        self.link(1, "/dev/null")
        self.assertIsNone(procfs.tty_atime(1))
        with mock.patch.object(procfs.os, "readlink", side_effect=AssertionError("no path round-trip")):
            self.assertIsNone(procfs.tty_atime(1))
            self.assertIsNone(procfs.tty_atime(2))          # no such pid
            pts = sorted(n for n in os.listdir("/dev/pts") if n.isdigit()) if os.path.isdir("/dev/pts") else []
            if pts:
                self.link(3, "/dev/pts/" + pts[0])
                self.assertIsInstance(procfs.tty_atime(3), float)
        regular = os.path.join(self.root, "pts-lookalike")
        with open(regular, "w"):
            pass
        self.link(4, regular)                               # not a character device
        self.assertIsNone(procfs.tty_atime(4))


if __name__ == "__main__":
    unittest.main()
