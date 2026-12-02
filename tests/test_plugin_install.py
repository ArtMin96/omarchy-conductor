"""install.sh / uninstall.sh, run against a sandbox HOME with faked system tools.

Every command with side effects outside HOME (systemctl, omarchy, omarchy-shell)
is replaced by a logging fake placed first on PATH, so these tests never touch
the real session, the real shell or real units.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
REAL_VALIDATE = "/usr/share/omarchy/bin/omarchy-plugin-validate"
PID = "artmins96.conductor"

FAKE_SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
case "$*" in *is-active*) exit 3 ;; esac
exit 0
"""

FAKE_OMARCHY = """#!/bin/sh
echo "omarchy $*" >> "$FAKE_LOG"
if [ "$1 $2" = "plugin validate" ] && [ -x "@REAL_VALIDATE@" ] && command -v jq >/dev/null; then
  exec "@REAL_VALIDATE@" "$3"
fi
exit 0
"""

FAKE_SHELL = """#!/bin/sh
[ "$1" = "-q" ] && shift
echo "omarchy-shell $*" >> "$FAKE_LOG"
[ "$FAKE_SHELL" = "down" ] && exit 1
case "$2" in
  putBarWidget|setPluginEnabled) echo ok ;;
esac
exit 0
"""

USER_MENU = """{
  // Extend the Quickshell Omarchy menu with JSONC.
  // "personal.notes": {"icon":"","label":"Notes"},

  "language-input": {"icon": "x", "label": "Language & Input", "action": "true"}
}
"""

SHELL_JSON = {
    "version": 1,
    "bar": {"position": "top", "layout": {
        "left": [{"id": "omarchy.menu"}],
        "right": [{"id": "drawer", "type": "qml", "items": [{"id": "artmins96.tray"}]}, {"id": "omarchy.power"}],
    }},
    "plugins": [{"id": "xarishark.language-input"}],
}


def strip_jsonc(raw: str, trailing_commas: bool = True) -> str:
    raw = re.sub(r"^\s*//[^\n]*(\n|$)", "", raw, flags=re.M)
    return re.sub(r",(\s*[}\]])", r"\1", raw) if trailing_commas else raw


def tree_digest(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
    return out


def count_ids(node: object, pid: str) -> int:
    if isinstance(node, dict):
        return (node.get("id") == pid) + sum(count_ids(v, pid) for v in node.values())
    if isinstance(node, list):
        return sum(count_ids(v, pid) for v in node)
    return 0


class Sandbox:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="conductor-install-")
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.repo = base / "repo"
        self.bin = base / "fakebin"
        self.log = base / "fake.log"
        self.runtime = base / "run"
        for d in (self.home, self.bin, self.runtime):
            d.mkdir(parents=True)
        self.log.touch()
        self._make_repo()
        self._make_fakes()

    def _make_repo(self) -> None:
        self.repo.mkdir()
        for name in ("install.sh", "uninstall.sh"):
            shutil.copy2(REPO / name, self.repo / name)
        shutil.copytree(REPO / "plugin", self.repo / "plugin", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(REPO / "menu", self.repo / "menu")
        pkg = self.repo / "conductor"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "cli.py").write_text("import sys\n\ndef main():\n    print('fake-cli', sys.argv[1:])\n    return 0\n")
        # The real config writer: install.sh serializes the package's DEFAULTS with it.
        (pkg / "core").mkdir()
        for rel in ("paths.py", "core/__init__.py", "core/config.py"):
            shutil.copy2(REPO / "conductor" / rel, pkg / rel)
        (pkg / "__pycache__").mkdir()
        (pkg / "__pycache__" / "junk.pyc").write_bytes(b"x")
        (self.repo / "systemd").mkdir()
        (self.repo / "systemd" / "conductor.service").write_text("[Service]\nExecStart=%h/.local/bin/conductor daemon\n")

    def _make_fakes(self) -> None:
        for name, body in (("systemctl", FAKE_SYSTEMCTL), ("omarchy", FAKE_OMARCHY), ("omarchy-shell", FAKE_SHELL)):
            path = self.bin / name
            path.write_text(body.replace("@REAL_VALIDATE@", REAL_VALIDATE))
            path.chmod(0o755)

    def env(self, shell: str = "down") -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": str(self.runtime),
            "FAKE_LOG": str(self.log),
            "FAKE_SHELL": shell,
            "LANG": "C.UTF-8",
        }

    def run(self, script: str, *args: str, shell: str = "down") -> subprocess.CompletedProcess[str]:
        return subprocess.run(["/bin/bash", str(self.repo / script), *args], env=self.env(shell),
                              capture_output=True, text=True, timeout=120)

    def seed_user_files(self) -> None:
        cfg = self.home / ".config" / "omarchy"
        (cfg / "extensions").mkdir(parents=True)
        (cfg / "extensions" / "omarchy-menu.jsonc").write_text(USER_MENU)
        (cfg / "shell.json").write_text(json.dumps(SHELL_JSON, indent=2) + "\n")

    @property
    def menu(self) -> Path:
        return self.home / ".config" / "omarchy" / "extensions" / "omarchy-menu.jsonc"

    @property
    def shell_json(self) -> Path:
        return self.home / ".config" / "omarchy" / "shell.json"

    def backups(self) -> list[Path]:
        return sorted((self.home / ".config" / "omarchy").rglob("*.bak.conductor.*"))

    def close(self) -> None:
        self.tmp.cleanup()


class InstallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sb = Sandbox()
        self.addCleanup(self.sb.close)

    def assertOk(self, res: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_dry_run_changes_nothing(self) -> None:
        self.sb.seed_user_files()
        before = tree_digest(self.sb.home)
        res = self.sb.run("install.sh", "--dry-run")
        self.assertOk(res)
        self.assertIn("[dry-run]", res.stdout)
        self.assertEqual(tree_digest(self.sb.home), before)
        calls = self.sb.log.read_text().splitlines()
        self.assertFalse([c for c in calls if c.startswith("systemctl") and "is-active" not in c], calls)
        self.assertFalse([c for c in calls if c.startswith("omarchy-shell")], calls)

    def test_uninstall_dry_run_changes_nothing(self) -> None:
        self.sb.seed_user_files()
        self.assertOk(self.sb.run("install.sh"))
        before = tree_digest(self.sb.home)
        self.sb.log.write_text("")
        res = self.sb.run("uninstall.sh", "--dry-run", "--purge")
        self.assertOk(res)
        self.assertEqual(tree_digest(self.sb.home), before)
        self.assertEqual(self.sb.log.read_text(), "")

    def test_full_cycle(self) -> None:
        sb = self.sb
        sb.seed_user_files()
        original_menu = sb.menu.read_text()

        res = sb.run("install.sh")
        self.assertOk(res)

        app = sb.home / ".local/share/conductor/app/conductor"
        self.assertTrue((app / "cli.py").is_file())
        self.assertFalse((app / "__pycache__" / "junk.pyc").exists())
        launcher = sb.home / ".local/bin/conductor"
        self.assertTrue(os.access(launcher, os.X_OK))
        out = subprocess.run([str(launcher), "status", "--json"], env=sb.env(), capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "fake-cli ['status', '--json']")
        self.assertTrue((sb.home / ".config/systemd/user/conductor.service").is_file())

        plugin = sb.home / ".config/omarchy/plugins" / PID
        self.assertEqual(json.loads((plugin / "manifest.json").read_text())["id"], PID)
        self.assertFalse([p for p in plugin.rglob("*") if p.is_symlink()])

        shell = json.loads(sb.shell_json.read_text())
        self.assertEqual(count_ids(shell, PID), 1)
        self.assertEqual(shell["bar"]["layout"]["right"][-1], {"id": PID})
        self.assertEqual(shell["plugins"], SHELL_JSON["plugins"])

        merged = sb.menu.read_text()
        menu = json.loads(strip_jsonc(merged, trailing_commas=False))
        self.assertIn("language-input", menu)
        self.assertIn("conductor.panel", menu)
        self.assertIn("// Extend the Quickshell Omarchy menu with JSONC.", merged)
        self.assertEqual(len(sb.backups()), 2)

        calls = sb.log.read_text()
        for expected in ("systemctl --user daemon-reload", "systemctl --user enable conductor.service",
                         "systemctl --user start conductor.service", "omarchy plugin validate"):
            self.assertIn(expected, calls)

        # Second run: nothing changes, nothing new is backed up.
        digest = tree_digest(sb.home)
        res = sb.run("install.sh", "--no-start")
        self.assertOk(res)
        self.assertEqual(tree_digest(sb.home), digest)
        self.assertEqual(len(sb.backups()), 2)

        # A changed plugin file is picked up on the next run.
        (sb.repo / "plugin" / PID / "i18n" / "en.json").write_text('{"title": "Conductor 2"}\n')
        self.assertOk(sb.run("install.sh", "--no-start"))
        self.assertIn("Conductor 2", (plugin / "i18n" / "en.json").read_text())

        # Uninstall restores the user's files and keeps settings.
        settings = sb.home / ".config/conductor/config.toml"
        self.assertIn('mode = "active"', settings.read_text())          # default written by install
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        settings.write_text("enabled = true\n")
        sb.log.write_text("")
        res = sb.run("uninstall.sh")
        self.assertOk(res)
        self.assertEqual(sb.menu.read_text(), original_menu)
        self.assertEqual(json.loads(sb.shell_json.read_text()), SHELL_JSON)
        for gone in (plugin, launcher, app, sb.home / ".config/systemd/user/conductor.service"):
            self.assertFalse(gone.exists(), gone)
        self.assertTrue(settings.exists())
        self.assertIn("systemctl --user disable --now conductor.service", sb.log.read_text())

        # Purge also drops settings; a second uninstall is a no-op.
        self.assertOk(sb.run("uninstall.sh", "--purge"))
        self.assertFalse(settings.exists())
        self.assertOk(sb.run("uninstall.sh"))

    def test_running_shell_places_widget_over_ipc(self) -> None:
        self.sb.seed_user_files()
        before = self.sb.shell_json.read_text()
        self.assertOk(self.sb.run("install.sh", "--no-start", shell="ok"))
        calls = self.sb.log.read_text()
        self.assertIn("omarchy-shell shell rescanPlugins", calls)
        self.assertIn('omarchy-shell shell putBarWidget artmins96.conductor {"section":"right"}', calls)
        # The (fake) shell owns the edit; the installer only backed the file up.
        self.assertEqual(self.sb.shell_json.read_text(), before)
        self.assertEqual(len([b for b in self.sb.backups() if b.name.startswith("shell.json")]), 1)

    def test_menu_variants_stay_strict_json(self) -> None:
        for text in ("{}\n", "{\n  // only a comment\n}\n", '// header\n{\n  "a": {"label": "A"}\n}\n'):
            with self.subTest(text=text):
                self.sb.menu.parent.mkdir(parents=True, exist_ok=True)
                self.sb.menu.write_text(text)
                self.assertOk(self.sb.run("install.sh", "--no-start"))
                merged = self.sb.menu.read_text()
                data = json.loads(strip_jsonc(merged, trailing_commas=False))
                self.assertIn("conductor.mode.active", data)
                self.assertOk(self.sb.run("uninstall.sh"))
                # Restored up to whitespace ("{}" comes back as "{\n}").
                self.assertEqual(re.sub(r"\s+", "", self.sb.menu.read_text()), re.sub(r"\s+", "", text))

    def test_missing_menu_file_is_created(self) -> None:
        self.assertOk(self.sb.run("install.sh", "--no-start"))
        data = json.loads(strip_jsonc(self.sb.menu.read_text(), trailing_commas=False))
        self.assertIn("conductor", data)

    def test_conflicting_menu_entry_is_left_alone(self) -> None:
        self.sb.menu.parent.mkdir(parents=True)
        mine = '{\n  "conductor": {"label": "Mine"}\n}\n'
        self.sb.menu.write_text(mine)
        res = self.sb.run("install.sh", "--no-start")
        self.assertOk(res)
        self.assertIn("menu not updated", res.stderr)
        self.assertEqual(self.sb.menu.read_text(), mine)

    def test_rejects_unknown_option(self) -> None:
        self.assertEqual(self.sb.run("install.sh", "--bogus").returncode, 2)
        self.assertEqual(self.sb.run("uninstall.sh", "--bogus").returncode, 2)

    def test_refuses_symlinks_in_plugin(self) -> None:
        (self.sb.repo / "plugin" / PID / "evil").symlink_to("/etc/passwd")
        res = self.sb.run("install.sh", "--no-start")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("symlinks are not allowed", res.stderr)
        self.assertFalse((self.sb.home / ".config/omarchy/plugins" / PID).exists())


if __name__ == "__main__":
    unittest.main()
