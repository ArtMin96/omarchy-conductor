"""Unit-level CPU attribution (read-only, pure functions over a Snapshot).

Per-process sampling only sees processes that are alive when /proc is read. A unit
that keeps spawning short-lived children (e.g. a bar widget running `jq` many times a
second) burns CPU that no single process ever shows. cgroup v2 charges that CPU to
the unit's cgroup (cpu.stat usage_usec), so comparing the cgroup's CPU with the sum
of its live processes' CPU reveals it:

    unattributed = cgroup cpu - sum(cpu of processes seen in the cgroup)

The sampler also counts processes born during the last few intervals per cgroup
(CgroupInfo.spawned), which names the short-lived command (e.g. "jq").
"""

from __future__ import annotations

from conductor.model import CgroupInfo, ProcInfo, Snapshot

UNIT_SUFFIXES = (".scope", ".service")
SHORT_LIVED_MIN = 30.0          # % of one core that live processes do not explain
SHORT_LIVED_FRACTION = 0.5      # ...and at least this share of the unit's CPU


def _leaf_units(cgroups: dict[str, CgroupInfo]) -> list[CgroupInfo]:
    """Unit cgroups (.scope/.service) that contain no other unit cgroup.

    user@<uid>.service and session/app services that merely group other units would
    otherwise double-count their children.
    """
    units = [c for c in cgroups.values() if c.name.endswith(UNIT_SUFFIXES)]
    has_child_unit: set[str] = set()
    for c in units:
        node = c.path.rpartition("/")[0]
        while node:
            has_child_unit.add(node)
            node = node.rpartition("/")[0]
    return [c for c in units if c.path not in has_child_unit and not c.name.startswith("user@")]


def describe_spawned(spawned: dict[str, int]) -> str:
    comms = [c for c, _ in sorted(spawned.items(), key=lambda kv: -kv[1])][:3]
    if not comms:
        return "short-lived child processes"
    return "short-lived " + ", ".join(comms) + " processes"


def unit_rows(snap: Snapshot, min_cpu: float = 50.0, limit: int = 5) -> list[dict]:
    """Busiest leaf units by cgroup CPU, with how much of it live processes explain.

    Each row: path, name, cpu_pct, proc_cpu_pct, unattributed_pct, short_lived (bool),
    spawned ({comm: n}), top (label of the busiest live process or ""), label (one line
    for humans, e.g. "wayland-wm@hyprland.desktop.service: 280% CPU from short-lived
    jq processes").
    """
    by_pid: dict[int, ProcInfo] = {p.pid: p for p in snap.procs}
    rows: list[dict] = []
    for c in _leaf_units(snap.cgroups):
        if c.cpu_pct < min_cpu:
            continue
        live = [by_pid[p] for p in c.pids if p in by_pid]
        proc_cpu = sum(p.cpu_pct for p in live)
        unattributed = max(0.0, c.cpu_pct - proc_cpu)
        top = max(live, key=lambda p: p.cpu_pct, default=None)
        top_label = (top.label or top.comm) if top is not None and top.cpu_pct > 0 else ""
        short = unattributed >= SHORT_LIVED_MIN and unattributed >= SHORT_LIVED_FRACTION * c.cpu_pct
        if short:
            label = f"{c.name}: {c.cpu_pct:.0f}% CPU from {describe_spawned(c.spawned)}"
        else:
            label = f"{c.name}: {c.cpu_pct:.0f}% CPU" + (f" ({top_label})" if top_label else "")
        rows.append({
            "path": c.path, "name": c.name, "cpu_pct": round(c.cpu_pct, 1),
            "proc_cpu_pct": round(proc_cpu, 1), "unattributed_pct": round(unattributed, 1),
            "short_lived": short, "spawned": dict(c.spawned), "top": top_label, "label": label,
        })
    rows.sort(key=lambda r: -r["cpu_pct"])
    return rows[:limit]
