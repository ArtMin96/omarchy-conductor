"""systemd --user / D-Bus wrappers. argv lists only, always with timeouts, never a shell.

Not for the per-tick hot path: call only on events and user actions.
"""

from __future__ import annotations

import re

from conductor.tools import _exec

UNIT_RE = re.compile(r"^[A-Za-z0-9:_.@-]{1,200}\.(service|scope|slice|timer|socket|target)$")
_PROP_RE = re.compile(r"^[A-Za-z]{1,64}$")
DEFAULT_TIMEOUT = 5.0


def valid_unit(name: str) -> bool:
    return isinstance(name, str) and bool(UNIT_RE.match(name))


def run(argv: list[str], timeout: float = DEFAULT_TIMEOUT) -> _exec.RunResult | None:
    """Run argv (no shell); None if the binary is missing or it timed out.

    Goes through _exec.run: binary pinned to system dirs (no $PATH hijack), minimal
    environment, bounded output.
    """
    return _exec.run(argv, timeout=timeout)


def start_transient_scope(name: str, pids: list[int], slice_: str, description: str,
                          cpu_weight: int | None = None) -> bool:
    """StartTransientUnit of a scope holding pids, in the given user slice.

    cpu_weight: when given, the scope is created with CPUWeight=<n>. Setting any CPU
    property makes systemd enable the cpu controller in the parent slice's
    subtree_control, so the new scope gets its own cpu.weight/cpu.max files
    (verified on systemd 262: without it, app-conductor.slice only delegates
    "memory pids").
    """
    if not valid_unit(name) or not name.endswith(".scope") or not valid_unit(slice_):
        return False
    pid_list = [str(int(p)) for p in pids if int(p) > 1]
    if not pid_list:
        return False
    props = ["PIDs", "au", str(len(pid_list)), *pid_list,
             "Slice", "s", slice_,
             "Description", "s", description[:120]]
    if cpu_weight is not None:
        props += ["CPUWeight", "t", str(max(1, min(10000, int(cpu_weight))))]
    argv = [
        "busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
        name, "fail", str(3 if cpu_weight is None else 4),
        *props,
        "0",
    ]
    r = run(argv)
    return r is not None and r.returncode == 0


def show(unit: str, props: list[str]) -> dict[str, str]:
    """systemctl --user show <unit> -p A,B -> {A: ..., B: ...}."""
    props = [p for p in props if _PROP_RE.match(p)]
    if not valid_unit(unit) or not props:
        return {}
    r = run(["systemctl", "--user", "show", unit, "-p", ",".join(props), "--"])
    if r is None or r.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in r.stdout.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k] = v
    return out


def stop_unit(unit: str) -> bool:
    if not valid_unit(unit):
        return False
    r = run(["systemctl", "--user", "stop", "--", unit], timeout=15.0)
    return r is not None and r.returncode == 0


def is_active(unit: str, user: bool = True) -> bool:
    if not valid_unit(unit):
        return False
    argv = ["systemctl"] + (["--user"] if user else []) + ["is-active", "--quiet", "--", unit]
    r = run(argv)
    return r is not None and r.returncode == 0


def list_units(pattern: str) -> list[str]:
    """Names of loaded user units matching a glob pattern (validated)."""
    if not re.match(r"^[A-Za-z0-9:_.@*-]{1,200}$", pattern):
        return []
    r = run(["systemctl", "--user", "list-units", "--plain", "--no-legend", "--all", "--", pattern])
    if r is None or r.returncode != 0:
        return []
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.split() and valid_unit(ln.split()[0])][:500]


def user_environment() -> dict[str, str]:
    """systemctl --user show-environment as a dict."""
    r = run(["systemctl", "--user", "show-environment"])
    if r is None or r.returncode != 0:
        return {}
    env: dict[str, str] = {}
    for line in r.stdout.splitlines()[:2000]:
        k, sep, v = line.partition("=")
        if sep:
            env[k] = v
    return env
