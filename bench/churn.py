#!/usr/bin/python3
"""churn - spawn and kill many short-lived processes (soak test helper).

Spawns --count processes over --duration seconds (at most --max-alive at once),
each killed after a random 0.05-1.5 s. Every 10th one is a 0.3 s CPU burst
(bench/build/load) so the daemon sees CPU-active short-lived pids too.
Prints a JSON summary. Children are always reaped; SIGTERM ends early.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LOAD = os.path.join(HERE, "build", "load")


def child_argv(i: int) -> list[str]:
    if i % 10 == 9 and os.access(LOAD, os.X_OK):
        return [LOAD, "--threads", "1", "--duration", "0.3"]
    return ["/usr/bin/sleep", f"{30 + i % 97}"]       # varied cmdlines for the daemon's caches


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--count", type=int, default=1000)
    ap.add_argument("--duration", type=float, default=600.0)
    ap.add_argument("--max-alive", type=int, default=16)
    args = ap.parse_args(argv)
    if not (1 <= args.count <= 100000 and 1 <= args.duration <= 7200 and 1 <= args.max_alive <= 64):
        print(json.dumps({"error": "argument out of range"}))
        return 2

    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))
    rng = random.Random(1234)
    alive: list[tuple[subprocess.Popen, float]] = []
    spawned = killed = failed = 0
    gap = args.duration / args.count
    t_end = time.monotonic() + args.duration
    next_spawn = time.monotonic()
    try:
        while not stop["flag"] and (spawned < args.count or alive) and time.monotonic() < t_end + 5:
            now = time.monotonic()
            keep = []
            for p, kill_at in alive:
                if p.poll() is not None:
                    continue
                if now >= kill_at:
                    p.kill()
                    p.wait()
                    killed += 1
                else:
                    keep.append((p, kill_at))
            alive = keep
            if spawned < args.count and now >= next_spawn and len(alive) < args.max_alive:
                try:
                    p = subprocess.Popen(child_argv(spawned), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    alive.append((p, now + rng.uniform(0.05, 1.5)))
                except OSError:
                    failed += 1
                spawned += 1
                next_spawn = now + gap
            time.sleep(min(0.02, gap))
    finally:
        for p, _ in alive:
            if p.poll() is None:
                p.kill()
            p.wait()
    print(json.dumps({"spawned": spawned, "killed": killed, "failed": failed,
                      "interrupted": stop["flag"]}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
