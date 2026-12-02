"""Transient systemd --user scopes for benchmark workloads.

Each workload runs as 'systemd-run --user --scope --unit=bench-<name>-<rand>'
so it lands in its own scope under app.slice (windowless, like a background
app). systemd-run execs the command after creating the scope, so the Popen pid
is the workload itself. Only units matching BENCH_UNIT_RE are ever stopped.
"""
from __future__ import annotations

import os
import re
import secrets
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence

from . import proc

BENCH_UNIT_RE = re.compile(r"^bench-[a-z0-9][a-z0-9-]{0,48}-[0-9a-f]{8}\.scope$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def make_unit_name(name: str) -> str:
    """'bench-<name>-<8 hex>.scope' with a validated name."""
    if not _NAME_RE.match(name):
        raise ValueError(f"invalid scope name: {name!r}")
    unit = f"bench-{name}-{secrets.token_hex(4)}.scope"
    assert BENCH_UNIT_RE.match(unit)
    return unit


def scope_argv(unit: str, argv: Sequence[str]) -> list[str]:
    if not BENCH_UNIT_RE.match(unit):
        raise ValueError(f"refusing non-bench unit: {unit!r}")
    if not argv or isinstance(argv, str):
        raise ValueError("argv must be a non-empty sequence")
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
            f"--unit={unit}", "--", *argv]


class ScopedProcess:
    """A workload process running in its own bench-* scope."""

    def __init__(self, name: str, argv: Sequence[str],
                 env: Mapping[str, str] | None = None,
                 stdout_path: str | None = None) -> None:
        self.unit = make_unit_name(name)
        self.argv = list(argv)
        self._env = dict(env) if env is not None else None
        self._stdout_path = stdout_path
        self._out_fh = None
        self.popen: subprocess.Popen[str] | None = None
        self.stdout = ""
        self.returncode: int | None = None
        self.started_at = 0.0

    def start(self) -> "ScopedProcess":
        if self._stdout_path:
            self._out_fh = open(self._stdout_path, "w", encoding="utf-8")
        self.popen = subprocess.Popen(
            scope_argv(self.unit, self.argv), stdin=subprocess.DEVNULL,
            stdout=self._out_fh or subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env=self._env, start_new_session=True)
        self.started_at = time.monotonic()
        return self

    @property
    def pid(self) -> int | None:
        return self.popen.pid if self.popen else None

    def running(self) -> bool:
        return self.popen is not None and self.popen.poll() is None

    def cgroup(self, host, timeout: float = 3.0) -> str | None:
        """Relative cgroup path once systemd has moved the process into the scope."""
        if not self.popen:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            path = host.pid_cgroup(self.popen.pid)
            if path and path.endswith("/" + self.unit):
                return path
            if self.popen.poll() is not None:
                return None
            time.sleep(0.02)
        return None

    def wait(self, timeout: float) -> int | None:
        """Wait for exit and collect stdout. None if still running after timeout."""
        if not self.popen:
            return None
        try:
            if self._out_fh is None:
                out, _ = self.popen.communicate(timeout=timeout)
                self.stdout += out or ""
            else:
                self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        self.returncode = self.popen.returncode
        self._close_out()
        return self.returncode

    def stop(self, grace: float = 5.0) -> None:
        """SIGTERM (workloads print their summary), then SIGKILL, then stop the unit."""
        if self.popen and self.popen.poll() is None:
            try:
                self.popen.send_signal(signal.SIGTERM)
            except OSError:
                pass
            if self.wait(grace) is None:
                try:
                    self.popen.kill()
                except OSError:
                    pass
                self.wait(grace)
        elif self.popen and self.returncode is None:
            self.wait(grace)
        stop_units([self.unit])
        self._close_out()

    def _close_out(self) -> None:
        if self._out_fh is not None:
            self._out_fh.close()
            self._out_fh = None
            if self._stdout_path and os.path.exists(self._stdout_path):
                with open(self._stdout_path, encoding="utf-8", errors="replace") as fh:
                    self.stdout = fh.read(1 << 20)


class InheritedProcess(ScopedProcess):
    """A workload that stays in the launcher's own cgroup (no systemd-run scope).

    Used to place the probe inside the focused terminal's scope so it stands in
    for the focused app. Stopping it only signals this one pid; no unit is touched.
    """

    def __init__(self, name: str, argv: Sequence[str],
                 env: Mapping[str, str] | None = None,
                 stdout_path: str | None = None) -> None:
        super().__init__(name, argv, env, stdout_path)
        self.unit = ""

    def start(self) -> "InheritedProcess":
        self.popen = subprocess.Popen(
            list(self.argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env=self._env)
        self.started_at = time.monotonic()
        return self

    def cgroup(self, host, timeout: float = 3.0) -> str | None:
        return host.pid_cgroup(self.popen.pid) if self.popen else None

    def stop(self, grace: float = 5.0) -> None:
        if self.popen and self.popen.poll() is None:
            try:
                self.popen.send_signal(signal.SIGTERM)
            except OSError:
                pass
            if self.wait(grace) is None:
                try:
                    self.popen.kill()
                except OSError:
                    pass
                self.wait(grace)
        elif self.popen and self.returncode is None:
            self.wait(grace)


def list_bench_units() -> list[str]:
    rc, out = proc.run(["systemctl", "--user", "list-units", "--all", "--plain",
                        "--no-legend", "--no-pager", "bench-*.scope"], timeout=10)
    if rc != 0:
        return []
    units = []
    for line in out.splitlines():
        fields = line.split()
        if fields and BENCH_UNIT_RE.match(fields[0]):
            units.append(fields[0])
    return units


def stop_units(units: Sequence[str]) -> None:
    safe = [u for u in units if BENCH_UNIT_RE.match(u)]
    if safe:
        proc.run(["systemctl", "--user", "stop", "--no-block", *safe], timeout=15)


def stop_all_bench_scopes(exclude: Sequence[str] = ()) -> list[str]:
    """Stop every leftover bench-* scope (never anything else). Returns stopped units."""
    units = [u for u in list_bench_units() if u not in set(exclude)]
    if units:
        proc.run(["systemctl", "--user", "stop", *units], timeout=30)
    return units
