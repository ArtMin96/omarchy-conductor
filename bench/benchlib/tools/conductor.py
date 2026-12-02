"""Adapters for the Conductor daemon: its CLI, the installed service, a private instance.

All CLI calls are argv lists with timeouts. Nothing here decides *when* to
toggle; scenarios/runner do that.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence

from . import proc
from .scopes import ScopedProcess

MODES = ("monitor", "advise", "active")
SERVICE = "conductor.service"
GOVERNORS = ("focus_boost", "background_tamer", "thermal_guard", "memory_guard")


def default_cli_argv() -> list[str] | None:
    found = shutil.which("conductor")
    if found:
        return [found]
    local = os.path.expanduser("~/.local/bin/conductor")
    return [local] if os.access(local, os.X_OK) else None


def _unwrap(payload: object) -> object:
    """Accept both a bare JSON value and an IPC-style {'ok', 'data'} wrapper."""
    if isinstance(payload, dict) and "ok" in payload and "data" in payload:
        return payload["data"]
    return payload


class ConductorCLI:
    """Runs 'conductor <subcommand>' with an optional private environment."""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str] | None = None) -> None:
        self.argv = list(argv)
        self.env = dict(env) if env is not None else None

    def _run(self, *args: str, timeout: float = 15.0) -> tuple[int, str]:
        return proc.run([*self.argv, *args], timeout=timeout, env=self.env)

    def _json(self, *args: str) -> object | None:
        rc, out = self._run(*args)
        if rc != 0 or not out.strip():
            return None
        try:
            return _unwrap(json.loads(out))
        except json.JSONDecodeError:
            return None

    def status(self) -> dict | None:
        data = self._json("status", "--json")
        return data if isinstance(data, dict) else None

    def state(self) -> dict | None:
        """{'enabled': bool, 'mode': str} or None when the daemon is unreachable."""
        st = self.status()
        if not st or "enabled" not in st or st.get("mode") not in MODES:
            return None
        return {"enabled": bool(st["enabled"]), "mode": str(st["mode"])}

    def set_master(self, on: bool) -> bool:
        return self._run("on" if on else "off")[0] == 0

    def set_mode(self, mode: str) -> bool:
        if mode not in MODES:
            raise ValueError(mode)
        return self._run("mode", mode)[0] == 0

    def apply_state(self, enabled: bool, mode: str) -> bool:
        """Mode first, then master, so turning ON never briefly runs in an old mode."""
        ok = self.set_mode(mode)
        return self.set_master(enabled) and ok

    def actions(self, since_s: float, not_before: float | None = None) -> list[dict]:
        secs = max(1, int(since_s + 0.999))
        data = self._json("actions", "--since", f"{secs}s", "--json")
        if data is None:
            data = self._json("actions", "--since", str(secs), "--json")
        if isinstance(data, dict):
            data = data.get("actions")
        if not isinstance(data, list):
            return []
        out = [a for a in data if isinstance(a, dict)]
        if not_before is not None:
            out = [a for a in out if not isinstance(a.get("ts"), (int, float))
                   or a["ts"] >= not_before]
        return out[:1000]


class ServiceControl:
    """Start/stop conductor.service itself, so OFF means 'the daemon does not exist'.

    stop() captures the ledger first, stops the unit (the daemon reverts on
    SIGTERM, ExecStopPost runs 'revert --ledger-only'), then verifies: the
    ledger file is gone or empty and every ledger target is back at its
    recorded original value.
    """

    def __init__(self, cli: ConductorCLI, cgroup_root: str = "/sys/fs/cgroup") -> None:
        self.cli = cli
        self.cgroup_root = cgroup_root

    @staticmethod
    def ledger_path() -> str:
        return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
                            "conductor", "ledger.json")

    def ledger_entries(self) -> list[dict]:
        try:
            with open(self.ledger_path(), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return []
        ents = data.get("entries") if isinstance(data, dict) else None
        return [e for e in ents or [] if isinstance(e, dict)]

    def is_active(self) -> bool:
        rc, out = proc.run(["systemctl", "--user", "is-active", SERVICE], timeout=10)
        return out.strip() == "active"

    def _read(self, target: str, file: str) -> str | None:
        p = os.path.normpath(os.path.join(self.cgroup_root, target.lstrip("/"), file))
        if not p.startswith(self.cgroup_root + os.sep):
            return None
        try:
            with open(p, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return None

    def stop(self, timeout: float = 30.0) -> dict:
        before = self.ledger_entries()
        rc, _ = proc.run(["systemctl", "--user", "stop", SERVICE], timeout=timeout)
        deadline = time.monotonic() + 10.0
        while self.is_active() and time.monotonic() < deadline:
            time.sleep(0.2)
        after = self.ledger_entries()
        leftovers = []
        for e in before:
            cur = self._read(str(e.get("target", "")), str(e.get("file", "")))
            orig = str(e.get("original", ""))
            if cur is not None and cur != orig:
                leftovers.append({"target": e.get("target"), "file": e.get("file"),
                                  "original": orig, "now": cur})
        return {"stopped": rc == 0 and not self.is_active(), "ledger_before": len(before),
                "ledger_after": len(after), "ledger_file_exists": os.path.exists(self.ledger_path()),
                "not_reverted": leftovers,
                "clean": rc == 0 and not after and not leftovers}

    def start(self, timeout: float = 30.0) -> bool:
        proc.run(["systemctl", "--user", "start", SERVICE], timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.cli.state()
            if st is not None:
                return True
            time.sleep(0.5)
        return False


def installed_daemon_pid() -> int | None:
    rc, out = proc.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", SERVICE],
                       timeout=10)
    try:
        pid = int(out.strip()) if rc == 0 else 0
    except ValueError:
        pid = 0
    return pid or None


class InstalledDaemon:
    """The user's conductor.service, driven via its CLI."""

    kind = "installed"
    can_activate = True

    def __init__(self, cli: ConductorCLI) -> None:
        self.cli = cli

    def pid(self) -> int | None:
        return installed_daemon_pid()

    def close(self) -> None:
        pass


