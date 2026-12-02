# Conductor — CPU/memory protection plugin for Omarchy (SPEC v1)

Repo: omarchy-conductor. Python 3 **standard library only** (no pip deps), run with /usr/bin/python3 (NOT the mise shim).
Tests: stdlib unittest (no pytest): /usr/bin/python3 -m unittest discover -s tests -v

## 0. Facts about the reference machine (verified)
HP ProBook 450 G5, i7-8550U 4C/8T, 15.5 GiB RAM, cooling problem (98-100C, constant thermal throttling), Omarchy 4.5.0-3, kernel 7.2 (cgroup v2, PSI, sched_ext capable, scx NOT installed).
systemd-oomd active: kills cgroups under user app.slice at 50% memory PSI for 20s. zram 15.5G.
User cgroup delegation: controllers cpu memory pids (NO io) at user@1000.service, app.slice. User can write cpu.weight, cpu.max, cpu.idle, memory.high, memory.max, cgroup.freeze, memory.reclaim on scopes under app.slice. ulimit -e = 0 => nice can only be raised (lowering priority is irreversible) => DO NOT use renice; use cgroups.
Apps launched via uwsm into app.slice/app-*.scope or app.slice/app-graphical.slice/app-Hyprland-*.scope. Brave main proc moves itself to app.slice/app-org.chromium.Chromium-<pid>.scope; its renderers stay in the launch scope.
Terminal (ghostty) scope app-ghostty-surface-transient-*.scope holds claude, lerd mcp, shells, and whatever they spawn.
Hogs observed: terminal-started 'just' Gradle builds (run-*.scope under app.slice, up to 9.5G), 6 lerd Vite dev servers (user units lerd-vite-*.service, process name node-MainThread), Omarchy Agents widget collectors (omarchy-agent-usage-*), llama-server in docker (system.slice — out of reach, report only).
Hyprland socket: $XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock (events) and .socket.sock (requests, e.g. 'j/activewindow', 'j/clients'). HYPRLAND_INSTANCE_SIGNATURE is in the systemd --user environment. If unset, glob $XDG_RUNTIME_DIR/hypr/*/.socket2.sock.
powerprofilesctl get/set works unprivileged (profiles: performance, balanced, power-saver).

## 1. Architecture & layout (each agent owns only its files)
Layered, one-way dependencies:  cli -> core.ipc client;  core (daemon) -> services/controllers -> observe -> tools -> model.
- tools/       = thin, stateless(ish) adapters to the OS. ONLY place that touches /proc, /sys, cgroupfs, sockets, subprocess. No policy, no decisions.
- observe/     = turns raw tool data into Snapshots, labels, history, incidents. No writes to the system.
- controllers/ = governing policies (decide + act through core.ledger only). Never import other controllers. Never touch files directly — only via tools.cgroup through the Ledger.
- services/    = non-governing features (recorder, advisor, exit_watch). Read-only to the system (except advisor actions executed only when the user clicks Apply).
- core/        = daemon loop, registry of features, config, ledger, ipc, state building, security checks.

conductor/__init__.py, __main__.py                 [A]
conductor/model.py                                 [A]  shared dataclasses (section 3), EXACTLY as specified
conductor/paths.py                                 [A]
conductor/core/config.py                           [A]
conductor/core/ledger.py                           [A]
conductor/core/ipc.py                              [A]
conductor/core/daemon.py                           [A]  loop, scheduling, signal handling, DaemonContext
conductor/core/registry.py                         [A]  feature registry: name -> class, enable/disable lifecycle
conductor/core/state.py                            [A]  builds the section-8 state dict
conductor/core/protect.py                          [A]  is_protected(), manageable-root checks
conductor/cli.py                                   [A]
conductor/features/base.py                         [A]  Feature base class (section 4; "Module" in text below == Feature)
conductor/tools/cgroupfs.py                        [A]  (was cgroup.py) read/write/list/pids/cgroup_of/psi parsing/isolate_pids
conductor/tools/systemd.py                         [A]  busctl/systemctl --user wrappers (argv lists only), StartTransientUnit, unit show/stop
conductor/tools/notify.py                          [A]
conductor/tools/procfs.py                          [B]  /proc readers: stat, statm, cmdline, cwd, cgroup, meminfo, loadavg, stat(cpu), pressure
conductor/tools/sysfs.py                           [B]  thermal zones, throttle counters, cpufreq, platform_profile
conductor/tools/power.py                           [C]  powerprofilesctl get/set
conductor/tools/hyprland.py                        [C]  socket2 event listener thread + request socket (activewindow, clients)
conductor/tools/scx.py                             [C]  scxctl wrapper
conductor/observe/sampler.py                       [B]
conductor/observe/explain.py                       [B]
conductor/observe/history.py                       [B]
conductor/observe/incidents.py                     [B]
conductor/services/recorder.py                     [B]
conductor/services/advisor.py                      [B]
conductor/services/exit_watch.py                   [C]
conductor/controllers/focus_boost.py               [C]
conductor/controllers/background_tamer.py          [C]
conductor/controllers/thermal_guard.py             [C]
conductor/controllers/memory_guard.py              [C]
conductor/controllers/scheduler.py                 [C]
plugin/artmins96.conductor/**                      [D]  Omarchy shell plugin (QML)
menu/omarchy-menu-conductor.jsonc                  [D]
install.sh, uninstall.sh                           [D]
systemd/conductor.service                          [A]
bench/**                                           [E]
tests/test_<area>_*.py  (A: test_core_*, B: test_observe_*, C: test_govern_*, E: test_bench_*); tests/fixtures/ fake /proc, /sys, cgroup trees
docs/ (later phase)
Feature names used in config/IPC/UI: recorder, advisor, exit_watch (services); focus_boost, background_tamer, thermal_guard, memory_guard, scheduler (controllers).
Wherever the text below says "conductor/cgroup.py" read "conductor/tools/cgroupfs.py"; "modules/" read "features/" (base), "services/" or "controllers/".

## 2. Paths (conductor/paths.py) — every path overridable by env for tests
CONFIG_FILE  = $CONDUCTOR_CONFIG or ~/.config/conductor/config.toml
STATE_DIR    = $CONDUCTOR_STATE_DIR or ~/.local/state/conductor        (history.db lives here)
RUNTIME_DIR  = $CONDUCTOR_RUNTIME_DIR or $XDG_RUNTIME_DIR/conductor    (conductor.sock, ledger.json)
PROC_ROOT    = $CONDUCTOR_PROC_ROOT or /proc
SYS_ROOT     = $CONDUCTOR_SYS_ROOT or /sys
CGROUP_ROOT  = $CONDUCTOR_CGROUP_ROOT or /sys/fs/cgroup
USER_ROOT    = CGROUP_ROOT/user.slice/user-<uid>.slice/user@<uid>.service   (uid = os.getuid())
MANAGEABLE   = [USER_ROOT/app.slice, USER_ROOT/background.slice]  — the ONLY subtrees Conductor may ever write to.
Expose functions (not module constants) so env changes in tests take effect: config_file(), state_dir(), runtime_dir(), socket_path(), ledger_path(), history_db(), proc_root(), sys_root(), cgroup_root(), user_root(), manageable_roots().

## 3. conductor/model.py (shared dataclasses — exact)
from dataclasses import dataclass, field
@dataclass
class ProcInfo:
    pid: int; ppid: int; comm: str; cmdline: list[str]
    cpu_pct: float          # % of ONE core over last interval (can exceed 100)
    rss_kb: int; cgroup: str  # cgroup path relative to cgroup root, e.g. "/user.slice/.../app.slice/run-p1.scope"
    unit: str               # last path component ending in .scope/.service or ""
    label: str = ""         # human explanation from explain.py (filled by sampler)
    starttime: int = 0      # field 22 of /proc/pid/stat (guards PID reuse)
@dataclass
class CgroupInfo:
    path: str               # relative to cgroup root
    name: str               # basename
    cpu_pct: float          # from cpu.stat usage_usec delta, % of one core
    mem_current: int        # bytes (memory.current)
    mem_peak: int           # bytes (memory.peak if exists else 0)
    psi_mem_some10: float   # memory.pressure some avg10
    psi_cpu_some10: float
    pids: list[int] = field(default_factory=list)   # all pids in this cgroup AND descendants
    has_window: bool = False   # filled by daemon from hyprland clients
    focused: bool = False
@dataclass
class SystemInfo:
    cpu_pct: float          # 0..100 of whole machine
    load1: float
    mem_total: int; mem_available: int; swap_total: int; swap_used: int  # bytes
    psi_cpu_some10: float; psi_mem_some10: float; psi_mem_full10: float; psi_io_some10: float; psi_io_full10: float
    temp_c: float | None    # max of x86_pkg_temp thermal zones / coretemp package
    throttle_per_s: float   # package_throttle_count delta per second (sum is fine, use cpu0 package counter)
    freq_mhz: float         # mean scaling_cur_freq
    power_profile: str      # from /sys/firmware/acpi/platform_profile or powerprofilesctl get (cache 30s)
@dataclass
class Snapshot:
    ts: float; interval: float
    system: SystemInfo
    procs: list[ProcInfo]   # ALL user-visible processes with cpu/rss
    cgroups: dict[str, CgroupInfo]  # keyed by relative path; only cgroups under user_root (all depths) plus top-level system.slice children for reporting
    focused_pid: int | None = None
@dataclass
class Action:              # a reversible change performed by a governor module
    module: str; target: str  # target = cgroup relative path
    file: str               # e.g. "cpu.weight"
    old: str; new: str; reason: str; ts: float; label: str = ""
@dataclass
class Suggestion:
    id: str                 # stable id, e.g. "vite-idle:lerd-vite-foo.service"
    severity: str           # "info" | "warning" | "critical"
    title: str; body: str
    action: dict | None = None  # {"cmd": <ipc cmd>, "args": {...}, "label": "Stop it"} or None
    module: str = "advisor"
@dataclass
class Incident:
    id: int | None; kind: str   # "cpu" | "memory" | "io" | "thermal"
    start: float; end: float | None; peak: float
    culprit: str            # label of top contributor
    details: dict = field(default_factory=dict)  # top 5 procs/cgroups with labels, focused window title, temp, actions taken

## 4. conductor/modules/base.py
class Module:
    name: str = "base"
    governs: bool = False     # True => only acts when mode == "active" (in "advise" it must emit Suggestions describing what it WOULD do; in "monitor" it does nothing)
    def __init__(self, ctx): self.ctx = ctx   # ctx: DaemonContext (below)
    def start(self) -> None: ...              # called when module becomes enabled
    def stop(self) -> None: ...               # called when disabled / daemon shutdown / master off. Governing modules MUST revert all their actions here via ctx.ledger.revert_module(self.name)
    def tick(self, snap: "Snapshot") -> None: ...   # called every sample
    def status(self) -> dict: return {}        # shown in UI: {"active": bool, "text": str, ...}
    def suggestions(self) -> list["Suggestion"]: return []
    def handle(self, cmd: str, args: dict) -> dict | None: return None  # optional module-specific IPC commands ("<module>.<cmd>")
DaemonContext (defined in daemon.py, passed to modules) attributes:
    config: dict (live, whole config), mode: str, ledger: Ledger, history: History|None (set by recorder), notify(title, body, urgency="normal"),
    hypr: HyprlandWatcher|None, last_snapshot: Snapshot|None, log: logging.Logger,
    is_protected(cgroup_path:str, procs:list[ProcInfo]) -> bool,
    record_action(action: Action) -> None  (stores into history if available + in-memory recent list),
    emit_incident(Incident), now() -> float

## 5. Config (~/.config/conductor/config.toml) — defaults in config.py DEFAULTS; unknown keys preserved; writer is a small own TOML serializer (tables of scalars/lists only)
enabled = true                  # MASTER switch. false => all modules stopped, every change reverted, sampling stops; daemon keeps only IPC alive.
mode = "active"                 # "monitor" | "advise" | "active"
[recorder]          enabled=true  interval_busy=2.0 interval_idle=5.0 retention_days=7 top_n=15
[advisor]           enabled=true
[notify]            enabled=true  min_severity="warning"   # info|warning|critical
[focus_boost]       enabled=true  weight=500              # cpu.weight for cgroups of the focused app (and its process tree), up to (excluding) app.slice
[background_tamer]  enabled=true  cpu_threshold=120.0 sustain_s=6 calm_s=45 weight=10 use_cpu_idle=false isolate_from_windowed=true exclude=[]
[thermal_guard]     enabled=true  temp_high=96.0 temp_ok=88.0 sustain_s=20 cap_cpus=3.0 power_profile_switch=false hot_profile="balanced"
[memory_guard]      enabled=true  psi_some=15.0 avail_min_pct=12.0 sustain_s=5 squeeze_ratio=0.85 freeze_enabled=false freeze_psi=35.0 freeze_max_s=30
[exit_watch]        enabled=true  apps=["brave","chromium","chrome","firefox","code","zed"]
[scheduler]         enabled=false scheduler="scx_bpfland" scx_mode="auto"
[protect]           comms=["Hyprland","quickshell","qs","pipewire","wireplumber","pipewire-pulse","uwsm","systemd","dbus-broker","conductor"] units=["session.slice"] cgroup_globs=[] user_patterns=[]   # "Never touch" list: case-insensitive substrings of a process label/comm or unit name (2-120 chars, max 64); CLI 'conductor protect add|remove|list', IPC protect.add/protect.remove/protect.list {pattern}, panel pin button on process and intervention rows; state.protect.user_patterns. A matching cgroup is protected: nothing is boosted, demoted, capped, squeezed, frozen or isolated there, and existing holds are released on the next tick.
Config is re-read on SIGHUP and after every IPC "set"/"toggle"/"mode"/"master" (which also persist it). Validation clamps numbers to sane ranges (weight 1..10000, ratios 0.3..1.0, temps 50..105, cap_cpus 0.5..nproc).

## 6. Ledger (conductor/ledger.py) — the safety core
class Ledger:
    def __init__(self, path)   # persisted JSON list of Actions at runtime_dir/ledger.json (atomic write) so a crashed daemon's changes are reverted on next start
    def apply(self, action: Action) -> bool   # reads current value into action.old if first change of (target,file); writes new; records; returns False if target outside manageable_roots(), missing, or write fails. Never raises.
    def revert(self, target: str, file: str | None = None) -> int
    def revert_module(self, module: str) -> int
    def revert_all(self) -> int
    def active(self) -> list[Action]
    def prune_missing(self) -> None   # drop entries whose cgroup no longer exists
Rule: original value captured once per (target,file); multiple modules touching same (target,file) => last writer wins but revert restores the ORIGINAL only when no other module still holds it (keep a per-(target,file) owner stack). The original is NOT restored when the live value is no longer ours (changed outside Conductor meanwhile). memory.high below 64 MiB is never written.
Single instance: the daemon takes flock(LOCK_EX) on runtime_dir/conductor.lock BEFORE reading or recovering ledger.json and holds it for its lifetime; a second daemon exits with code 75 (RestartPreventExitStatus=75). 'revert --ledger-only' (and ExecStopPost) takes the same lock and refuses while a live daemon holds it.
cgroup.py helpers: read(path_rel, file)->str|None, write(path_rel, file, value)->bool (refuses outside manageable_roots), list_cgroups(root_rel)->list[str], pids(path_rel, recursive=True)->list[int], cgroup_of(pid)->str, is_under(path, root)->bool, parse_psi(text)->dict, read_cpu_usage_usec(path)->int|None.
Moving processes (isolate): via systemd D-Bus: busctl --user call org.freedesktop.systemd1 /org/freedesktop/systemd1 org.freedesktop.systemd1.Manager StartTransientUnit "ssa(sv)a(sa(sv))" "conductor-isolated-<pid>-<n>.scope" fail 3 PIDs au <N> <pids...> Slice s background.slice Description s "Conductor: isolated <label>" 0 — implemented in cgroup.py as isolate_pids(pids, label)->str|None (returns new scope relative path). Reversible: Ledger.record_move stores (pid, starttime, original cgroup) per moved pid in ledger.json "moves"; every revert path (calm, protected/focused/windowed, isolate_from_windowed off, feature stop, mode change, off, revert, daemon stop, crash recovery, revert --ledger-only) writes the processes still in the scope back to their original cgroup.procs (cgroupfs.move_pid: manageable, no symlinks, owned by us; else left and logged); systemd collects the empty scope.

## 7. IPC (conductor/ipc.py) — unix socket at socket_path(), mode 0600, newline-delimited JSON
Request: {"cmd": str, "args": {...}}  Response: {"ok": bool, "data": ..., "error": str|None}
Commands (daemon.py implements): 
 status -> state dict (section 8)
 subscribe -> streams one state JSON line per tick until client disconnects (no response wrapper per line; each line is the state dict)
 config.get -> whole config;  config.set {"key":"background_tamer.weight","value":20} -> persists
 master {"on": bool};  mode {"mode": "monitor|advise|active"};  toggle {"module": name, "on": bool}
 top {"since": seconds|None, "limit": 15} -> aggregated from history (B: History.top)
 history {"at": epoch, "window": 120} -> system + top procs around that time (B)
 incidents {"since": seconds} ;  actions {"since": seconds} ; exits {"since": seconds}
 suggestions ; apply {"id": suggestion id} ; dismiss {"id": id, "hours": 24}
 explain {"pid": int} -> label + details (B: explain.explain_pid)
 revert {"module": name|None} -> reverts; when module given only that module
 details {"kind": "cpu|memory|gpu"} -> on-demand detail view data (observe/details.py): per-core usage/clock/temp, throttling, load; RAM composition, zram ratio, swaps, memory PSI vs systemd-oomd's kill line; GPU clocks (sysfs gt_*_freq_mhz), RC6 idle, busy per engine and per app from DRM fdinfo. Computed only when asked (no per-tick cost), small bounded delta caches forgotten after 30 s unused; rates need two asks ("warm"). The panel runs ONE 'conductor details <kind> --stream' process (a JSON line every 1.5 s) only while a detail view is open.
 <module>.<cmd> -> forwarded to Module.handle
Client: ipc.request(cmd, args, timeout=3) -> dict ; ipc.stream(cmd) -> iterator of dicts.

## 8. State dict (what "status"/"subscribe" return; the QML plugin consumes this)
{"ts": float, "version": "0.1.0", "enabled": bool, "mode": str,
 "modules": {name: {"enabled": bool, "active": bool, "text": str}},
 "system": {"cpu_pct", "mem_pct", "mem_used_gb", "mem_total_gb", "swap_used_gb", "psi_cpu", "psi_mem", "psi_io", "temp_c", "throttling": bool, "freq_mhz", "power_profile"},
 "top": [{"pid","label","cpu_pct","rss_mb","unit"}] (max 8, by cpu),
 "top_mem": [same] (max 8, by rss, grouped per app label),
 "interventions": [{"module","target","label","what","since"}],   # active ledger entries, human readable ("CPU share lowered to 10")
 "suggestions": [Suggestion as dict],
 "incidents": [last 5 Incident as dict],
 "actions_24h": {"total": int, "by_module": {module: int}},   # automatic actions in the last 24 h (hourly buckets, seeded from history); the panel's "auto-actions today"
 "spark": {"cpu": [last 60 floats], "mem": [...], "temp": [...]} }

## 9. Install layout (install.sh, idempotent; uninstall.sh reverses everything)
Python package copied to ~/.local/share/conductor/app/conductor/ ; launcher ~/.local/bin/conductor = exec /usr/bin/python3 -P -c "import sys; sys.path.insert(0, '$HOME/.local/share/conductor/app'); from conductor.cli import main; main()" "$@" (or equivalent script file)
systemd user unit ~/.config/systemd/user/conductor.service: ExecStart=%h/.local/bin/conductor daemon ; ExecStopPost=%h/.local/bin/conductor revert --ledger-only ; Restart=on-failure ; Slice=session.slice ; MemoryMax=256M ; CPUWeight=200 ; Nice=0 ; WantedBy=graphical-session.target (or default.target if graphical-session not available) — enable --now.
Shell plugin copied (NO symlinks) to ~/.config/omarchy/plugins/artmins96.conductor/ then 'omarchy plugin validate', 'omarchy plugin enable artmins96.conductor --section right' (check exact CLI syntax with --help), menu snippet merged into ~/.config/omarchy/extensions/omarchy-menu.jsonc WITHOUT destroying existing entries (backup first).
Default config written only if absent.

## 10. Behaviour rules (governing modules) — apply only when enabled && mode=="active"; in "advise" produce Suggestions with action {"cmd":"<module>.apply","args":{...}} the user can click; in "monitor" do nothing
- NEVER touch cgroups outside manageable_roots(); NEVER touch cgroups containing a protected process (ctx.is_protected) or the focused window's cgroups (except focus_boost raising them); never touch conductor's own cgroup.
- Every change goes through ctx.ledger.apply and ctx.record_action, and is auto-reverted when its condition clears (hysteresis), when the module is disabled, on mode change away from active, on master off, and on daemon exit.
- Fail closed without window data: when Hyprland focus/window data is missing or stale (no watcher, disconnected, failed refresh), background_tamer, memory_guard and thermal_guard start NO new demote/isolate/squeeze/freeze/cap (nor suggest one); they only keep or revert what they hold, and say so in their status text.
- A focus change between ticks immediately releases every governing module's hold (freeze, cap, squeeze, demotion) on the newly focused app's cgroups.
- focus_boost: on Hyprland activewindow change, get focused pid, collect the cgroups of that pid and all its descendants (by ppid tree) and each ancestor cgroup up to but excluding app.slice; set cpu.weight=weight. Revert the previous focus's boosts on change. Multi-window/multi-surface apps (Hyprland reports one pid for several windows, e.g. Ghostty; or the pid has shell children in two or more cgroups of their own = tabs/splits): the focused pid cannot say which surface is focused, so the surface whose pty saw the most recent input (stat of /dev/pts/N on the surface shell's stdin: atime, 8 s granularity) within 60 s is treated as focused and boosted with the app's own process tree; on a tie (a focus switch stamps both terminals) or no recent input, only the app's own tree is boosted. Other surfaces (SnapIndex.surface_cgroups) are neither focused nor windowed, and NO controller ever restricts a surface scope as a whole (SURFACES_ELIGIBLE=False): background_tamer only isolates+demotes heavy child subtrees inside it (never the shell, claude, terminal or editor processes).
- background_tamer: a cgroup under app.slice/background.slice with no window (has_window False), not focused, not protected, with cpu_pct >= cpu_threshold in at least 3 of the last 4 samples (latest included) that cover >= sustain_s (default 6 s; a sample covers its own interval) => cpu.weight=weight (or cpu.idle=1 if use_cpu_idle). Revert after cpu below threshold/2 for calm_s. isolate_from_windowed: if the hog is a process subtree inside a WINDOWED, focused or terminal-surface scope (e.g. a build started from the terminal / Claude Code), and the subtree's cpu >= threshold for sustain_s, move that subtree into a new scope in app-conductor.slice via cgroup.isolate_pids, then demote that scope. Record it (with the original cgroups, see "Moving processes"). Only TRUE JOBS: the root's parent is a shell/terminal/agent/editor (JOB_PARENTS); never the shell/terminal/claude/editor itself, never a subtree holding a window or the focused pid, a protected comm or never-touch match, or a Chromium/Electron helper (--type=renderer|gpu-process|utility|zygote|...), never a process whose ancestor chain reaches a windowed/focused app's main pid other than a terminal, never in a cgroup protected by [protect] (units, cgroup_globs, comms, user_patterns, own cgroup). Moved back when calm for calm_s.
- thermal_guard: if temp_c >= temp_high (or throttle_per_s > 50) sustained sustain_s => set cpu.max "<cap_cpus*100000> 100000" on background cgroups that are hogging NOW (non-focused, windowless, cpu>50%; being demoted alone does not qualify); a cap is released per cgroup once its cpu < 25% for 30s, even mid-episode; optionally powerprofilesctl set hot_profile (remember previous profile; restore when temp <= temp_ok for 60s). Notify once per episode. Chronic heat (observe/heat.py: hot for 10 min without cooling to temp_ok for 2 min, e.g. a laptop idling at 95-100°C): the power profile is restored and not switched again, the thermal incident is recorded once as "chronic heat" (closed) instead of staying open, the advisor shows one "Cooling problem: CPU is hot even at idle" suggestion, and state.heat.state = "chronic" (bar: warning tone, not the red incident tone).
- memory_guard: if psi_mem_some10 >= psi_some or mem_available < avail_min_pct% sustained sustain_s => pick largest non-focused, non-protected, windowless cgroup by mem_current (>= 300 MB) and set memory.high = int(mem_current*squeeze_ratio) (never below 256MB). Once something is squeezed, pressure is judged by the PSI of the NOT-squeezed unit cgroups (the squeezed cgroup's own stalls must not cause more squeezes or block release). Release (memory.high back to original) oldest first, one per 10s, once pressure < psi_some/2 (and memory available) for 30s; no squeeze lives longer than 10 min (then a 2 min cooldown for that cgroup). If freeze_enabled and psi_mem_some10 >= freeze_psi: cgroup.freeze=1 on that cgroup for at most freeze_max_s, then thaw (always thaw). Notify. Must act BEFORE systemd-oomd (50%/20s).
- exit_watch: track cgroups whose processes' comm/cmdline matches an app in apps; when the app's main scope disappears, record an exit record {ts, app, scope, last memory of app, system state (psi, mem avail, swap, temp), top 5 hogs, oomd/kernel OOM evidence from 'journalctl --user/-k --since -60s' grep, focused at the time} into history (History.add_exit) and expose via IPC exits. Notify if it looks abnormal (no user focus change right before? keep simple: always record, notify only if oom evidence).
- scheduler: if scxctl and scx_loader exist: on start -> 'scxctl start --sched <bpfland|lavd> --mode <auto>' (check real CLI with --help) ; stop -> 'scxctl stop'. If missing -> status text "scx not installed (pacman -S scx-scheds scx-tools)" and no-op. Default disabled.
- Advisor (B) rules: (1) lerd-vite-* units running > 2h with avg cpu < 1% => "idle dev server" with action stop unit (systemctl --user stop) ; (2) >=4 vite dev servers => warning; (3) power profile "performance" while throttling => suggest balanced (action powerprofilesctl set balanced) ; (4) omarchy-agent-usage-* processes > 150% cpu combined => explain Omarchy bug #18973 fixed in 4.6 ; (5) any cgroup peak memory > 6 GB in last 24h => suggest MemoryHigh / background.slice for that command ; (6) swap used > 50% ; (7) scx not installed (info) ; (8) recurring incidents with same culprit (>=3 in 24h). Plus the "would do" suggestions emitted by governing modules in advise mode.

## 11. Sampler (B) performance budget
Daemon must use < 1.5% of one core average at interval 2s and < 80 MB RSS. Read /proc/<pid>/stat for all pids each tick; cache cmdline/cgroup/label per (pid, starttime); compute cpu from utime+stime deltas; cgroup cpu from cpu.stat usage_usec deltas. Interval: busy (system cpu > 40% or any psi > 5, or a governing feature's wants_fast(): background_tamer while it watches a possible hog) => interval_busy else interval_idle. config.toml carries config_version (2); on load, values that still equal an old default are moved to the new one (v2: background_tamer.sustain_s 15 -> 6). Incident detection: kind cpu: system cpu >= 90% for 3 of last 4 samples; memory: psi_mem_some10 >= 10; io: psi_io_full10 >= 10; thermal: temp >= temp_high. Merge incidents < 60s apart.

## 12. Shell plugin (D)
id "artmins96.conductor", kinds ["service","bar-widget"] (add "panel" if the API needs it), keepLoaded true for the service. Service runs \`conductor subscribe\` (long-running Process + SplitParser, restart with backoff) and exposes state; commands via \`conductor <subcommand>\` Process calls (never interpolate untrusted text into shell; pass argv arrays).
Bar widget: icon whose color reflects state (off=dim, monitor=normal, advise=accent, active=green, intervening=orange, chronic heat=orange, critical incident=red) + small CPU/temp sparkline; tooltip with cpu/mem/temp/mode.
Panel (popup on click): MASTER on/off switch; mode selector Monitor/Advise/Active; one switch per module (recorder, advisor, focus_boost, background_tamer, thermal_guard, memory_guard (+ freeze sub-toggle), exit_watch, scheduler) with its status text; live system metrics; top CPU and top memory (labels, Text.PlainText); active interventions each with Undo; suggestions with Apply/Dismiss; recent incidents; buttons "History in terminal" (launch terminal running 'conductor top --since 1h' ) and "Revert all".
Menu entries: "Conductor: open panel", "Conductor: turn protection on/off", "Conductor: mode".

## 13. CLI (A) — 'conductor <cmd>'
daemon | status [--json] | on | off | mode <monitor|advise|active> | enable <module> | disable <module> | set <key> <value> | config | top [--since 1h] | history --at "14:32"|"2026-12-02 14:32" [--window 2m] | incidents [--since 24h] | actions [--since 24h] | exits [--since 7d] | suggestions | apply <id> | dismiss <id> | explain <pid> | revert [--module m] [--ledger-only (no daemon needed: reverts ledger.json directly)] | subscribe | watch (live TUI-ish refresh every 2s, plain text) | details <cpu|memory|gpu> [--json] | doctor (checks: cgroup delegation, writable files, hyprland socket, oomd, scx, plugin installed)
Human output is compact plain text tables; --json for machine output.

## 14. Non-negotiable quality rules (performance, memory, security)
Performance:
- Daemon budget: < 1.5% of one core average (2s interval) and < 60 MB RSS steady state. Benchmarks (E) measure and FAIL if exceeded.
- No subprocess calls in the per-tick hot path. Subprocesses (powerprofilesctl, busctl, journalctl, systemctl) only on events/actions, cached (power profile cached 30s).
- Read only what's needed: /proc/<pid>/stat each tick; cmdline/cwd/cgroup/explain ONCE per (pid, starttime) and cached; smaps never in hot path.
- SQLite: WAL mode, one connection owned by the daemon thread, batched inserts per tick in one transaction, indexes on ts; retention pruning at most once per hour; VACUUM never in hot path.
- IPC subscribe pushes the pre-built state dict (built once per tick, serialized once, sent to all subscribers).
Memory leaks:
- Every cache is bounded and keyed by (pid, starttime); entries for dead pids are evicted every tick (set difference). Per-cgroup caches evicted when the cgroup disappears. Deques with maxlen for sparklines/recent lists. No unbounded lists/dicts anywhere — reviewer will grep for them.
- Threads: only the hyprland listener thread + the IPC server thread(s); subscribers that disconnect are removed; sockets/files always closed (with-statements); no thread per tick.
- Test: a 'soak' test (E) runs the daemon for >= 10 minutes with churn (spawn/kill 1000 short processes, create/destroy scopes) and asserts RSS growth < 5 MB after warmup.
Security:
- The daemon runs as the user, never root, never sudo/pkexec. Root-only things (installing scx) are only ever SUGGESTED as a command for the user.
- IPC socket in $XDG_RUNTIME_DIR/conductor/ (dir 0700, socket 0600); verify peer uid via SO_PEERCRED == os.getuid() on every connection; max request size 64 KB; JSON only; unknown commands rejected; per-connection timeout.
- Never use shell=True; subprocess always with argv lists and timeouts; never interpolate process names/cmdlines (untrusted) into commands or QML markup (QML uses Text.PlainText).
- Writes only through Ledger -> tools.cgroupfs.write, which resolves realpath and refuses anything not strictly under manageable_roots() (no symlinks, no '..'), and only to an allowlist of files: cpu.weight, cpu.idle, cpu.max, memory.high, cgroup.freeze. Values validated (ints/ranges/"max").
- Advisor 'apply' actions are an allowlist of fixed operations (stop a user unit whose name matches ^lerd-vite-[A-Za-z0-9_.@-]+\.service$, set power profile from a fixed set, etc.) — never arbitrary commands from config or IPC.
- Config file values validated and clamped; config parse error => keep last good config, log, notify. At startup (no last good config) a parse error, or an invalid mode/enabled value, starts the daemon in monitor mode (never active) and notifies; nothing is written back to the broken file. Toggles apply in memory first and persist best-effort (writing through a symlinked config, backing the original up once to config.toml.orig).
- Files created with restrictive umask (0077) for state/runtime; history db contains cmdlines => 0600.
- Fail safe: any exception in a feature tick is caught, logged, the feature is disabled after 3 consecutive failures and its actions reverted; the daemon itself never crashes the loop. On SIGTERM/SIGINT: revert all, close db, remove socket.
