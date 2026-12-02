"""Aggregation, PASS/FAIL evaluation and the Markdown report."""
from __future__ import annotations

from collections.abc import Sequence

from .scenarios import PAIRED, S2_NOTE, TITLES
from .stats import dig, pct_change, spread

# (dotted path, label, better direction)
METRICS: dict[str, list[tuple[str, str, str]]] = {
    "probe": [
        ("probe.wake_us.p50", "probe wake p50 (us)", "lower"),
        ("probe.wake_us.p95", "probe wake p95 (us)", "lower"),
        ("probe.wake_us.p99", "probe wake p99 (us)", "lower"),
        ("probe.wake_us.max", "probe wake max (us)", "lower"),
        ("probe.frame_us.p99", "probe frame p99 (us)", "lower"),
        ("probe.miss_pct", "deadline misses (%)", "lower"),
    ],
    "load": [("load.units_per_s", "load throughput (units/s)", "higher")],
    "build": [("build.compiles_per_s", "build throughput (compiles/s)", "higher")],
    "memhog": [
        ("memhog.allocated_mb", "memhog allocated (MB)", "higher"),
        ("memhog.step_ms.p95", "alloc step p95 (ms)", "lower"),
        ("memhog.worst_mib_touch_ms", "worst 1 MiB touch (ms)", "lower"),
    ],
    "system": [
        ("metrics.cpu_pct.avg", "system CPU avg (%)", "info"),
        ("metrics.psi_cpu_some.avg", "PSI cpu some avg10 (avg)", "lower"),
        ("metrics.psi_mem_some.max", "PSI mem some avg10 (peak)", "lower"),
        ("metrics.psi_mem_full.max", "PSI mem full avg10 (peak)", "lower"),
        ("metrics.mem_available_mb.min", "MemAvailable min (MB)", "higher"),
        ("metrics.temp_c.avg", "temp avg (C)", "lower"),
        ("metrics.temp_c.max", "temp max (C)", "lower"),
        ("metrics.throttle_per_s", "throttle events/s", "lower"),
        ("metrics.freq_mhz.avg", "freq avg (MHz)", "info"),
        ("actions_count", "conductor actions", "info"),
        ("oom_kills", "OOM kills (oomd+kernel)", "lower"),
    ],
}
SCENARIO_GROUPS = {"S0": ("probe", "system"), "S1": ("probe", "load", "system"),
                   "S1W": ("probe", "load", "system"), "S7": ("probe", "build", "system"),
                   "S3": ("probe", "memhog", "system"), "S4": ("load", "probe", "system")}
S1_P99_GAIN_PCT = 30.0
S3_PSI_TOLERANCE = 1.0
S5_CPU_MAX = 1.5
S5_RSS_MAX_MB = 60.0
S6_GROWTH_MAX_MB = 5.0


def valid_runs(runs: Sequence[dict], sid: str, cond: str) -> list[dict]:
    return [r for r in runs if r.get("scenario") == sid and r.get("condition") == cond
            and not r.get("aborted")]


def summarize(runs: Sequence[dict]) -> dict:
    """{sid: {cond: {path: spread}}} for every paired scenario present."""
    out: dict = {}
    for sid in PAIRED:
        conds = sorted({r["condition"] for r in runs if r.get("scenario") == sid})
        if not conds:
            continue
        out[sid] = {}
        for cond in conds:
            good = valid_runs(runs, sid, cond)
            out[sid][cond] = {path: spread(dig(r, path) for r in good)
                              for grp in SCENARIO_GROUPS[sid] for path, _, _ in METRICS[grp]}
            out[sid][cond]["_runs"] = {"valid": len(good), "total": sum(
                1 for r in runs if r.get("scenario") == sid and r.get("condition") == cond)}
    return out


def _med(summary: dict, sid: str, cond: str, path: str) -> float | None:
    return summary.get(sid, {}).get(cond, {}).get(path, {}).get("median")


