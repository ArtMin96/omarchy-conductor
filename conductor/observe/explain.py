"""Human labels for processes: "what is this, really?"

Resolves runtime wrappers (node, node-MainThread, bun, python, java, sh, ...) to the
real tool (Vite, tsserver, Gradle daemon, an MCP server, a Brave renderer, ...) and
appends project context (git repo/worktree basename of the cwd) and the systemd unit.

Pure string work except project_of() (stat calls, cached per directory) and
explain_pid() (reads /proc through tools.procfs). Never raises on odd input:
cmdlines are untrusted and only ever used as data.
"""

from __future__ import annotations

import os
import re
from collections import OrderedDict

from conductor.model import ProcInfo
from conductor.tools import procfs

SEP = " · "
ELLIPSIS = "…"
MAX_LABEL = 160
_GIT_DEPTH = 8
_GIT_CACHE_MAX = 1024
_git_cache: OrderedDict[str, str | None] = OrderedDict()
_HOME = os.path.realpath(os.path.expanduser("~"))

_BROWSERS = {
    "brave": "Brave", "brave-browser": "Brave", "chrome": "Chrome", "google-chrome": "Chrome",
    "google-chrome-stable": "Chrome", "chromium": "Chromium", "chromium-browser": "Chromium",
}
_ELECTRON = {"code": "VS Code", "code-oss": "VS Code", "electron": "Electron", "cursor": "Cursor",
             "obsidian": "Obsidian", "slack": "Slack", "discord": "Discord"}
_FIREFOX_COMMS = {"isolated web co", "web content", "webextensions", "rdd process",
                  "socket process", "privileged cont", "utility process", "forkserver"}
_NODE_RUNTIMES = {"node", "nodejs", "bun", "deno", "npx", "bunx", "pnpm", "yarn", "npm", "tsx", "ts-node"}
_SHELLS = {"sh", "bash", "dash", "zsh", "fish"}
_PASSTHROUGH = {"env", "nice", "ionice", "timeout", "nohup", "setsid", "stdbuf", "chrt", "taskset", "exec"}
_MCP_RE = re.compile(r"(?:^|[^a-z0-9])mcp(?:[^a-z0-9]|$)|modelcontextprotocol")
_DOCKER_RE = re.compile(r"docker-([0-9a-f]{12})[0-9a-f]*\.scope")
_PODMAN_RE = re.compile(r"libpod-(?:payload-|conmon-)?([0-9a-f]{12})")
_PY_RE = re.compile(r"^python[0-9.]*$")
_RUN_VERBS = ("bun run", "npm run", "pnpm run", "yarn run")

# package / script name -> label (node ecosystem), checked against the resolved package.
_NODE_TOOLS: dict[str, str] = {
    "vite": "Vite dev server", "next": "Next.js dev server", "webpack": "Webpack",
    "webpack-cli": "Webpack", "webpack-dev-server": "Webpack dev server",
    "typescript-language-server": "TypeScript language server",
    "tsserver": "TypeScript language server (tsserver)",
    "tsc": "TypeScript compiler (tsc)", "eslint": "ESLint", "eslint_d": "ESLint daemon",
    "intelephense": "Intelephense (PHP language server)", "vitest": "Vitest", "jest": "Jest",
    "esbuild": "esbuild", "turbo": "Turborepo", "nodemon": "nodemon", "prettier": "Prettier",
    "nuxt": "Nuxt dev server", "astro": "Astro dev server", "storybook": "Storybook",
    "rollup": "Rollup", "tailwindcss": "Tailwind CSS", "vp": "Vite launcher (vp)",
}
_DEV_SERVERS = ("vite", "next", "nuxt", "astro")


