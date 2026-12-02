#!/usr/bin/python3
"""memhog - allocate and touch memory in steps, with a hard safety floor.

Grows anonymous memory (filled with incompressible data, so zram cannot cheat)
in --step-mb steps up to --target-mb, then holds it until --hold seconds pass
or SIGTERM. Safety (checked before every step and every 0.25 s while holding):
  * never grow if MemAvailable would drop below --floor-mb (default 3072);
  * ABORT (release everything, exit) if MemAvailable < floor, memory PSI
    some avg10 > --psi-max (default 30), or any reading is unavailable.
Prints one JSON summary: allocated MB, per-step stall times, abort reason.
"""
from __future__ import annotations

import argparse
import json
import mmap
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from benchlib.stats import percentile  # noqa: E402
from benchlib.tools.host import Host  # noqa: E402

MiB = 1 << 20
HARD_MAX_MB = 16384
HARD_MAX_RUNTIME_S = 3600.0


def safety_problem(avail_bytes: int | None, psi_some10: float | None, floor_bytes: int,
                   psi_max: float) -> str | None:
    """Reason to abort now, or None when it is safe to keep the memory."""
    if avail_bytes is None or psi_some10 is None:
        return "cannot read MemAvailable/PSI"
    if avail_bytes < floor_bytes:
        return f"MemAvailable {avail_bytes // MiB} MB < floor {floor_bytes // MiB} MB"
    if psi_some10 > psi_max:
        return f"memory PSI some avg10 {psi_some10:.1f} > {psi_max:.1f}"
    return None


def can_grow(avail_bytes: int, step_bytes: int, floor_bytes: int) -> bool:
    return avail_bytes - step_bytes >= floor_bytes


class Hog:
    def __init__(self) -> None:
        self.maps: list[mmap.mmap] = []
        self.block = os.urandom(MiB)          # incompressible 1 MiB pattern

    @property
    def allocated(self) -> int:
        return sum(len(m) for m in self.maps)

    def grow(self, step_bytes: int) -> tuple[float, float]:
        """Map and touch step_bytes. Returns (step seconds, worst 1 MiB touch seconds)."""
        t0 = time.monotonic()
        m = mmap.mmap(-1, step_bytes, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        self.maps.append(m)
        worst = 0.0
        for off in range(0, step_bytes, MiB):
            t = time.monotonic()
            m[off:off + MiB] = self.block[:min(MiB, step_bytes - off)]
            worst = max(worst, time.monotonic() - t)
        return time.monotonic() - t0, worst

    def release(self) -> None:
        for m in self.maps:
            m.close()
        self.maps.clear()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--target-mb", type=int, required=True)
    ap.add_argument("--step-mb", type=int, default=128)
    ap.add_argument("--floor-mb", type=int, default=3072)
    ap.add_argument("--psi-max", type=float, default=30.0)
    ap.add_argument("--hold", type=float, default=60.0, help="seconds to hold after growing")
    ap.add_argument("--step-pause", type=float, default=0.05)
    args = ap.parse_args(argv)
    if not (0 < args.target_mb <= HARD_MAX_MB and 1 <= args.step_mb <= 1024
            and args.floor_mb >= 3072 and 0 < args.psi_max <= 60
            and 0 <= args.hold <= HARD_MAX_RUNTIME_S):
        print(json.dumps({"error": "argument out of range (floor must be >= 3072 MB)"}))
        return 2

    stop = {"flag": False}

    def on_signal(_sig: int, _frm: object) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    host = Host()
    floor = args.floor_mb * MiB
    step = args.step_mb * MiB
    target = args.target_mb * MiB
    hog = Hog()
    steps: list[float] = []
    worst_mib = 0.0
    min_avail: int | None = None
    psi_peak = 0.0
    aborted: str | None = None
    stopped_early: str | None = None
    t_start = time.monotonic()
    grown_s = 0.0

    def check() -> str | None:
        nonlocal min_avail, psi_peak
        avail = host.mem_available_bytes()
        psi = host.psi_avg10("memory", "some")
        if avail is not None:
            min_avail = avail if min_avail is None else min(min_avail, avail)
        if psi is not None:
            psi_peak = max(psi_peak, psi)
        return safety_problem(avail, psi, floor, args.psi_max)

    try:
        while hog.allocated < target and not stop["flag"]:
            aborted = check()
            if aborted:
                break
            this_step = min(step, target - hog.allocated)
            avail = host.mem_available_bytes() or 0
            if not can_grow(avail, this_step, floor):
                stopped_early = "safety floor reached"
                break
            secs, worst = hog.grow(this_step)
            steps.append(secs)
            worst_mib = max(worst_mib, worst)
            if args.step_pause:
                time.sleep(args.step_pause)
        grown_s = time.monotonic() - t_start
        hold_end = time.monotonic() + args.hold
        while not aborted and not stop["flag"] and time.monotonic() < hold_end:
            aborted = check()
            if not aborted:
                time.sleep(0.25)
    finally:
        allocated = hog.allocated
        hog.release()

    ms = [s * 1000.0 for s in steps]
    print(json.dumps({
        "target_mb": args.target_mb,
        "allocated_mb": allocated // MiB,
        "steps": len(steps),
        "grow_s": round(grown_s, 3),
        "grow_mb_per_s": round(allocated / MiB / grown_s, 1) if grown_s > 0 else None,
        "step_ms": {"p50": percentile(ms, 50), "p95": percentile(ms, 95), "max": max(ms, default=None)},
        "worst_mib_touch_ms": round(worst_mib * 1000.0, 3),
        "min_mem_available_mb": None if min_avail is None else min_avail // MiB,
        "psi_mem_some_peak": psi_peak,
        "stopped_early": stopped_early,
        "aborted": aborted,
        "interrupted": stop["flag"],
    }), flush=True)
    return 3 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())
