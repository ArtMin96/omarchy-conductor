# Conductor

Conductor keeps an Omarchy desktop responsive when something in the background eats
the CPU, the memory or the thermal budget. A small user daemon watches every process
and cgroup, explains in plain words who is using what ("Vite dev server", "cargo
build moved out of Ghostty", "Brave renderer"), and, if you let it, adjusts the
**cgroup settings** of your own apps: it gives the focused app a bigger CPU share,
lowers the share of windowless hogs, caps hogs while the CPU overheats and limits
memory before systemd-oomd would kill something. Every change is recorded in a ledger
and reverted automatically. It runs as your user, never as root, and is controlled from a
bar widget, a panel and a CLI.

| Monitor | Advise | Active | CPU cores |
|---|---|---|---|
| ![Monitor view](docs/img/monitor.png) | ![Advise view](docs/img/advise.png) | ![Active view](docs/img/active.png) | ![CPU cores detail](docs/img/cpu-cores.png) |

The screenshots come from a test harness with sample data. The `<img src=x …>` row is
a test process name: it shows that process names are rendered as plain text, never as markup.

## Features

- **Live view**: CPU, memory, temperature and pressure (PSI) with sparklines, top
  processes with readable labels, incidents ("what was hogging the CPU at 14:32").
- **Detail views**: click the CPU, Memory or Temperature tile, or the GPU row. They show
  per-core usage, clock and temperature, throttling, RAM composition, zram and swap,
  systemd-oomd's kill line, and GPU engines and per-app GPU use (Intel i915).
- **Focus boost**: the focused window's app gets `cpu.weight` 500. For Ghostty, the
  tab you typed in gets it.
- **Background tamer**: windowless hogs, and heavy jobs started from a terminal or by
  Claude Code, get `cpu.weight` 10 after about 6 s.
- **Thermal guard**: while the CPU is at 96 °C or more, current hogs are capped at 3 CPUs.
- **Memory guard**: under memory pressure, the largest restrictable app gets a
  `memory.high` soft limit. Freezing it is optional and off by default.
- **Advisor**: suggestions such as idle dev servers, the power profile while throttling,
  swap filling up, or a cooling problem. Each has Apply and Dismiss.
- **Exit watch**: when a browser or editor disappears, it records why (OOM evidence,
  memory, pressure, top hogs).
- **Recorder**: 7 days of history in SQLite (`conductor top`, `history`, `incidents`).
- **Scheduler** (off by default): starts a sched_ext scheduler through `scxctl` if one is installed.

## Install / uninstall

```sh
./install.sh             # install or update, enable and start conductor.service
./install.sh --dry-run   # show every step, change nothing
./uninstall.sh           # remove it (reverts all changes), keep settings and history
./uninstall.sh --purge   # also remove settings and history
```

The installer copies the package to `~/.local/share/conductor`, puts a launcher in
`~/.local/bin/conductor`, a user unit in `~/.config/systemd/user`, and the shell plugin in
`~/.config/omarchy/plugins/artmins96.conductor`. It also adds the bar widget and menu
entries, backing up `shell.json` and the menu file first. A default
`~/.config/conductor/config.toml` is written only if you don't have one. After an
update, run `omarchy restart shell`: the shell's hot reload keeps the old plugin code loaded.

## Usage

Click the speedometer icon in the bar to open the panel.

- **Master switch** (top right): off reverts every change and stops sampling.
- **Modes**:
  - **Monitor**: watches and records only, never changes anything.
  - **Advise**: shows what it *would* do. You approve each change with Apply.
  - **Active**: acts on its own, and every change reverts itself when the reason goes away.
- **Features** card: one switch per feature (and the freeze sub-switch under Memory guard).
- **Undo / Revert all** on every live intervention.
- **Never touch**: the pin button on a process or intervention row (shown on hover)
  adds the app to your never-touch list. Click it again to remove the app.

CLI cheat sheet:

```sh
conductor status                 # mode, features, live interventions
conductor on | off               # master switch
conductor mode monitor|advise|active
conductor enable|disable thermal_guard
conductor set background_tamer.weight 20
conductor top --since 1h         # biggest consumers from history
conductor history --at 14:32     # what was going on at 14:32
conductor incidents | actions --since 1h | exits
conductor explain <pid>          # why a process is labelled what it is
conductor protect add "brave"    # never touch it (list / remove too)
conductor details cpu|memory|gpu
conductor revert                 # undo everything now
conductor doctor                 # check delegation, sockets, oomd, scx, plugin
```

## Requirements

- Omarchy (tested on 4.5) with Hyprland and the Omarchy shell.
- systemd user session with cgroup v2 and the `cpu` and `memory` controllers delegated to
  `user@.service`. This is the Arch default; `conductor doctor` checks it.
- `/usr/bin/python3` 3.11 or newer. Standard library only, nothing from pip.
- No root. Optional: power-profiles-daemon (profile advice), `scx-scheds` + `scx-tools`
  (scheduler feature), an Intel i915 GPU (GPU detail view).

## Safety

- **Only cgroup settings, only your apps**: `cpu.weight`, `cpu.idle`, `cpu.max`,
  `memory.high` and `cgroup.freeze`, and only under your user's `app.slice` and
  `background.slice`. It never kills, renices or signals a process on its own (the one
  exception is the advisor's "Stop it" for an idle `lerd-vite-*` dev server, and only
  when you click Apply). It never writes outside those subtrees: paths are resolved and
  checked, and symlinks and `..` are refused.
- **Never touched**: Hyprland, the shell, PipeWire, uwsm, systemd, dbus, Conductor
  itself, everything in `session.slice`, your never-touch list, and the focused app
  (which is only ever boosted). Apps with a window and terminal tabs are never
  restricted as a whole.
- **Auto-revert**: every change is undone when its reason clears, on mode change, on
  master off, when a feature is disabled and when the daemon stops. A ledger in
  `$XDG_RUNTIME_DIR/conductor/ledger.json` keeps the original values, so changes left
  by a crashed daemon are reverted on the next start, or by the unit's `ExecStopPost`.
- **Fails closed**: without fresh window and focus data from Hyprland it starts no new
  restriction. A broken config starts it in Monitor mode.
- **No root, small attack surface**: the IPC socket is `0600` and every connection's peer
  uid is checked. Advisor actions come from a fixed allowlist. Subprocesses get argv lists, never a shell.

Details: [how it decides](docs/how-it-decides.md), [architecture](docs/architecture.md),
[configuration](docs/configuration.md), [benchmarks](docs/benchmarks.md).

## Benchmarks, honestly

Measured on one laptop (i7-8550U, 8 threads, 15.5 GiB) with a **cooling problem**: it
idles near 88 °C and sits at 98-100 °C under load. The stand-in for the app you are
using is a 60 fps probe. Each cell is the median of 3 runs of its 99th-percentile wake
latency, OFF (service stopped) vs ON (Active mode), with the background load on all 8 threads.

| Scenario | Round 1 (mostly *performance* profile) | Round 2, final build (*balanced* profile) |
|---|---|---|
| S1 CPU hog, probe in the focused terminal | 2112 → 1074 µs (-49%) | 2106 → 1905 µs (-9.5%) |
| S1W CPU hog, probe not focused | 2117 → 1141 µs (-46%) | 2005 → 1343 µs (-33%) |
| S7 8-job gcc build | 2077 → 1650 µs (-21%) | 2137 → 1835 µs (-14%) |
| S4 sustained heat | 2118 → 1352 µs (-36%) | 2121 → 1124 µs (-47%) |

What to take from it:

- **The background work pays.** Hog throughput fell 30-46% and the gcc build ran 35%
  slower. Conductor trades background speed for foreground smoothness. It does not make the machine faster.
- **Most of the gain comes from the thermal cap.** Capping the hog by hand with the
  service stopped got most of the same benefit. Focus boost added nothing measurable.
  Conductor's value is applying the cap automatically and reverting it cleanly.
- **It does not fix the cooling.** Average temperature fell by 1-4 °C at most, the 100 °C
  peaks stayed, and throttle events fell by 50-70%.
- **The rounds are not directly comparable**: different power profiles, a desktop in
  use, a screensaver during one run, and one round-2 run where Conductor did not act.
  With n = 3, overlapping ranges are inconclusive.
- **No measurable effect** at idle or under the memory test (memory guard never triggered).
- **Overhead**: 0.2-1.4% of one core and about 25 MB RSS. One round-2 run measured
  1.52% under full load, just over the 1.5% budget. A 10-minute soak grew RSS by 0.2 MB.

Full numbers: [docs/benchmarks.md](docs/benchmarks.md).

## License

MIT, see [LICENSE](LICENSE).

Credits: the cooperative canvas rendering in `plugin/artmins96.conductor/ui/Sparkline.qml`
follows `ui/HistoryGraph.qml` from [crmne/omastats](https://github.com/crmne/omastats)
(MIT). The plugin is built on the Omarchy shell's plugin API and theme (`qs.Commons`).