def _base(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def unit_of(cgroup: str) -> str:
    """Deepest path component ending in .scope/.service ("" if none)."""
    for part in reversed(cgroup.split("/")):
        if part.endswith(".scope") or part.endswith(".service"):
            return part
    return ""


def container_of(cgroup: str) -> tuple[str, str] | None:
    """("docker"|"podman", short id) when the cgroup belongs to a container."""
    m = _DOCKER_RE.search(cgroup)
    if m:
        return "docker", m.group(1)
    m = _PODMAN_RE.search(cgroup)
    if m:
        return "podman", m.group(1)
    return None


def project_of(cwd: str | None) -> str | None:
    """Basename of the git repo/worktree containing cwd.

    Walks up at most 8 levels and only below $HOME (a dotfiles repo in $HOME must not
    label every shell). Cached per directory in a bounded LRU.
    """
    if not cwd or not cwd.startswith("/") or "\0" in cwd:
        return None
    if cwd in _git_cache:
        _git_cache.move_to_end(cwd)
        return _git_cache[cwd]
    found: str | None = None
    d = os.path.normpath(cwd)
    for _ in range(_GIT_DEPTH):
        if not d.startswith(_HOME + "/"):
            break
        try:
            if os.path.lexists(d + "/.git"):
                found = _base(d)
                break
        except (OSError, ValueError):
            break
        d = os.path.dirname(d)
    _git_cache[cwd] = found
    if len(_git_cache) > _GIT_CACHE_MAX:
        _git_cache.popitem(last=False)
    return found


def _arg_value(argv: list[str], prefix: str) -> str:
    for a in argv:
        if a.startswith(prefix):
            return a[len(prefix):]
    return ""


def _browser(name: str, argv: list[str]) -> str:
    kind = _arg_value(argv, "--type=")
    if not kind:
        return name
    if kind == "renderer":
        return f"{name} extension" if "--extension-process" in argv else f"{name} renderer"
    if kind == "gpu-process":
        return f"{name} GPU process"
    if kind == "utility":
        sub = _arg_value(argv, "--utility-sub-type=").split(".mojom", 1)[0].rsplit(".", 1)[-1]
        return f"{name} utility ({sub[:24]})" if sub else f"{name} utility"
    if kind == "zygote":
        return f"{name} zygote"
    if kind == "crashpad-handler":
        return f"{name} crash handler"
    return f"{name} {kind[:24]}"


def _first_positional(args: list[str], skip_with_value: frozenset[str] = frozenset()) -> int:
    """Index of the first non-option argument in args (-1 if none)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in skip_with_value:
            i += 2
            continue
        if not a.startswith("-"):
            return i
        i += 1
    return -1


def _node_package(script: str) -> str:
    """'/x/node_modules/@scope/pkg/dist/cli.js' -> '@scope/pkg'; '.bin/vite' -> 'vite'."""
    if "/node_modules/" in script:
        rest = script.rsplit("/node_modules/", 1)[1].split("/")
        if rest[0] == ".bin" and len(rest) > 1:
            return rest[1]
        if rest[0].startswith("@") and len(rest) > 1:
            return f"{rest[0]}/{rest[1]}"
        return rest[0]
    return _base(script)


def _mcp_name(argv: list[str]) -> str | None:
    """Name of an MCP server if one of the first arguments mentions mcp."""
    for i, a in enumerate(argv[:16]):
        if a.startswith("--") and "=" in a:
            continue
        b = _base(a)
        if "/node_modules/" in a:           # .../node_modules/@scope/mcp-pkg/dist/index.js
            pkg = _node_package(a)
            b, low = _base(pkg), pkg.lower()
        else:
            low = b.lower()
        if len(low) > 80 or not _MCP_RE.search(low):
            continue
        if low == "mcp" and i > 0:
            return _base(argv[0])
        for ext in (".js", ".mjs", ".cjs", ".py", ".ts"):
            if b.endswith(ext):
                b = b[: -len(ext)]
        return b
    return None


def _node_tool(runtime: str, args: list[str]) -> str:
    pos = _first_positional(args)
    if pos < 0:
        return runtime
    script, rest = args[pos], args[pos + 1:]
    if runtime in ("bun", "npm", "pnpm", "yarn") and script == "run" and rest:
        verb = next((a for a in rest if not a.startswith("-")), "")
        return f"{runtime} run {verb[:40]}".rstrip()
    pkg = _node_package(script)
    low = script.lower()
    if "tsserver" in low:
        return _NODE_TOOLS["tsserver"]
    if pkg == "typescript" or pkg == "tsc":
        return "TypeScript compiler (tsc)" + (" --watch" if ("-w" in rest or "--watch" in rest) else "")
    if pkg == "@anthropic-ai/claude-code":
        return "Claude Code"
    if "eslint" in pkg.lower() or "eslintserver" in low:
        return "ESLint server" if "server" in low else _NODE_TOOLS.get(pkg, "ESLint")
    key = pkg[:-3] if pkg.endswith(".js") else pkg
    tool = _NODE_TOOLS.get(key)
    if tool:
        verb = next((a for a in rest if not a.startswith("-")), "")
        if key in _DEV_SERVERS and verb in ("build", "preview"):
            return tool.replace(" dev server", "") + " " + verb
        if key == "vp" and verb:
            return f"Vite launcher (vp {verb[:20]})"
        return tool
    return f"{runtime}: {key[:60]}"


def _java_tool(argv: list[str]) -> str:
    text = " ".join(argv[1:64])
    if "GradleDaemon" in text or "org.gradle.launcher.daemon" in text:
        return "Gradle daemon"
    if "GradleWrapperMain" in text or "org.gradle.launcher" in text or "gradle-launcher" in text:
        return "Gradle (client)"
    if "KotlinCompileDaemon" in text or "kotlin-daemon" in text:
        return "Kotlin compile daemon"
    if "kotlin" in text.lower() and "language-server" in text.lower():
        return "Kotlin language server"
    args = argv[1:]
    if "-jar" in args:
        j = args.index("-jar")
        if j + 1 < len(args):
            return f"java: {_base(args[j + 1])[:60]}"
    pos = _first_positional(args, frozenset({"-cp", "-classpath", "--class-path", "--module-path",
                                             "-p", "--add-opens", "--add-exports"}))
    return f"java: {args[pos].rsplit('.', 1)[-1][:60]}" if pos >= 0 else "java"


def _python_tool(runtime: str, args: list[str]) -> str:
    if "-m" in args:
        j = args.index("-m")
        if j + 1 < len(args):
            return f"python -m {args[j + 1][:60]}"
    if "-c" in args:
        return "python -c"
    pos = _first_positional(args, frozenset({"-W", "-X"}))
    if pos < 0:
        return runtime
    name = _base(args[pos])
    return f"python {name[:60]}" if name.endswith(".py") else name[:60]


def _shell_tool(shell: str, args: list[str], depth: int) -> str:
    if "-c" in args:
        j = args.index("-c")
        cmd = args[j + 1] if j + 1 < len(args) else ""
        inner = cmd.split()[:32]
        if inner and depth < 2:
            sub = describe(_base(inner[0])[:15], inner, "", depth + 1)
            if sub and sub != _base(inner[0])[:15]:
                return sub
        return f"{shell} -c: {cmd[:48]}"
    pos = _first_positional(args)
    if pos >= 0:
        return f"{_base(args[pos])[:60]} ({shell})"
    return f"{shell} shell"


def describe(comm: str, argv: list[str], unit: str = "", depth: int = 0) -> str:
    """The tool a process really is, without project/unit context."""
    if not argv:
        return comm or "?"
    lcomm = comm.lower()
    # Processes that rewrite argv into one string ("php-fpm: pool www", "postgres: ...").
    if len(argv) == 1 and " " in argv[0]:
        head = argv[0]
        if head.startswith("php-fpm"):
            if "pool " in head:
                return "PHP-FPM pool " + head.split("pool ", 1)[1].split(" ")[0][:32]
            return "PHP-FPM master"
        if lcomm.startswith("postgres"):
            return "PostgreSQL" + (": " + head.split(":", 1)[1].strip()[:40] if ":" in head else "")
        argv = head.split()[:64]
    a0 = _base(argv[0])
    low0 = a0.lower()
    # Exec wrappers: look through to the real program.
    while low0 in _PASSTHROUGH and len(argv) > 1 and depth < 4:
        pos = _first_positional(argv[1:], frozenset({"-n", "-c", "-p", "-k", "-s", "-u"}))
        if pos < 0:
            break
        argv = argv[1 + pos:]
        a0 = _base(argv[0])
        low0 = a0.lower()
        depth += 1
    if low0 in _BROWSERS or lcomm in _BROWSERS:
        return _browser(_BROWSERS.get(low0) or _BROWSERS[lcomm], argv)
    if low0 == "chrome_crashpad_handler" or lcomm.startswith("chrome_crashpad"):
        return "Browser crash handler"
    if low0 in _ELECTRON and any(a.startswith("--type=") for a in argv):
        return _browser(_ELECTRON[low0], argv)
    if lcomm in _FIREFOX_COMMS or (low0 == "firefox" and "-contentproc" in argv):
        return "Firefox content process"
    if low0 == "firefox":
        return "Firefox"
    for a in argv[:3]:
        b = _base(a)
        if b.startswith("omarchy-agent-usage-"):
            what = b[len("omarchy-agent-usage-"):][:32]
            return "Omarchy Agents usage updater" if what == "update" else f"Omarchy Agents collector ({what})"
    if lcomm.startswith("omarchy-agent-u"):
        return "Omarchy Agents collector"
    if low0 == "claude" or lcomm == "claude":
        return "Claude Code"
    mcp = _mcp_name(argv)
    if mcp:
        return f"MCP server: {mcp[:48]}"
    if low0 in _NODE_RUNTIMES or low0.startswith("node") or lcomm.startswith("node-") or lcomm == "node":
        return _node_tool("node" if low0.startswith("node") else low0, argv[1:])
    if low0 in _NODE_TOOLS:  # e.g. node_modules/.bin/vite executed directly
        return _node_tool("node", argv)
    if low0 == "java" or lcomm == "java":
        return _java_tool(argv)
    if _PY_RE.match(low0):
        return _python_tool(low0, argv[1:])
    if low0 in _SHELLS:
        return _shell_tool(low0, argv[1:], depth)
    if low0 in ("just", "make"):
        verb = " ".join(a for a in argv[1:3] if not a.startswith("-"))
        return f"{low0} {verb[:48]}".strip()
    if low0 == "next-server" or lcomm == "next-server":
        return "Next.js server"
    if low0.startswith("php-fpm"):
        return "PHP-FPM"
    if low0 == "intelephense":
        return _NODE_TOOLS["intelephense"]
    if low0 == "lerd" and len(argv) > 1 and not argv[1].startswith("-"):
        return f"lerd {argv[1][:32]}"
    return comm or a0


def _short_unit(unit: str) -> str:
    return unit if len(unit) <= 28 else f"{unit[:10]}{ELLIPSIS}{unit.rsplit('.', 1)[-1]}"


def label_for(proc: ProcInfo, cwd: str | None) -> str:
    """'<tool> · <project> (<unit>)', e.g.
    'Vite dev server · acme.test-feat-checkout (lerd-vite-…service)'."""
    try:
        tool = describe(proc.comm, proc.cmdline, proc.unit)
        unit = proc.unit or unit_of(proc.cgroup)
        container = container_of(proc.cgroup)
        is_browser = tool.startswith(("Brave", "Chrome", "Chromium", "Firefox", "VS Code", "Browser"))
        project = None if (container or is_browser) else project_of(cwd)
        if unit.startswith("lerd-vite-") and tool.startswith(_RUN_VERBS):
            tool = f"Vite launcher ({tool})"
        out = tool
        if project:
            out += SEP + project
        suffix: list[str] = []
        if unit and not unit.startswith("app-") and not unit.startswith("docker-"):
            suffix.append(_short_unit(unit) if project else unit)
        if container:
            suffix.append(f"{container[0]} {container[1]}")
        if suffix:
            out += f" ({', '.join(suffix)})"
        return out[:MAX_LABEL]
    except Exception:  # untrusted input must never break sampling
        return (proc.comm or "?")[:MAX_LABEL]


def _proc_for(pid: int) -> tuple[ProcInfo, str | None, procfs.PidStat] | None:
    st = procfs.read_stat(pid)
    if st is None:
        return None
    cgroup = procfs.read_cgroup(pid)
    proc = ProcInfo(pid=pid, ppid=st.ppid, comm=st.comm.decode("utf-8", "replace"),
                    cmdline=procfs.read_cmdline(pid), cpu_pct=0.0, rss_kb=st.rss_kb,
                    cgroup=cgroup, unit=unit_of(cgroup), starttime=st.starttime)
    cwd = procfs.read_cwd(pid)
    proc.label = label_for(proc, cwd)
    return proc, cwd, st


def explain_pid(pid: int) -> dict:
    """Everything we can tell about one pid (fresh reads; only git roots are cached)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return {"pid": None, "error": "invalid pid"}
    if pid <= 0:
        return {"pid": pid, "error": "invalid pid"}
    got = _proc_for(pid)
    if got is None:
        return {"pid": pid, "error": "no such process"}
    proc, cwd, st = got
    parent = _proc_for(proc.ppid) if proc.ppid > 0 else None
    container = container_of(proc.cgroup)
    return {
        "pid": pid, "ppid": proc.ppid, "comm": proc.comm, "label": proc.label,
        "tool": describe(proc.comm, proc.cmdline, proc.unit), "project": project_of(cwd),
        "cmdline": " ".join(proc.cmdline)[:2048], "cwd": cwd, "cgroup": proc.cgroup,
        "unit": proc.unit, "container": f"{container[0]} {container[1]}" if container else None,
        "rss_kb": proc.rss_kb, "starttime": proc.starttime, "kernel_thread": st.kthread,
        "parent": parent[0].label if parent else "",
    }
