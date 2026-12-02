"""Shared fixtures for core tests (no TestCase here): fake cgroup/proc trees + env."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from typing import Iterable

UID = os.getuid()
USER_REL = f"/user.slice/user-{UID}.slice/user@{UID}.service"
APP = USER_REL + "/app.slice"
BG = USER_REL + "/background.slice"
SESSION = USER_REL + "/session.slice"

DEFAULT_FILES = {
    "cpu.weight": "100",
    "cpu.idle": "0",
    "cpu.max": "max 100000",
    "memory.high": "max",
    "cgroup.freeze": "0",
    "cgroup.procs": "",
    "cpu.stat": "usage_usec 0\nuser_usec 0\nsystem_usec 0\n",
    "memory.current": "0",
    "cgroup.controllers": "cpu memory pids",
    "cgroup.subtree_control": "cpu memory pids",
}
ENV_KEYS = ("CONDUCTOR_CGROUP_ROOT", "CONDUCTOR_PROC_ROOT", "CONDUCTOR_SYS_ROOT", "CONDUCTOR_RUNTIME_DIR",
            "CONDUCTOR_STATE_DIR", "CONDUCTOR_CONFIG")


class FakeEnv:
    """Temp dirs for cgroup root, /proc, /sys, runtime, state and config; env vars set."""

    def __init__(self) -> None:
        self.base = tempfile.mkdtemp(prefix="cdt-")
        self.cg = os.path.join(self.base, "cg")
        self.proc = os.path.join(self.base, "proc")
        self.sys = os.path.join(self.base, "sys")
        self.run = os.path.join(self.base, "run")
        self.state = os.path.join(self.base, "state")
        self.config = os.path.join(self.base, "config.toml")
        for d in (self.cg, self.proc, self.sys):
            os.makedirs(d)
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ.update({
            "CONDUCTOR_CGROUP_ROOT": self.cg, "CONDUCTOR_PROC_ROOT": self.proc,
            "CONDUCTOR_SYS_ROOT": self.sys, "CONDUCTOR_RUNTIME_DIR": self.run,
            "CONDUCTOR_STATE_DIR": self.state, "CONDUCTOR_CONFIG": self.config,
        })
        for rel in (USER_REL, APP, BG, SESSION):
            self.mkcg(rel)
        # Expected warnings/tracebacks (fail-safe tests etc.) would only add noise.
        self._logger = logging.getLogger("conductor")
        self._old_level = self._logger.level
        self._logger.setLevel(logging.CRITICAL + 1)

    def env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in ENV_KEYS}

    def path(self, rel: str, file: str = "") -> str:
        p = os.path.join(self.cg, rel.lstrip("/"))
        return os.path.join(p, file) if file else p

    def mkcg(self, rel: str, procs: Iterable[int] = (), **files: str) -> str:
        d = self.path(rel)
        os.makedirs(d, exist_ok=True)
        content = dict(DEFAULT_FILES)
        content.update({k.replace("__", "."): v for k, v in files.items()})
        content["cgroup.procs"] = "".join(f"{p}\n" for p in procs)
        for name, value in content.items():
            fp = os.path.join(d, name)
            if not os.path.exists(fp):
                with open(fp, "w") as f:
                    f.write(value + ("" if value.endswith("\n") or not value else "\n"))
        return rel

    def readf(self, rel: str, file: str) -> str:
        with open(self.path(rel, file)) as f:
            return f.read().strip()

    def setf(self, rel: str, file: str, value: str) -> None:
        with open(self.path(rel, file), "w") as f:
            f.write(value + "\n")

    def cleanup(self) -> None:
        self._logger.setLevel(self._old_level)
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.base, ignore_errors=True)
