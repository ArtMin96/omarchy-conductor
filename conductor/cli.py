"""Command line interface: `conductor <cmd>` (SPEC section 13).

Talks to the daemon over IPC; only `daemon`, `revert --ledger-only` and `doctor`
work without a running daemon. Output is compact plain text, or JSON with --json.
Untrusted text (process names, labels) is stripped of control characters before
printing so it cannot inject terminal escape sequences.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import sys
import time
from typing import Any, Iterable

from conductor import __version__, paths
from conductor.core import ipc

MODULES = ("recorder", "advisor", "exit_watch", "focus_boost", "background_tamer",
           "thermal_guard", "memory_guard", "scheduler")
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([smhdw]?)")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class CliError(Exception):
    pass


# --------------------------------------------------------------------------- parsing helpers
def parse_duration(text: str) -> float:
    """'90', '90s', '2m', '1h30m', '7d' -> seconds."""
    s = text.strip().lower().replace(" ", "")
    if not s:
        raise CliError("empty duration")
    pos, total = 0, 0.0
    for m in _DUR_RE.finditer(s):
        if m.start() != pos:
            break
        total += float(m.group(1)) * _UNITS[m.group(2)]
        pos = m.end()
    if pos != len(s):
        raise CliError(f"invalid duration: {text!r} (use e.g. 90s, 2m, 1h, 7d)")
    return total


def parse_at(text: str, now: dt.datetime | None = None) -> float:
    """'14:32' (today, or yesterday if in the future), '2026-12-02 14:32[:ss]' or epoch."""
    s = text.strip()
    now = now or dt.datetime.now()
    try:
        return float(s)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return dt.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = dt.datetime.strptime(s, fmt).time()
        except ValueError:
            continue
        when = dt.datetime.combine(now.date(), t)
        if when > now:
            when -= dt.timedelta(days=1)
        return when.timestamp()
    raise CliError(f"invalid time: {text!r} (use HH:MM or 'YYYY-MM-DD HH:MM')")


def parse_value(text: str) -> Any:
    """CLI value -> JSON scalar/list if it parses, else the raw string."""
    try:
        v = json.loads(text)
    except ValueError:
        return text
    return v if isinstance(v, (bool, int, float, list, str)) else text


# --------------------------------------------------------------------------- output helpers
def clean(v: Any, width: int = 60) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        s = f"{v:.1f}"
    elif isinstance(v, (list, dict)):
        s = json.dumps(v, separators=(",", ":"), default=str)
    else:
        s = str(v)
    s = _CTRL_RE.sub(" ", s)
    return s if len(s) <= width else s[: width - 1] + "…"


def table(rows: list[dict[str, Any]], cols: list[str] | None = None, width: int = 48) -> str:
    if not rows:
        return "(none)"
    if cols is None:
        cols = []
        for r in rows[:20]:
            for k, v in r.items():
                if k not in cols and not isinstance(v, (dict, list)):
                    cols.append(k)
        cols = cols[:8]
    cells = [[clean(r.get(c), width) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    out = ["  ".join(c.upper().ljust(w) for c, w in zip(cols, widths)).rstrip()]
    out += ["  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip() for row in cells]
    return "\n".join(out)


def fmt_time(ts: Any) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "-"


def render_generic(data: Any) -> str:
    if isinstance(data, list):
        rows = [r for r in data if isinstance(r, dict)]
        for r in rows:
            for k in ("ts", "start", "end", "since"):
                if isinstance(r.get(k), (int, float)) and r[k] > 1e9:
                    r[k] = fmt_time(r[k])
        return table(rows) if rows else ("(none)" if not data else "\n".join(clean(x, 200) for x in data))
    if isinstance(data, dict):
        lines = []
        for k, v in data.items():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                lines.append(f"{clean(k)}:")
                lines.append("  " + render_generic(v).replace("\n", "\n  "))
            else:
                lines.append(f"{clean(k)}: {clean(v, 200)}")
        return "\n".join(lines)
    return clean(data, 400)


def render_status(st: dict[str, Any]) -> str:
    sysd = st.get("system") or {}
    on = "ON" if st.get("enabled") else "OFF"
    lines = [f"Conductor {clean(st.get('version'))}  protection {on}  mode {clean(st.get('mode'))}"]
    if sysd:
        temp = sysd.get("temp_c")
        lines.append(
            f"CPU {clean(sysd.get('cpu_pct'))}%  MEM {clean(sysd.get('mem_used_gb'))}/{clean(sysd.get('mem_total_gb'))} GB "
            f"({clean(sysd.get('mem_pct'))}%)  swap {clean(sysd.get('swap_used_gb'))} GB  "
            f"temp {clean(temp) + 'C' if temp is not None else '-'}{' THROTTLING' if sysd.get('throttling') else ''}  "
            f"psi cpu/mem/io {clean(sysd.get('psi_cpu'))}/{clean(sysd.get('psi_mem'))}/{clean(sysd.get('psi_io'))}  "
            f"profile {clean(sysd.get('power_profile'))}")
    mods = st.get("modules") or {}
    if mods:
        lines += ["", table([{"module": n, "on": "yes" if m.get("enabled") else "no",
                              "active": "yes" if m.get("active") else "", "status": m.get("text", "")}
                             for n, m in mods.items()], width=70)]
    if st.get("top"):
        lines += ["", "Top CPU:", table(st["top"], ["pid", "cpu_pct", "rss_mb", "label", "unit"])]
    if st.get("top_mem"):
        lines += ["", "Top memory:", table(st["top_mem"], ["pid", "rss_mb", "cpu_pct", "label"])]
    if st.get("interventions"):
        rows = [dict(r, since=fmt_time(r.get("since"))) for r in st["interventions"]]
        lines += ["", "Interventions:", table(rows, ["module", "label", "what", "since"])]
    if st.get("suggestions"):
        lines += ["", "Suggestions:", table(st["suggestions"], ["severity", "id", "title"])]
    if st.get("incidents"):
        rows = [dict(r, start=fmt_time(r.get("start"))) for r in st["incidents"]]
        lines += ["", "Recent incidents:", table(rows, ["kind", "start", "peak", "culprit"])]
    return "\n".join(lines)


def emit(data: Any, as_json: bool, render: Any = render_generic) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(render(data))


def call(cmd: str, args: dict[str, Any] | None = None, timeout: float = 5.0) -> Any:
    try:
        resp = ipc.request(cmd, args or {}, timeout=timeout)
    except ipc.IPCError as e:
        raise CliError(str(e)) from None
    if not resp.get("ok"):
        raise CliError(str(resp.get("error") or "request failed"))
    return resp.get("data")


# --------------------------------------------------------------------------- commands
def cmd_daemon(a: argparse.Namespace) -> int:
    from conductor.core import daemon
    return daemon.main()


def cmd_status(a: argparse.Namespace) -> int:
    emit(call("status"), a.json, render_status)
    return 0


def _simple(cmd: str, args: dict[str, Any]):
    def run(a: argparse.Namespace) -> int:
        emit(call(cmd, args), a.json)
        return 0
    return run


def cmd_mode(a: argparse.Namespace) -> int:
    emit(call("mode", {"mode": a.mode}), a.json)
    return 0


def cmd_toggle(on: bool):
    def run(a: argparse.Namespace) -> int:
        emit(call("toggle", {"module": a.module, "on": on}), a.json)
        return 0
    return run


def cmd_set(a: argparse.Namespace) -> int:
    emit(call("config.set", {"key": a.key, "value": parse_value(a.value)}), a.json)
    return 0


def cmd_config(a: argparse.Namespace) -> int:
    from conductor.core import config as configmod
    data = call("config.get")
    if a.json:
        emit(data, True)
    else:
        sys.stdout.write(configmod.dumps(data))
    return 0


def _since(a: argparse.Namespace) -> float | None:
    return parse_duration(a.since) if getattr(a, "since", None) else None


def cmd_top(a: argparse.Namespace) -> int:
    emit(call("top", {"since": _since(a), "limit": a.limit}, timeout=15), a.json)
    return 0


def cmd_history(a: argparse.Namespace) -> int:
    args = {"at": parse_at(a.at), "window": parse_duration(a.window)}
    emit(call("history", args, timeout=15), a.json)
    return 0


def cmd_since(cmd: str):
    def run(a: argparse.Namespace) -> int:
        emit(call(cmd, {"since": _since(a)}, timeout=15), a.json)
        return 0
    return run


def cmd_apply(a: argparse.Namespace) -> int:
    emit(call("apply", {"id": a.id}, timeout=30), a.json)
    return 0


def cmd_dismiss(a: argparse.Namespace) -> int:
    emit(call("dismiss", {"id": a.id, "hours": a.hours}), a.json)
    return 0


def cmd_protect(a: argparse.Namespace) -> int:
    if a.action == "list":
        data = call("protect.list")
        if a.json:
            emit(data, True)
        else:
            pats = data.get("patterns") or []
            print("\n".join(pats) if pats else "(never-touch list is empty)")
        return 0
    if not a.pattern:
        raise CliError(f"protect {a.action} needs a pattern, e.g. conductor protect {a.action} 'Claude Code'")
    data = call(f"protect.{a.action}", {"pattern": a.pattern})
    if a.json:
        emit(data, True)
    else:
        print(("never touching" if a.action == "add" else "no longer protecting") + f": {a.pattern}")
        print("list: " + (", ".join(data.get("patterns") or []) or "(empty)"))
    return 0


def cmd_explain(a: argparse.Namespace) -> int:
    emit(call("explain", {"pid": a.pid}), a.json)
    return 0


def cmd_revert(a: argparse.Namespace) -> int:
    if a.ledger_only:
        from conductor.core.instance import InstanceLock, LockBusy
        from conductor.core.ledger import Ledger
        ledger_path = paths.ledger_path()
        lock = InstanceLock(os.path.join(os.path.dirname(ledger_path), "conductor.lock"))
        try:
            lock.acquire(wait_s=1.0, write_pid=False)
        except LockBusy as e:
            # A live daemon owns this ledger: reverting it behind its back would undo
            # changes it still believes are applied (and it would never re-apply them).
            raise CliError(f"{e}; refusing to revert its ledger. Use 'conductor revert' "
                           "(asks the daemon) or stop the daemon first") from None
        except OSError as e:
            raise CliError(f"cannot take the instance lock: {e}") from None
        try:
            led = Ledger(ledger_path)
            n = led.revert_module(a.module) if a.module else led.revert_all()
            led.prune_missing()
        finally:
            lock.release()
        emit({"reverted": n, "remaining": len(led)}, a.json)
        return 0
    args: dict[str, Any] = {}
    if a.module:
        args["module"] = a.module
    if a.target:
        args["target"] = a.target
    emit(call("revert", args), a.json)
    return 0


def _gb(v: Any) -> str:
    return f"{float(v) / 1024 ** 3:.1f} GB" if isinstance(v, (int, float)) else "-"


def _pct(v: Any) -> str:
    return f"{float(v):.0f}%" if isinstance(v, (int, float)) else "n/a"


def render_details(d: dict[str, Any]) -> str:
    kind = d.get("kind")
    lines: list[str] = []
    if kind == "cpu":
        load = d.get("load") or {}
        pol = d.get("policy") or {}
        lines.append(f"CPU {_pct(d.get('usage'))}  avg {clean(d.get('freq_mhz'))} MHz  package "
                     f"{clean(d.get('temp_c'))}C  throttled {_pct(d.get('throttled_pct'))} of the time"
                     f" ({clean(d.get('throttle_per_s'))}/s)")
        lines.append(f"load {clean(load.get('load1'))} {clean(load.get('load5'))} {clean(load.get('load15'))}"
                     f"  tasks {clean(load.get('running'))}/{clean(load.get('tasks'))}"
                     f"  {clean(pol.get('driver'))} {clean(pol.get('governor'))} {clean(pol.get('epp'))}")
        lines += ["", table([{"cpu": c.get("cpu"), "core": c.get("core"), "usage": _pct(c.get("usage")),
                              "iowait": _pct(c.get("iowait")), "mhz": c.get("freq_mhz"),
                              "temp_c": c.get("temp_c")} for c in d.get("cores") or []])]
        if d.get("top"):
            lines += ["", "Top CPU:", table(d["top"], ["pid", "cpu_pct", "label"])]
    elif kind == "memory":
        lines.append(f"used {_gb(d.get('used'))} of {_gb(d.get('total'))}  available {_gb(d.get('available'))}"
                     f"  free {_gb(d.get('free'))}")
        lines.append(f"apps {_gb(d.get('apps'))}  cached {_gb(d.get('cached'))}  buffers {_gb(d.get('buffers'))}"
                     f"  shared {_gb(d.get('shared'))}")
        for z in d.get("zram") or []:
            lines.append(f"{clean(z.get('name'))} ({clean(z.get('algorithm'))}): {_gb(z.get('orig'))} stored in "
                         f"{_gb(z.get('compr'))} (ratio {clean(z.get('ratio'))}x), RAM used {_gb(z.get('mem_used'))}"
                         f" of {_gb(z.get('disksize'))}")
        for s in d.get("swaps") or []:
            lines.append(f"swap {clean(s.get('name'))} [{clean(s.get('kind'))}]: {_gb(s.get('used'))} of {_gb(s.get('size'))}")
        psi = d.get("psi") or {}
        lines.append(f"pressure some {clean(psi.get('some10'))}% / full {clean(psi.get('full10'))}% (avg10)")
        o = d.get("oomd") or {}
        lines.append(f"systemd-oomd {'running' if o.get('running') else 'not running'}: kills in app.slice at "
                     f"{clean(o.get('limit_pct'))}% full pressure for {clean(o.get('duration_s'))}s; now "
                     f"{clean(o.get('pressure_full10'))}% (headroom {clean(o.get('headroom_pct'))} points)")
        if d.get("top"):
            lines += ["", "Top memory:", table(d["top"], ["pid", "rss_mb", "label"])]
    elif kind == "gpu":
        if not d.get("available"):
            return "No DRM GPU found."
        f = d.get("freq") or {}
        lines.append(f"{clean(d.get('name') or d.get('driver'))} ({clean(d.get('driver'))}, {clean(d.get('card'))})"
                     f"  busy {_pct(d.get('busy_pct'))}  idle (RC6) {_pct(d.get('rc6_pct'))}")
        lines.append(f"clock {clean(f.get('act'))} MHz (requested {clean(f.get('cur'))}, "
                     f"range {clean(f.get('min'))}-{clean(f.get('max'))}, boost {clean(f.get('boost'))})")
        lines.append("engines: " + ", ".join(f"{clean(e.get('name'))} {_pct(e.get('busy_pct'))}"
                                             for e in d.get("engines") or []))
        if d.get("procs"):
            lines += ["", table([{"pid": p.get("pid"), "busy": _pct(p.get("busy_pct")), "mem_mb": p.get("mem_mb"),
                                  "label": p.get("label")} for p in d["procs"]])]
        src = d.get("sources") or {}
        lines.append("sources: " + ", ".join(f"{k} {'ok' if v else 'n/a'}" for k, v in src.items()))
    else:
        return render_generic(d)
    return "\n".join(lines)


STREAM_MIN_INTERVAL = 0.5
MAX_INTERVAL = 3600.0


def interval_arg(text: str) -> float:
    """argparse type for --interval: a finite number of seconds, > 0 and <= 3600.
    NaN, infinities, 1e999, zero and negatives are rejected with a usage error
    (exit 2) instead of a traceback later in time.sleep()."""
    try:
        v = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not math.isfinite(v) or v <= 0 or v > MAX_INTERVAL:
        raise argparse.ArgumentTypeError(
            f"must be a finite number of seconds, > 0 and <= {MAX_INTERVAL:g} (got {text!r})")
    return v


def cmd_details(a: argparse.Namespace) -> int:
    if getattr(a, "stream", False):
        return _details_stream(a.kind, max(STREAM_MIN_INTERVAL, float(a.interval)))
    data = call("details", {"kind": a.kind})
    # Rates are deltas between two asks: a cold daemon cache answers once without
    # them, so ask again shortly (in this process, the daemon never waits).
    if isinstance(data, dict) and data.get("warm") is False:
        time.sleep(0.6)
        data = call("details", {"kind": a.kind})
    emit(data, a.json, render_details)
    return 0


def _details_stream(kind: str, interval: float) -> int:
    """One compact JSON line per interval ({"ok", "data", "error"}) until the reader
    goes away (broken pipe), the parent exits (we were re-parented) or SIGTERM.

    For the panel's detail views: one long-lived process instead of a new Python
    interpreter every 1.5 s. A daemon that is down is reported as an error line and
    retried; the stream itself never ends because of it."""
    parent = os.getppid()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while True:
            try:
                resp = ipc.request("details", {"kind": kind}, timeout=5.0)
            except ipc.IPCError as e:
                resp = {"ok": False, "data": None, "error": str(e)}
            sys.stdout.write(json.dumps(resp, separators=(",", ":"), allow_nan=False, default=str) + "\n")
            sys.stdout.flush()
            time.sleep(interval)
            if os.getppid() != parent:
                return 0
    except BrokenPipeError:
        _silence_stdout()
    except ValueError:      # a non-finite number from a broken daemon: stop, do not spin
        return 1
    return 0


def cmd_subscribe(a: argparse.Namespace) -> int:
    """Raw state JSON lines (one per tick) for the shell plugin."""
    try:
        for state in ipc.stream("subscribe"):
            sys.stdout.write(json.dumps(state, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    except ipc.IPCError as e:
        raise CliError(str(e)) from None
    except BrokenPipeError:
        _silence_stdout()
    return 0


def _silence_stdout() -> None:
    """The reader went away: point stdout at /dev/null so the exit flush stays quiet."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except OSError:
        pass


