"""Configuration: defaults, TOML load (tomllib), validation/clamping, and a tiny writer.

Unknown keys/tables are preserved on save. Values are validated and clamped; a parse
error raises ConfigError so callers can keep the last good config.
"""

from __future__ import annotations

import copy
import math
import os
import re
import tempfile
import tomllib
from typing import Any

from conductor import paths

MODES = ("monitor", "advise", "active")
SEVERITIES = ("info", "warning", "critical")
POWER_PROFILES = ("performance", "balanced", "power-saver")
SCX_MODES = ("auto", "gaming", "powersave", "lowlatency", "server")
FEATURES = ("recorder", "advisor", "exit_watch",
            "focus_boost", "background_tamer", "thermal_guard", "memory_guard", "scheduler")
MAX_FILE_BYTES = 256 * 1024
_MAX_LIST = 64
_MAX_STR = 256
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SCHED_RE = re.compile(r"^scx_[a-z0-9_]{1,32}$")

# Bumped when a default changes in a way existing files should pick up. Files written
# by conductor contain every key, so an old default cannot be told from a user choice
# by its presence; MIGRATIONS move a value only if it still equals the old default.
CONFIG_VERSION = 2
MIGRATIONS: dict[int, list[tuple[str, str, Any, Any]]] = {
    # v2: background_tamer reacts in ~6 s (3 of 4 samples) instead of 15 s.
    2: [("background_tamer", "sustain_s", 15, 6)],
}

DEFAULTS: dict[str, Any] = {
    "config_version": CONFIG_VERSION,
    "enabled": True,
    "mode": "active",
    "recorder": {"enabled": True, "interval_busy": 2.0, "interval_idle": 5.0, "retention_days": 7, "top_n": 15},
    "advisor": {"enabled": True},
    "notify": {"enabled": True, "min_severity": "warning"},
    "focus_boost": {"enabled": True, "weight": 500},
    "background_tamer": {"enabled": True, "cpu_threshold": 120.0, "sustain_s": 6, "calm_s": 45, "weight": 10,
                         "use_cpu_idle": False, "isolate_from_windowed": True, "exclude": []},
    "thermal_guard": {"enabled": True, "temp_high": 96.0, "temp_ok": 88.0, "sustain_s": 20, "cap_cpus": 3.0,
                      "power_profile_switch": False, "hot_profile": "balanced"},
    "memory_guard": {"enabled": True, "psi_some": 15.0, "avail_min_pct": 12.0, "sustain_s": 5, "squeeze_ratio": 0.85,
                     "freeze_enabled": False, "freeze_psi": 35.0, "freeze_max_s": 30},
    "exit_watch": {"enabled": True, "apps": ["brave", "chromium", "chrome", "firefox", "code", "zed"]},
    "scheduler": {"enabled": False, "scheduler": "scx_bpfland", "scx_mode": "auto"},
    "protect": {"comms": ["Hyprland", "quickshell", "qs", "pipewire", "wireplumber", "pipewire-pulse", "uwsm",
                          "systemd", "dbus-broker", "conductor"],
                "units": ["session.slice"], "cgroup_globs": [], "user_patterns": []},
}


def _nproc() -> float:
    return float(os.cpu_count() or 1)


# (section, key) -> (min, max); max may be a callable evaluated at validation time.
RANGES: dict[tuple[str, str], tuple[float, Any]] = {
    ("recorder", "interval_busy"): (0.5, 60.0),
    ("recorder", "interval_idle"): (0.5, 300.0),
    ("recorder", "retention_days"): (1, 365),
    ("recorder", "top_n"): (1, 100),
    ("focus_boost", "weight"): (1, 10000),
    ("background_tamer", "weight"): (1, 10000),
    ("background_tamer", "cpu_threshold"): (5.0, lambda: 100.0 * _nproc()),
    ("background_tamer", "sustain_s"): (1, 3600),
    ("background_tamer", "calm_s"): (1, 3600),
    ("thermal_guard", "temp_high"): (50.0, 105.0),
    ("thermal_guard", "temp_ok"): (50.0, 105.0),
    ("thermal_guard", "sustain_s"): (1, 3600),
    ("thermal_guard", "cap_cpus"): (0.5, _nproc),
    ("memory_guard", "psi_some"): (1.0, 100.0),
    ("memory_guard", "avail_min_pct"): (1.0, 50.0),
    ("memory_guard", "sustain_s"): (1, 600),
    ("memory_guard", "squeeze_ratio"): (0.3, 1.0),
    ("memory_guard", "freeze_psi"): (1.0, 100.0),
    ("memory_guard", "freeze_max_s"): (1, 120),
}
CHOICES: dict[tuple[str, str], tuple[str, ...]] = {
    ("notify", "min_severity"): SEVERITIES,
    ("thermal_guard", "hot_profile"): POWER_PROFILES,
    ("scheduler", "scx_mode"): SCX_MODES,
}


