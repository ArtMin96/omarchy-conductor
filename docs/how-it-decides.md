# How Conductor decides

This page explains, in plain language, what Conductor looks at and when it changes
anything. All numbers are the defaults in `~/.config/conductor/config.toml`.

## What Conductor can change

Conductor only changes **cgroup settings** of your apps (under `app.slice` and
`background.slice` of your user session). It never kills a process. Every change is
written to a ledger and reverted automatically: when the reason goes away, when you
switch mode, when you turn protection off, or when the daemon stops.

| Setting | Effect | Used by |
|---|---|---|
| `cpu.weight` 500 | the app gets a bigger CPU share when the CPU is busy | focus boost |
| `cpu.weight` 10 | the app gets a small CPU share when the CPU is busy (it still runs at full speed on an idle CPU) | background tamer |
| `cpu.max` 3 CPUs | hard limit of 3 CPUs' worth of time | thermal guard |
| `memory.high` 85 % | the app is slowed down instead of growing further | memory guard |
| `cgroup.freeze` | the app is paused for at most 30 s (off by default) | memory guard |

Conductor samples every 5 s when the machine is quiet and every 2 s when it is busy
(CPU over 40 %, any pressure stall over 5 %, or while it is timing a possible hog).

## Who is never touched

- **Protected processes and units**: Hyprland, quickshell, PipeWire, uwsm, systemd,
  dbus and Conductor itself, plus everything in `session.slice`.
- **Your "Never touch" list**: anything you pinned with the pin button in the panel
  or with `conductor protect add "<name>"`. A pattern is a case-insensitive part of a
  process name or label, or of a unit name (2 to 120 characters). Pinned apps are not
  boosted, demoted, capped, squeezed, frozen or moved, and anything Conductor was doing
  to them is undone within one sample. `conductor protect list` shows the list,
  `conductor protect remove "<name>"` (or clicking the pin again) removes an entry.
- **The focused app** is never restricted.
- **Apps with a window** are never demoted, capped or squeezed as a whole.
- **Terminal tabs and windows** (for example each Ghostty tab, which runs in its own
  `app-ghostty-surface-transient-*.scope`) are never demoted, capped or squeezed as a
  whole. The shell, Claude Code, the terminal and editors inside them are never moved.

## The rules

1. **Focus boost.** The app whose window is focused gets `cpu.weight` 500.
   Ghostty runs all its windows in one process, so Hyprland cannot tell which Ghostty
   window or tab is focused. Conductor then looks at the terminal devices
   (`/dev/pts/N`) of the tabs: the tab that received keyboard input in the last 60 s,
   and more recently than any other tab, counts as focused and is boosted. The kernel
   records input time with 8 s precision. Switching windows can stamp two tabs at
   the same moment; then no tab is boosted until you type again.
2. **Background tamer, whole apps.** An app *without* a window, not focused and not
   protected, that uses at least **120 % CPU** (1.2 cores) in **3 of the last 4
   samples**, covering at least **6 s**, gets `cpu.weight` 10. It is restored after
   its CPU stays below 60 % for 45 s.
3. **Background tamer, jobs inside windows and terminals.** If a busy app that has a
   window, or a terminal tab, contains a heavy child job (a build, a test runner, a
   dev server started by the shell or by Claude Code) using at least 120 % CPU by the
   same 3-of-4 rule, that job alone (the process and its children) is moved to its own
   scope in `app-conductor.slice` and that scope gets `cpu.weight` 10. The move
   itself stays; the lower weight is undone like any other change.
4. **Thermal guard.** If the CPU is at **96 °C** or more (or throttles more than 50
   times a second) for **20 s**, apps that use more than **50 % CPU right now** and
   are allowed to be restricted (no window, not focused, not a terminal tab, not
   protected; an isolated job qualifies) get a 3-CPU cap. Each cap is lifted as soon
   as that app stays under 25 % CPU for 30 s, even while the CPU is still hot, and all
   caps end when the CPU has stayed at 88 °C or less for 60 s. A laptop that is hot
   for 10 minutes without cooling down is flagged as "chronic heat" (a cooling
   problem); only current hogs are capped then.
5. **Memory guard.** If memory pressure (PSI some) reaches **15 %** or available
   memory falls under **12 %** for **5 s**, the largest restrictable app (no window,
   not focused, not a terminal tab, not protected, at least 300 MB) gets
   `memory.high` = 85 % of its current size (never below 256 MB), one more app per
   further 5 s of pressure. Limits are lifted oldest first, one every 10 s, once
   pressure has been below 7.5 % with enough free memory for 30 s; no limit lasts
   longer than 10 minutes. Optional freezing (off by default): at 35 % pressure the
   limited app is paused for at most 30 s, then always thawed.

## Worked example: Claude Code busy in a Ghostty tab, Brave in the background

Setup: two Ghostty windows (one Ghostty process, two tabs with their own scopes).
You are typing in tab A, where Claude Code runs. Brave is open behind it.

- **Focus.** Hyprland reports the Ghostty process as focused. Tab A received your
  keystrokes a few seconds ago and tab B did not, so tab A plus Ghostty itself get
  `cpu.weight` 500. Tab B gets nothing.
- **Claude Code itself using a lot of CPU** (for example 300 %): nothing is
  restricted. Claude Code is an interactive process in a terminal tab; tab A is
  neither demoted nor capped, even when the CPU is hot.
- **Claude Code starts `npm run build`** in tab A, and the build uses 6 cores.
  After 3 of 4 samples over about 6 s, the build's process tree (not Claude Code,
  not the shell) is moved to its own scope and gets `cpu.weight` 10. Your typing,
  Claude Code's output and Brave keep their CPU share; the build still uses every
  idle core. When the build ends, its scope disappears with it.
- **Brave in the background.** Brave has a window, so it is never demoted, capped or
  squeezed as a whole. A single Brave child process that burns more than 1.2 cores
  for 6 s can be moved and demoted by rule 3. If you do not want that, pin Brave.
- **The CPU reaches 96 °C for 20 s.** The isolated build (over 50 % CPU) is capped at
  3 CPUs until it calms down. Claude Code, tab A and Brave are not capped.
- **Memory runs short.** The largest app that is allowed to be limited (no window,
  not a terminal tab, not pinned), for example an idle dev server, is limited.
  Claude Code's tab is never limited.

## Seeing and undoing what happened

- Panel: "Live interventions" lists every change with Undo and a pin button.
- `conductor status`, `conductor actions --since 1h`, `conductor explain <pid>`.
- `conductor revert` undoes everything; `conductor mode monitor` stops all changes.
