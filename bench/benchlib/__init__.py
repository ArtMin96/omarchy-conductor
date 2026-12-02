"""Conductor benchmark suite library.

Layering (one-way):  run.py -> runner -> scenarios -> (monitor, workloads) -> tools.
tools/ is the only place that touches /proc, /sys, cgroupfs or spawns subprocesses.
"""
