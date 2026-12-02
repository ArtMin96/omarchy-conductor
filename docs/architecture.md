# Architecture

Conductor is two parts: a Python daemon (`conductor/`, standard library only) that runs
as a systemd **user** service, and an Omarchy shell plugin (`plugin/artmins96.conductor/`)
that only displays state and sends commands through the CLI.

```
  Omarchy shell plugin (QML)          terminal
  bar widget + panel                  conductor <cmd>
        |  conductor subscribe / details / <cmd>  (argv, no shell)
        v                                 v
  +-------------------- cli.py -> core/ipc client --------------------+
                                  | unix socket, NDJSON, 0600, peer uid check
  +---------------------------- core/ (daemon) -----------------------+
  |  daemon loop . registry . config . state . protect . ledger       |
  +-----------+---------------------------------------+---------------+
              | tick(snapshot)                         | apply/revert
  +-----------v-----------+   +-------------------+    |
  | controllers/          |   | services/         |    |
  | focus_boost           |   | recorder (SQLite) |    |
  | background_tamer      |   | advisor           |    |
  | thermal_guard         |   | exit_watch        |    |
  | memory_guard          |   +---------+---------+    |
  | scheduler             |             |              |
  +-----------+-----------+             |              |
              +-------------+-----------+              |
                            v                          |
  +---------------------- observe/ -------------------+|
  | sampler . explain (labels) . attribution . heat   ||
  | incidents . history . details (on demand)         ||
  +------------------------+--------------------------+|
                           v                           v
  +------------------------ tools/ -----------------------------------+
  | procfs . sysfs . cgroupfs (the only writer) . hyprland . systemd  |
  | power . scx . gpu . oomd . journal . notify                       |
  +-------------------------------------------------------------------+
            /proc   /sys   /sys/fs/cgroup   Hyprland socket   D-Bus
```

## Layers

Dependencies go one way, downwards.

| Layer | Job | Rule |
|---|---|---|
| `tools/` | thin adapters to the OS | The only code that touches /proc, /sys, cgroupfs, sockets and subprocesses. No policy. |
| `observe/` | turns raw data into snapshots, labels, incidents and history | Never writes to the system. |
| `controllers/` | governing policies | Change things only through the ledger. Never import each other. |
| `services/` | recorder, advisor, exit watch | Read-only. An advisor action runs only when you click Apply. |
| `core/` | daemon loop, feature registry, config, ledger, IPC, state, protection | Owns all lifecycle and safety. |
| `plugin/` | QML bar widget and panel | Runs `conductor` with argv arrays, renders every string as plain text. |

## One tick

The loop runs every 2 s when busy and every 5 s when quiet. Busy means CPU over 40 %,
any PSI over 5 %, or a possible hog being timed.

1. `sampler.sample()` reads `/proc/<pid>/stat` for every process and `cpu.stat` and
   `memory.current` for every user cgroup, plus PSI, temperature, throttle counters and
   frequency. Per-process details (cmdline, cgroup, label) are read once per
   (pid, start time) and cached.
2. Hyprland data marks each cgroup `has_window` and `focused`.
3. The heat tracker updates (hot / chronic), and the never-touch list is matched.
4. `registry.tick(snapshot)` runs every enabled feature. Controllers decide and call the
   ledger. In Advise mode they emit "would do" suggestions instead.
5. The state dict is built once, serialized once and pushed to every `subscribe` client.

A focus change between ticks does not trigger a new sample. It re-annotates the last
snapshot, releases holds on the newly focused app and re-runs focus_boost.

## IPC

- Unix socket `$XDG_RUNTIME_DIR/conductor/conductor.sock`, directory `0700`, socket `0600`.
- Newline-delimited JSON: `{"cmd": ..., "args": {...}}` gets `{"ok", "data", "error"}` back.
  `subscribe` streams one state line per tick.
- Every connection's peer uid (SO_PEERCRED) must be yours. Requests are capped at 64 KB,
  unknown commands are rejected, connections have deadlines, and slow subscribers are dropped.
- The panel keeps one `conductor subscribe` process open. While a detail view is open, it
  also keeps one `conductor details <kind> --stream` process open, which asks the daemon
  every 1.5 s and prints one JSON line each time; it is stopped when the view closes. The
  detail data is computed only on request, so it adds nothing to the tick.

## Ledger and revert

- Every write is an `Action` (module, cgroup, file, old, new, reason) applied by
  `core/ledger.py` through `tools/cgroupfs.write`.
- The original value is captured once per (cgroup, file). Several modules can hold the
  same file (last writer wins). The original comes back only when the last holder
  releases it, and only if the live value is still the one Conductor wrote.
- The ledger is saved atomically to `$XDG_RUNTIME_DIR/conductor/ledger.json` after every
  change. On start, the daemon reverts whatever a crashed predecessor left. The unit's
  `ExecStopPost=conductor revert --ledger-only` does the same.
- A single-instance `flock` on `conductor.lock` makes sure two daemons never share a
  ledger. A second daemon exits with code 75.
- Isolating a job moves its processes into a new scope under `app-conductor.slice` via
  systemd's `StartTransientUnit`. The ledger records each moved pid with its starttime
  and original cgroup (`moves` in ledger.json). When the job is calm, becomes
  protected/focused/windowed, or on disable, mode change, `off`, `revert`, daemon stop
  and crash recovery, every process still in that scope is written back to its original
  cgroup's `cgroup.procs` (a child forked later follows its nearest recorded ancestor).
  If the original cgroup is gone or not ours, the process is left and the reason is
  logged. systemd then collects the empty scope.
- Only true jobs are isolated: a subtree whose root's parent is a shell, terminal,
  coding agent or editor, with no window, no focused process, no browser/Electron helper
  (`--type=renderer`, `gpu-process`, `utility`, `zygote` ...), not reached from a
  windowed app other than a terminal, and nothing protected by `[protect]`.

## Threads

The main thread does sampling, feature ticks, ledger writes and command handling. There
are only two other threads: the IPC socket thread and the Hyprland event listener.
Both only queue work and wake the main loop through a pipe, so no locks are needed
around policy state.

## Performance budget

- Under 1.5 % of one core on average at the 2 s interval, and under 60 MB RSS. Measured:
  0.2-1.4 % and about 25 MB (see [benchmarks](benchmarks.md)).
- No subprocesses in the per-tick path. The power profile is read from
  power-profiles-daemon's state file; `busctl`, `systemctl` and `journalctl` run only
  when there is an event or an action.
- Every cache and list is bounded and evicts entries for dead pids and removed cgroups.
- SQLite runs in WAL mode with one transaction per tick. Retention pruning runs at most hourly.

## Security model

- Runs as your user, with `NoNewPrivileges` and `UMask=0077`. It never runs sudo or
  pkexec. Root-only fixes (installing scx) are only suggested as a command.
- It writes only `cpu.weight`, `cpu.idle`, `cpu.max`, `memory.high` and
  `cgroup.freeze`, and only strictly below your `app.slice` and `background.slice`. The
  path is realpath-checked, values are validated, and `memory.high` is never set below 64 MiB.
- Process names and command lines are untrusted. They never reach a shell or QML markup
  (`Text.PlainText` everywhere), and subprocesses always get argv lists with timeouts.
- Advisor actions come from a fixed allowlist (stop a `lerd-vite-*.service` unit, set a
  power profile from a fixed set), never from config or IPC input.
- The config is validated and clamped. A parse error or an invalid mode starts the daemon
  in Monitor mode, so it never governs on a broken file.
