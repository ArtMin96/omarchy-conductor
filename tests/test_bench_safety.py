"""Safety-critical bench logic: scope names, cleanup filters, CLI parsing,
memhog floor, and the runner's restore-in-finally / interleaving."""
import os
import sys
import unittest

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bench")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "bench")
if BENCH not in sys.path:
    sys.path.insert(0, BENCH)

import importlib.util  # noqa: E402
import json  # noqa: E402
import tempfile  # noqa: E402
from unittest import mock  # noqa: E402

from benchlib import runner as rn  # noqa: E402
from benchlib import scenarios as sc  # noqa: E402
from benchlib.tools import conductor as cd  # noqa: E402
from benchlib.tools import proc, scopes  # noqa: E402

_spec = importlib.util.spec_from_file_location("bench_memhog", os.path.join(BENCH, "memhog.py"))
memhog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(memhog)
MiB = 1 << 20


class ScopeTests(unittest.TestCase):
    def test_unit_names(self) -> None:
        u = scopes.make_unit_name("probe")
        self.assertRegex(u, r"^bench-probe-[0-9a-f]{8}\.scope$")
        for bad in ("", "Probe", "a;rm", "../x", "a b", "x" * 60):
            with self.assertRaises(ValueError):
                scopes.make_unit_name(bad)

    def test_scope_argv_is_list_and_refuses_foreign_units(self) -> None:
        argv = scopes.scope_argv("bench-load-0123abcd.scope", ["/bin/true", "x y"])
        self.assertEqual(argv[-3:], ["--", "/bin/true", "x y"])
        self.assertIn("--user", argv)
        with self.assertRaises(ValueError):
            scopes.scope_argv("app-firefox-1.scope", ["/bin/true"])
        with self.assertRaises(ValueError):
            scopes.scope_argv("bench-load-0123abcd.scope", "/bin/true")

    def test_cleanup_only_touches_bench_units(self) -> None:
        listing = ("bench-load-0123abcd.scope loaded active running x\n"
                   "app-firefox-1.scope loaded active running y\n"
                   "bench-evil.scope;rm loaded active running z\n")
        calls = []

        def fake_run(argv, timeout=15.0, env=None):
            calls.append(list(argv))
            return (0, listing) if "list-units" in argv else (0, "")

        with mock.patch.object(proc, "run", side_effect=fake_run):
            stopped = scopes.stop_all_bench_scopes()
        self.assertEqual(stopped, ["bench-load-0123abcd.scope"])
        self.assertEqual(calls[-1], ["systemctl", "--user", "stop", "bench-load-0123abcd.scope"])

    def test_proc_run_rejects_string(self) -> None:
        with self.assertRaises(TypeError):
            proc.run("echo hi")


class ConductorCLITests(unittest.TestCase):
    def test_state_and_wrapped_payload(self) -> None:
        cli = cd.ConductorCLI(["conductor"])
        payload = json.dumps({"ok": True, "data": {"enabled": True, "mode": "advise"}})
        with mock.patch.object(proc, "run", return_value=(0, payload)) as m:
            self.assertEqual(cli.state(), {"enabled": True, "mode": "advise"})
        self.assertEqual(m.call_args[0][0], ["conductor", "status", "--json"])

    def test_state_rejects_bad_mode(self) -> None:
        cli = cd.ConductorCLI(["conductor"])
        with mock.patch.object(proc, "run", return_value=(0, '{"enabled": true, "mode": "evil"}')):
            self.assertIsNone(cli.state())
        with self.assertRaises(ValueError):
            cli.set_mode("evil")

    def test_actions_filter_and_fallback(self) -> None:
        cli = cd.ConductorCLI(["conductor"])
        data = json.dumps([{"ts": 100.0, "module": "a"}, {"ts": 200.0, "module": "b"}, "junk"])
        with mock.patch.object(proc, "run", side_effect=[(2, ""), (0, data)]) as m:
            acts = cli.actions(10.2, not_before=150.0)
        self.assertEqual([a["module"] for a in acts], ["b"])
        self.assertEqual(m.call_args_list[0][0][0][-3:], ["--since", "11s", "--json"])
        self.assertEqual(m.call_args_list[1][0][0][-3:], ["--since", "11", "--json"])

    def test_apply_state_sets_mode_then_master(self) -> None:
        cli = cd.ConductorCLI(["c"])
        with mock.patch.object(proc, "run", return_value=(0, "")) as m:
            self.assertTrue(cli.apply_state(False, "monitor"))
        self.assertEqual([c[0][0][1:] for c in m.call_args_list], [["mode", "monitor"], ["off"]])


