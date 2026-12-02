"""CLI helpers, 'revert --ledger-only' without a daemon, and an end-to-end daemon smoke test."""

from __future__ import annotations

import datetime as dt
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from conductor import cli, paths
from conductor.core.ledger import Ledger
from conductor.model import Action
from test_core_support import APP, FakeEnv

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable


class CliHelpersTest(unittest.TestCase):
    def test_durations(self) -> None:
        self.assertEqual(cli.parse_duration("90"), 90)
        self.assertEqual(cli.parse_duration("60s"), 60)   # bench: 'actions --since 60s'
        self.assertEqual(cli.parse_duration("2m"), 120)
        self.assertEqual(cli.parse_duration("1h30m"), 5400)
        self.assertEqual(cli.parse_duration("7d"), 7 * 86400)
        for bad in ("", "abc", "1x", "h"):
            with self.assertRaises(cli.CliError):
                cli.parse_duration(bad)

    def test_parse_at(self) -> None:
        now = dt.datetime(2026, 12, 2, 15, 0)
        self.assertEqual(cli.parse_at("14:32", now), dt.datetime(2026, 12, 2, 14, 32).timestamp())
        self.assertEqual(cli.parse_at("16:00", now), dt.datetime(2026, 12, 1, 16, 0).timestamp())
        self.assertEqual(cli.parse_at("2026-12-02 14:32", now), dt.datetime(2026, 12, 2, 14, 32).timestamp())
        with self.assertRaises(cli.CliError):
            cli.parse_at("noon", now)

    def test_untrusted_text_is_sanitized(self) -> None:
        self.assertNotIn("\x1b", cli.clean("evil\x1b]0;pwned\x07name"))
        out = cli.table([{"label": "a\x1b[2Jb", "pid": 1}])
        self.assertNotIn("\x1b", out)

    def test_parse_value(self) -> None:
        self.assertEqual(cli.parse_value("20"), 20)
        self.assertEqual(cli.parse_value("false"), False)
        self.assertEqual(cli.parse_value("balanced"), "balanced")
        self.assertEqual(cli.parse_value('["a","b"]'), ["a", "b"])


def run_cli(env: dict[str, str], *args: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PY, "-m", "conductor", *args], cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=timeout, check=False)


class EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.scope = self.env.mkcg(APP + "/run-p1.scope")
        with open(self.env.config, "w") as f:
            f.write('mode = "monitor"\n[notify]\nenabled = false\n[recorder]\ninterval_busy = 0.5\ninterval_idle = 0.5\n')
        self.child_env = dict(os.environ)
        self.child_env.update(self.env.env())
        self.child_env["XDG_RUNTIME_DIR"] = self.env.base      # keep away from the real Hyprland socket
        self.child_env.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
        self.child_env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.child_env["PYTHONPATH"] = REPO

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_revert_ledger_only_without_daemon(self) -> None:
        led = Ledger(paths.ledger_path())
        self.assertTrue(led.apply(Action("background_tamer", self.scope, "cpu.weight", "", "10", "t", 0.0)))
        r = run_cli(self.child_env, "revert", "--ledger-only", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["reverted"], 1)
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100")
        r = run_cli(self.child_env, "status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not running", r.stderr)

    def test_daemon_smoke(self) -> None:
        # A leftover from a "crashed" daemon must be reverted on startup.
        Ledger(paths.ledger_path()).apply(Action("memory_guard", self.scope, "cpu.weight", "", "7", "t", 0.0))
        self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "7")
        proc = subprocess.Popen([PY, "-m", "conductor", "daemon"], cwd=REPO, env=self.child_env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            sock = paths.socket_path()
            deadline = time.monotonic() + 15
            while not os.path.exists(sock) and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(sock), "daemon did not create its socket")
            self.assertEqual(self.env.readf(self.scope, "cpu.weight"), "100", "crash recovery")
            time.sleep(1.2)   # let a couple of ticks run
            r = run_cli(self.child_env, "status", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            st = json.loads(r.stdout)
            self.assertEqual(st["mode"], "monitor")
            self.assertTrue(st["enabled"])
            for key in ("modules", "system", "top", "top_mem", "interventions", "suggestions", "incidents", "spark"):
                self.assertIn(key, st)
            self.assertEqual(run_cli(self.child_env, "status").returncode, 0)
            r = run_cli(self.child_env, "mode", "advise", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(self.env.config) as f:
                self.assertIn('mode = "advise"', f.read())
            proc.send_signal(signal.SIGHUP)   # reload must keep the daemon alive
            time.sleep(0.3)
            self.assertIsNone(proc.poll())
            self.assertEqual(run_cli(self.child_env, "status").returncode, 0)
            r = run_cli(self.child_env, "bogus")
            self.assertNotEqual(r.returncode, 0)
            r = run_cli(self.child_env, "reload", "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(json.loads(r.stdout)["reloaded"])
            # details --stream: one process, one JSON line per interval
            det = subprocess.Popen([PY, "-m", "conductor", "details", "memory", "--stream", "--interval", "0.5"],
                                   cwd=REPO, env=self.child_env, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True)
            try:
                lines = [json.loads(det.stdout.readline()) for _ in range(2)]
                self.assertTrue(all(x["ok"] and x["data"]["kind"] == "memory" for x in lines), lines)
                self.assertIsNone(det.poll())
            finally:
                det.terminate()
                self.assertEqual(det.wait(5), 0)
                det.stdout.close()
            # subscribe gets at least one line
            sub = subprocess.Popen([PY, "-m", "conductor", "subscribe"], cwd=REPO, env=self.child_env,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                line = sub.stdout.readline()
                self.assertEqual(json.loads(line)["mode"], "advise")
            finally:
                sub.terminate()
                sub.wait(5)
                sub.stdout.close()
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                _, err = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate()
        self.assertEqual(proc.returncode, 0, err[-2000:])
        self.assertFalse(os.path.exists(paths.socket_path()), "socket removed on SIGTERM")
        self.assertNotIn("Traceback", err, err[-3000:])


if __name__ == "__main__":
    unittest.main()