class PrivateDaemon:
    """A throwaway daemon from the repo, with temp config/state/runtime dirs.

    It runs in a bench-daemon-* scope, in 'monitor' mode unless allow_active,
    so it never fights an installed instance over cgroups.
    """

    kind = "private"

    def __init__(self, repo_root: str, mode: str = "monitor", allow_active: bool = False,
                 python: str = "/usr/bin/python3", tmp_parent: str | None = None) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        self.can_activate = allow_active
        self.mode = mode if (mode != "active" or allow_active) else "monitor"
        self.repo_root = repo_root
        self.python = python
        parent = tmp_parent or os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        self.tmp = tempfile.mkdtemp(prefix="conductor-bench-", dir=parent)
        os.chmod(self.tmp, 0o700)
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": repo_root,
            "CONDUCTOR_CONFIG": os.path.join(self.tmp, "config.toml"),
            "CONDUCTOR_STATE_DIR": os.path.join(self.tmp, "state"),
            "CONDUCTOR_RUNTIME_DIR": os.path.join(self.tmp, "run"),
        })
        self.env = env
        self.cli = ConductorCLI([python, "-m", "conductor"], env=env)
        self.scope: ScopedProcess | None = None

    @staticmethod
    def available(repo_root: str) -> bool:
        return os.path.isfile(os.path.join(repo_root, "conductor", "__main__.py"))

    def config_text(self) -> str:
        """Private config: governing controllers stay disabled unless allow_active."""
        lines = ["enabled = true", f'mode = "{self.mode}"', "", "[scheduler]", "enabled = false"]
        if not self.can_activate:
            for name in GOVERNORS:
                lines += ["", f"[{name}]", "enabled = false"]
        return "\n".join(lines) + "\n"

    def start(self, timeout: float = 15.0) -> bool:
        """Start and verify the daemon honours our mode; stops it again otherwise."""
        with open(self.env["CONDUCTOR_CONFIG"], "w", encoding="utf-8") as fh:
            fh.write(self.config_text())
        self.scope = ScopedProcess("daemon", [self.python, "-m", "conductor", "daemon"],
                                   env=self.env,
                                   stdout_path=os.path.join(self.tmp, "daemon.log")).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.scope.running():
                return False
            state = self.cli.state()
            if state is not None:
                if state["mode"] == self.mode:
                    return True
                self.scope.stop()          # config not honoured: never leave it governing
                return False
            time.sleep(0.5)
        return False

    def pid(self) -> int | None:
        return self.scope.pid if self.scope and self.scope.running() else None

    def close(self) -> None:
        try:
            if self.scope:
                self.scope.stop(grace=10.0)
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)