def cmd_watch(a: argparse.Namespace) -> int:
    interval = max(0.5, a.interval)
    tty = sys.stdout.isatty()
    while True:
        try:
            text = render_status(call("status"))
        except CliError as e:
            text = f"conductor: {e}"
        if tty:
            sys.stdout.write("\x1b[H\x1b[2J")
        sys.stdout.write(f"{time.strftime('%H:%M:%S')}  (Ctrl-C to quit)\n{text}\n")
        sys.stdout.flush()
        time.sleep(interval)


# --------------------------------------------------------------------------- doctor
def _check(results: list[dict[str, str]], name: str, level: str, detail: str) -> None:
    results.append({"check": name, "result": level, "detail": detail})


def doctor() -> list[dict[str, str]]:
    from conductor.core import config as configmod
    from conductor.core.ledger import Ledger
    from conductor.tools import cgroupfs, systemd
    r: list[dict[str, str]] = []
    _check(r, "python", "OK" if sys.version_info >= (3, 11) else "FAIL", sys.version.split()[0])
    _check(r, "not root", "OK" if os.geteuid() != 0 else "FAIL", f"uid {os.geteuid()}")
    ur = paths.user_root_rel()
    ctrls = (cgroupfs.read(ur, "cgroup.controllers") or "").split()
    if not ctrls:
        _check(r, "cgroup v2", "FAIL", f"cannot read {paths.user_root()}/cgroup.controllers")
    else:
        missing = [c for c in ("cpu", "memory") if c not in ctrls]
        _check(r, "cgroup delegation", "FAIL" if missing else "OK",
               f"user controllers: {' '.join(ctrls)}" + (f" (missing {', '.join(missing)})" if missing else ""))
    for root in paths.manageable_roots_rel():
        sub = (cgroupfs.read(root, "cgroup.subtree_control") or "").split()
        name = root.rsplit('/', 1)[-1]
        ok = {"cpu", "memory"} <= set(sub)
        note = ""
        if not ok and name == "background.slice":
            note = " (CPU limits are not possible here; Conductor isolates heavy jobs into app.slice/app-conductor.slice instead)"
        _check(r, f"subtree {name}", "OK" if ok else ("INFO" if note else "WARN"),
               "subtree_control: " + (" ".join(sub) or "(none / missing)") + note)
    app = paths.manageable_roots_rel()[0]
    sample = next((c for c in cgroupfs.list_cgroups(app)[1:] if c.endswith(".scope")), None)
    if sample is None:
        _check(r, "writable files", "WARN", "no scope under app.slice to test")
    else:
        base = cgroupfs.abspath(sample) or ""
        bad = [f for f in sorted(cgroupfs.WRITABLE_FILES) if not os.access(os.path.join(base, f), os.W_OK)]
        _check(r, "writable files", "WARN" if bad else "OK",
               f"{sample.rsplit('/', 1)[-1]}: " + (f"not writable: {', '.join(bad)}" if bad else "all writable (checked with access(), nothing written)"))
    try:
        from conductor.tools import hyprland
        d = hyprland.socket_dir()
        _check(r, "hyprland socket", "OK" if d else "WARN",
               d or "not found: governing features will not demote/squeeze/freeze/cap anything "
                    "without current window and focus data")
    except Exception as e:  # noqa: BLE001
        _check(r, "hyprland socket", "WARN", f"adapter unavailable: {e}")
    oomd = systemd.is_active("systemd-oomd.service", user=False)
    _check(r, "systemd-oomd", "INFO", "active (Conductor must act before 50% PSI / 20s)" if oomd else "inactive")
    scx = [b for b in ("scxctl", "scx_loader") if shutil.which(b)]
    _check(r, "scx", "OK" if len(scx) == 2 else "INFO",
           "installed" if len(scx) == 2 else "not installed (sudo pacman -S scx-scheds scx-tools)")
    plugin = os.path.expanduser("~/.config/omarchy/plugins/artmins96.conductor")
    _check(r, "shell plugin", "OK" if os.path.isdir(plugin) else "WARN", plugin if os.path.isdir(plugin) else "not installed")
    try:
        _, problems = configmod.load_checked()
        _check(r, "config", "WARN" if problems else "OK",
               "; ".join(problems)[:300] if problems else paths.config_file())
    except configmod.ConfigError as e:
        _check(r, "config", "FAIL", f"{e} (the daemon starts in monitor mode until this is fixed)")
    from conductor.core import instance
    holder = instance.held_by_other(os.path.join(os.path.dirname(paths.ledger_path()), "conductor.lock"))
    _check(r, "instance lock", "OK" if holder is None or holder > 0 else "INFO",
           f"held by daemon pid {holder}" if holder and holder > 0
           else ("held (pid unknown)" if holder else "free (no daemon running)"))
    n = len(Ledger(paths.ledger_path()))
    try:
        ping = ipc.request("ping", timeout=2)
        running = bool(ping.get("ok"))
    except ipc.IPCError:
        running = False
    _check(r, "daemon", "OK" if running else "WARN", "running" if running else "not running")
    if n and not running:
        _check(r, "ledger", "WARN", f"{n} unreverted change(s); run 'conductor revert --ledger-only'")
    else:
        _check(r, "ledger", "OK", f"{n} active change(s)")
    return r


