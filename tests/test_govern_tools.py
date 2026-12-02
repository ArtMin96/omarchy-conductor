"""tools.power / tools.scx / tools.journal / tools._exec (subprocess always mocked
except harmless /usr/bin/true, sleep and a missing binary)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from conductor.tools import _exec, journal, power, scx


def ok(stdout: str = "", rc: int = 0) -> _exec.RunResult:
    return _exec.RunResult(rc, stdout, "")


class TestExec(unittest.TestCase):
    def test_run_real_and_missing_and_timeout(self) -> None:
        self.assertEqual(_exec.run(["true"]).returncode, 0)
        self.assertIsNone(_exec.run(["definitely-not-a-binary-xyz"]))
        t0 = time.monotonic()
        self.assertIsNone(_exec.run(["sleep", "5"], timeout=0.2))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIsNone(_exec.run([]))
        self.assertIsNone(_exec.run(["echo", 1]))  # type: ignore[list-item]

    def test_prefers_system_dirs(self) -> None:
        self.assertTrue(_exec.which("true").startswith(("/usr/bin/", "/bin/")))


class TestPower(unittest.TestCase):
    def setUp(self) -> None:
        power.invalidate()
        self._tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self._tmp.name, "state.ini")   # absent unless a test writes it
        patcher = mock.patch.dict(os.environ, {"CONDUCTOR_PPD_STATE": self.state})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_state_file_is_read_without_subprocess(self) -> None:
        with open(self.state, "w") as f:
            f.write("[State]\nbattery_aware=true\nCpuDriver=intel_pstate\nProfile=performance\n\n"
                    "[Actions]\nProfile=balanced\n")
        with mock.patch.object(_exec, "run") as run:
            self.assertEqual(power.get(), "performance")
            run.assert_not_called()

    def test_state_file_garbage_falls_back_to_powerprofilesctl(self) -> None:
        with open(self.state, "w") as f:
            f.write("[State]\nProfile=turbo; rm -rf /\n")
        self.assertEqual(power.read_state_file(), "")
        with mock.patch.object(_exec, "run", return_value=ok("balanced\n")) as run:
            self.assertEqual(power.get(), "balanced")
            run.assert_called_once_with(["powerprofilesctl", "get"], timeout=3.0)

    def test_get_cached_uses_ttl(self) -> None:
        with mock.patch.object(_exec, "run", return_value=ok("balanced\n")) as run:
            self.assertEqual(power.get_cached(30), "balanced")
            self.assertEqual(power.get_cached(30), "balanced")
            self.assertEqual(run.call_count, 1)
            run.assert_called_with(["powerprofilesctl", "get"], timeout=3.0)

    def test_get_unknown_output(self) -> None:
        with mock.patch.object(_exec, "run", return_value=ok("turbo; rm -rf /\n")):
            self.assertEqual(power.get(), "")
        with mock.patch.object(_exec, "run", return_value=None):
            self.assertEqual(power.get(), "")

    def test_set_profile_allowlist(self) -> None:
        with mock.patch.object(_exec, "run", return_value=ok()) as run:
            self.assertFalse(power.set_profile("turbo"))
            self.assertFalse(power.set_profile("balanced --foo"))
            run.assert_not_called()
            self.assertTrue(power.set_profile("power-saver"))
            run.assert_called_once_with(["powerprofilesctl", "set", "power-saver"], timeout=5.0)
            self.assertEqual(power.get_cached(), "power-saver")   # cache updated, no call
            self.assertEqual(run.call_count, 1)


class TestScx(unittest.TestCase):
    def test_parse_get(self) -> None:
        self.assertFalse(scx.parse_get("no scx scheduler running").running)
        st = scx.parse_get("running Bpfland in Auto mode\n")
        self.assertEqual((st.running, st.sched, st.mode), (True, "bpfland", "auto"))
        st = scx.parse_get('running Lavd with arguments "-v"')
        self.assertEqual((st.running, st.sched, st.mode), (True, "lavd", None))

    def test_normalize(self) -> None:
        self.assertEqual(scx.normalize_sched("scx_bpfland"), "bpfland")
        self.assertEqual(scx.normalize_sched("lavd"), "lavd")
        for bad in ("-rf", "../x", "bpf land", "", "scx_" + "a" * 40):
            self.assertIsNone(scx.normalize_sched(bad), bad)
        self.assertEqual(scx.normalize_mode("Auto"), "auto")
        self.assertIsNone(scx.normalize_mode("--evil"))

    def test_commands_use_argv(self) -> None:
        with mock.patch.object(_exec, "run", return_value=ok("started")) as run:
            self.assertEqual(scx.start("scx_bpfland", "auto"), (True, "started"))
            run.assert_called_with(["scxctl", "start", "--sched", "bpfland", "--mode", "auto"], timeout=15.0)
            scx.switch("lavd", "gaming")
            run.assert_called_with(["scxctl", "switch", "--sched", "lavd", "--mode", "gaming"], timeout=15.0)
            scx.stop()
            run.assert_called_with(["scxctl", "stop"], timeout=15.0)
            self.assertFalse(scx.start("-x", "auto")[0])
            self.assertEqual(run.call_count, 3)

    def test_available(self) -> None:
        with mock.patch.object(_exec, "which", return_value=None):
            self.assertFalse(scx.available())
        with mock.patch.object(_exec, "which", side_effect=lambda n: "/usr/bin/" + n):
            self.assertTrue(scx.available())

    def test_get_failure(self) -> None:
        with mock.patch.object(_exec, "run", return_value=ok("", rc=1)):
            self.assertIsNone(scx.get())


class TestJournal(unittest.TestCase):
    def test_oom_evidence_argv_and_filter(self) -> None:
        out = ("2026-12-02T10:00:00 host systemd[1]: app-brave.scope: systemd-oomd killed 12 process(es)\n"
               "2026-12-02T10:00:01 host something unrelated\n")
        with mock.patch.object(_exec, "run", return_value=ok(out)) as run:
            lines = journal.oom_evidence(60)
        self.assertEqual(len(lines), 2)    # one matching line from each of --user and -k
        self.assertTrue(all("oomd" in ln for ln in lines))
        argv = run.call_args_list[0].args[0]
        self.assertEqual(argv[:3], ["journalctl", "--user", "--since=-60s"])
        self.assertEqual(run.call_args_list[1].args[0][1], "-k")

    def test_bounded(self) -> None:
        out = "\n".join(f"Out of memory: Killed process {i} " + "x" * 1000 for i in range(100))
        with mock.patch.object(_exec, "run", return_value=ok(out)):
            lines = journal.oom_evidence(10_000)
        self.assertEqual(len(lines), journal.MAX_LINES)
        self.assertTrue(all(len(ln) <= journal.MAX_LINE_LEN for ln in lines))


if __name__ == "__main__":
    unittest.main()
