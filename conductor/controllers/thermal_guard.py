"""thermal_guard: cap background hogs while the CPU is overheating (SPEC 10).

Episode starts when temp_c >= temp_high (or throttle_per_s > 50) for sustain_s and
ends when temp_c <= temp_ok (throttling stopped when no sensor) for COOL_S. During an
episode, non-focused, windowless, unprotected unit cgroups CURRENTLY using > HOG_CPU
(a background_tamer-demoted cgroup such as the isolation slice qualifies only on the
same terms) get cpu.max = "<cap_cpus*100000> 100000".

Caps are per cgroup and temporary: a capped cgroup whose CPU stays below RELEASE_CPU
for RELEASE_S is released even while the episode continues, so on a machine that is
always hot a cap never becomes permanent policy.

Chronic heat (observe.heat: hot for CHRONIC_S without cooling down, e.g. a laptop with
a cooling problem that idles at 95-100 °C): the power profile is restored and not
switched again; only real, current hogs are still capped (and released when calm).

Optionally switches the power profile to hot_profile and restores the previous one.
The profile is not a cgroup file, so it is reverted here (stop/mode change/episode end),
not by the ledger.
"""

from __future__ import annotations

from typing import Any

from conductor.controllers._common import GoverningFeature, SnapIndex, index_for, short
from conductor.model import Action, Snapshot
from conductor.observe.heat import HeatTracker
from conductor.tools import cgroupfs, power

FILE = "cpu.max"
PERIOD = 100000
THROTTLE_HOT = 50.0     # package throttle events per second treated as "hot"
THROTTLE_COOL = 5.0
COOL_S = 60.0
HOG_CPU = 50.0
RELEASE_CPU = HOG_CPU / 2     # a capped cgroup below this ...
RELEASE_S = 30.0              # ... for this long is released, even mid-episode
MAX_CAPPED = 32


