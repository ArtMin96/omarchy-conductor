"""Single-instance lock: one governing daemon per user (flock on runtime_dir/conductor.lock).

The daemon takes the lock BEFORE it reads or recovers the ledger and holds it for its
whole lifetime (the fd is O_CLOEXEC, so helpers never inherit it). `revert --ledger-only`
(also run by the unit's ExecStopPost) takes the same lock, so it can never revert the
changes of a live daemon. The lock dies with the process: a crashed daemon never
leaves a stale lock behind.
"""

from __future__ import annotations

import errno
import fcntl
import os
import time

from conductor import paths

EXIT_LOCKED = 75          # EX_TEMPFAIL: another daemon holds the lock (RestartPreventExitStatus)


class LockBusy(RuntimeError):
    def __init__(self, path: str, holder: int | None) -> None:
        self.path = path
        self.holder = holder
        who = f" (pid {holder})" if holder else ""
        super().__init__(f"another conductor daemon is running{who}: {path} is locked")


def lock_path() -> str:
    return os.path.join(paths.runtime_dir(), "conductor.lock")


def _open(path: str) -> int:
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)


def _holder(fd: int) -> int | None:
    try:
        raw = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
        pid = int(raw)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


class InstanceLock:
    """flock(LOCK_EX) on the lock file; release() or process exit drops it."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or lock_path()
        self.fd: int | None = None

    def acquire(self, wait_s: float = 0.0, write_pid: bool = True) -> "InstanceLock":
        """Take the lock, polling for up to wait_s seconds. Raises LockBusy."""
        fd = _open(self.path)
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    holder = _holder(fd)
                    os.close(fd)
                    raise LockBusy(self.path, holder) from None
                time.sleep(0.1)
        if write_pid:
            try:
                os.ftruncate(fd, 0)
                os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
            except OSError:
                pass
        self.fd = fd
        return self

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "InstanceLock":
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def held_by_other(path: str | None = None) -> int | None:
    """Pid (or -1 when unknown) of a live process holding the lock, else None."""
    p = path or lock_path()
    try:
        fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return _holder(fd) or -1
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)
