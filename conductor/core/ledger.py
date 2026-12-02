"""Ledger: the safety core. Every system change goes through here and is reversible.

Per (target, file) we keep the ORIGINAL value (captured once) and an owner stack of
the actions currently holding it (at most one per module). The effective value is
the top of the stack (last writer wins). Reverting a module pops its entry; the
original is restored only when no other module still holds that (target, file),
otherwise the next owner's value is re-applied.

State is persisted atomically to ledger.json (0600) after every change so a crashed
daemon's changes are reverted on the next start (or by `conductor revert --ledger-only`).

Process moves (background_tamer isolation) are recorded too: per isolated scope, each
moved pid with its starttime and ORIGINAL cgroup. Undoing a move writes every process
still in the scope back to its original cgroup (cgroupfs.move_pid); a process forked
after the move goes where its nearest recorded ancestor came from. The empty scope is
then collected by systemd. Every revert path (module, target, all, crash recovery,
`revert --ledger-only`) undoes moves after restoring cgroup values.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict
from typing import Any

from conductor.model import Action
from conductor.tools import cgroupfs, procfs

log = logging.getLogger("conductor.ledger")

MAX_ENTRIES = 2048          # bound memory: (target, file) pairs held at once
MIN_MEMORY_HIGH = 64 * 1024 * 1024   # never squeeze an app below this (reclaim thrash)
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_MOVES = 64              # isolated scopes recorded at once
MAX_MOVE_PIDS = 256         # pids recorded per move (isolate_pids moves at most 256)
MOVE_SCOPE_PREFIX = "conductor-isolated-"
MOVE_SETTLE_S = 60.0        # a fresh move whose scope is not there yet is kept this long
MOVE_APPEAR_WAIT_S = 3.0    # undoing a fresh move: wait this long for systemd to create the scope
MAX_UNDO_ATTEMPTS = 5       # a move whose processes cannot be moved back is retried this often
_VERSION = 1

Key = tuple[str, str]


class _Entry:
    __slots__ = ("original", "stack")

    def __init__(self, original: str) -> None:
        self.original = original
        self.stack: list[Action] = []   # bounded by number of modules

    def top(self) -> Action | None:
        return self.stack[-1] if self.stack else None


class _Move:
    """Processes moved into an isolated scope: (pid, starttime, original cgroup)."""
    __slots__ = ("module", "scope", "pids", "label", "ts", "born", "settled", "attempts")

    def __init__(self, module: str, scope: str, pids: list[tuple[int, int, str]],
                 label: str = "", ts: float = 0.0) -> None:
        self.module = module
        self.scope = scope
        self.pids = pids
        self.label = label
        self.ts = ts
        # Monotonic time the record was written by THIS process (None: loaded from
        # disk). A fresh record's scope may not exist yet: systemd creates it a few ms
        # after StartTransientUnit returns (the record is written before the move).
        self.born: float | None = None
        self.settled = False        # the move was seen to have happened (processes attached)
        self.attempts = 0

    def maybe_pending(self) -> bool:
        """Written by us moments ago and the move not seen to finish: systemd may still
        be creating the scope or attaching the processes, so "missing" or "empty" does
        not mean "collected" yet."""
        return (self.born is not None and not self.settled
                and time.monotonic() - self.born < MOVE_SETTLE_S)

    def live_pids(self) -> list[int]:
        """Recorded pids that still run the same process (starttime matches)."""
        out = []
        for pid, start, _origin in self.pids:
            st = procfs.read_stat(pid)
            if st is not None and st.starttime == start:
                out.append(pid)
        return out

    def as_dict(self) -> dict[str, Any]:
        return {"module": self.module, "scope": self.scope, "label": self.label, "ts": self.ts,
                "pids": [[p, s, o] for p, s, o in self.pids]}


def _valid_move_scope(scope: str | None) -> bool:
    return (scope is not None and cgroupfs.is_manageable(scope)
            and scope.rsplit("/", 1)[-1].startswith(MOVE_SCOPE_PREFIX) and scope.endswith(".scope"))


def _move_from_dict(d: Any) -> _Move | None:
    if not isinstance(d, dict):
        return None
    scope = cgroupfs.normalize(str(d.get("scope", "")))
    if not _valid_move_scope(scope):
        return None
    pids: list[tuple[int, int, str]] = []
    for raw in (d.get("pids") or [])[:MAX_MOVE_PIDS]:
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            continue
        pid, start, origin = raw
        o = cgroupfs.normalize(str(origin))
        if (isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and isinstance(start, int)
                and not isinstance(start, bool) and start >= 0 and o is not None and cgroupfs.is_manageable(o)):
            pids.append((pid, start, o))
    if not pids:
        return None
    try:
        ts = float(d.get("ts", 0.0))
    except (TypeError, ValueError):
        ts = 0.0
    return _Move(str(d.get("module", ""))[:64], scope, pids, str(d.get("label", ""))[:200], ts)


class Ledger:
    def __init__(self, path: str, load: bool = True) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._entries: dict[Key, _Entry] = {}
        self._moves: dict[str, _Move] = {}
        if load:
            self._load()

    def reload(self) -> None:
        """Re-read ledger.json (the daemon calls this once it holds the instance lock)."""
        with self._lock:
            self._entries = {}
            self._moves = {}
            self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        except OSError as e:
            log.warning("ledger: cannot stat %s: %s", self.path, e)
            return
        if not os.path.isfile(self.path) or os.path.islink(self.path) or st.st_size > MAX_FILE_BYTES:
            log.warning("ledger: ignoring suspicious ledger file %s", self.path)
            return
        if st.st_uid != os.getuid():
            log.warning("ledger: %s not owned by us, ignoring", self.path)
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("ledger: unreadable %s: %s", self.path, e)
            return
        for raw in (data.get("entries", []) if isinstance(data, dict) else [])[:MAX_ENTRIES]:
            try:
                target, file, original = str(raw["target"]), str(raw["file"]), str(raw["original"])
                stack = [_action_from_dict(a) for a in raw.get("stack", [])][:64]
            except (KeyError, TypeError, ValueError):
                continue
            if file not in cgroupfs.WRITABLE_FILES or not cgroupfs.validate_value(file, original):
                continue
            if file == "memory.high" and _below_floor(original):
                # A captured original this small cannot come from a cgroup we squeeze
                # (>= 300 MB): treat the file as tampered and restore "no limit".
                log.warning("ledger: implausible memory.high original %r for %s; restoring max", original, target)
                original = "max"
            e = _Entry(original)
            e.stack = stack
            self._entries[(target, file)] = e
        for raw in (data.get("moves", []) if isinstance(data, dict) else [])[:MAX_MOVES]:
            mv = _move_from_dict(raw)
            if mv is not None:
                self._moves[mv.scope] = mv

    def _save(self) -> bool:
        data = {
            "version": _VERSION,
            "entries": [
                {"target": t, "file": f, "original": e.original, "stack": [asdict(a) for a in e.stack]}
                for (t, f), e in self._entries.items()
            ],
            "moves": [m.as_dict() for m in self._moves.values()],
        }
        d = os.path.dirname(self.path) or "."
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            if not self._entries and not self._moves:
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass
                return True
            fd, tmp = tempfile.mkstemp(prefix=".ledger.", dir=d)   # created 0600
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, separators=(",", ":"))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
                _fsync_dir(d)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            log.error("ledger: cannot persist %s: %s", self.path, e)
            return False
        return True

    # ------------------------------------------------------------------ mutations
    def apply(self, action: Action) -> bool:
        """Apply action.new to (target, file). Never raises."""
        try:
            return self._apply(action)
        except Exception:  # noqa: BLE001 - the ledger must never take the daemon down
            log.exception("ledger: apply failed for %s/%s", action.target, action.file)
            return False

    def _apply(self, action: Action) -> bool:
        target = cgroupfs.normalize(action.target)
        if (target is None or action.file not in cgroupfs.WRITABLE_FILES
                or not cgroupfs.validate_value(action.file, action.new)
                or not cgroupfs.is_manageable(target) or not cgroupfs.exists(target)):
            return False
        if action.file == "memory.high" and _below_floor(action.new):
            log.warning("ledger: refusing memory.high=%s on %s (floor %d MiB)", action.new, target,
                        MIN_MEMORY_HIGH >> 20)
            return False
        action.target = target
        key = (target, action.file)
        with self._lock:
            entry = self._entries.get(key)
            created = entry is None
            if entry is None:
                if len(self._entries) >= MAX_ENTRIES:
                    log.warning("ledger: full (%d entries), refusing %s", MAX_ENTRIES, key)
                    return False
                current = cgroupfs.read(target, action.file)
                if current is None or not cgroupfs.validate_value(action.file, current):
                    return False
                entry = _Entry(current)
                action.old = current
            else:
                top = entry.top()
                action.old = top.new if top else entry.original
                if top is not None and top.module == action.module and top.new == action.new:
                    return True  # idempotent: nothing to write, nothing to persist
            if not cgroupfs.write(target, action.file, action.new):
                return False
            if not action.ts:
                action.ts = time.time()
            entry.stack = [a for a in entry.stack if a.module != action.module]
            entry.stack.append(action)
            if created:
                self._entries[key] = entry
            self._save()
            return True

    def _release(self, key: Key, module: str | None) -> int:
        """Drop module's hold (or all holds) on key; write back what should be effective."""
        entry = self._entries.get(key)
        if entry is None:
            return 0
        before = len(entry.stack)
        was_top = entry.top()
        entry.stack = [] if module is None else [a for a in entry.stack if a.module != module]
        removed = before - len(entry.stack)
        if removed == 0 and entry.stack:
            return 0
        target, file = key
        top = entry.top()
        if top is None:
            if was_top is not None and _drifted(file, cgroupfs.read(target, file), was_top.new):
                # Someone else (systemctl set-property, a daemon-reload, the user) changed
                # the value after us: restoring our captured original would clobber it.
                log.info("ledger: %s/%s changed outside Conductor; not restoring %s", target, file, entry.original)
                del self._entries[key]
                return max(removed, 1)
            ok = cgroupfs.write(target, file, entry.original)
            if ok or not cgroupfs.exists(target):
                del self._entries[key]   # restored, or the cgroup is gone (nothing to restore)
            else:
                log.warning("ledger: could not restore %s/%s=%s; kept for retry", target, file, entry.original)
                return 0
        elif was_top is not top:
            cgroupfs.write(target, file, top.new)
        return max(removed, 1)

    # ------------------------------------------------------------------ process moves
    def record_move(self, module: str, scope: str, pids: list[tuple[int, int, str]],
                    label: str = "", ts: float = 0.0) -> bool:
        """Remember that *pids* ((pid, starttime, original cgroup)) are being moved into
        *scope*, so every revert path can move them back. Persisted (fsync) before it
        returns: callers record BEFORE asking systemd to move anything (write-ahead,
        see cgroupfs.isolate_pids(before_start=...)), so a stop or crash at any point
        after the move started finds the record. Returns False if it was not stored."""
        s = cgroupfs.normalize(scope)
        mv = _move_from_dict({"module": module, "scope": s or "", "label": label, "ts": ts or time.time(),
                              "pids": [list(p) for p in pids]})
        if mv is None or not module:
            return False
        with self._lock:
            if s not in self._moves and len(self._moves) >= MAX_MOVES:
                log.warning("ledger: too many recorded moves, refusing %s", s)
                return False
            mv.born = time.monotonic()
            self._moves[mv.scope] = mv
            if not self._save():
                del self._moves[mv.scope]
                return False
            return True

    def confirm_move(self, scope: str) -> bool:
        """True once the recorded processes are in the scope (the move happened);
        remembers it, so a later "missing" means collected rather than not created yet."""
        with self._lock:
            mv = self._moves.get(cgroupfs.normalize(scope) or "")
            if mv is None:
                return False
            if not mv.settled and cgroupfs.wait_attached(mv.scope, mv.live_pids(), 0.0):
                mv.settled = True
            return mv.settled

    def forget_move(self, scope: str) -> bool:
        """Drop a written-ahead record whose move never started (systemd refused it).
        Anything that did land in the scope is moved back first."""
        with self._lock:
            mv = self._moves.get(cgroupfs.normalize(scope) or "")
            if mv is None:
                return False
            mv.born = None          # systemd failed: do not wait for the scope to appear
            if cgroupfs.exists(mv.scope):
                self._undo(mv)
            self._moves.pop(mv.scope, None)
            self._save()
            return True

    def moves(self, module: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [m.as_dict() for m in self._moves.values() if module is None or m.module == module]

    def undo_move(self, scope: str) -> int:
        """Move the processes still in *scope* back to their original cgroups and forget
        the record. Returns the number of processes moved back."""
        s = cgroupfs.normalize(scope)
        with self._lock:
            mv = self._moves.get(s or "")
            if mv is None:
                return 0
            n = self._undo(mv)
            self._save()
            return n

    def _undo(self, mv: _Move) -> int:
        """Move mv's processes back. Never raises.

        The record is dropped once nothing of ours is left in the scope (all moved
        back, exited, or the scope is gone). It is KEPT, with a warning, while the
        scope still holds processes we could not move back, or while a fresh scope has
        not appeared yet; it then stays in ledger.json, so a later revert or the next
        start's crash recovery retries. After MAX_UNDO_ATTEMPTS it is dropped with an
        error naming what was left behind (retrying forever would not help)."""
        mv.attempts += 1
        try:
            moved, left, appeared = _move_back(mv)
        except Exception:  # noqa: BLE001 - the ledger must never take the daemon down
            log.exception("ledger: moving processes back from %s failed", mv.scope)
            moved, left, appeared = 0, [], True
        keep = bool(left) or not appeared
        if keep and mv.attempts < MAX_UNDO_ATTEMPTS:
            if left:
                log.warning("ledger: %d process(es) still in %s after moving %d back (%s); keeping the "
                            "record to retry", len(left), mv.scope, moved, ", ".join(map(str, left[:8])))
            else:
                log.warning("ledger: %s has not appeared yet; keeping its move record to retry", mv.scope)
            return moved
        if keep:
            log.error("ledger: giving up on %s after %d attempts; %d process(es) left in it: %s",
                      mv.scope, mv.attempts, len(left), ", ".join(map(str, left[:8])) or "none seen")
        self._moves.pop(mv.scope, None)
        return moved

    def _undo_moves(self, module: str | None = None, scope: str | None = None) -> int:
        mvs = [m for m in list(self._moves.values())
               if (module is None or m.module == module) and (scope is None or m.scope == scope)]
        return sum(self._undo(m) for m in mvs)

    def revert(self, target: str, file: str | None = None) -> int:
        """Revert every hold on target (optionally one file). Returns number reverted.
        Reverting an isolated scope (no file given) also moves its processes back."""
        t = cgroupfs.normalize(target)
        if t is None:
            return 0
        with self._lock:
            keys = [k for k in self._entries if k[0] == t and (file is None or k[1] == file)]
            n = sum(self._release(k, None) for k in keys)
            moved = t in self._moves and file is None
            if moved:
                n += max(1, self._undo_moves(scope=t))
            if keys or moved:
                self._save()
            return n

    def release(self, target: str, file: str, module: str) -> int:
        """Drop only *module*'s hold on (target, file).

        The next holder's value becomes effective; the original is restored only when
        no other module still holds it. Returns 1 if a hold was dropped, else 0.
        """
        t = cgroupfs.normalize(target)
        if t is None or not isinstance(module, str) or not module:
            return 0
        key = (t, file)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or not any(a.module == module for a in entry.stack):
                return 0
            n = self._release(key, module)
            self._save()
            return n

    def revert_module(self, module: str) -> int:
        with self._lock:
            keys = [k for k, e in self._entries.items() if any(a.module == module for a in e.stack)]
            n = sum(self._release(k, module) for k in keys)
            mvs = [m for m in self._moves.values() if m.module == module]
            for m in mvs:
                n += max(1, self._undo(m))
            if keys or mvs:
                self._save()
            return n

    def revert_all(self) -> int:
        with self._lock:
            keys = list(self._entries)
            n = sum(self._release(k, None) for k in keys)
            mvs = list(self._moves.values())
            for m in mvs:
                n += max(1, self._undo(m))
            if keys or mvs:
                self._save()
            return n

    def prune_missing(self) -> None:
        """Forget entries and moves whose cgroup no longer exists.

        A move recorded less than MOVE_SETTLE_S ago is kept even when its scope does
        not exist: the record is written before systemd creates the scope, so "missing"
        may mean "not created yet" (dropping it then would strand the job)."""
        with self._lock:
            gone = [k for k in self._entries if not cgroupfs.exists(k[0])]
            for k in gone:
                del self._entries[k]
            gone_moves = [s for s, m in self._moves.items() if not m.maybe_pending() and not cgroupfs.exists(s)]
            for s in gone_moves:
                log.info("ledger: %s is gone (its processes exited); forgetting the move record", s)
                del self._moves[s]
            if gone or gone_moves:
                self._save()

    # ------------------------------------------------------------------ queries
    def active(self) -> list[Action]:
        """The effective (top-of-stack) action per (target, file)."""
        with self._lock:
            return [e.stack[-1] for e in self._entries.values() if e.stack]

    def holders(self, target: str, file: str) -> list[str]:
        with self._lock:
            e = self._entries.get((cgroupfs.normalize(target) or "", file))
            return [a.module for a in e.stack] if e else []

    def original(self, target: str, file: str) -> str | None:
        with self._lock:
            e = self._entries.get((cgroupfs.normalize(target) or "", file))
            return e.original if e else None

    def __len__(self) -> int:
        return len(self._entries) + len(self._moves)


def _move_back(mv: _Move) -> tuple[int, list[int], bool]:
    """Write every live process in mv.scope back to its original cgroup.

    Returns (moved, left, appeared): left lists pids that are still in the scope
    afterwards (a failed write); appeared is False only for a fresh move whose scope
    systemd has not created yet, even after waiting MOVE_APPEAR_WAIT_S."""
    if mv.maybe_pending():
        # Written-ahead record, start job still running in systemd: wait until the
        # processes are attached, otherwise they land in the scope after we looked
        # and stay isolated.
        if not cgroupfs.wait_attached(mv.scope, mv.live_pids(), MOVE_APPEAR_WAIT_S):
            return 0, [], False
        mv.settled = True
    if not cgroupfs.exists(mv.scope):
        return 0, [], True       # every moved process exited and systemd collected the scope
    rec = {pid: (start, origin) for pid, start, origin in mv.pids}
    default = mv.pids[0][2]          # the subtree root's origin
    moved = 0
    seen: set[int] = set()
    left: list[int] = []
    for _pass in range(3):           # a child forked while we were moving its parent
        new = [p for p in cgroupfs.pids(mv.scope, recursive=True)[:4096] if p not in seen]
        if not new:
            break
        for pid in new:
            seen.add(pid)
            origin = _origin_for(pid, rec, default)
            if origin is None:
                continue                 # exited meanwhile
            ok, why = cgroupfs.move_pid(pid, origin)
            if ok:
                moved += 1
            elif procfs.read_stat(pid) is not None:
                # Retry later only when the origin is still there (a transient write
                # failure); a vanished origin (terminal closed) will not come back.
                if cgroupfs.exists(origin):
                    left.append(pid)
                log.warning("ledger: could not move pid %d back to %s (%s); leaving it in %s",
                            pid, origin, why, mv.scope)
    if moved:
        log.info("ledger: moved %d process(es) from %s back to their original cgroup", moved, mv.scope)
    return moved, left, True


def _fsync_dir(d: str) -> None:
    """Make the rename of ledger.json durable (best effort)."""
    try:
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _origin_for(pid: int, rec: dict[int, tuple[int, str]], default: str) -> str | None:
    """Original cgroup of a recorded pid (starttime must match: no reused pid), else of
    its nearest recorded ancestor (a process forked after the move), else *default*."""
    cur, hops = pid, 0
    while cur > 1 and hops < 64:
        st = procfs.read_stat(cur)
        if st is None:
            return None if cur == pid else default
        r = rec.get(cur)
        if r is not None and r[0] == st.starttime:
            return r[1]
        cur, hops = st.ppid, hops + 1
    return default


def _norm(file: str, value: str) -> str:
    v = " ".join(value.split())
    if file == "cpu.max" and " " not in v:
        v += " 100000"                       # "max" reads back as "max 100000"
    if file == "memory.high" and v.isdigit():
        v = str(int(v) // 4096)              # the kernel rounds to whole pages
    return v


def _drifted(file: str, current: str | None, ours: str) -> bool:
    """True only when the live value is readable, valid and clearly not what we wrote."""
    if current is None or not cgroupfs.validate_value(file, current):
        return False
    return _norm(file, current) != _norm(file, ours)


def _below_floor(value: str) -> bool:
    v = value.strip()
    return v != "max" and v.isdigit() and int(v) < MIN_MEMORY_HIGH


def _action_from_dict(d: Any) -> Action:
    if not isinstance(d, dict):
        raise TypeError("action must be a dict")
    return Action(
        module=str(d["module"]), target=str(d["target"]), file=str(d["file"]),
        old=str(d.get("old", "")), new=str(d["new"]), reason=str(d.get("reason", ""))[:500],
        ts=float(d.get("ts", 0.0)), label=str(d.get("label", ""))[:200],
    )
