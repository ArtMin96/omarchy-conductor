"""The Conductor daemon: main loop, scheduling, signals, IPC command handling.

Single-threaded core: sampling, feature ticks, ledger writes and IPC command handling
all run on the main thread. The only other threads are the IPC socket thread and the
Hyprland listener; both just queue work and wake the main loop through a pipe.
"""

from __future__ import annotations

import logging
import math
import os
import select
import signal
import sys
import time
from collections import deque
from typing import Any, Callable

from conductor import paths
from conductor.core import config as configmod
from conductor.core.instance import EXIT_LOCKED, InstanceLock, LockBusy
from conductor.core.ipc import IPCServer, Request
from conductor.core.ledger import Ledger
from conductor.core.protect import PATTERN_MAX, PATTERN_MIN, Protector
from conductor.core.registry import Registry
from conductor.core.state import ActionTally, StateBuilder, serialize
from conductor.model import Action, Incident, ProcInfo, Snapshot, Suggestion
from conductor.observe import heat as heatmod
from conductor.tools import cgroupfs

log = logging.getLogger("conductor")

_SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}
_URGENCY_RANK = {"low": 0, "normal": 1, "critical": 2}
_NOTIFY_DEDUPE_S = 300.0
_MAX_DISMISSED = 256
_PRUNE_EVERY_TICKS = 30
_FOCUS_MIN_GAP_S = 0.5
_FOCUS_FEATURES = frozenset({"focus_boost"})   # re-run on a focus change between ticks
_TOP_DEFAULT_S = 86400.0
_TOP_MAX_S = 7 * 86400.0
_LOCK_WAIT_S = 3.0            # a concurrent 'revert --ledger-only' finishes well within this
_OFF_PUBLISH_S = 5.0          # state line cadence while the master switch is off
# Core commands a suggestion's "apply" may trigger, besides "<feature>.<cmd>" forwards.
# None: no feature emits one, and a future suggestion built from untrusted data must
# not be able to flip the mode or rewrite the config.
_APPLY_CORE_CMDS: frozenset[str] = frozenset()


class DaemonContext:
    """What features get to see and use (SPEC section 4)."""

    def __init__(self, config: dict[str, Any], ledger: Ledger, protector: Protector,
                 notifier: Callable[[str, str, str], bool] | None = None) -> None:
        self.config = config
        self.mode: str = config.get("mode", "active")
        self.ledger = ledger
        self.history: Any = None            # set by the recorder feature
        self.hypr: Any = None               # HyprlandWatcher or None
        self.last_snapshot: Snapshot | None = None
        self.log = logging.getLogger("conductor.feature")
        self.recent_actions: deque[Action] = deque(maxlen=200)
        self.action_tally = ActionTally()   # per-module counts for the last 24 h
        self.recent_incidents: deque[Incident] = deque(maxlen=50)
        self.heat = heatmod.HeatTracker()   # chronic vs acute heat, fed once per full tick
        self._protector = protector
        self._notifier = notifier
        self._notified: dict[str, float] = {}

    def now(self) -> float:
        return time.time()

    def is_protected(self, cgroup_path: str, procs: list[ProcInfo] | None = None) -> bool:
        return self._protector.is_protected(cgroup_path, procs)

    def notify(self, title: str, body: str, urgency: str = "normal") -> None:
        ncfg = self.config.get("notify", {})
        if not ncfg.get("enabled", True):
            return
        min_rank = _SEVERITY_RANK.get(ncfg.get("min_severity", "warning"), 1)
        if _URGENCY_RANK.get(urgency, 1) < min_rank:
            return
        now = time.monotonic()
        key = f"{title}\x00{body}"
        if now - self._notified.get(key, -1e9) < _NOTIFY_DEDUPE_S:
            return
        if len(self._notified) >= 128:   # bounded: drop expired, then oldest
            self._notified = {k: t for k, t in self._notified.items() if now - t < _NOTIFY_DEDUPE_S}
            while len(self._notified) >= 128:
                self._notified.pop(next(iter(self._notified)))
        self._notified[key] = now
        if self._notifier is None:
            from conductor.tools import notify as notify_tool
            self._notifier = notify_tool.send
        try:
            self._notifier(title, body, urgency)
        except Exception:  # noqa: BLE001
            log.exception("notification failed")

    def record_action(self, action: Action) -> None:
        self.recent_actions.append(action)
        self.action_tally.add(action.module, action.ts)
        add = getattr(self.history, "add_action", None)
        if add is not None:
            try:
                add(action)
            except Exception:  # noqa: BLE001
                log.exception("history.add_action failed")

    def emit_incident(self, incident: Incident) -> None:
        """Track an incident for the UI (the recorder owns persistence). Updates replace."""
        for i, existing in enumerate(self.recent_incidents):
            if existing is incident or (incident.id is not None and existing.id == incident.id):
                self.recent_incidents[i] = incident
                return
        self.recent_incidents.append(incident)


