# Configuration

File: `~/.config/conductor/config.toml`, or `$CONDUCTOR_CONFIG`. The installer writes it
with every key at its default. Change values with `conductor set <section.key> <value>`,
the panel, or by editing the file and running `systemctl --user reload conductor`.
Values are validated and clamped to the ranges shown. An invalid `mode` or `enabled`,
or a file that does not parse, starts the daemon in **monitor** mode.
Conductor rewrites the file without comments; the first time it does, your
hand-written original is kept as `config.toml.orig`.

Defaults come from `DEFAULTS` in `conductor/core/config.py`.

## Top level

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Master switch. `false` stops every feature, reverts every change and stops sampling. |
| `mode` | `"active"` | `monitor` (watch only), `advise` (suggest, you approve), `active` (act and auto-revert). |
| `config_version` | `2` | Format version, used to migrate old defaults. Don't edit. |

## [recorder]: sampling and history

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Keep history in `~/.local/state/conductor/history.db`. |
| `interval_busy` | `2.0` | Seconds between samples when busy (0.5-60). |
| `interval_idle` | `5.0` | Seconds between samples when quiet (0.5-300). |
| `retention_days` | `7` | Days of history to keep (1-365). |
| `top_n` | `15` | Processes stored per sample (1-100). |

## [advisor]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Show suggestions (idle dev servers, power profile, swap, cooling problem, ...). |

## [notify]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Send desktop notifications. |
| `min_severity` | `"warning"` | Lowest severity to notify: `info`, `warning`, `critical`. |

## [focus_boost]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Boost the focused app. |
| `weight` | `500` | `cpu.weight` given to the focused app's cgroups (1-10000; systemd's default is 100). |

## [background_tamer]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Demote background hogs. |
| `cpu_threshold` | `120.0` | CPU % of one core that counts as a hog (5 to 100 × CPU count). |
| `sustain_s` | `6` | Seconds the hog must be hot, in 3 of the last 4 samples (1-3600). |
| `calm_s` | `45` | Seconds below half the threshold before the demotion is undone (1-3600). |
| `weight` | `10` | `cpu.weight` given to a hog (1-10000). |
| `use_cpu_idle` | `false` | Use `cpu.idle=1` (run only on idle CPUs) instead of a low weight. |
| `isolate_from_windowed` | `true` | Move heavy child jobs (builds, test runners) out of windowed apps and terminal tabs into their own scope, then demote that scope. |
| `exclude` | `[]` | Glob patterns (case-sensitive) for cgroup names or process names this feature must ignore, e.g. `"lerd-vite-*"`. |

## [thermal_guard]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Cap hogs while the CPU overheats. |
| `temp_high` | `96.0` | °C that starts an episode (50-105). More than 50 throttle events/s also counts. |
| `temp_ok` | `88.0` | °C that ends it once held for 60 s (50-105; forced below `temp_high`). |
| `sustain_s` | `20` | Seconds above `temp_high` before acting (1-3600). |
| `cap_cpus` | `3.0` | `cpu.max` cap in CPUs for each hog using more than 50 % (0.5 to CPU count). |
| `power_profile_switch` | `false` | Also switch the power profile during an episode (restored afterwards, never during chronic heat). |
| `hot_profile` | `"balanced"` | Profile to switch to: `performance`, `balanced`, `power-saver`. |

## [memory_guard]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Limit memory hogs before systemd-oomd kills something. |
| `psi_some` | `15.0` | Memory pressure (PSI some avg10, %) that triggers it (1-100). |
| `avail_min_pct` | `12.0` | Or: available memory below this % of RAM (1-50). |
| `sustain_s` | `5` | Seconds the condition must hold (1-600). |
| `squeeze_ratio` | `0.85` | `memory.high` = current size × this (0.3-1.0, never below 256 MB). |
| `freeze_enabled` | `false` | Allow pausing the limited app with `cgroup.freeze`. |
| `freeze_psi` | `35.0` | Pressure % at which it freezes (1-100). |
| `freeze_max_s` | `30` | Longest freeze in seconds, then always thaw (1-120). |

## [exit_watch]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Record why watched apps exited. |
| `apps` | `["brave", "chromium", "chrome", "firefox", "code", "zed"]` | Names to watch. |

## [scheduler]

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Start a sched_ext scheduler through `scxctl`. Does nothing if scx is not installed. |
| `scheduler` | `"scx_bpfland"` | Scheduler name (must look like `scx_<name>`). |
| `scx_mode` | `"auto"` | `auto`, `gaming`, `powersave`, `lowlatency`, `server`. |

## [protect]: the never-touch list

Nothing that matches is boosted, demoted, capped, squeezed, frozen or moved, and
existing holds on it are released on the next tick. Conductor's own cgroup is always protected.

| Key | Default | Meaning |
|---|---|---|
| `comms` | `["Hyprland", "quickshell", "qs", "pipewire", "wireplumber", "pipewire-pulse", "uwsm", "systemd", "dbus-broker", "conductor"]` | Exact process names (comm) that make their cgroup protected. |
| `units` | `["session.slice"]` | Unit or slice names. Any cgroup below one of them is protected. |
| `cgroup_globs` | `[]` | Glob patterns matched against the cgroup path relative to `/sys/fs/cgroup`. |
| `user_patterns` | `[]` | Your pins: case-insensitive parts of a process name or label, or of a unit name (2-120 characters, at most 64). Managed with the panel's pin button or `conductor protect add|remove|list`. |

## Environment overrides (for tests and private daemons)

`CONDUCTOR_CONFIG`, `CONDUCTOR_STATE_DIR`, `CONDUCTOR_RUNTIME_DIR`, `CONDUCTOR_PROC_ROOT`,
`CONDUCTOR_SYS_ROOT`, `CONDUCTOR_CGROUP_ROOT`.