def evaluate(summary: dict, overhead: dict | None, soak: dict | None) -> list[dict]:
    """PASS/FAIL/N/A verdicts against the documented targets."""
    v: list[dict] = []

    def add(sid: str, target: str, status: str, detail: str) -> None:
        v.append({"scenario": sid, "target": target, "status": status, "detail": detail})

    for sid in ("S1", "S1W", "S7"):
        if sid not in summary:
            continue
        off_p99, on_p99 = (_med(summary, sid, c, "probe.wake_us.p99") for c in ("off", "on"))
        off_m, on_m = (_med(summary, sid, c, "probe.miss_pct") for c in ("off", "on"))
        target = f"probe p99 wake latency -{S1_P99_GAIN_PCT:.0f}% or fewer deadline misses"
        if off_p99 is None or on_p99 is None:
            add(sid, target, "N/A", "needs both OFF and ON runs")
        else:
            gain = pct_change(off_p99, on_p99)
            fewer_misses = off_m is not None and on_m is not None and on_m < off_m
            ok = (gain is not None and gain <= -S1_P99_GAIN_PCT) or fewer_misses
            add(sid, target, "PASS" if ok else "FAIL",
                f"p99 {off_p99:.0f} -> {on_p99:.0f} us ({_pct(gain)}), "
                f"misses {_num(off_m)} -> {_num(on_m)} %")
    if "S3" in summary:
        target = "no OOM kill with conductor ON and PSI mem peak not higher than OFF"
        off_psi, on_psi = (_med(summary, "S3", c, "metrics.psi_mem_some.max") for c in ("off", "on"))
        kills = summary["S3"].get("on", {}).get("oom_kills", {}).get("max")
        if on_psi is None or off_psi is None:
            add("S3", target, "N/A", "needs both OFF and ON runs")
        else:
            ok = not kills and on_psi <= off_psi + S3_PSI_TOLERANCE
            add("S3", target, "PASS" if ok else "FAIL",
                f"PSI peak {off_psi:.1f} -> {on_psi:.1f} (tolerance +{S3_PSI_TOLERANCE}), "
                f"ON oom kills max {_num(kills)}")
    if overhead and overhead.get("cells"):
        cells = overhead["cells"]
        bad = [c for c in cells if c.get("error") or c.get("cpu_pct") is None
               or c["cpu_pct"] >= S5_CPU_MAX or (c.get("rss_mb", {}).get("max") or 0) >= S5_RSS_MAX_MB]
        worst_cpu = max((c.get("cpu_pct") or 0 for c in cells), default=0)
        worst_rss = max((c.get("rss_mb", {}).get("max") or 0 for c in cells), default=0)
        add("S5", f"daemon < {S5_CPU_MAX}% CPU and < {S5_RSS_MAX_MB:.0f} MB RSS",
            "FAIL" if bad else "PASS", f"worst cpu {worst_cpu:.2f}%, worst rss {worst_rss:.1f} MB")
    if soak:
        status = {True: "PASS", False: "FAIL"}.get(soak.get("pass"), "N/A")
        add("S6", f"RSS growth after warmup < {S6_GROWTH_MAX_MB:.0f} MB", status,
            f"growth {_num(soak.get('growth_mb'))} MB, slope {_num(soak.get('slope_mb_per_h'))} MB/h"
            + (f" ({soak['note']})" if soak.get("note") else "") + (f" ({soak['error']})" if soak.get("error") else ""))
    return v


def _num(x: float | None, nd: int = 2) -> str:
    return "-" if x is None else f"{x:.{nd}f}"


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1f}%"


def _cell(s: dict) -> str:
    if not s or s.get("median") is None:
        return "-"
    if s["n"] > 1:
        return f"{s['median']:.1f} [{s['min']:.1f}-{s['max']:.1f}]"
    return f"{s['median']:.1f}"