def cmd_doctor(a: argparse.Namespace) -> int:
    results = doctor()
    emit(results, a.json, lambda d: table(d, ["result", "check", "detail"], width=90))
    return 1 if any(x["result"] == "FAIL" for x in results) else 0


# --------------------------------------------------------------------------- argparse
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    p = argparse.ArgumentParser(prog="conductor", description="CPU/memory protection for Omarchy")
    p.add_argument("--version", action="version", version=f"conductor {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    def add(name: str, func: Any, help_: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, parents=[common], help=help_)
        sp.set_defaults(func=func)
        return sp

    add("daemon", cmd_daemon, "run the daemon in the foreground")
    add("status", cmd_status, "show current state")
    add("reload", _simple("reload", {}), "re-read config.toml (same as systemctl --user reload conductor)")
    add("on", _simple("master", {"on": True}), "turn protection on")
    add("off", _simple("master", {"on": False}), "turn protection off (reverts everything)")
    add("mode", cmd_mode, "set mode").add_argument("mode", choices=("monitor", "advise", "active"))
    add("enable", cmd_toggle(True), "enable a module").add_argument("module", choices=MODULES)
    add("disable", cmd_toggle(False), "disable a module").add_argument("module", choices=MODULES)
    sp = add("set", cmd_set, "set a config key, e.g. background_tamer.weight 20")
    sp.add_argument("key")
    sp.add_argument("value")
    add("config", cmd_config, "print the live config")
    sp = add("top", cmd_top, "top consumers from history")
    sp.add_argument("--since", default=None, help="e.g. 1h, 30m, 3d (default: 24h, at most 7d)")
    sp.add_argument("--limit", type=int, default=15)
    sp = add("history", cmd_history, "what was happening at a given time")
    sp.add_argument("--at", required=True, help="'14:32' or '2026-12-02 14:32'")
    sp.add_argument("--window", default="2m")
    for name, default in (("incidents", "24h"), ("actions", "24h"), ("exits", "7d")):
        add(name, cmd_since(name), f"list {name}").add_argument("--since", default=default)
    add("suggestions", _simple("suggestions", {}), "list suggestions")
    add("apply", cmd_apply, "apply a suggestion").add_argument("id")
    sp = add("dismiss", cmd_dismiss, "dismiss a suggestion")
    sp.add_argument("id")
    sp.add_argument("--hours", type=float, default=24.0)
    add("explain", cmd_explain, "explain a process").add_argument("pid", type=int)
    sp = add("protect", cmd_protect, "never touch matching apps: protect add|remove|list [pattern]")
    sp.add_argument("action", choices=("add", "remove", "list"))
    sp.add_argument("pattern", nargs="?", default=None,
                    help="case-insensitive part of a process label/name or unit, e.g. 'Claude Code'")
    sp = add("revert", cmd_revert, "revert active changes")
    sp.add_argument("--module", default=None)
    sp.add_argument("--target", default=None, help="revert one cgroup (relative path)")
    sp.add_argument("--ledger-only", action="store_true", help="no daemon needed: revert ledger.json directly")
    add("subscribe", cmd_subscribe, "stream state JSON lines (for the shell plugin)")
    add("watch", cmd_watch, "live status refresh").add_argument("--interval", type=interval_arg, default=2.0)
    add("doctor", cmd_doctor, "check the environment")
    dp = add("details", cmd_details, "CPU cores, memory or GPU details")
    dp.add_argument("kind", choices=("cpu", "memory", "gpu"))
    dp.add_argument("--stream", action="store_true",
                    help="keep running: one JSON line per --interval (for the shell plugin)")
    dp.add_argument("--interval", type=interval_arg, default=1.5,
                    help="seconds between lines with --stream (finite, > 0, <= 3600)")
    return p


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        code = args.func(args)
    except CliError as e:
        print(f"conductor: {e}", file=sys.stderr)
        code = 1
    except KeyboardInterrupt:
        code = 130
    except BrokenPipeError:
        _silence_stdout()
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