class PrivateDaemonTests(unittest.TestCase):
    def test_private_config_disables_governors_and_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = cd.PrivateDaemon("/repo", mode="active", tmp_parent=tmp)
            try:
                self.assertEqual(d.mode, "monitor")
                text = d.config_text()
                self.assertIn('mode = "monitor"', text)
                for g in cd.GOVERNORS:
                    self.assertIn(f"[{g}]\nenabled = false", text)
                self.assertEqual(d.env["CONDUCTOR_RUNTIME_DIR"], os.path.join(d.tmp, "run"))
                self.assertEqual(os.stat(d.tmp).st_mode & 0o777, 0o700)
            finally:
                d.close()
            self.assertFalse(os.path.exists(d.tmp))

    def test_dedicated_cgroup(self) -> None:
        self.assertTrue(sc.dedicated_cgroup("/u/session.slice/conductor.service"))
        self.assertTrue(sc.dedicated_cgroup("/u/app.slice/bench-daemon-0123abcd.scope"))
        self.assertFalse(sc.dedicated_cgroup("/u/app.slice/app-ghostty-surface-transient-1.scope"))


class MemhogSafetyTests(unittest.TestCase):
    FLOOR = 3072 * MiB

    def test_floor_and_psi(self) -> None:
        self.assertIsNone(memhog.safety_problem(4096 * MiB, 1.0, self.FLOOR, 30))
        self.assertIn("floor", memhog.safety_problem(3000 * MiB, 1.0, self.FLOOR, 30))
        self.assertIn("PSI", memhog.safety_problem(4096 * MiB, 31.0, self.FLOOR, 30))
        self.assertIsNotNone(memhog.safety_problem(None, 1.0, self.FLOOR, 30))
        self.assertIsNotNone(memhog.safety_problem(4096 * MiB, None, self.FLOOR, 30))

    def test_can_grow(self) -> None:
        self.assertTrue(memhog.can_grow(4096 * MiB, 128 * MiB, self.FLOOR))
        self.assertFalse(memhog.can_grow(3100 * MiB, 128 * MiB, self.FLOOR))

    def test_rejects_floor_below_3g(self) -> None:
        with mock.patch("builtins.print") as p:
            self.assertEqual(memhog.main(["--target-mb", "10", "--floor-mb", "1024"]), 2)
        self.assertIn("error", p.call_args[0][0])


class FakeCLI:
    def __init__(self) -> None:
        self.calls = []

    def state(self):
        return {"enabled": False, "mode": "advise"}

    def set_master(self, on):
        self.calls.append(("master", on))
        return True

    def apply_state(self, enabled, mode):
        self.calls.append(("apply", enabled, mode))
        return True

    def actions(self, *_a, **_k):
        return []


class RunnerTests(unittest.TestCase):
    def _runner(self, tmp, cli, ids=("S1",), reps=2):
        opts = sc.Options(duration=5, reps=reps, work_iters=1000, repo_root="/nonexistent")
        return rn.Runner(opts, list(ids), os.path.join(tmp, "out"), cli, log=lambda m: None)

    def _patches(self):
        return [mock.patch.object(rn, "ensure_built", return_value=True),
                mock.patch.object(rn, "cooldown", return_value=0.0),
                mock.patch.object(rn.scopes, "stop_all_bench_scopes", return_value=[])]

    def test_interleaves_and_restores(self) -> None:
        cli = FakeCLI()
        seen = []

        def fake_run(ctx, sid, cond, rep):
            seen.append((cond, rep))
            return {"scenario": sid, "condition": cond, "rep": rep, "aborted": None}

        with tempfile.TemporaryDirectory() as tmp:
            ps = self._patches()
            for p in ps:
                p.start()
            try:
                with mock.patch.object(sc, "run_contention", side_effect=fake_run):
                    res = self._runner(tmp, cli).run()
                self.assertTrue(os.path.isfile(os.path.join(tmp, "out", "report.md")))
                with open(os.path.join(tmp, "out", "results.json"), encoding="utf-8") as fh:
                    self.assertEqual(len(json.load(fh)["runs"]), 4)
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(seen, [("off", 1), ("on", 1), ("on", 2), ("off", 2)])   # ABBA order
        self.assertEqual(cli.calls[-1], ("apply", False, "advise"))
        self.assertTrue(any("restored" in n for n in res["notes"]))

    def test_restores_even_when_scenario_crashes(self) -> None:
        cli = FakeCLI()
        with tempfile.TemporaryDirectory() as tmp:
            ps = self._patches()
            for p in ps:
                p.start()
            try:
                with mock.patch.object(sc, "run_contention", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        self._runner(tmp, cli).run()
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(cli.calls[-1], ("apply", False, "advise"))

    def test_no_conductor_runs_single_condition_and_skips_daemon_scenarios(self) -> None:
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            ps = self._patches()
            for p in ps:
                p.start()
            try:
                with mock.patch.object(sc, "run_contention",
                                       side_effect=lambda c, s, cond, r: seen.append(cond) or
                                       {"scenario": s, "condition": cond, "rep": r}):
                    res = self._runner(tmp, None, ids=("S0", "S5"), reps=1).run()
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(seen, ["none"])
        self.assertTrue(any("S5: skipped" in n for n in res["notes"]))

    def test_unreachable_daemon_is_an_error(self) -> None:
        cli = FakeCLI()
        cli.state = lambda: None
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(RuntimeError):
            with mock.patch.object(rn.scopes, "stop_all_bench_scopes", return_value=[]):
                self._runner(tmp, cli).run()
        self.assertEqual(cli.calls, [])


if __name__ == "__main__":
    unittest.main()
