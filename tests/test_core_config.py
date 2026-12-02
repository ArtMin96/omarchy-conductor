"""Config defaults, validation/clamping, TOML round-trip, set_key."""

from __future__ import annotations

import os
import stat
import tomllib
import unittest

from conductor import paths
from conductor.core import config as c
from test_core_support import FakeEnv


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()

    def tearDown(self) -> None:
        self.env.cleanup()

    def test_missing_file_gives_defaults(self) -> None:
        self.assertEqual(c.load(), c.DEFAULTS)

    def test_roundtrip_and_unknown_keys_preserved(self) -> None:
        with open(paths.config_file(), "w") as f:
            f.write('mode = "advise"\nfuture = 3\n[focus_boost]\nweight = 800\nextra = "x"\n[newtable]\na = [1, 2]\n')
        cfg = c.load()
        self.assertEqual(cfg["mode"], "advise")
        self.assertEqual(cfg["focus_boost"]["weight"], 800)
        self.assertEqual(cfg["focus_boost"]["extra"], "x")
        self.assertEqual(cfg["newtable"], {"a": [1, 2]})
        self.assertEqual(cfg["future"], 3)
        c.save(cfg)
        self.assertEqual(stat.S_IMODE(os.stat(paths.config_file()).st_mode), 0o600)
        self.assertEqual(c.load(), cfg)

    def test_clamping_and_invalid_values(self) -> None:
        raw = {"mode": "turbo", "focus_boost": {"weight": 999999},
               "memory_guard": {"squeeze_ratio": 0.01, "sustain_s": "nope"},
               "thermal_guard": {"temp_high": 200, "temp_ok": 300, "cap_cpus": 999, "hot_profile": "ludicrous"},
               "scheduler": {"scheduler": "rm -rf /"}, "background_tamer": {"exclude": ["a", 3, True]}}
        problems: list[str] = []
        cfg = c.validate(raw, problems)
        self.assertEqual(cfg["mode"], "monitor")     # an invalid mode never means "active"
        self.assertTrue(any(p.startswith("mode:") for p in problems), problems)
        self.assertTrue(any(p.startswith("memory_guard.sustain_s") for p in problems), problems)
        self.assertEqual(cfg["focus_boost"]["weight"], 10000)
        self.assertEqual(cfg["memory_guard"]["squeeze_ratio"], 0.3)
        self.assertEqual(cfg["memory_guard"]["sustain_s"], 5)
        self.assertEqual(cfg["thermal_guard"]["temp_high"], 105.0)
        self.assertLess(cfg["thermal_guard"]["temp_ok"], cfg["thermal_guard"]["temp_high"])
        self.assertEqual(cfg["thermal_guard"]["cap_cpus"], float(os.cpu_count() or 1))
        self.assertEqual(cfg["thermal_guard"]["hot_profile"], "balanced")
        self.assertEqual(cfg["scheduler"]["scheduler"], "scx_bpfland")
        self.assertEqual(cfg["background_tamer"]["exclude"], ["a", "3"])

    def test_parse_error_raises(self) -> None:
        with open(paths.config_file(), "w") as f:
            f.write("mode = = =\n")
        with self.assertRaises(c.ConfigError):
            c.load()

    def test_set_key(self) -> None:
        cfg = c.set_key(c.DEFAULTS, "background_tamer.weight", "20")
        self.assertEqual(cfg["background_tamer"]["weight"], 20)
        self.assertEqual(c.DEFAULTS["background_tamer"]["weight"], 10, "defaults not mutated")
        self.assertFalse(c.set_key(cfg, "enabled", "off")["enabled"])
        self.assertEqual(c.set_key(cfg, "mode", "monitor")["mode"], "monitor")
        for key, value in (("nope.x", 1), ("mode", "turbo"), ("focus_boost.weight", "abc"),
                           ("focus_boost", 3), ("a.b.c", 1), ("thermal_guard.hot_profile", "x")):
            with self.assertRaises(c.ConfigError, msg=key):
                c.set_key(cfg, key, value)

    def test_writer_escapes(self) -> None:
        value = 'a\\"b\n\x01é'
        self.assertEqual(tomllib.loads("x = " + c._fmt(value))["x"], value)


if __name__ == "__main__":
    unittest.main()
