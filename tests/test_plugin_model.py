"""Behaviour of plugin/artmins96.conductor/Model.js, run under node.

Model.js is a QML ".pragma library" file of plain functions; the harness strips
the pragma and evaluates it in a fresh node vm context per call.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MODEL = REPO / "plugin" / "artmins96.conductor" / "Model.js"
FIXTURE = REPO / "tests" / "fixtures" / "plugin" / "state.json"


def find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in (Path.home() / ".local/share/lerd/bin/node", Path("/usr/bin/node")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


NODE = find_node()

RUNNER = r"""
const fs = require("fs"), vm = require("vm");
const [modelPath, expr] = process.argv.slice(1);
const argsJson = fs.readFileSync(0, "utf8");
const ctx = vm.createContext({});
vm.runInContext(fs.readFileSync(modelPath, "utf8").replace(/^\.pragma library\s*$/m, ""), ctx);
ctx.__args = JSON.parse(argsJson);
const out = vm.runInContext(expr, ctx);
process.stdout.write(JSON.stringify(out === undefined ? null : out));
"""


def js(expr: str, *args: object) -> object:
    res = subprocess.run(
        [NODE, "-e", RUNNER, str(MODEL), expr],
        input=json.dumps(list(args)), capture_output=True, text=True, timeout=30,
    )
    if res.returncode != 0:
        raise AssertionError(res.stderr)
    return json.loads(res.stdout)


@unittest.skipUnless(NODE, "node not available")
class NormalizeStateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.state = js("parseStateLine(JSON.stringify(__args[0]))", cls.raw)

    def test_modules_are_allowlisted(self) -> None:
        self.assertNotIn("bogus_module", self.state["modules"])
        self.assertEqual(len(self.state["modules"]), 8)
        self.assertEqual(self.state["modules"]["scheduler"]["enabled"], False)

    def test_suggestion_ids_are_validated(self) -> None:
        by_title = {s["title"]: s for s in self.state["suggestions"]}
        self.assertTrue(by_title["Idle dev server"]["hasAction"])
        self.assertEqual(by_title["Idle dev server"]["actionLabel"], "Stop it")
        self.assertEqual(by_title["Option-shaped id"]["id"], "")
        self.assertFalse(by_title["Option-shaped id"]["hasAction"])
        self.assertEqual(by_title["scx not installed"]["severity"], "info")

    def test_interventions_keep_only_known_modules(self) -> None:
        modules = [i["module"] for i in self.state["interventions"]]
        self.assertEqual(modules, ["background_tamer", ""])
        self.assertTrue(self.state["interventions"][0]["targetPath"].endswith("run-p4242.scope"))
        self.assertEqual(self.state["interventions"][1]["targetPath"], "")

    def test_markup_is_kept_as_plain_data(self) -> None:
        # Text sinks are PlainText; the model passes the label through verbatim.
        self.assertTrue(self.state["top"][1]["label"].startswith("<img"))

    def test_spark_is_capped_to_last_60(self) -> None:
        cpu = self.state["spark"]["cpu"]
        self.assertEqual(len(cpu), 60)
        self.assertEqual(cpu[-1], self.raw["spark"]["cpu"][-1])

    def test_open_incident_is_critical(self) -> None:
        self.assertIsNone(self.state["incidents"][0]["end"])
        self.assertEqual(js("tone(__args[0], true, true)", self.state), "critical")


@unittest.skipUnless(NODE, "node not available")
class BoundsTest(unittest.TestCase):
    def test_rejects_garbage_lines(self) -> None:
        for line in ["", "not json", "[1,2]", "42", '{"ok": false, "error": "x"}']:
            self.assertIsNone(js("parseStateLine(__args[0])", line), line)

    def test_rejects_oversized_line(self) -> None:
        line = json.dumps({"enabled": True, "pad": "a" * 300000})
        self.assertIsNone(js("parseStateLine(__args[0])", line))

    def test_unwraps_response_wrapper(self) -> None:
        st = js("parseStateLine(JSON.stringify({ok: true, data: {enabled: true, mode: 'advise'}}))")
        self.assertEqual((st["enabled"], st["mode"]), (True, "advise"))

    def test_lists_and_strings_are_capped(self) -> None:
        st = js("normalizeState({mode: 'evil', top: Array(50).fill({label: 'x'.repeat(5000), cpu_pct: 'NaN'}),"
                " suggestions: Array(99).fill({id: 'a', title: 't'})})")
        self.assertEqual(st["mode"], "monitor")
        self.assertEqual(len(st["top"]), 8)
        self.assertLessEqual(len(st["top"][0]["label"]), 120)
        self.assertEqual(st["top"][0]["cpu_pct"], 0)
        self.assertEqual(len(st["suggestions"]), 20)

    def test_control_characters_are_removed(self) -> None:
        self.assertEqual(js("text(__args[0])", "a\x00b\x1bc"), "a b c")

    def test_missing_temperature_is_null(self) -> None:
        self.assertIsNone(js("normalizeSystem({temp_c: null}).temp_c"))
        self.assertEqual(js("temp(null)"), "—")


@unittest.skipUnless(NODE, "node not available")
class ArgvTest(unittest.TestCase):
    BIN = "/home/u/.local/bin/conductor"

    def test_builders(self) -> None:
        b = self.BIN
        self.assertEqual(js("masterArgv(__args[0], false)", b), [b, "off"])
        self.assertEqual(js("modeArgv(__args[0], 'advise')", b), [b, "mode", "advise"])
        self.assertEqual(js("moduleArgv(__args[0], 'thermal_guard', true)", b), [b, "enable", "thermal_guard"])
        self.assertEqual(js("freezeArgv(__args[0], true)", b), [b, "set", "memory_guard.freeze_enabled", "true"])
        self.assertEqual(js("applyArgv(__args[0], 'vite-idle:lerd-vite-a.service')", b),
                         [b, "apply", "vite-idle:lerd-vite-a.service"])
        self.assertEqual(js("dismissArgv(__args[0], 'x')", b), [b, "dismiss", "x"])
        self.assertEqual(js("revertArgv(__args[0], 'memory_guard')", b), [b, "revert", "--module", "memory_guard"])
        self.assertEqual(js("revertArgv(__args[0], null)", b), [b, "revert"])
        target = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-ghostty\\x2dsurface.scope"
        self.assertEqual(js("revertTargetArgv(__args[0], __args[1])", b, target), [b, "revert", "--target", target])
        for bad in ("relative/path", "/a/../b", "/a/..", "/a b", "/$(id)", "-x"):
            self.assertIsNone(js("revertTargetArgv(__args[0], __args[1])", b, bad), bad)
        self.assertEqual(js("startArgv()"), ["systemctl", "--user", "start", "conductor.service"])

    def test_rejects_untrusted_arguments(self) -> None:
        b = self.BIN
        for expr in ("modeArgv(__args[0], 'turbo')", "moduleArgv(__args[0], 'x; rm -rf ~', true)",
                     "applyArgv(__args[0], '--help')", "applyArgv(__args[0], 'a b')",
                     "applyArgv(__args[0], '$(id)')", "dismissArgv(__args[0], 'x'.repeat(201))",
                     "revertArgv(__args[0], 'nope')", "masterArgv('', true)"):
            self.assertIsNone(js(expr, b), expr)

    def test_history_passes_binary_as_argument(self) -> None:
        argv = js("historyArgv(__args[0])", "/p/with 'quote/conductor")
        self.assertEqual(argv[:3], ["omarchy-launch-tui", "--app-id=org.omarchy.conductor", "/bin/bash"])
        self.assertEqual(argv[-1], "/p/with 'quote/conductor")
        self.assertNotIn("quote", argv[4])
        res = subprocess.run(["/bin/bash", "-c", argv[4], "x", "/bin/echo"], input="\n",
                             capture_output=True, text=True, timeout=10)
        self.assertIn("top --since 1h", res.stdout)

    def test_probe_script_finds_local_bin(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            local = Path(home, ".local", "bin")
            local.mkdir(parents=True)
            exe = local / "conductor"
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            res = subprocess.run(["/bin/sh", "-c", js("PROBE_SCRIPT")],
                                 env={"HOME": home, "PATH": "/usr/bin:/bin"},
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(js("probeResult(__args[0])", res.stdout), str(exe))
        self.assertEqual(js("probeResult('conductor')"), "")


@unittest.skipUnless(NODE, "node not available")
class PresentationTest(unittest.TestCase):
    def test_tone_priority(self) -> None:
        base = js("emptyState()")
        self.assertEqual(js("tone(__args[0], false, true)", base), "offline")
        self.assertEqual(js("tone(__args[0], true, false)", base), "offline")
        self.assertEqual(js("tone(__args[0], true, true)", base), "off")
        base["enabled"] = True
        base["mode"] = "advise"
        self.assertEqual(js("tone(__args[0], true, true)", base), "advise")
        base["interventions"] = [{"module": "focus_boost"}]
        self.assertEqual(js("tone(__args[0], true, true)", base), "advise", "a focus boost is not an intervention")
        base["interventions"] = [{"module": "focus_boost"}, {"module": "memory_guard"}]
        self.assertEqual(js("tone(__args[0], true, true)", base), "intervening")

    def test_actions_tally(self) -> None:
        self.assertIsNone(js("normalizeTally(null)"))
        self.assertEqual(js("normalizeTally(__args[0])", {"total": 5, "by_module": {"focus_boost": 3, "rm -rf": 9, "memory_guard": "2"}}),
                         {"total": 5, "by_module": {"focus_boost": 3, "memory_guard": 2}})
        out = '[{"module": "focus_boost"}, {"module": "focus_boost"}, {"module": "evil"}, {"module": "thermal_guard"}]'
        self.assertEqual(js("countActions(__args[0])", out), {"total": 3, "by_module": {"focus_boost": 2, "thermal_guard": 1}})
        self.assertIsNone(js("countActions('not json')"))
        self.assertEqual(js("actionsArgv('/bin/c')"), ["/bin/c", "actions", "--since", "24h", "--json"])
        self.assertIsNone(js("actionsArgv('')"))
        self.assertEqual(js("normalizeState(__args[0]).actions24h.total", {"actions_24h": {"total": 2, "by_module": {"scheduler": 2}}}), 2)

    def test_mode_colors_stay_distinct(self) -> None:
        # Jade-like theme: accent == green, so Advise must not reuse it.
        self.assertEqual(js("adviseHue(__args[0])", {"accent": "#8bcbb1", "green": "#8bcbb1", "magenta": "#b7a1c8"}), "#b7a1c8")
        self.assertEqual(js("adviseHue(__args[0])", {"accent": "#7aa2f7", "green": "#9ece6a"}), "#7aa2f7")
        self.assertEqual(js("fraction(50, 200)"), 0.25)
        self.assertEqual(js("fraction(500, 200)"), 1)
        self.assertEqual(js("fraction(5, 0)"), 0)

    def test_toml_bool(self) -> None:
        toml = 'enabled = false\n[memory_guard]\nfreeze_enabled = true # on\n[other]\nfreeze_enabled = false\n'
        self.assertIs(js("tomlBool(__args[0], 'memory_guard', 'freeze_enabled')", toml), True)
        self.assertIsNone(js("tomlBool(__args[0], 'memory_guard', 'missing')", toml))
        self.assertIsNone(js("tomlBool('', 'memory_guard', 'freeze_enabled')"))

    def test_theme_colors(self) -> None:
        colors = js("parseColors(__args[0])", 'green = "#8bcbb1"\nred = "javascript:x"\norange = "#d2ab8d"\n')
        self.assertEqual(colors, {"green": "#8bcbb1", "orange": "#d2ab8d"})

    def test_formatters(self) -> None:
        self.assertEqual(js("pct(63.6)"), "64%")
        self.assertEqual(js("mb(2048)"), "2.0 GB")
        self.assertEqual(js("ago(1000, 1000000 + 125000)"), "2m")
        self.assertEqual(js("scale([0, 50, 150, -5], 0, 100)"), [0, 0.5, 1, 0])


if __name__ == "__main__":
    unittest.main()
