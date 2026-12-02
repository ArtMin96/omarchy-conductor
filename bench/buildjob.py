#!/usr/bin/python3
"""buildjob - a realistic 'make -jN' stand-in for the S7 scenario.

Runs real compiler jobs (gcc -O2 -c on the bench's own C sources, output to
/dev/null) with --jobs in parallel until --duration ends or SIGTERM. Every
compile is a short-lived process tree (gcc -> cc1 -> as), the pattern a real
build has. Prints a JSON summary: compiles finished and compiles per second.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = [os.path.join(HERE, "probe.c"), os.path.join(HERE, "load.c")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--duration", type=float, default=60.0)
    args = ap.parse_args(argv)
    if not (1 <= args.jobs <= 64 and 1 <= args.duration <= 7200):
        print(json.dumps({"error": "argument out of range"}))
        return 2
    cc = shutil.which("gcc") or shutil.which("cc")
    if not cc:
        print(json.dumps({"error": "no compiler"}))
        return 2
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))
    t0 = time.monotonic()
    t_end = t0 + args.duration
    running: list[subprocess.Popen] = []
    done = failed = started = 0
    try:
        while not stop["flag"] and time.monotonic() < t_end:
            keep = []
            for p in running:
                rc = p.poll()
                if rc is None:
                    keep.append(p)
                elif rc == 0:
                    done += 1
                else:
                    failed += 1
            running = keep
            while len(running) < args.jobs:
                src = SOURCES[started % len(SOURCES)]
                running.append(subprocess.Popen(
                    [cc, "-O2", "-std=c11", "-pthread", "-c", src, "-o", "/dev/null"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                started += 1
            time.sleep(0.005)
    finally:
        for p in running:
            if p.poll() is None:
                p.kill()
            p.wait()
    elapsed = time.monotonic() - t0
    print(json.dumps({"jobs": args.jobs, "compiles": done, "failed": failed, "elapsed_s": round(elapsed, 3),
                      "compiles_per_s": round(done / elapsed, 3) if elapsed > 0 else None,
                      "interrupted": stop["flag"]}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
