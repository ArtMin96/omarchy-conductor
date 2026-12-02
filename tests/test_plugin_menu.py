"""menu/omarchy-menu-conductor.jsonc: structure and the shell conditions it runs."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MENU = REPO / "menu" / "omarchy-menu-conductor.jsonc"


def strip_jsonc(raw: str) -> str:
    # Omarchy's reader strips whole-line comments only.
    return re.sub(r"^\s*//[^\n]*(\n|$)", "", raw, flags=re.M)


def load() -> dict:
    return json.loads(strip_jsonc(MENU.read_text(encoding="utf-8")))


def condition(expr: str, config_text: str | None) -> bool:
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d, "config.toml")
        if config_text is not None:
            cfg.write_text(config_text)
        res = subprocess.run(["/bin/bash", "-c", expr], env={"PATH": "/usr/bin:/bin", "HOME": d,
                             "CONDUCTOR_CONFIG": str(cfg)}, capture_output=True, text=True, timeout=10)
        return res.returncode == 0


class MenuTest(unittest.TestCase):
    def setUp(self) -> None:
        self.menu = load()

    def test_is_strict_json_after_comment_strip(self) -> None:
        self.assertIsInstance(self.menu, dict)
        self.assertTrue(all(k == "conductor" or k.startswith("conductor.") for k in self.menu))

    def test_required_entries(self) -> None:
        labels = {v["label"] for v in self.menu.values()}
        for label in ("Conductor: open panel", "Conductor: turn protection on",
                      "Conductor: turn protection off", "Conductor: mode"):
            self.assertIn(label, labels)
        self.assertEqual(self.menu["conductor.panel"]["action"],
                         "omarchy-shell shell toggle artmins96.conductor '{}'")

    def test_actions_are_fixed_commands(self) -> None:
        allowed = re.compile(r'^(omarchy-shell shell toggle artmins96\.conductor \'\{\}\'|'
                             r'"\$HOME/\.local/bin/conductor" (on|off|mode (monitor|advise|active)))$')
        for key, entry in self.menu.items():
            if "action" in entry:
                self.assertRegex(entry["action"], allowed, key)

    def test_comments_are_whole_lines(self) -> None:
        for line in MENU.read_text(encoding="utf-8").splitlines():
            if "//" in line and not line.lstrip().startswith("//"):
                # Only allowed inside JSON strings (none of ours contain //).
                self.fail("inline comment: " + line)

    def test_protection_conditions(self) -> None:
        on, off = self.menu["conductor.protection-on"]["when"], self.menu["conductor.protection-off"]["when"]
        cases = {
            "enabled = true\nmode = \"active\"\n": False,
            "enabled = false\n": True,
            # A table's own enabled flag is not the master switch.
            "mode = \"active\"\n[recorder]\nenabled = false\n": False,
            None: False,  # no config yet: defaults are on
        }
        for text, master_off in cases.items():
            with self.subTest(config=text):
                self.assertEqual(condition(on, text), master_off)
                self.assertEqual(condition(off, text), not master_off)

    def test_mode_checks(self) -> None:
        text = 'enabled = true\nmode = "advise"\n[scheduler]\nscx_mode = "auto"\n'
        self.assertTrue(condition(self.menu["conductor.mode.advise"]["checked"], text))
        self.assertFalse(condition(self.menu["conductor.mode.active"]["checked"], text))
        self.assertFalse(condition(self.menu["conductor.mode.monitor"]["checked"], None))


if __name__ == "__main__":
    unittest.main()
