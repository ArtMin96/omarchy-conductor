#!/usr/bin/python3
"""Conductor benchmark suite: conductor OFF vs ON on this machine.

Scenarios: S0 idle, S1 CPU contention, S2 (documented skip), S3 memory
pressure, S4 thermal, S5 daemon overhead, S6 soak/leak. Results land in
bench/results/<timestamp>/{results.json,report.md}. Run with --help for options.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from benchlib import scenarios as sc  # noqa: E402
from benchlib.runner import Runner  # noqa: E402
from benchlib.tools.conductor import ConductorCLI, default_cli_argv  # noqa: E402

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCENARIOS = "S0,S1,S1W,S3,S4,S7,S5,S6"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Conductor OFF vs ON benchmark suite")
    ap.add_argument("--scenarios", default=DEFAULT_SCENARIOS, help=f"comma list of {','.join(sc.ALL)}")
    ap.add_argument("--duration", type=float, default=60.0, help="seconds per run (S0-S4)")
    ap.add_argument("--warmup", type=float, default=20.0,
                    help="probe ignores the first N s (capped at duration/3) so conductor can react")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--threads", type=int, default=0, help="load threads (0 = nproc)")
    ap.add_argument("--settle", type=float, default=3.0)
    ap.add_argument("--cooldown-temp", type=float, default=90.0)
    ap.add_argument("--cooldown-max", type=float, default=60.0)
    ap.add_argument("--abort-temp", type=float, default=100.0)
    ap.add_argument("--abort-seconds", type=float, default=10.0)
    ap.add_argument("--mem-target-mb", type=int, default=0, help="S3 target (default MemAvailable - 3.5 GiB)")
    ap.add_argument("--overhead-window", type=float, default=120.0)
    ap.add_argument("--soak-minutes", type=float, default=10.0)
    ap.add_argument("--soak-warmup", type=float, default=120.0)
    ap.add_argument("--soak-procs", type=int, default=1000)
    ap.add_argument("--soak-scopes", type=int, default=50)
    ap.add_argument("--soak-mode", choices=("monitor", "advise", "active"), default="active")
    ap.add_argument("--private-daemon", action="store_true",
                    help="S5/S6 use a throwaway daemon from this repo (monitor mode)")
    ap.add_argument("--allow-private-active", action="store_true",
                    help="let the private daemon run in active mode (it will govern real cgroups)")
    ap.add_argument("--no-conductor", action="store_true", help="do not toggle conductor (not installed)")
    ap.add_argument("--conductor-cmd", default=None, help="path to the conductor CLI")
    ap.add_argument("--out", default=None, help="results directory")
    ap.add_argument("--off-method", choices=("service", "switch"), default="service",
                    help="OFF = stop conductor.service (default, as if not installed) or 'conductor off'")
    ap.add_argument("--probe-placement", choices=("focused", "scope"), default="focused",
                    help="focused: probe inherits this terminal's cgroup (stands in for the focused app); "
                         "scope: probe in its own windowless bench scope (S1W always uses scope)")
    ap.add_argument("--build-jobs", type=int, default=0, help="S7 parallel compile jobs (0 = nproc)")
    args = ap.parse_args(argv)
    ids = [s.strip().upper() for s in args.scenarios.split(",") if s.strip()]
    bad = [s for s in ids if s not in sc.ALL]
    if bad:
        ap.error(f"unknown scenarios: {bad}")
    args.ids = ids
    checks = [(1 <= args.duration <= 3600, "--duration 1..3600"), (1 <= args.reps <= 50, "--reps 1..50"),
              (0 <= args.threads <= 256, "--threads 0..256"), (60 <= args.abort_temp <= 105, "--abort-temp 60..105"),
              (0.5 <= args.soak_minutes <= 240, "--soak-minutes 0.5..240"),
              (5 <= args.overhead_window <= 3600, "--overhead-window 5..3600"),
              (0 <= args.mem_target_mb <= 16384, "--mem-target-mb 0..16384")]
    for ok, msg in checks:
        if not ok:
            ap.error(f"out of range: {msg}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    os.umask(0o077)
    opts = sc.Options(
        duration=args.duration, warmup=args.warmup, reps=args.reps, threads=args.threads,
        settle=args.settle, cooldown_temp=args.cooldown_temp, cooldown_max=args.cooldown_max,
        abort_temp=args.abort_temp, abort_s=args.abort_seconds, mem_target_mb=args.mem_target_mb,
        overhead_window=args.overhead_window, soak_minutes=args.soak_minutes,
        soak_warmup=args.soak_warmup, soak_procs=args.soak_procs, soak_scopes=args.soak_scopes,
        soak_mode=args.soak_mode, private_daemon=args.private_daemon,
        allow_private_active=args.allow_private_active, repo_root=os.path.dirname(BENCH_DIR),
        probe_placement=args.probe_placement, build_jobs=args.build_jobs)
    cli = None
    if not args.no_conductor:
        cmd = [args.conductor_cmd] if args.conductor_cmd else default_cli_argv()
        if not cmd:
            print("conductor CLI not found; install it or pass --no-conductor", file=sys.stderr)
            return 2
        cli = ConductorCLI(cmd)
    out = args.out or os.path.join(BENCH_DIR, "results", time.strftime("%Y%m%d-%H%M%S"))
    runner = Runner(opts, args.ids, out, cli, log=lambda m: print(m, flush=True))
    if cli is not None and args.off_method == "service":
        runner.use_service_toggle()
    try:
        results = runner.run()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"\nresults: {out}/results.json\nreport:  {out}/report.md")
    for v in results.get("verdicts", []):
        print(f"  {v['scenario']}: {v['status']} - {v['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
