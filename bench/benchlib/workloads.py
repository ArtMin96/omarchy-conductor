"""Benchmark workload programs: paths, argv builders and output parsing.

Pure functions (no process spawning) so scenarios stay declarative and tests
can check argv without running anything.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

BENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_DIR = os.path.join(BENCH_DIR, "build")
PROBE = os.path.join(BUILD_DIR, "probe")
LOAD = os.path.join(BUILD_DIR, "load")
MEMHOG = os.path.join(BENCH_DIR, "memhog.py")
CHURN = os.path.join(BENCH_DIR, "churn.py")
BUILDJOB = os.path.join(BENCH_DIR, "buildjob.py")
PYTHON = "/usr/bin/python3"


@dataclass
class Workload:
    """One program to run in its own scope during a run."""
    name: str                       # scope name part and results key: probe, load, memhog
    argv: list[str]
    primary: bool = False           # the run ends when the primary exits
    extra: dict = field(default_factory=dict)


def binaries_present() -> bool:
    return all(os.access(p, os.X_OK) for p in (PROBE, LOAD))


def probe(duration: float, warmup: float = 0.0, mode: str = "frame",
          work_iters: int | None = None, work_us: float = 2000.0) -> Workload:
    argv = [PROBE, "--mode", mode, "--duration", f"{duration:g}", "--warmup", f"{warmup:g}",
            "--work-us", f"{work_us:g}"]
    if work_iters:
        argv += ["--work-iters", str(int(work_iters))]
    return Workload("probe", argv, primary=True)


def calibrate_argv(work_us: float = 2000.0) -> list[str]:
    return [PROBE, "--mode", "calibrate", "--work-us", f"{work_us:g}"]


def load(duration: float, threads: int | None = None) -> Workload:
    n = threads or os.cpu_count() or 1
    return Workload("load", [LOAD, "--threads", str(n), "--duration", f"{duration:g}"])


def memhog(target_mb: int, hold: float, floor_mb: int = 3072, step_mb: int = 128) -> Workload:
    return Workload("memhog", [PYTHON, "-I", MEMHOG, "--target-mb", str(int(target_mb)),
                               "--hold", f"{hold:g}", "--floor-mb", str(int(floor_mb)),
                               "--step-mb", str(int(step_mb))])


def buildjob(duration: float, jobs: int | None = None) -> Workload:
    n = jobs or os.cpu_count() or 1
    return Workload("build", [PYTHON, "-I", BUILDJOB, "--jobs", str(int(n)), "--duration", f"{duration:g}"])


def churn(count: int, duration: float) -> Workload:
    return Workload("churn", [PYTHON, "-I", CHURN, "--count", str(int(count)),
                              "--duration", f"{duration:g}"])


def parse_json_output(text: str) -> dict | None:
    """Last JSON object line printed by a workload, or None."""
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                val = json.loads(line)
            except json.JSONDecodeError:
                return None
            return val if isinstance(val, dict) else None
    return None