def render(results: dict) -> str:
    meta = results.get("meta", {})
    summary = results.get("summary", {})
    lines = [f"# Conductor benchmark report ({meta.get('started', '?')})", "",
             f"Host: {meta.get('host', '?')}, nproc {meta.get('nproc', '?')}, "
             f"duration {meta.get('duration')} s, warmup {meta.get('warmup')} s, reps {meta.get('reps')}, "
             f"conductor: {meta.get('conductor_mode', '?')}", "",
             "Values are medians across repetitions, [min-max] spread. Aborted runs are excluded.", "",
             "## Verdicts", "", "| Scenario | Target | Result | Detail |", "|---|---|---|---|"]
    for v in results.get("verdicts", []):
        lines.append(f"| {v['scenario']} | {v['target']} | **{v['status']}** | {v['detail']} |")
    if not results.get("verdicts"):
        lines.append("| - | - | N/A | no comparable data |")
    for sid in PAIRED:
        if sid not in summary:
            continue
        conds = list(summary[sid].keys())
        conds.sort(key=lambda c: {"off": 0, "on": 1}.get(c, 2))
        lines += ["", f"## {sid}: {TITLES[sid]}", ""]
        runs_line = ", ".join(f"{c}: {summary[sid][c]['_runs']['valid']}/{summary[sid][c]['_runs']['total']} valid runs"
                              for c in conds)
        lines += [runs_line, ""]
        header = "| Metric | " + " | ".join(c.upper() for c in conds)
        paired = "off" in conds and "on" in conds
        lines.append(header + (" | Delta ON vs OFF |" if paired else " |"))
        lines.append("|---" * (len(conds) + 1 + (1 if paired else 0)) + "|")
        for grp in SCENARIO_GROUPS[sid]:
            for path, label, _ in METRICS[grp]:
                cells = [summary[sid][c].get(path, {}) for c in conds]
                if all(not c or c.get("median") is None for c in cells):
                    continue
                row = f"| {label} | " + " | ".join(_cell(c) for c in cells)
                if paired:
                    row += " | " + _pct(pct_change(_med(summary, sid, "off", path),
                                                   _med(summary, sid, "on", path)))
                lines.append(row + " |")
    governed = [r for r in results.get("runs", []) if r.get("governed")]
    if governed:
        lines += ["", "### Cgroup changes observed on bench scopes", ""]
        for r in governed:
            desc = "; ".join(f"{name} {f}: {' -> '.join(vals)}" for name, files in r["governed"].items()
                             for f, vals in files.items())
            lines.append(f"- {r['scenario']} {r['condition']} rep {r['rep']}: {desc}")
    aborted = [r for r in results.get("runs", []) if r.get("aborted")]
    if aborted:
        lines += ["", "### Aborted / skipped runs", ""]
        lines += [f"- {r['scenario']} {r['condition']} rep {r['rep']}: {r['aborted']}" for r in aborted]
    if "S2" in meta.get("scenarios", []):
        lines += ["", "## S2", "", S2_NOTE]
    ov = results.get("overhead")
    if ov:
        lines += ["", f"## S5: {TITLES['S5']} ({ov.get('daemon')} daemon)", "",
                  "| Mode | Load | CPU % (pid) | CPU % (cgroup) | RSS avg MB | RSS max MB |",
                  "|---|---|---|---|---|---|"]
        for c in ov.get("cells", []):
            if c.get("error"):
                lines.append(f"| {c.get('mode')} | {'yes' if c.get('loaded') else 'no'} | {c['error']} | | | |")
                continue
            lines.append(f"| {c['mode']} | {'yes' if c['loaded'] else 'no'} | {_num(c.get('cpu_pct'))} | "
                         f"{_num(c.get('cgroup_cpu_pct'))} | {_num(c['rss_mb'].get('avg'), 1)} | "
                         f"{_num(c['rss_mb'].get('max'), 1)} |")
    soak = results.get("soak")
    if soak:
        lines += ["", f"## S6: {TITLES['S6']} ({soak.get('daemon')} daemon)", "",
                  f"- duration {soak.get('minutes')} min, warmup {_num(soak.get('warmup_s'), 0)} s, "
                  f"scopes created {soak.get('scopes_created')}, churn {soak.get('churn')}",
                  f"- RSS baseline {_num(soak.get('baseline_mb'))} MB, final {_num(soak.get('final_mb'))} MB, "
                  f"growth {_num(soak.get('growth_mb'))} MB, slope {_num(soak.get('slope_mb_per_h'))} MB/h, "
                  f"daemon CPU {_num(soak.get('daemon_cpu_pct'))} % during churn"]
    notes = results.get("notes") or []
    if notes:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in notes]
    return "\n".join(lines) + "\n"
