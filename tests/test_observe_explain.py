"""observe.explain: wrapper resolution, project/unit context, explain_pid."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from conductor.model import ProcInfo
from conductor.observe import explain
from test_observe_support import APP_REL, FakeSystem

NODE = "/home/u/.local/share/mise/installs/node/26.14.0/bin/node"
SITE = "/home/u/Projects/acme.test/acme.test-feat-checkout"
VITE_UNIT = APP_REL + "/lerd-vite-acme-acme-test-feat-checkout.service"
BRAVE = "/opt/brave-bin/brave"


def proc(comm: str, argv: list[str], cgroup: str = APP_REL + "/app-ghostty-surface-transient-1.scope") -> ProcInfo:
    return ProcInfo(1, 1, comm, argv, 0.0, 0, cgroup, explain.unit_of(cgroup))


class DescribeTest(unittest.TestCase):
    CASES = [
        # (comm, argv, expected tool) -- shapes taken from real processes on the target laptop
        ("node-MainThread", [NODE, SITE + "/node_modules/vite/dist/vite/bin/vite.js", "dev", "--port", "5180"],
         "Vite dev server"),
        ("node-MainThread", ["node", SITE + "/node_modules/.bin/vp", "dev", "--config", "x"], "Vite launcher (vp dev)"),
        ("bun", ["/x/bun", "run", "dev", "--", "--config", "node_modules/.lerd/vite.config.mjs"], "bun run dev"),
        ("node", [NODE, "/p/node_modules/vite/bin/vite.js", "build"], "Vite build"),
        ("next-server", ["next-server (v15)"], "Next.js server"),
        ("node", [NODE, "/p/node_modules/next/dist/bin/next", "dev"], "Next.js dev server"),
        ("node", [NODE, "/p/node_modules/webpack/bin/webpack.js", "--watch"], "Webpack"),
        ("node", [NODE, "/p/node_modules/typescript/lib/tsserver.js", "--serverMode"],
         "TypeScript language server (tsserver)"),
        ("node", [NODE, "/p/node_modules/typescript/bin/tsc", "-w"], "TypeScript compiler (tsc) --watch"),
        ("node", [NODE, "/home/u/.local/bin/typescript-language-server", "--stdio"], "TypeScript language server"),
        ("node", [NODE, "/x/node_modules/eslint/bin/eslint.js", "."], "ESLint"),
        ("node", [NODE, "/x/vscode-eslint/server/out/eslintServer.js", "--stdio"], "ESLint server"),
        ("node", [NODE, "/x/node_modules/intelephense/lib/intelephense.js", "--stdio"],
         "Intelephense (PHP language server)"),
        ("claude", ["/home/u/.local/share/mise/installs/claude/latest/claude"], "Claude Code"),
        ("node", [NODE, "/x/node_modules/@anthropic-ai/claude-code/cli.js"], "Claude Code"),
        ("lerd", ["lerd", "mcp"], "MCP server: lerd"),
        ("python", ["/x/mcp-venv/bin/python", "-m", "weather_mcp"], "MCP server: weather_mcp"),
        ("node", [NODE, "/x/node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"],
         "MCP server: server-filesystem"),
        ("java", ["/usr/lib/jvm/bin/java", "-Xmx2g", "-cp", "/g/gradle-launcher-8.jar",
                  "org.gradle.launcher.daemon.bootstrap.GradleDaemon", "8.10"], "Gradle daemon"),
        ("java", ["java", "-cp", "/k/kotlin-daemon.jar", "org.jetbrains.kotlin.daemon.KotlinCompileDaemon"],
         "Kotlin compile daemon"),
        ("java", ["java", "-jar", "/x/app.jar"], "java: app.jar"),
        ("php-fpm", ["php-fpm: pool www"], "PHP-FPM pool www"),
        ("php-fpm", ["php-fpm: master process (/usr/local/etc/php-fpm.conf)"], "PHP-FPM master"),
        ("omarchy-agent-u", ["/usr/bin/python3", "/usr/share/omarchy/bin/omarchy-agent-usage-claude"],
         "Omarchy Agents collector (claude)"),
        ("omarchy-agent-u", ["bash", "/usr/share/omarchy/bin/omarchy-agent-usage-update"],
         "Omarchy Agents usage updater"),
        ("brave", [BRAVE, "--type=renderer", "--crashpad-handler-pid=1"], "Brave renderer"),
        ("brave", [BRAVE, "--type=renderer", "--extension-process"], "Brave extension"),
        ("brave", [BRAVE, "--type=gpu-process"], "Brave GPU process"),
        ("brave", [BRAVE, "--type=utility", "--utility-sub-type=network.mojom.NetworkService"],
         "Brave utility (network)"),
        ("brave", [BRAVE, "--ozone-platform=wayland"], "Brave"),
        ("chrome", ["/opt/google/chrome/chrome", "--type=zygote"], "Chrome zygote"),
        ("Isolated Web Co", ["/usr/lib/firefox/firefox", "-contentproc"], "Firefox content process"),
        ("sh", ["sh", "-c", "vite dev --port 3000"], "Vite dev server"),
        ("bash", ["bash", "-c", "sleep 5; echo hi"], "bash -c: sleep 5; echo hi"),
        ("bash", ["/usr/bin/bash"], "bash shell"),
        ("just", ["just", "build", "--release"], "just build"),
        ("python3", ["python3", "/app/gateway.py"], "python gateway.py"),
        ("udiskie", ["/usr/bin/python", "/usr/bin/udiskie", "--automount"], "udiskie"),
        ("nice", ["nice", "-n", "10", "make", "-j8", "all"], "make all"),
        ("kworker", [], "kworker"),
    ]

    def test_cases(self) -> None:
        for comm, argv, want in self.CASES:
            with self.subTest(argv=argv):
                self.assertEqual(explain.describe(comm, argv), want)

    def test_hostile_input_never_raises(self) -> None:
        for argv in ([""], ["\0\0"], ["x" * 100000], ["sh", "-c"], ["java", "-jar"], ["/"], ["python", "-m"]):
            explain.describe("x", argv)
            explain.label_for(proc("x", argv), "\0bad")


class LabelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        self.repo = os.path.join(self.home, "Projects", "acme.test", "acme.test-feat-checkout")
        os.makedirs(os.path.join(self.repo, "src", "deep"))
        with open(os.path.join(self.repo, ".git"), "w") as f:   # worktree: .git is a file
            f.write("gitdir: /elsewhere\n")
        self.patch = mock.patch.object(explain, "_HOME", self.home)
        self.patch.start()
        explain._git_cache.clear()

    def tearDown(self) -> None:
        self.patch.stop()
        explain._git_cache.clear()
        self.tmp.cleanup()

    def test_vite_label_matches_spec_example(self) -> None:
        p = proc("node-MainThread", [NODE, self.repo + "/node_modules/vite/dist/vite/bin/vite.js", "dev"], VITE_UNIT)
        self.assertEqual(explain.label_for(p, self.repo),
                         "Vite dev server · acme.test-feat-checkout (lerd-vite-…service)")
        launcher = proc("bun", ["bun", "run", "dev"], VITE_UNIT)
        self.assertTrue(explain.label_for(launcher, self.repo).startswith("Vite launcher (bun run dev) · "))

    def test_project_walks_up_capped_and_cached(self) -> None:
        self.assertEqual(explain.project_of(os.path.join(self.repo, "src", "deep")), "acme.test-feat-checkout")
        self.assertIn(os.path.join(self.repo, "src", "deep"), explain._git_cache)
        self.assertIsNone(explain.project_of(self.home))           # $HOME itself never counts
        self.assertIsNone(explain.project_of("/usr/lib"))          # outside $HOME
        self.assertIsNone(explain.project_of(None))
        deep = os.path.join(self.repo, *["d"] * 10)
        os.makedirs(deep)
        self.assertIsNone(explain.project_of(deep))                # deeper than 8 levels

    def test_git_cache_bounded(self) -> None:
        for i in range(explain._GIT_CACHE_MAX + 50):
            explain.project_of(f"/nonexistent/{i}")
        self.assertLessEqual(len(explain._git_cache), explain._GIT_CACHE_MAX)

    def test_containers_units_and_browsers(self) -> None:
        dock = proc("llama-server", ["/app/llama-server", "-m", "x"],
                    "/system.slice/docker-a6884105cfcbd69c977fa28ae703ca1115c657a2b5edff560cd9fb75581f224e.scope")
        self.assertEqual(explain.label_for(dock, "/"), "llama-server (docker a6884105cfcb)")
        pod = proc("php-fpm", ["php-fpm: pool www"], APP_REL + "/lerd-php84-fpm.service/libpod-payload-53af565a30ea377f")
        self.assertEqual(explain.label_for(pod, "/var/www/html"), "PHP-FPM pool www (lerd-php84-fpm.service, podman 53af565a30ea)")
        br = proc("brave", [BRAVE, "--type=renderer"], APP_REL + "/app-graphical.slice/app-Hyprland-x.scope")
        self.assertEqual(explain.label_for(br, self.repo), "Brave renderer")      # app-* scopes and cwd ignored
        svc = proc("lerd", ["lerd", "serve-ui"], APP_REL + "/lerd-ui.service")
        self.assertEqual(explain.label_for(svc, self.home), "lerd serve-ui (lerd-ui.service)")

    def test_unit_of(self) -> None:
        self.assertEqual(explain.unit_of(APP_REL + "/lerd-mysql.service/libpod-payload-abc"), "lerd-mysql.service")
        self.assertEqual(explain.unit_of("/"), "")


class ExplainPidTest(unittest.TestCase):
    def test_explain_pid_from_fixture(self) -> None:
        fs = FakeSystem()
        try:
            with fs.env():
                fs.add_proc(1, "systemd", ["/usr/lib/systemd/systemd", "--user"], cgroup=APP_REL + "/init.scope")
                fs.add_proc(77, "node-MainThread", [NODE, "/s/node_modules/vite/dist/vite/bin/vite.js", "dev"],
                            cgroup=VITE_UNIT, ppid=1, rss_pages=100, cwd="/nonexistent")
                d = explain.explain_pid(77)
                self.assertEqual(d["tool"], "Vite dev server")
                self.assertEqual(d["unit"], "lerd-vite-acme-acme-test-feat-checkout.service")
                self.assertTrue(d["label"].startswith("Vite dev server ("))
                self.assertEqual(d["parent"], "systemd (init.scope)")
                self.assertEqual(explain.explain_pid(4242)["error"], "no such process")
                self.assertEqual(explain.explain_pid("x")["error"], "invalid pid")
                self.assertEqual(explain.explain_pid(-1)["error"], "invalid pid")
        finally:
            fs.cleanup()


if __name__ == "__main__":
    unittest.main()
