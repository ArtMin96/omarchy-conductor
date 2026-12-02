"""Behaviour of plugin/artmins96.conductor/Details.js (detail views), run under node."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from tests.test_plugin_model import NODE, RUNNER

DETAILS = Path(__file__).resolve().parent.parent / "plugin" / "artmins96.conductor" / "Details.js"
ESC = chr(27)


def js(expr: str, *args: object) -> object:
    res = subprocess.run([NODE, "-e", RUNNER, str(DETAILS), expr], input=json.dumps(list(args)),
                         capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise AssertionError(res.stderr)
    return json.loads(res.stdout)


@unittest.skipUnless(NODE, "node not available")
class DetailsJsTest(unittest.TestCase):
    def test_argv_validates_kind(self) -> None:
        self.assertEqual(js("argv('/bin/conductor', 'gpu')"), ["/bin/conductor", "details", "gpu", "--json"])
        for bad in ("disk", "--help", "gpu; rm -rf /", ""):
            self.assertIsNone(js("argv('/bin/conductor', __args[0])", bad))
        self.assertIsNone(js("argv('', 'cpu')"))

    def test_parse_rejects_garbage(self) -> None:
        for raw in ("", "not json", "[]", json.dumps({"kind": "disk"}), "x" * 300000):
            self.assertIsNone(js("parse(__args[0])", raw))

    def test_parse_cpu_sanitizes_and_caps(self) -> None:
        raw = {"kind": "cpu", "warm": True, "usage": "nope",
               "cores": [{"cpu": i, "usage": 50, "core": i % 4, "temp_c": 90} for i in range(400)],
               "top": [{"pid": 1, "label": "<b>x</b>" + ESC + "[31m" + "y" * 500, "cpu_pct": 5}] * 20}
        d = js("parse(__args[0])", json.dumps({"ok": True, "data": raw}))
        self.assertEqual(d["kind"], "cpu")
        self.assertIsNone(d["usage"])
        self.assertEqual(len(d["cores"]), 256)
        self.assertEqual(len(d["top"]), 8)
        label = d["top"][0]["label"]
        self.assertTrue(label.startswith("<b>x</b> [31m"))     # kept as plain data, control chars gone
        self.assertLessEqual(len(label), 120)

    def test_parse_memory_and_gpu(self) -> None:
        m = js("parse(__args[0])", json.dumps({"kind": "memory", "total": 100, "swaps": [{"name": "/dev/zram0", "kind": "evil"}],
                                               "oomd": {"running": "yes", "limit_pct": 50}}))
        self.assertEqual(m["swaps"][0]["kind"], "partition")
        self.assertFalse(m["oomd"]["running"])
        self.assertEqual(m["oomd"]["limit_pct"], 50)
        g = js("parse(__args[0])", json.dumps({"kind": "gpu", "available": True, "warm": True, "busy_pct": 12.5,
                                               "engines": [{"name": "render", "busy_pct": 12.5}, {"name": ""}],
                                               "procs": [{"label": "Hyprland", "busy_pct": 10}] * 30,
                                               "sources": {"freq": True, "rc6": 1}}))
        self.assertEqual(len(g["engines"]), 1)
        self.assertEqual(len(g["procs"]), 8)
        self.assertEqual(g["sources"], {"freq": True, "rc6": False, "fdinfo": False})

    def test_core_groups_and_series(self) -> None:
        cores = [{"cpu": i, "core": i % 2, "temp_c": 80 + i % 2, "usage": i} for i in range(4)]
        groups = js("coreGroups(__args[0])", cores)
        self.assertEqual([[c["cpu"] for c in g["cpus"]] for g in groups], [[0, 2], [1, 3]])
        self.assertEqual(groups[1]["temp_c"], 81)
        series = js("var s = []; for (var i = 0; i < 100; i++) s = push(s, i); s")
        self.assertEqual(len(series), 60)
        self.assertEqual(series[-1], 99)

    def test_formatters(self) -> None:
        self.assertEqual(js("[pct(null), pct(12.6), bytes(1610612736), bytes(2048), mhz(750), ghz(2534), frac(5, 0), frac(150, 100)]"),
                         ["—", "13%", "1.5 GB", "2 KB", "750 MHz", "2.5", 0, 1])
        self.assertEqual(js("[engineKey('video-enhance'), engineKey('<x>')]"), ["videoenhance", ""])


if __name__ == "__main__":
    unittest.main()