class ConfigError(ValueError):
    pass


# --------------------------------------------------------------------------- validation
def _coerce(value: Any, default: Any) -> Any:
    """Coerce value to the type of default; raises ValueError/TypeError if impossible."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "on", "yes", "1", "false", "off", "no", "0"):
            return value.lower() in ("true", "on", "yes", "1")
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        raise TypeError("expected bool")
    if isinstance(default, int):
        if isinstance(value, bool):
            raise TypeError("expected int")
        f = float(value)
        if not math.isfinite(f):
            raise ValueError("not finite")
        return int(round(f))
    if isinstance(default, float):
        if isinstance(value, bool):
            raise TypeError("expected number")
        f = float(value)
        if not math.isfinite(f):
            raise ValueError("not finite")
        return f
    if isinstance(default, str):
        if not isinstance(value, str):
            raise TypeError("expected string")
        if len(value) > _MAX_STR or any(not c.isprintable() for c in value):
            raise ValueError("invalid string")
        return value
    if isinstance(default, list):
        if isinstance(value, str):
            value = [v.strip() for v in value.split(",") if v.strip()]
        if not isinstance(value, list):
            raise TypeError("expected list")
        out = [str(v) for v in value if isinstance(v, (str, int, float)) and not isinstance(v, bool)]
        return [v for v in out if len(v) <= _MAX_STR and v.isprintable()][:_MAX_LIST]
    raise TypeError("unsupported type")


def _validate_value(section: str | None, key: str, value: Any, default: Any) -> Any:
    v = _coerce(value, default)
    if section is None:
        if key == "mode" and v not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        return v
    rng = RANGES.get((section, key))
    if rng is not None:
        lo, hi = rng
        hi = hi() if callable(hi) else hi
        v = type(v)(min(max(v, lo), hi))
    choices = CHOICES.get((section, key))
    if choices is not None and v not in choices:
        raise ValueError(f"{section}.{key} must be one of {', '.join(choices)}")
    if (section, key) == ("scheduler", "scheduler") and not _SCHED_RE.match(v):
        raise ValueError("scheduler must look like scx_<name>")
    return v


SAFE_MODE = "monitor"     # what a broken/invalid config falls back to: never governs


def validate(raw: dict[str, Any], problems: list[str] | None = None) -> dict[str, Any]:
    """Merge raw over DEFAULTS, clamp/validate known keys, keep unknown ones.

    Invalid known values fall back to their default and are reported in *problems*;
    an invalid top-level 'mode' or 'enabled' falls back to SAFE_MODE (monitor), so a
    typo can never turn governing on.
    """
    cfg = copy.deepcopy(DEFAULTS)
    report = problems if problems is not None else []
    if not isinstance(raw, dict):
        return cfg
    unsafe = False
    for key, value in raw.items():
        if not isinstance(key, str) or not _KEY_RE.match(key):
            continue
        default = DEFAULTS.get(key)
        if isinstance(default, dict):
            if not isinstance(value, dict):
                continue
            for k, v in value.items():
                if not isinstance(k, str) or not _KEY_RE.match(k):
                    continue
                if k in default:
                    try:
                        cfg[key][k] = _validate_value(key, k, v, default[k])
                    except (TypeError, ValueError) as e:
                        report.append(f"{key}.{k}: invalid value {v!r} ({e}); using {default[k]!r}")
                elif _is_plain(v):
                    cfg[key][k] = v
        elif default is not None:
            try:
                cfg[key] = _validate_value(None, key, value, default)
            except (TypeError, ValueError) as e:
                report.append(f"{key}: invalid value {value!r} ({e})")
                if key in ("mode", "enabled"):
                    unsafe = True
        elif isinstance(value, dict):
            cfg[key] = {k: v for k, v in value.items() if isinstance(k, str) and _KEY_RE.match(k) and _is_plain(v)}
        elif _is_plain(value):
            cfg[key] = value
    _migrate(raw, cfg)
    if unsafe:
        cfg["mode"] = SAFE_MODE
        report.append(f"starting in {SAFE_MODE} mode until the config is fixed")
    tg = cfg["thermal_guard"]
    if tg["temp_ok"] >= tg["temp_high"]:
        tg["temp_ok"] = max(50.0, tg["temp_high"] - 2.0)
    return cfg


def _migrate(raw: dict[str, Any], cfg: dict[str, Any]) -> None:
    """Upgrade values that still hold an old default (see MIGRATIONS); stamp the version."""
    ver = raw.get("config_version", 1)
    if isinstance(ver, bool) or not isinstance(ver, int):
        ver = 1
    for v in sorted(MIGRATIONS):
        if ver >= v:
            continue
        for sec, key, old, new in MIGRATIONS[v]:
            section_raw = raw.get(sec)
            if isinstance(section_raw, dict) and section_raw.get(key) == old and cfg.get(sec, {}).get(key) == old:
                cfg[sec][key] = new
    cfg["config_version"] = max(CONFIG_VERSION, ver)


def safe_defaults() -> dict[str, Any]:
    """Defaults, but in monitor mode: used when config.toml cannot be parsed."""
    cfg = copy.deepcopy(DEFAULTS)
    cfg["mode"] = SAFE_MODE
    return cfg


def _is_plain(v: Any) -> bool:
    if isinstance(v, (bool, int, float, str)):
        return True
    return isinstance(v, list) and len(v) <= _MAX_LIST and all(isinstance(x, (bool, int, float, str)) for x in v)


# --------------------------------------------------------------------------- load/save
def load(path: str | None = None) -> dict[str, Any]:
    """Read + validate config. Missing file => defaults. Parse error => ConfigError."""
    return load_checked(path)[0]


def load_checked(path: str | None = None) -> tuple[dict[str, Any], list[str]]:
    """Like load(), also returning the invalid values that were replaced."""
    path = path or paths.config_file()
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS), []
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    if len(data) > MAX_FILE_BYTES:
        raise ConfigError(f"{path} is too large")
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    problems: list[str] = []
    cfg = validate(raw, problems)
    return cfg, problems


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if math.isfinite(v) else "0.0"
    if isinstance(v, list):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    s = str(v)
    out = []
    for c in s:
        if c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def dumps(cfg: dict[str, Any]) -> str:
    """Serialize a config of scalars, lists and one level of tables to TOML."""
    lines = ["# Conductor configuration (written by conductor; comments are not preserved)"]
    for k, v in cfg.items():
        if not isinstance(v, dict):
            lines.append(f"{k} = {_fmt(v)}")
    for k, v in cfg.items():
        if isinstance(v, dict):
            lines.append("")
            lines.append(f"[{k}]")
            lines.extend(f"{kk} = {_fmt(vv)}" for kk, vv in v.items() if not isinstance(vv, dict))
    return "\n".join(lines) + "\n"


def _backup_once(real: str) -> None:
    """Keep the user's hand-written file (comments and all) before our first rewrite."""
    bak = real + ".orig"
    if os.path.lexists(bak):
        return
    try:
        with open(real, "rb") as src:
            data = src.read(MAX_FILE_BYTES + 1)
    except OSError:
        return     # nothing to keep (missing/unreadable)
    if b"written by conductor" in data.split(b"\n", 1)[0]:
        return     # already our own format
    fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def save(cfg: dict[str, Any], path: str | None = None) -> None:
    """Atomically write cfg (0600).

    Writes through a symlink (dotfile managers: stow/chezmoi/yadm) instead of replacing
    it with a regular file, and backs the original up once to <file>.orig, because the
    writer does not preserve comments.
    """
    path = path or paths.config_file()
    real = os.path.realpath(path)
    d = os.path.dirname(real) or "."
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        _backup_once(real)
    except OSError:
        pass   # best effort: never block a safety toggle on the backup
    fd, tmp = tempfile.mkstemp(prefix=".config.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(dumps(cfg))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- mutation
def set_key(cfg: dict[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    """Return a NEW validated config with dotted key ("section.key" or top-level) set.

    Only keys present in DEFAULTS can be set. Raises ConfigError on bad key/value.
    """
    if not isinstance(dotted, str):
        raise ConfigError("key must be a string")
    parts = dotted.split(".")
    new = copy.deepcopy(cfg)
    try:
        if len(parts) == 1 and parts[0] in DEFAULTS and not isinstance(DEFAULTS[parts[0]], dict):
            new[parts[0]] = _validate_value(None, parts[0], value, DEFAULTS[parts[0]])
        elif len(parts) == 2 and isinstance(DEFAULTS.get(parts[0]), dict) and parts[1] in DEFAULTS[parts[0]]:
            sec, key = parts
            new.setdefault(sec, {})[key] = _validate_value(sec, key, value, DEFAULTS[sec][key])
        else:
            raise ConfigError(f"unknown config key: {dotted}")
    except (TypeError, ValueError) as e:
        raise ConfigError(f"invalid value for {dotted}: {e}") from e
    return validate(new)


def get_key(cfg: dict[str, Any], dotted: str) -> Any:
    cur: Any = cfg
    for p in dotted.split("."):
        if not isinstance(cur, dict) or p not in cur:
            raise ConfigError(f"unknown config key: {dotted}")
        cur = cur[p]
    return cur
