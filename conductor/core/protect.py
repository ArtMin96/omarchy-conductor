"""Protection rules: which cgroups Conductor must never touch.

A cgroup is protected when it is outside the manageable roots (or IS a root), when it
contains or is an ancestor of Conductor's own cgroup, when it matches a protected unit
name or glob, or when it (or a descendant) holds a process with a protected comm.
"""

from __future__ import annotations

import fnmatch
import os
from typing import Any, Iterable

from conductor.model import ProcInfo
from conductor.tools import cgroupfs


def own_cgroup() -> str:
    return cgroupfs.cgroup_of(os.getpid())


def is_manageable(cgroup_path: str) -> bool:
    return cgroupfs.is_manageable(cgroup_path)


class Protector:
    """Evaluates protection against the live [protect] config.

    refresh(procs) precomputes the set of cgroups holding protected processes once
    per tick so is_protected() is O(#protected cgroups) instead of O(#procs).
    """

    def __init__(self, config: dict[str, Any]) -> None:
        self._own = own_cgroup()
        self._protected_cgroups: frozenset[str] = frozenset()
        self._procs_ref: list[ProcInfo] | None = None
        self.configure(config)

    def configure(self, config: dict[str, Any]) -> None:
        p = config.get("protect", {}) if isinstance(config, dict) else {}
        self.comms = frozenset(str(c) for c in p.get("comms", []))
        self.units = frozenset(str(u) for u in p.get("units", []))
        self.globs = tuple(str(g) for g in p.get("cgroup_globs", []))
        # "Never touch" list from the panel/CLI: case-insensitive substrings of a
        # process label or comm, or of a unit name. Shorter than 2 chars is ignored.
        self.user_patterns = normalize_patterns(p.get("user_patterns", []))
        self._procs_ref = None
        self._memo: dict[str, bool] = {}

    def refresh(self, procs: list[ProcInfo]) -> None:
        self._protected_cgroups = self._scan(procs)
        self._procs_ref = procs
        self._memo = {}

    def _scan(self, procs: Iterable[ProcInfo]) -> frozenset[str]:
        return frozenset(p.cgroup for p in procs
                         if p.cgroup and (p.comm in self.comms or self.proc_matches(p)))

    def proc_matches(self, p: ProcInfo) -> bool:
        """Does a "Never touch" pattern match this process (label, comm or unit)?"""
        if not self.user_patterns:
            return False
        hay = ((p.label or "").lower(), (p.comm or "").lower(), (p.unit or "").lower())
        return any(pat in h for pat in self.user_patterns for h in hay if h)

    def name_matches(self, cgroup_path: str) -> bool:
        name = cgroup_path.rstrip("/").rsplit("/", 1)[-1].lower()
        return bool(name) and any(pat in name for pat in self.user_patterns)

    def is_protected(self, cgroup_path: str, procs: list[ProcInfo] | None = None) -> bool:
        """Memoized per refresh() for the current snapshot's process list (controllers
        ask about the same cgroups several times per tick)."""
        current = procs is None or procs is self._procs_ref
        if current:
            hit = self._memo.get(cgroup_path)
            if hit is not None:
                return hit
        out = self._is_protected(cgroup_path, procs)
        if current and len(self._memo) < 8192:
            self._memo[cgroup_path] = out
        return out

    def _is_protected(self, cgroup_path: str, procs: list[ProcInfo] | None) -> bool:
        rel = cgroupfs.normalize(cgroup_path)
        if rel is None or not cgroupfs.is_manageable(rel):
            return True
        if self._own and (cgroupfs.is_under(self._own, rel) or cgroupfs.is_under(rel, self._own)):
            return True
        parts = rel.split("/")
        if any(part in self.units for part in parts):
            return True
        if any(fnmatch.fnmatchcase(rel, g) for g in self.globs):
            return True
        if self.user_patterns and self.name_matches(rel):
            return True
        if procs is None or procs is self._procs_ref:
            prot = self._protected_cgroups
        else:
            prot = self._scan(procs)
        return any(cgroupfs.is_under(c, rel) for c in prot)


PATTERN_MIN, PATTERN_MAX = 2, 120


def normalize_patterns(raw: Any) -> tuple[str, ...]:
    """Lower-cased, stripped, de-duplicated patterns of a sane length."""
    out: list[str] = []
    for v in raw if isinstance(raw, (list, tuple)) else []:
        s = str(v).strip().lower()
        if PATTERN_MIN <= len(s) <= PATTERN_MAX and s.isprintable() and s not in out:
            out.append(s)
    return tuple(out)


def is_protected(cgroup_path: str, procs: list[ProcInfo], config: dict[str, Any]) -> bool:
    """Stateless convenience wrapper (builds a Protector; prefer the daemon's instance)."""
    return Protector(config).is_protected(cgroup_path, procs)
