# Benchmarks

The suite in `bench/` compares the machine **without** Conductor (service stopped) and
**with** it (Active mode, default config). The stand-in for the app you are using is
`probe`, a 60 fps frame loop doing about 2 ms of work per frame. It measures how late
each frame's wake-up is (wake latency) and how many frames miss their 16.7 ms deadline.

## Running it

```sh
make -C bench                      # builds bench/build/probe and bench/build/load
/usr/bin/python3 bench/run.py      # all scenarios, 3 reps, ABBA order
/usr/bin/python3 bench/run.py --scenarios S1,S1W,S7 --reps 3 --duration 60
/usr/bin/python3 bench/run.py --help
```

- Results go to `bench/results/<YYYYMMDD-HHMMSS>/`: `results.json` plus a generated
  `report.md`. The directory is in `.gitignore`.
- OFF means `systemctl --user stop conductor.service` (`--off-method service`, the
  default). Before every OFF run, the suite checks that the ledger is empty and that
  every governed cgroup file is back to its original value.
- Each run lasts 60 s. The probe ignores the first 20 s so Conductor has time to react.
  Before each run the suite waits up to 60 s for the CPU to cool below 90 °C, and it
  aborts a run that stays at 100 °C for 10 s.
- The load runs in `bench-*` scopes. A `finally` block restores the service, the mode and
  the master switch. `--no-conductor` runs without touching Conductor.
- Close heavy apps and leave the desktop alone while it runs. Switching focus or a
  screensaver changes the result.

## Scenarios

| ID | What it measures |
|---|---|
| S0 | Idle baseline: the probe alone. |
| S1 | CPU contention: a hog on every thread, with the probe in the focused terminal's cgroup. |
| S1W | Same as S1, but the probe is in its own windowless scope (no focus boost). Shows the effect of restricting the hog. |
| S2 | Load inside a windowed app (not automated: needs a real unfocused window). |
| S3 | Memory pressure: memhog fills RAM down to MemAvailable - 3.5 GiB (a 3 GiB floor is kept). |
| S4 | Thermal: sustained load. Temperature, throttle events and clock, plus probe latency. |
| S5 | Daemon overhead: CPU % and RSS in Monitor and Active modes, idle and under load. Budget: 1.5 % of a core, 60 MB. |
| S6 | Soak: 10 min of process and scope churn. RSS growth must stay under 5 MB. |
| S7 | Build while browsing: 8 parallel `gcc -O2 -c` jobs plus the probe. |

S1, S1W and S7 pass if probe p99 wake latency drops at least 30 % or deadline misses drop.

## Results so far

All runs were on one laptop with a cooling problem (about 88 °C at idle, 98-100 °C
under load). Each number is the median of 3 runs of probe p99 wake latency, OFF → ON.

| Scenario | Round 1 `20261202-211719` | Round 2, run 2 `20261202-225934` | Round 2, run 3 `20261202-234628` (final) |
|---|---|---|---|
| S1 | 2112 → 1074 µs (-49 %) | 2107 → 2097 µs (-0.5 %) | 2106 → 1905 µs (-9.5 %) |
| S1W | 2117 → 1141 µs (-46 %) | 1904 → 1923 µs (+1 %) | 2005 → 1343 µs (-33 %) |
| S7 | 2077 → 1650 µs (-21 %) | 2118 → 1618 µs (-24 %) | 2137 → 1835 µs (-14 %) |
| S4 | 2118 → 1352 µs | 2134 → 1392 µs | 2121 → 1124 µs |

- **Round 1** ran mostly on the *performance* power profile. The hand-written analysis,
  including a 3-way control, is in
  `bench/results/20261202-211719/REPORT-round1.md`. The control capped the hog by hand
  with the service stopped and got most of Conductor's gain, so the gain comes from the
  thermal cap and the low weight, not from focus boost.
- **Round 2, run 2** used a build that still allowed restricting whole terminal tabs.
  thermal_guard capped the probe's own terminal tab, which is why S1 and S1W failed. This
  led to the rule that no controller restricts a whole terminal tab.
- **Round 2, run 3** is the final policy, on the *balanced* profile. It passes S1, S1W
  and S7. In one S1 rep Conductor took no action, and the cause is not known. In another,
  the screensaver had focus for 7 of 12 samples.
- **Cost**: the background load lost 30-46 % of its throughput, and the S7 build ran
  about 35 % slower in round 1.
- **Temperature**: average temperature fell by 1-4 °C, peaks stayed at 100 °C, and
  throttle events fell by 50-70 %.
- **Overhead**: 0.29-1.36 % of one core and at most 25.4 MB RSS in round 1. Run 2
  measured 1.52 % under full load, just over the budget. The soak grew RSS by 0.2 MB.

The rounds used different power profiles and the desktop was in use, so compare
columns with care. With 3 reps, overlapping min-max ranges are inconclusive. The
results directories stay on the machine that ran them and are not committed.