class ThermalGuard(GoverningFeature):
    name = "thermal_guard"
    DEFAULTS: dict[str, Any] = {
        "enabled": True, "temp_high": 96.0, "temp_ok": 88.0, "sustain_s": 20.0,
        "cap_cpus": 3.0, "power_profile_switch": False, "hot_profile": "balanced",
    }

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._prev_profile: str | None = None
        self._own_heat = HeatTracker()    # used only when the daemon provides no ctx.heat
        self.reset()

    def reset(self) -> None:
        self._hot_since: float | None = None
        self._cool_since: float | None = None
        self._episode = False
        self._chronic = False
        self._capped: set[str] = set()
        self._calm: dict[str, float] = {}     # capped cgroup -> since (cpu < RELEASE_CPU)

    def release_all(self) -> None:
        try:
            self._restore_profile()
        finally:
            super().release_all()

    # ------------------------------------------------------------------------- tick
    def tick(self, snap: Snapshot) -> None:
        mode = self.sync_mode()
        self._suggestions = []
        if mode == "monitor":
            self._text = "monitoring"
            return
        cfg = self.cfg()
        now = self.ctx.now()
        s = snap.system
        hot = (s.temp_c is not None and s.temp_c >= cfg["temp_high"]) or s.throttle_per_s > THROTTLE_HOT
        cool = (s.temp_c <= cfg["temp_ok"]) if s.temp_c is not None else s.throttle_per_s <= THROTTLE_COOL

        chronic = self._heat_state(snap, cfg) == "chronic"
        if chronic and not self._chronic:
            # A cooling problem, not an emergency: hand the power profile back and stop
            # treating it as an episode-long policy. Real hogs are still capped below.
            self._restore_profile()
            self.log.info("thermal_guard: chronic heat; restored the power profile, capping only current hogs")
        self._chronic = chronic

        if not self._episode:
            if not hot:
                self._hot_since = None
                self._text = "chronic heat (cooling problem)" if chronic else "ok"
                return
            if self._hot_since is None:
                self._hot_since = now
            if now - self._hot_since < cfg["sustain_s"]:
                self._text = "warming"
                return
            self._start_episode(snap, cfg, mode)
        elif cool:
            if self._cool_since is None:
                self._cool_since = now
            if now - self._cool_since >= COOL_S:
                self._end_episode()
                return
        else:
            self._cool_since = None

        idx = index_for(self.ctx, snap)
        self._maintain_caps(idx, now)
        prefix = "chronic heat" if chronic else "hot"
        if not self.can_act(idx):
            self._text = f"{prefix}: {self.PAUSED_TEXT} (keeping {len(self._capped)})"
            return
        targets = self.targets(idx)
        quota = self._quota(cfg)
        if mode == "advise":
            for path in targets:
                if path not in self._capped:
                    info = snap.cgroups[path]
                    self.suggest("cap", path, "warning", f"Overheating: cap {idx.label(path)}",
                                 f"CPU is at {s.temp_c or 0:.0f}°C. {short(path)} uses {info.cpu_pct:.0f}% CPU; "
                                 f"would limit it to {cfg['cap_cpus']:g} CPUs until temperatures recover.",
                                 {"target": path}, label="Cap CPU")
            if (cfg["power_profile_switch"] and not chronic and self._prev_profile is None
                    and self._profile_hotter(cfg)):
                self.suggest("profile", "power", "warning", f"Overheating: switch to {cfg['hot_profile']}",
                             "Would switch the power profile until temperatures recover.",
                             {"profile": cfg["hot_profile"]}, label="Switch profile")
        else:
            for path in targets:
                if path not in self._capped and len(self._capped) < MAX_CAPPED:
                    self._cap(idx, path, quota)
        self._text = f"{prefix}: capping {len(self._capped)} cgroup(s)"

    def _heat_state(self, snap: Snapshot, cfg: dict[str, Any]) -> str:
        heat = getattr(self.ctx, "heat", None)
        if heat is not None:
            try:
                return str(heat.state(snap.ts))   # fed once per tick by the daemon
            except Exception:  # noqa: BLE001
                return "ok"
        return self._own_heat.feed(snap, float(cfg["temp_high"]), float(cfg["temp_ok"]))

    def _maintain_caps(self, idx: SnapIndex, now: float) -> None:
        """Release caps on cgroups that are gone, now protected/focused/windowed, or calm."""
        for path in list(self._capped):
            info = idx.snap.cgroups.get(path)
            drop = (info is None and not cgroupfs.exists(path)) or not self.eligible(idx, path)
            cpu = info.cpu_pct if info is not None else 0.0   # not sampled = no processes left
            if not drop and cpu < RELEASE_CPU:
                since = self._calm.setdefault(path, now)
                drop = now - since >= RELEASE_S
            elif not drop:
                self._calm.pop(path, None)
            if drop:
                self._uncap(path)

    def _uncap(self, path: str) -> None:
        self.release(path, FILE)
        self._capped.discard(path)
        self._calm.pop(path, None)

    def release_focused(self, idx: SnapIndex) -> None:
        for path in list(self._capped):
            if path in idx.focused_cgroups:
                self._uncap(path)

    # ---------------------------------------------------------------------- helpers
    @staticmethod
    def _quota(cfg: dict[str, Any]) -> str:
        cpus = max(0.5, float(cfg["cap_cpus"]))
        return f"{int(cpus * PERIOD)} {PERIOD}"

    def targets(self, idx: SnapIndex) -> list[str]:
        demoted = {a.target for a in self.ctx.ledger.active() if a.module == "background_tamer"}
        out = []
        for path in idx.units | demoted:   # demoted may include the isolation slice
            info = idx.snap.cgroups.get(path)
            if info is None or info.cpu_pct <= HOG_CPU:
                continue   # only what is hogging NOW (demoted or not)
            if self.eligible(idx, path):
                out.append(path)
        out.sort(key=lambda p: -idx.snap.cgroups[p].cpu_pct)
        return out

    def _cap(self, idx: SnapIndex, path: str, quota: str) -> bool:
        current = cgroupfs.read(path, FILE)
        if current:
            parts = current.split()
            if parts and parts[0] != "max" and len(parts) == 2:
                try:
                    if int(parts[0]) / int(parts[1]) <= int(quota.split()[0]) / PERIOD:
                        return False  # already tighter than our cap
                except (ValueError, ZeroDivisionError):
                    return False
        if self.apply_change(path, FILE, quota, "CPU overheating", idx.label(path)):
            self._capped.add(path)
            return True
        return False

    def _start_episode(self, snap: Snapshot, cfg: dict[str, Any], mode: str) -> None:
        self._episode = True
        self._cool_since = None
        temp = snap.system.temp_c
        what = f"{temp:.0f}°C" if temp is not None else f"{snap.system.throttle_per_s:.0f} throttle events/s"
        try:
            self.ctx.notify("Conductor: CPU overheating",
                            f"{what}. Limiting background work until it cools down.", "normal")
        except Exception:  # noqa: BLE001
            self.log.exception("thermal_guard: notify failed")
        if mode == "active" and cfg["power_profile_switch"] and not self._chronic:
            self._switch_profile(cfg["hot_profile"])

    def _end_episode(self) -> None:
        for path in list(self._capped):
            self.release(path, FILE)
        self._capped.clear()
        self._calm.clear()
        self._restore_profile()
        self._episode = False
        self._hot_since = self._cool_since = None
        self._text = "ok"

    def _profile_hotter(self, cfg: dict[str, Any]) -> bool:
        cur = power.get_cached()
        hot = cfg["hot_profile"]
        return (cur in power.COOLNESS and hot in power.COOLNESS
                and power.COOLNESS[cur] < power.COOLNESS[hot])

    def _switch_profile(self, hot: str) -> bool:
        if hot not in power.PROFILES or self._prev_profile is not None:
            return False
        cur = power.get()
        if cur not in power.COOLNESS or power.COOLNESS[cur] >= power.COOLNESS[hot]:
            return False  # already as cool or cooler: never heat things up
        if not power.set_profile(hot):
            return False
        self._prev_profile = cur
        try:
            self.ctx.record_action(Action(module=self.name, target="power-profile", file="power_profile",
                                          old=cur, new=hot, reason="CPU overheating", ts=self.ctx.now(),
                                          label="power profile"))
        except Exception:  # noqa: BLE001
            self.log.exception("thermal_guard: record_action failed")
        return True

    def _restore_profile(self) -> None:
        prev, self._prev_profile = self._prev_profile, None
        if prev is None:
            return
        hot = self.cfg()["hot_profile"]
        if power.get() == hot:   # the user did not change it meanwhile
            power.set_profile(prev)

    # ---------------------------------------------------------------------- advise
    def apply_suggestion(self, idx: SnapIndex, args: dict[str, Any]) -> dict[str, Any]:
        if not self._episode:
            return {"ok": False, "error": "CPU is no longer overheating"}
        cfg = self.cfg()
        if "profile" in args:
            if not cfg["power_profile_switch"] or args["profile"] != cfg["hot_profile"]:
                return {"ok": False, "error": "profile switching is not enabled"}
            if self._chronic:
                return {"ok": False, "error": "chronic heat: a cooling problem, not switching the profile"}
            ok = self._switch_profile(cfg["hot_profile"])
            return {"ok": ok} if ok else {"ok": False, "error": "profile not changed"}
        target = str(args["target"])
        if target not in self.targets(idx):
            return {"ok": False, "error": "that cgroup is gone or no longer eligible"}
        ok = self._cap(idx, target, self._quota(cfg))
        return {"ok": ok} if ok else {"ok": False, "error": "could not change the cgroup"}


FEATURE = ThermalGuard