class Daemon:
    def __init__(self, *, config_path: str | None = None, ledger_path: str | None = None,
                 socket_path: str | None = None, use_hyprland: bool = True) -> None:
        self.config_path = config_path or paths.config_file()
        self.ledger_path = ledger_path or paths.ledger_path()
        self.socket_path = socket_path or paths.socket_path()
        self.use_hyprland = use_hyprland
        self._stop = False
        self._reload = False
        self._focus_changed = False
        self._wake_r, self._wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self._ticks = 0
        self._last_tick = 0.0
        self._next_tick = 0.0
        self._last_publish = 0.0
        self._sampler: Any = None
        self._sampler_error = ""
        self._dismissed: dict[str, float] = {}
        self._state: dict[str, Any] = {}
        self._state_line = b"{}\n"
        self._suggestions: list[Suggestion] = []
        self.builder = StateBuilder()
        self._tally_seeded = False
        self._config_problem = ""        # startup config trouble, notified once run() starts
        self._config_broken = False      # config.toml unparsable: running in safe mode
        cfg = self._load_config_initial()
        self.protector = Protector(cfg)
        # Not read yet: the ledger is loaded only once the instance lock is held (run()).
        self.ledger = Ledger(self.ledger_path, load=False)
        self._instance: InstanceLock | None = None
        self.ctx = DaemonContext(cfg, self.ledger, self.protector)
        self.registry = Registry(self.ctx)
        self.server = IPCServer(self.socket_path, on_request=self._wake)

    # ------------------------------------------------------------------ setup
    def _load_config_initial(self) -> dict[str, Any]:
        """Fail safe: an unreadable config starts in monitor mode, never active-all."""
        try:
            cfg, problems = configmod.load_checked(self.config_path)
        except configmod.ConfigError as e:
            log.error("config error, starting in safe mode (%s): %s", configmod.SAFE_MODE, e)
            self._config_broken = True
            self._config_problem = (f"{e}. Running in {configmod.SAFE_MODE} mode (nothing is changed) "
                                    "until the file is fixed; then run: conductor reload")
            return configmod.safe_defaults()
        if problems:
            log.warning("config: %s", "; ".join(problems))
            self._config_problem = "; ".join(problems)
        return cfg

    def _wake(self, *_: Any) -> None:
        try:
            os.write(self._wake_w, b"x")
        except (BlockingIOError, OSError):
            pass

    def _on_signal(self, signum: int, _frame: Any) -> None:
        if signum == signal.SIGHUP:
            self._reload = True
        else:
            self._stop = True
        self._wake()

    def _on_hypr_change(self, kind: str) -> None:   # called on the hyprland thread
        if kind == "focus":
            self._focus_changed = True
            self._wake()

    def _recover_ledger(self) -> None:
        if len(self.ledger):
            n = self.ledger.revert_all()
            log.warning("crash recovery: reverted %d leftover change(s) from %s", n, self.ledger_path)
        self.ledger.prune_missing()
        self._warn_orphan_scopes()

    def _warn_orphan_scopes(self) -> None:
        """An isolated scope with processes but no ledger record cannot be moved back
        automatically (its origin is unknown): say so instead of staying silent."""
        try:
            known = {m["scope"] for m in self.ledger.moves()}
            for root in paths.manageable_roots_rel():
                base = root + "/app-conductor.slice"
                if not cgroupfs.exists(base):
                    continue
                for cg in cgroupfs.list_cgroups(base)[:256]:
                    name = cg.rsplit("/", 1)[-1]
                    if not name.startswith("conductor-isolated-") or cg in known:
                        continue
                    pids = cgroupfs.pids(cg, recursive=True)
                    if pids:
                        log.warning("isolated scope %s holds %d process(es) but has no ledger record; "
                                    "stop or move them by hand (systemctl --user stop %s ends them)",
                                    cg, len(pids), name)
        except Exception:  # noqa: BLE001 - diagnostics only
            log.exception("checking for orphan isolated scopes failed")

    def _start_hyprland(self) -> None:
        if not self.use_hyprland:
            return
        try:
            from conductor.tools.hyprland import HyprlandWatcher
            self.ctx.hypr = HyprlandWatcher(on_change=self._on_hypr_change)
            self.ctx.hypr.start()
        except Exception as e:  # noqa: BLE001
            log.warning("hyprland watcher unavailable: %s", e)
            self.ctx.hypr = None

    def _ensure_sampler(self) -> Any:
        if self._sampler is not None or self._sampler_error:
            return self._sampler
        try:
            from conductor.observe.sampler import Sampler
            self._sampler = Sampler()
        except Exception as e:  # noqa: BLE001
            self._sampler_error = f"{type(e).__name__}: {e}"[:300]
            log.error("sampler unavailable: %s", self._sampler_error)
        return self._sampler

    # ------------------------------------------------------------------ run
    def run(self) -> int:
        os.umask(0o077)
        if os.geteuid() == 0:
            log.error("refusing to run as root")
            return 2
        # Single instance: lock BEFORE reading or recovering the ledger, so a second
        # daemon can never revert (and delete) the ledger of a live one.
        lock = InstanceLock(self.lock_path())
        try:
            lock.acquire(wait_s=_LOCK_WAIT_S)
        except LockBusy as e:
            log.error("%s; exiting without touching its ledger", e)
            return EXIT_LOCKED
        except OSError as e:
            log.error("cannot take the instance lock %s: %s", lock.path, e)
            return 1
        self._instance = lock
        try:
            return self._run_locked()
        finally:
            self._instance = None
            lock.release()

    def lock_path(self) -> str:
        """The instance lock lives next to the ledger it protects (runtime_dir/conductor.lock)."""
        return os.path.join(os.path.dirname(self.ledger_path) or ".", "conductor.lock")

    def _run_locked(self) -> int:
        self.ledger.reload()
        self._recover_ledger()
        try:
            self.server.start()
        except (RuntimeError, OSError) as e:
            log.error("cannot start IPC server: %s", e)
            return 1
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self._on_signal)
        self._start_hyprland()
        self.registry.sync()
        self._publish()
        if self._config_problem:
            self.ctx.notify("Conductor: config error", self._config_problem[:300], "normal")
        log.info("conductor daemon started (mode=%s, enabled=%s)", self.ctx.mode, self.ctx.config.get("enabled"))
        try:
            self._loop()
        finally:
            self._shutdown()
        return 0

    def _loop(self) -> None:
        self._next_tick = time.monotonic()
        while not self._stop:
            try:
                self._iteration()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("daemon loop error")
                time.sleep(1.0)

    def _iteration(self) -> None:
        sampling = bool(self.ctx.config.get("enabled", True))
        now = time.monotonic()
        if sampling:
            timeout = max(0.0, self._next_tick - now)
        else:   # master off: no sampling, but keep subscribers fed (fresh ts, enabled=false)
            timeout = max(0.0, self._last_publish + _OFF_PUBLISH_S - now)
        self._wait(timeout)
        if self._stop:
            return
        if self._reload:
            self._reload = False
            self._reload_config()
        self._handle_requests()
        now = time.monotonic()
        if not self.ctx.config.get("enabled", True):
            self._focus_changed = False
            if now - self._last_publish >= _OFF_PUBLISH_S:
                self._publish()
            return
        if now >= self._next_tick:
            self._focus_changed = False
            self._tick()
            self._last_tick = time.monotonic()
            self._next_tick = self._last_tick + self._interval()
        elif self._focus_changed and now - self._last_tick >= _FOCUS_MIN_GAP_S:
            # Between ticks: never sample again (a second sample() moments after the
            # last one is what produced bogus ~100% CPU readings); re-annotate the last
            # snapshot with the new focus and run only the focus-driven features.
            self._focus_changed = False
            self._focus_tick()

    def _wait(self, timeout: float) -> None:
        try:
            r, _, _ = select.select([self._wake_r], [], [], timeout)
        except InterruptedError:
            return
        if r:
            try:
                while os.read(self._wake_r, 4096):
                    pass
            except (BlockingIOError, OSError):
                pass

    def _interval(self) -> float:
        rec = self.ctx.config.get("recorder", {})
        busy_i, idle_i = float(rec.get("interval_busy", 2.0)), float(rec.get("interval_idle", 5.0))
        snap = self.ctx.last_snapshot
        if snap is None:
            return busy_i
        s = snap.system
        # io PSI is left out: on a laptop SSD it idles at 2-5 and kept the daemon on the
        # busy interval for no CPU or memory reason (final audit M3).
        busy = s.cpu_pct > 40.0 or max(s.psi_cpu_some10, s.psi_mem_some10) > 5.0
        # A new hog on a many-core machine barely moves system CPU% (one 150% process is
        # ~19% of 8 CPUs): follow it at the busy interval from the first hot sample on.
        if not busy:
            try:
                busy = self.registry.wants_fast()
            except Exception:  # noqa: BLE001
                busy = False
        return busy_i if busy else idle_i

    def _tick(self) -> None:
        sampler = self._ensure_sampler()
        snap: Snapshot | None = None
        if sampler is not None:
            try:
                snap = sampler.sample()
            except Exception:  # noqa: BLE001
                log.exception("sampling failed")
        if snap is not None:
            self._annotate_windows(snap)
            self.ctx.last_snapshot = snap
            self._feed_heat(snap)
            self.protector.refresh(snap.procs)
            self.registry.tick(snap)
            self.builder.push_sample(snap)
        self._ticks += 1
        if self._ticks % _PRUNE_EVERY_TICKS == 0:
            self.ledger.prune_missing()
        self._publish()

    def _feed_heat(self, snap: Snapshot) -> None:
        heat = self.ctx.heat
        was = heat.state(snap.ts)
        try:
            now = heat.feed(snap, *heatmod.thresholds(self.ctx.config))
        except Exception:  # noqa: BLE001
            log.exception("heat tracking failed")
            return
        if now == "chronic" and was != "chronic":
            log.warning("chronic heat: CPU hot for %.0f min without cooling down", (snap.ts - (heat.run_since or snap.ts)) / 60)
            self.ctx.notify("Conductor: CPU is always hot",
                            "The CPU has stayed hot for over 10 minutes"
                            + (", even at idle" if heat.idle_hot else "")
                            + ". This looks like a cooling problem; see Conductor's suggestions.", "normal")

    def _focus_tick(self) -> None:
        snap = self.ctx.last_snapshot
        if snap is None:
            return
        self._annotate_windows(snap)
        # Thaw/uncap/unsqueeze/undemote the app that just got focus, without waiting
        # for the next full tick (which may be interval_idle seconds away).
        self.registry.focus(snap)
        self.registry.tick(snap, only=_FOCUS_FEATURES)
        self._publish()

    def _annotate_windows(self, snap: Snapshot) -> None:
        """Set has_window/focused from Hyprland (idempotent: safe to redo on focus change)."""
        hypr = self.ctx.hypr
        if hypr is None:
            return
        try:
            wp = hypr.window_pids()
            fp = hypr.focused_pid()
        except Exception:  # noqa: BLE001
            return
        snap.focused_pid = fp
        for cg in snap.cgroups.values():
            pids = cg.pids
            cg.has_window = bool(wp) and not wp.isdisjoint(pids)
            cg.focused = fp is not None and fp in pids

    def _publish(self) -> None:
        """Build the state once, serialize once, fan out to all subscribers."""
        now = time.time()
        self._suggestions = [s for s in self.registry.suggestions() if not self._is_dismissed(s.id, now)]
        modules = self.registry.statuses()
        mg = modules.get("memory_guard")
        if mg is not None:   # the panel's freeze sub-toggle reads this
            mg["freeze_enabled"] = bool(self.ctx.config.get("memory_guard", {}).get("freeze_enabled", False))
        if self._sampler_error:
            modules["sampler"] = {"enabled": True, "active": False, "text": "unavailable: " + self._sampler_error,
                                  "available": False}
        state = self.builder.build(
            ts=now, enabled=bool(self.ctx.config.get("enabled", True)), mode=self.ctx.mode,
            modules=modules, snap=self.ctx.last_snapshot, actions=self.ledger.active(),
            suggestions=self._suggestions, incidents=self.ctx.recent_incidents,
            heat=self.ctx.heat.to_dict(),
            actions_24h=self._actions_24h(now),
            user_patterns=self._patterns(),
        )
        self._state = state
        self._state_line = serialize(state)
        self._last_publish = time.monotonic()
        self.server.broadcast(self._state_line)

    def _actions_24h(self, now: float) -> dict[str, Any]:
        hist = self.ctx.history
        if not self._tally_seeded and hist is not None and hasattr(hist, "actions"):
            self._tally_seeded = True   # once: history covers actions from before this start
            try:
                self.ctx.action_tally.seed(hist.actions(86400.0))
            except Exception:  # noqa: BLE001
                log.exception("seeding the action tally failed")
        return self.ctx.action_tally.counts(now)

    def _is_dismissed(self, sid: str, now: float) -> bool:
        if self._dismissed.get(sid, 0.0) > now:
            return True
        check = getattr(self.ctx.history, "is_dismissed", None)   # persisted dismissals (recorder)
        try:
            return bool(check(sid)) if callable(check) else False
        except Exception:  # noqa: BLE001
            return False

    def _shutdown(self) -> None:
        log.info("shutting down: reverting all changes")
        try:
            self.registry.stop_all()
        except Exception:  # noqa: BLE001
            log.exception("stopping features failed")
        try:
            self.ledger.revert_all()
        except Exception:  # noqa: BLE001
            log.exception("revert on shutdown failed")
        if self.ctx.hypr is not None:
            try:
                self.ctx.hypr.stop()
            except Exception:  # noqa: BLE001
                pass
        close = getattr(self._sampler, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        self.server.stop()
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------ config
    def _reload_config(self) -> None:
        try:
            new, problems = configmod.load_checked(self.config_path)
        except configmod.ConfigError as e:
            log.error("config reload failed, keeping last good config: %s", e)
            self.ctx.notify("Conductor: config error", str(e)[:300], "normal")
            return
        if problems:
            log.warning("config: %s", "; ".join(problems))
            self.ctx.notify("Conductor: config error", "; ".join(problems)[:300], "normal")
        self._config_broken = False
        self.registry.reset_all_failures()
        if self._sampler is None:
            self._sampler_error = ""
        self._apply_config(new)
        log.info("config reloaded")

    def _apply_config(self, new: dict[str, Any], persist: bool = False) -> str | None:
        """Apply in memory FIRST (safety switches must work even when the file cannot
        be written), then persist best-effort. Returns a warning when not persisted."""
        old = self.ctx.config
        self.ctx.config = new
        self.protector.configure(new)
        was_on, now_on = bool(old.get("enabled", True)), bool(new.get("enabled", True))
        if was_on and not now_on:
            self.registry.sync()            # master off: stop everything...
            self.ledger.revert_all()        # ...and revert every change
            self.ctx.last_snapshot = None
        mode_changed = new.get("mode") != self.ctx.mode
        self.ctx.mode = new.get("mode", "active")
        if mode_changed:
            self.registry.restart_governing()
        self.registry.sync()
        if now_on and not was_on:
            self._next_tick = time.monotonic()
        warning = self._persist(new) if persist else None
        self._publish()
        return warning

    def _persist(self, new: dict[str, Any]) -> str | None:
        if self._config_broken:
            # Writing now would replace the user's (broken) file with defaults.
            return "applied for this session only: config.toml has errors (fix it, then run 'conductor reload')"
        try:
            configmod.save(new, self.config_path)
        except OSError as e:
            log.error("could not save %s: %s", self.config_path, e)
            return f"applied for this session only: could not save config ({e.strerror or e})"
        return None

    def _set_and_apply(self, key: str, value: Any) -> dict[str, Any]:
        new = configmod.set_key(self.ctx.config, key, value)
        warning = self._apply_config(new, persist=True)
        out: dict[str, Any] = {"key": key, "value": configmod.get_key(new, key), "persisted": warning is None}
        if warning:
            out["warning"] = warning
        return out

    # ------------------------------------------------------------------ IPC
    def _handle_requests(self) -> None:
        for req in self.server.pop_requests():
            self._handle(req)

    def _handle(self, req: Request) -> None:
        if req.cmd == "subscribe":
            self.server.subscribe(req.conn_id, self._state_line)
            return
        try:
            data = self.dispatch(req.cmd, req.args)
            resp = {"ok": True, "data": data, "error": None}
        except (KeyError, ValueError, TypeError, configmod.ConfigError, LookupError) as e:
            msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
            resp = {"ok": False, "data": None, "error": str(msg)[:500]}
        except Exception as e:  # noqa: BLE001
            log.exception("ipc command %s failed", req.cmd)
            resp = {"ok": False, "data": None, "error": f"internal error: {type(e).__name__}"}
        self.server.reply(req.conn_id, resp)

    def dispatch(self, cmd: str, args: dict[str, Any], *, from_apply: bool = False) -> Any:
        handler = self._COMMANDS.get(cmd)
        if handler is not None:
            if from_apply and cmd not in _APPLY_CORE_CMDS:
                raise ValueError(f"command not allowed from a suggestion: {cmd}")
            return handler(self, args)
        feature, sep, sub = cmd.partition(".")
        if sep and feature in self.registry.slots:
            result = self.registry.handle(feature, sub, args)
            if result is None:
                raise ValueError(f"unknown or unavailable command: {cmd}")
            self._publish()
            return result
        raise ValueError(f"unknown command: {cmd}")

    # -- command handlers (each takes args dict, returns JSON-able data or raises)
    def _cmd_status(self, args: dict[str, Any]) -> Any:
        return self._state

    def _cmd_ping(self, args: dict[str, Any]) -> Any:
        return {"pid": os.getpid(), "version": self._state.get("version")}

    def _cmd_reload(self, args: dict[str, Any]) -> Any:
        """Re-read config.toml now (the same as SIGHUP / systemctl --user reload conductor)."""
        self._reload_config()
        return {"reloaded": True, "config_error": self._config_broken}

    def _cmd_config_get(self, args: dict[str, Any]) -> Any:
        return self.ctx.config

    def _cmd_config_set(self, args: dict[str, Any]) -> Any:
        key = args.get("key")
        if not isinstance(key, str) or "value" not in args:
            raise ValueError("config.set needs key and value")
        return self._set_and_apply(key, args["value"])

    def _cmd_master(self, args: dict[str, Any]) -> Any:
        return self._set_and_apply("enabled", _bool_arg(args, "on"))

    def _cmd_mode(self, args: dict[str, Any]) -> Any:
        mode = args.get("mode")
        if mode not in configmod.MODES:
            raise ValueError(f"mode must be one of {', '.join(configmod.MODES)}")
        return self._set_and_apply("mode", mode)

    def _cmd_toggle(self, args: dict[str, Any]) -> Any:
        name = args.get("module")
        if name not in self.registry.slots:
            raise ValueError(f"unknown module: {name}")
        on = _bool_arg(args, "on")
        if on:
            self.registry.reset_failure(name)
        return self._set_and_apply(f"{name}.enabled", on)

    def _history(self) -> Any:
        if self.ctx.history is None:
            raise LookupError("history unavailable (recorder disabled or not running)")
        return self.ctx.history

    def _cmd_top(self, args: dict[str, Any]) -> Any:
        # Runs on the governing thread: bound the scan (default 24 h, at most 7 days).
        since = _num_arg(args, "since", None) or _TOP_DEFAULT_S
        since = max(60.0, min(since, _TOP_MAX_S))
        limit = int(_num_arg(args, "limit", 15) or 15)
        return self._history().top(since=since, limit=max(1, min(limit, 100)))

    def _cmd_history(self, args: dict[str, Any]) -> Any:
        at = _num_arg(args, "at", None)
        if at is None:
            raise ValueError("history needs 'at' (epoch seconds)")
        window = _num_arg(args, "window", 120.0) or 120.0
        return _call_first(self._history(), ("around", "at", "history"), at, max(1.0, min(window, 86400.0)))

    def _cmd_incidents(self, args: dict[str, Any]) -> Any:
        since = _num_arg(args, "since", 86400.0)
        hist = self.ctx.history
        if hist is not None and hasattr(hist, "incidents"):
            return hist.incidents(since)
        cutoff = time.time() - (since or 0) if since else 0.0
        return [i for i in self.ctx.recent_incidents if i.start >= cutoff]

    def _cmd_actions(self, args: dict[str, Any]) -> Any:
        since = _num_arg(args, "since", 86400.0)
        hist = self.ctx.history
        if hist is not None and hasattr(hist, "actions"):
            return hist.actions(since)
        cutoff = time.time() - (since or 0) if since else 0.0
        return [a for a in self.ctx.recent_actions if a.ts >= cutoff]

    def _cmd_exits(self, args: dict[str, Any]) -> Any:
        since = _num_arg(args, "since", 7 * 86400.0)
        hist = self.ctx.history
        if hist is not None and hasattr(hist, "exits"):
            return hist.exits(since)
        watcher = self.registry.instance("exit_watch")
        recent = getattr(watcher, "recent", None)
        if not callable(recent):
            raise LookupError("exit history unavailable (recorder and exit_watch not running)")
        cutoff = time.time() - since if since else 0.0
        return [e for e in recent() if not isinstance(e, dict) or float(e.get("ts", 0) or 0) >= cutoff]

    def _cmd_suggestions(self, args: dict[str, Any]) -> Any:
        return self._suggestions

    def _cmd_apply(self, args: dict[str, Any]) -> Any:
        sid = args.get("id")
        sug = next((s for s in self._suggestions if s.id == sid), None)
        if sug is None:
            raise LookupError(f"no such suggestion: {sid}")
        action = sug.action
        if not isinstance(action, dict) or not isinstance(action.get("cmd"), str):
            raise ValueError("this suggestion has no action")
        sub_args = action.get("args") or {}
        if not isinstance(sub_args, dict):
            raise ValueError("malformed suggestion action")
        result = self.dispatch(action["cmd"], sub_args, from_apply=True)
        self._publish()
        return result

    def _cmd_dismiss(self, args: dict[str, Any]) -> Any:
        sid = args.get("id")
        if not isinstance(sid, str) or not sid or len(sid) > 300:
            raise ValueError("dismiss needs an id")
        hours = max(0.1, min(float(_num_arg(args, "hours", 24.0) or 24.0), 24 * 30))
        now = time.time()
        self._dismissed = {k: v for k, v in self._dismissed.items() if v > now}
        while len(self._dismissed) >= _MAX_DISMISSED:
            self._dismissed.pop(next(iter(self._dismissed)))
        self._dismissed[sid] = now + hours * 3600
        persist = getattr(self.ctx.history, "dismiss", None)
        if callable(persist):
            try:
                persist(sid, hours)
            except Exception:  # noqa: BLE001
                log.exception("history.dismiss failed")
        self._publish()
        return {"id": sid, "until": self._dismissed[sid]}

    def _cmd_explain(self, args: dict[str, Any]) -> Any:
        pid = args.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ValueError("explain needs a positive integer pid")
        from conductor.observe import explain
        return explain.explain_pid(pid)

    def _cmd_revert(self, args: dict[str, Any]) -> Any:
        module, target, file = args.get("module"), args.get("target"), args.get("file")
        # A present but wrong-typed or empty selector is an error, never "revert everything".
        for key, val in (("target", target), ("module", module), ("file", file)):
            if key in args and (not isinstance(val, str) or not val.strip()):
                raise ValueError(f"'{key}' must be a non-empty string")
        if isinstance(target, str):
            n = self.ledger.revert(target, file)
        elif isinstance(module, str):
            n = self.ledger.revert_module(module)
        else:
            n = self.ledger.revert_all()
        self._publish()
        return {"reverted": n}

    # -- "Never touch" list (protect.user_patterns)
    def _patterns(self) -> list[str]:
        prot = self.ctx.config.get("protect", {})
        raw = prot.get("user_patterns", []) if isinstance(prot, dict) else []
        return [str(p) for p in raw] if isinstance(raw, list) else []

    @staticmethod
    def _pattern_arg(args: dict[str, Any]) -> str:
        pat = args.get("pattern")
        if not isinstance(pat, str):
            raise ValueError("protect needs a pattern")
        pat = pat.strip()
        if not (PATTERN_MIN <= len(pat) <= PATTERN_MAX) or not pat.isprintable():
            raise ValueError(f"pattern must be {PATTERN_MIN}-{PATTERN_MAX} printable characters")
        return pat

    def _cmd_protect_add(self, args: dict[str, Any]) -> Any:
        pat = self._pattern_arg(args)
        cur = self._patterns()
        if pat.lower() not in (p.strip().lower() for p in cur):
            if len(cur) >= 64:
                raise ValueError("the never-touch list is full (64 patterns)")
            out = self._set_and_apply("protect.user_patterns", cur + [pat])
        else:
            out = {"key": "protect.user_patterns", "value": cur, "persisted": True}
        self._next_tick = time.monotonic()    # release holds on what is now protected, now
        return dict(out, patterns=self._patterns(), added=pat)

    def _cmd_protect_remove(self, args: dict[str, Any]) -> Any:
        pat = self._pattern_arg(args).lower()
        cur = self._patterns()
        keep = [p for p in cur if p.strip().lower() != pat]
        if len(keep) == len(cur):
            raise LookupError(f"not in the never-touch list: {args.get('pattern')}")
        out = self._set_and_apply("protect.user_patterns", keep)
        return dict(out, patterns=self._patterns(), removed=pat)

    def _cmd_protect_list(self, args: dict[str, Any]) -> Any:
        return {"patterns": self._patterns()}

    # On-demand detail views (panel CPU/Memory/GPU views, 'conductor details'): computed
    # only when asked, with their own small bounded delta caches; no per-tick cost.
    _details: Any = None

    def _cmd_details(self, args: dict[str, Any]) -> Any:
        from conductor.observe import details as detailsmod
        kind = args.get("kind")
        if kind not in detailsmod.KINDS:
            raise ValueError(f"'kind' must be one of {', '.join(detailsmod.KINDS)}")
        if self._details is None:
            self._details = detailsmod.Details()

        def labels() -> dict[int, str]:
            snap = self.ctx.last_snapshot
            return {p.pid: p.label or p.comm for p in snap.procs} if snap is not None else {}

        return self._details.compute(kind, self._state, labels)

    _COMMANDS: dict[str, Callable[["Daemon", dict[str, Any]], Any]] = {
        "status": _cmd_status, "ping": _cmd_ping, "reload": _cmd_reload,
        "config.get": _cmd_config_get, "config.set": _cmd_config_set,
        "master": _cmd_master, "mode": _cmd_mode, "toggle": _cmd_toggle,
        "top": _cmd_top, "history": _cmd_history, "incidents": _cmd_incidents,
        "actions": _cmd_actions, "exits": _cmd_exits, "suggestions": _cmd_suggestions,
        "apply": _cmd_apply, "dismiss": _cmd_dismiss, "explain": _cmd_explain, "revert": _cmd_revert,
        "details": _cmd_details,
        "protect.add": _cmd_protect_add, "protect.remove": _cmd_protect_remove, "protect.list": _cmd_protect_list,
    }


def _bool_arg(args: dict[str, Any], key: str) -> bool:
    v = args.get(key)
    if not isinstance(v, bool):
        raise ValueError(f"'{key}' must be true or false")
    return v


def _num_arg(args: dict[str, Any], key: str, default: float | None) -> float | None:
    v = args.get(key, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"'{key}' must be a number")
    f = float(v)
    if not math.isfinite(f):
        raise ValueError(f"'{key}' must be a finite number")
    return f


def _call_first(obj: Any, names: tuple[str, ...], *args: Any) -> Any:
    for n in names:
        fn = getattr(obj, n, None)
        if callable(fn):
            return fn(*args)
    raise LookupError("history query not supported")


def setup_logging() -> None:
    level = os.environ.get("CONDUCTOR_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO), stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )


def main() -> int:
    setup_logging()
    return Daemon().run()
