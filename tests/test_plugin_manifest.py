"""Static checks of the Omarchy shell plugin: manifest, catalog, QML safety rules."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin" / "artmins96.conductor"
QML_FILES = sorted(PLUGIN.rglob("*.qml"))
VALIDATE = Path("/usr/share/omarchy/bin/omarchy-plugin-validate")
QMLLINT = Path("/usr/lib/qt6/bin/qmllint")
MODULES = ["recorder", "advisor", "focus_boost", "background_tamer",
           "thermal_guard", "memory_guard", "exit_watch", "scheduler"]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def blocks(source: str, type_name: str) -> list[str]:
    """Bodies of every `<type_name> {` block, brace-matched."""
    out = []
    for m in re.finditer(r"(?<![\w.])" + re.escape(type_name) + r"\s*\{", source):
        depth, i = 0, m.end() - 1
        while i < len(source):
            if source[i] == "{":
                depth += 1
            elif source[i] == "}":
                depth -= 1
                if depth == 0:
                    out.append(source[m.end():i])
                    break
            i += 1
    return out


class ManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(read(PLUGIN / "manifest.json"))

    def test_identity_and_kinds(self) -> None:
        m = self.manifest
        self.assertEqual(m["schemaVersion"], 1)
        self.assertEqual(m["id"], "artmins96.conductor")
        self.assertEqual(m["id"], PLUGIN.name)
        self.assertEqual(m["kinds"], ["service", "bar-widget"])
        self.assertIs(m["keepLoaded"], True)
        for field in ("name", "version", "author", "license", "description"):
            self.assertTrue(m[field], field)

    def test_entry_points_exist_and_are_relative(self) -> None:
        eps = self.manifest["entryPoints"]
        self.assertEqual(set(eps), {"service", "barWidget"})
        for path in eps.values():
            self.assertFalse(path.startswith("/") or ".." in path, path)
            self.assertTrue((PLUGIN / path).is_file(), path)

    def test_bar_widget_metadata(self) -> None:
        bw = self.manifest["barWidget"]
        self.assertEqual(bw["defaultSection"], "right")
        self.assertIs(bw["allowMultiple"], False)
        self.assertTrue(bw["displayName"])

    def test_no_symlinks(self) -> None:
        self.assertEqual([p for p in PLUGIN.rglob("*") if p.is_symlink()], [])

    @unittest.skipUnless(VALIDATE.exists() and shutil.which("jq"), "omarchy-plugin-validate not available")
    def test_omarchy_validate(self) -> None:
        res = subprocess.run([str(VALIDATE), str(PLUGIN)], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)


class TranslationsTest(unittest.TestCase):
    def test_every_used_key_is_in_en_json(self) -> None:
        catalog = json.loads(read(PLUGIN / "i18n" / "en.json"))
        used: set[str] = set()
        for f in QML_FILES:
            used |= set(re.findall(r'strings\.tn?\("([A-Za-z0-9_.]+)"\s*[,)]', read(f)))
        # Keys built at runtime from fixed sets.
        used |= {"module." + m for m in MODULES}
        used |= {"tone." + t for t in ("offline", "off", "monitor", "advise", "active", "intervening", "critical", "chronic")}
        used |= {"mode.hint." + m for m in ("monitor", "advise", "active")}
        used |= {"incident." + k for k in ("cpu", "memory", "io", "thermal")}
        missing = sorted(k for k in used if k not in catalog)
        self.assertEqual(missing, [])

    def test_catalog_values_are_strings_or_plural_forms(self) -> None:
        catalog = json.loads(read(PLUGIN / "i18n" / "en.json"))
        for key, value in catalog.items():
            if isinstance(value, dict):
                self.assertIn("other", value, key)
            else:
                self.assertIsInstance(value, str, key)
                self.assertNotRegex(value, r"<[a-zA-Z/]", key)


class QmlSafetyTest(unittest.TestCase):
    def test_every_text_is_plain(self) -> None:
        for f in QML_FILES:
            for body in blocks(read(f), "Text"):
                own = re.split(r"\n\s*[A-Z][A-Za-z]*\s*\{", body)[0]
                self.assertIn("textFormat: Text.PlainText", own, f"{f.name}: Text without PlainText")

    def test_no_rich_text_or_html(self) -> None:
        for f in QML_FILES:
            src = read(f)
            self.assertNotIn("RichText", src, f.name)
            self.assertNotIn("StyledText", src, f.name)
            self.assertNotIn("MarkdownText", src, f.name)

    def test_timers_are_not_faster_than_one_second(self) -> None:
        for f in QML_FILES:
            for body in blocks(read(f), "Timer"):
                m = re.search(r"interval:\s*(\d+)", body)
                self.assertIsNotNone(m, f"{f.name}: Timer without a literal interval")
                self.assertGreaterEqual(int(m.group(1)), 1000, f.name)

    def test_one_long_running_process(self) -> None:
        # Only the service streams; widgets never spawn processes.
        for f in QML_FILES:
            count = len(blocks(read(f), "Process"))
            if f.name == "Service.qml":
                self.assertEqual(count, 5, "probe, watcher, action, actions count, start")
            elif f.name == "DetailFeed.qml":
                # Owned by the service; runs only while a detail view is open.
                self.assertEqual(count, 1, "details fetch")
            else:
                self.assertEqual(count, 0, f.name)

    def test_commands_are_argv_arrays_from_model(self) -> None:
        svc = read(PLUGIN / "Service.qml")
        self.assertNotRegex(svc, r'command:\s*\[[^\]]*\+', "no string building inside command arrays")
        self.assertNotIn("execDetached(\"", svc)
        model = read(PLUGIN / "Model.js")
        for name in ("PROBE_SCRIPT", "HISTORY_SCRIPT"):
            line = next(l for l in model.splitlines() if l.startswith("var " + name))
            self.assertNotIn("+", line.split("=", 1)[1], f"{name} must be a constant")

    def test_animations_use_style_duration(self) -> None:
        for f in QML_FILES:
            for m in re.finditer(r"duration:\s*([^\n;]+)", read(f)):
                self.assertIn("Style.duration(", m.group(1), f.name)

    @unittest.skipUnless(QMLLINT.exists(), "qmllint not available")
    def test_qmllint_has_no_errors(self) -> None:
        res = subprocess.run([str(QMLLINT), *map(str, QML_FILES)], capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("Error:", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
