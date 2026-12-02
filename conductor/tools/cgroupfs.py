"""cgroup v2 filesystem adapter.

Paths passed around the code base are *relative* to paths.cgroup_root() with a
leading "/" (the format of /proc/<pid>/cgroup). Reads are allowed anywhere under the
cgroup root; writes are refused unless the target resolves (no symlinks, no "..")
strictly below one of paths.manageable_roots(), the file is allowlisted and the value
passes validation.
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from typing import Callable

from conductor import paths

WRITABLE_FILES: frozenset[str] = frozenset(
    {"cpu.weight", "cpu.idle", "cpu.max", "memory.high", "cgroup.freeze"}
)
_MAX_READ = 64 * 1024
_INT_RE = re.compile(r"^[0-9]{1,19}$")
_CPU_MAX_RE = re.compile(r"^(max|[0-9]{1,19})(?: ([0-9]{1,7}))?$")


# --------------------------------------------------------------------------- paths
def normalize(path_rel: str) -> str | None:
    """Return "/a/b" for a safe relative cgroup path, or None if it is unsafe."""
    if not isinstance(path_rel, str) or "\x00" in path_rel or len(path_rel) > 4096:
        return None
    parts = [p for p in path_rel.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None
    return "/" + "/".join(parts)


def abspath(path_rel: str) -> str | None:
    rel = normalize(path_rel)
    if rel is None:
        return None
    return os.path.join(paths.cgroup_root(), rel.lstrip("/")).rstrip("/") or "/"


def relpath(path_abs: str) -> str | None:
    """Absolute filesystem path -> relative cgroup path (None if outside the root)."""
    root = os.path.normpath(paths.cgroup_root())
    p = os.path.normpath(path_abs)
    if p == root:
        return "/"
    if not p.startswith(root.rstrip("/") + "/"):
        return None
    return "/" + p[len(root):].lstrip("/")


def is_under(path: str, root: str, strict: bool = False) -> bool:
    """Component-wise prefix test. strict=True excludes path == root."""
    p = "/" + "/".join(x for x in path.split("/") if x)
    r = "/" + "/".join(x for x in root.split("/") if x)
    if p == r:
        return not strict
    return p.startswith(r.rstrip("/") + "/")


def is_manageable(path_rel: str) -> bool:
    """True if path_rel is strictly below a manageable root (lexically)."""
    rel = normalize(path_rel)
    return rel is not None and any(is_under(rel, m, strict=True) for m in paths.manageable_roots_rel())


def _safe_dir_for_write(path_rel: str) -> str | None:
    """Resolve the target dir; refuse symlinks, '..', and anything not strictly managed."""
    rel = normalize(path_rel)
    if rel is None or not is_manageable(rel):
        return None
    real_root = os.path.realpath(paths.cgroup_root())
    candidate = os.path.join(real_root, rel.lstrip("/"))
    if os.path.realpath(candidate) != candidate or not os.path.isdir(candidate):
        return None  # a symlink somewhere in the chain, or missing
    for m in paths.manageable_roots_rel():
        mroot = os.path.join(real_root, m.lstrip("/"))
        if os.path.realpath(mroot) == mroot and candidate.startswith(mroot + "/"):
            return candidate
    return None


def exists(path_rel: str) -> bool:
    p = abspath(path_rel)
    return p is not None and os.path.isdir(p)


# --------------------------------------------------------------------------- values
def validate_value(file: str, value: str) -> bool:
    """Allowlist + range validation for every value we may write."""
    if file not in WRITABLE_FILES or not isinstance(value, str):
        return False
    v = value.strip()
    if file == "cpu.weight":
        return bool(_INT_RE.match(v)) and 1 <= int(v) <= 10000
    if file in ("cpu.idle", "cgroup.freeze"):
        return v in ("0", "1")
    if file == "memory.high":
        return v == "max" or bool(_INT_RE.match(v))
    if file == "cpu.max":
        m = _CPU_MAX_RE.match(v)
        if not m:
            return False
        quota, period = m.group(1), m.group(2)
        if quota != "max" and int(quota) < 1000:
            return False
        return period is None or 1000 <= int(period) <= 1_000_000
    return False


# --------------------------------------------------------------------------- read/write
def _read_file(path_abs: str) -> str | None:
    try:
        with open(path_abs, "rb") as f:
            return f.read(_MAX_READ).decode("utf-8", "replace")
    except OSError:
        return None


def read(path_rel: str, file: str) -> str | None:
    """Stripped content of <cgroup>/<file>, or None."""
    p = abspath(path_rel)
    if p is None or "/" in file or file in ("", ".", ".."):
        return None
    text = _read_file(os.path.join(p, file))
    return None if text is None else text.strip()


def write(path_rel: str, file: str, value: str) -> bool:
    """Write an allowlisted, validated value below the manageable roots. Never raises."""
    if not validate_value(file, value):
        return False
    d = _safe_dir_for_write(path_rel)
    if d is None:
        return False
    try:
        fd = os.open(os.path.join(d, file), os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        os.write(fd, value.strip().encode() + b"\n")
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- listing
def list_cgroups(root_rel: str = "/") -> list[str]:
    """root_rel and all descendant cgroups (relative paths). Never follows symlinks."""
    start = abspath(root_rel)
    rel0 = normalize(root_rel)
    if start is None or rel0 is None or not os.path.isdir(start):
        return []
    out: list[str] = [rel0]
    stack: deque[tuple[str, str]] = deque([(start, rel0)])
    while stack:
        d, rel = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        child = (rel.rstrip("/") + "/" + e.name)
                        out.append(child)
                        stack.append((e.path, child))
        except OSError:
            continue
    return out


def _parse_pids(text: str | None) -> list[int]:
    if not text:
        return []
    return [int(x) for x in text.split() if x.isdigit()]


def pids(path_rel: str, recursive: bool = True) -> list[int]:
    """PIDs in cgroup.procs of path_rel (and descendants when recursive)."""
    targets = list_cgroups(path_rel) if recursive else [path_rel]
    out: list[int] = []
    for t in targets:
        out.extend(_parse_pids(read(t, "cgroup.procs")))
    return out


def cgroup_of(pid: int) -> str:
    """cgroup v2 path of pid ("" if unknown)."""
    try:
        with open(os.path.join(paths.proc_root(), str(int(pid)), "cgroup"), "rb") as f:
            data = f.read(_MAX_READ).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""
    for line in data.splitlines():
        if line.startswith("0::"):
            return line[3:].strip()
    return ""


# --------------------------------------------------------------------------- parsing
def parse_psi(text: str | None) -> dict[str, dict[str, float]]:
    """'some avg10=1.0 avg60=...' lines -> {"some": {"avg10": 1.0, ...}, "full": {...}}."""
    out: dict[str, dict[str, float]] = {}
    if not text:
        return out
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        if kind not in ("some", "full"):
            continue
        vals: dict[str, float] = {}
        for tok in rest.split():
            k, _, v = tok.partition("=")
            try:
                vals[k] = float(v)
            except ValueError:
                continue
        out[kind] = vals
    return out


def read_psi(path_rel: str, resource: str) -> dict[str, dict[str, float]]:
    """PSI of a cgroup; resource in cpu|memory|io."""
    if resource not in ("cpu", "memory", "io"):
        return {}
    return parse_psi(read(path_rel, f"{resource}.pressure"))


def read_cpu_usage_usec(path_rel: str) -> int | None:
    text = read(path_rel, "cpu.stat")
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("usage_usec "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def read_int(path_rel: str, file: str) -> int | None:
    v = read(path_rel, file)
    if v is None or not _INT_RE.match(v):
        return None
    return int(v)


# --------------------------------------------------------------------------- move back
def move_pid(pid: int, path_rel: str) -> tuple[bool, str]:
    """Write pid into <path_rel>/cgroup.procs. Never raises.

    Only for cgroups strictly below a manageable root, reached without symlinks, that
    still exist and whose cgroup.procs is owned by us (systemd delegates the user
    manager's subtree to the user; anything else is refused). Returns (ok, reason)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False, "bad pid"
    d = _safe_dir_for_write(path_rel)
    if d is None:
        return False, "cgroup gone or not manageable"
    fp = os.path.join(d, "cgroup.procs")
    try:
        st = os.lstat(fp)
    except OSError as e:
        return False, f"cannot stat cgroup.procs: {e.strerror or e}"
    if st.st_uid != os.getuid():
        return False, "cgroup.procs not owned by us"
    try:
        fd = os.open(fp, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        return False, f"cannot open cgroup.procs: {e.strerror or e}"
    try:
        os.write(fd, f"{pid}\n".encode())
        return True, "moved"
    except OSError as e:
        return False, f"write failed: {e.strerror or e}"
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- isolate
_isolate_counter = 0


_SLICE_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,100}\.slice$")


def slice_rel(slice_: str) -> str | None:
    """Relative cgroup path of a user slice name (systemd '-' nesting), e.g.
    app-conductor.slice -> <user_root>/app.slice/app-conductor.slice."""
    if not _SLICE_RE.match(slice_ or ""):
        return None
    stem = slice_[: -len(".slice")]
    parts = stem.split("-")
    chain = ["-".join(parts[: i + 1]) + ".slice" for i in range(len(parts))]
    return paths.user_root_rel() + "/" + "/".join(chain)


SCOPE_APPEAR_S = 3.0      # how long isolate_pids waits for systemd to create the scope


def _elsewhere(pid: int, path_rel: str) -> bool:
    """pid is alive and NOT (yet) in path_rel or below it."""
    cg = cgroup_of(pid)
    return bool(cg) and not (cg == path_rel or cg.startswith(path_rel + "/"))


def wait_attached(path_rel: str, pids: list[int], timeout_s: float, step_s: float = 0.005) -> bool:
    """Poll until every pid that is still alive sits in path_rel (or below it), or
    *timeout_s* passes. systemd creates a new scope's cgroup first and attaches the
    processes after that, so "the cgroup exists" alone does not mean "moved"."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if exists(path_rel):
            inside = set(_parse_pids(read(path_rel, "cgroup.procs")))
            if not any(p not in inside and _elsewhere(p, path_rel) for p in pids):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(step_s)


def isolate_pids(
    pids: list[int],
    label: str,
    slice: str = "background.slice",
    _start: Callable[..., bool] | None = None,
    before_start: Callable[[str], bool] | None = None,
    wait_s: float | None = None,
) -> str | None:
    """Move pids into a new transient scope in *slice* via systemd.

    The scope is created with CPUWeight=100 (the kernel default) so systemd delegates
    the cpu controller to it and the ledger can demote it on its own. *slice* must
    resolve under a manageable root (app.slice/… or background.slice/…).

    Write-ahead: *before_start(scope_path)* is called with the scope's final relative
    path BEFORE systemd is asked to move anything; the caller persists the move record
    there (Ledger.record_move). If it returns False nothing is moved. So a daemon that
    stops or crashes at any point after this call still finds the record and can move
    the processes back.

    StartTransientUnit only queues the start job: the cgroup appears a few ms after
    busctl returns and the processes are attached after that. With the real systemd
    backend this waits up to SCOPE_APPEAR_S (or *wait_s*) until every live pid is in
    the scope, so callers normally see a finished move.

    Returns the new scope's relative cgroup path, or None on failure. The move is
    undone with move_pid(); once the scope is empty systemd collects it.
    """
    global _isolate_counter
    clean = sorted({int(p) for p in pids if isinstance(p, int) and p > 1})[:256]
    if not clean:
        return None
    _isolate_counter += 1
    name = f"conductor-isolated-{clean[0]}-{_isolate_counter}.scope"
    real_start = _start is None
    if _start is None:
        from conductor.tools import systemd
        _start = systemd.start_transient_scope
    parent = slice_rel(slice)
    if parent is None or not any(parent == r or is_under(parent, r) for r in paths.manageable_roots_rel()):
        return None
    rel = parent + "/" + name
    if before_start is not None and not before_start(rel):
        return None
    desc = "Conductor: isolated " + "".join(c for c in str(label)[:80] if c.isprintable())
    if not _start(name, clean, slice, desc, cpu_weight=100):
        return None
    if wait_s is None:
        wait_s = SCOPE_APPEAR_S if real_start else 0.0
    if wait_s > 0:
        wait_attached(rel, clean, wait_s)
    return rel
