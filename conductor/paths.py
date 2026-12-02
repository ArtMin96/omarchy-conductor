"""Filesystem locations. Functions (not constants) so env overrides apply at call time."""

from __future__ import annotations

import os

_HOME = os.path.expanduser("~")


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


def config_file() -> str:
    return _env("CONDUCTOR_CONFIG", os.path.join(_HOME, ".config", "conductor", "config.toml"))


def state_dir() -> str:
    return _env("CONDUCTOR_STATE_DIR", os.path.join(_HOME, ".local", "state", "conductor"))


def runtime_dir() -> str:
    xdg = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return _env("CONDUCTOR_RUNTIME_DIR", os.path.join(xdg, "conductor"))


def socket_path() -> str:
    return os.path.join(runtime_dir(), "conductor.sock")


def ledger_path() -> str:
    return os.path.join(runtime_dir(), "ledger.json")


def history_db() -> str:
    return os.path.join(state_dir(), "history.db")


def proc_root() -> str:
    return _env("CONDUCTOR_PROC_ROOT", "/proc")


def sys_root() -> str:
    return _env("CONDUCTOR_SYS_ROOT", "/sys")


def cgroup_root() -> str:
    return _env("CONDUCTOR_CGROUP_ROOT", "/sys/fs/cgroup")


def user_root_rel() -> str:
    """User manager cgroup, relative to cgroup_root() (leading '/')."""
    uid = os.getuid()
    return f"/user.slice/user-{uid}.slice/user@{uid}.service"


def user_root() -> str:
    """Absolute path of the user manager cgroup."""
    return os.path.join(cgroup_root(), user_root_rel().lstrip("/"))


def manageable_roots_rel() -> list[str]:
    base = user_root_rel()
    return [base + "/app.slice", base + "/background.slice"]


def manageable_roots() -> list[str]:
    """Absolute paths of the ONLY subtrees Conductor may write to."""
    return [os.path.join(cgroup_root(), r.lstrip("/")) for r in manageable_roots_rel()]
