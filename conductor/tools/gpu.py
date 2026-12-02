"""DRM GPU readers (read-only, unprivileged, on demand).

Sources, all readable by the desktop user without privileges:
- /sys/class/drm/cardN/gt_{act,cur,min,max,boost,RP0,RPn}_freq_mhz   (i915 GT clocks)
- /sys/class/drm/cardN/gt/gt0/rc6_residency_ms (or power/rc6_residency_ms): time the
  GPU spent in its RC6 sleep state, a monotonic counter -> idle share over a delta
- /proc/<pid>/fdinfo/<fd> of DRM file descriptors (kernel "drm fdinfo" format):
  drm-engine-<name>: <ns> busy-time counters per client -> per-process busy share.
  Only processes of the same user are readable; others simply do not show up.

Used only by observe.details (the panel's GPU view and 'conductor details gpu');
nothing here runs on the per-tick path.
"""

from __future__ import annotations

import os
import re
from typing import NamedTuple

from conductor import paths
from conductor.tools.procfs import read_bytes

CARD_RE = re.compile(r"^card\d+$")
FREQ_FILES = (("act", "gt_act_freq_mhz"), ("cur", "gt_cur_freq_mhz"), ("min", "gt_min_freq_mhz"),
              ("max", "gt_max_freq_mhz"), ("boost", "gt_boost_freq_mhz"),
              ("rp0", "gt_RP0_freq_mhz"), ("rpn", "gt_RPn_freq_mhz"))
PCI_IDS = ("/usr/share/hwdata/pci.ids", "/usr/share/misc/pci.ids")
MAX_FDS_PER_PID = 8192
MAX_ENGINES = 16
_UNITS = {"": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}
_pci_cache: dict[tuple[str, str], str] = {}


class DrmClient(NamedTuple):
    """One parsed DRM fdinfo: a GPU client (several fds may share one client id)."""
    driver: str
    client_id: int
    pdev: str
    engines: dict[str, int]       # busy ns per engine class
    capacity: dict[str, int]      # engine instances per class (default 1)
    resident: int                 # bytes of GPU memory resident, all regions


def _int(path: str) -> int | None:
    data = read_bytes(path, 64)
    if not data:
        return None
    try:
        return int(data.strip(), 0)
    except ValueError:
        return None


def list_cards() -> list[str]:
    """Absolute cardN directories under /sys/class/drm (connectors excluded)."""
    base = f"{paths.sys_root()}/class/drm"
    try:
        names = sorted(n for n in os.listdir(base) if CARD_RE.match(n))
    except OSError:
        return []
    return [f"{base}/{n}" for n in names[:16]]


def card_driver(card: str) -> str:
    try:
        return os.path.basename(os.readlink(f"{card}/device/driver"))
    except OSError:
        return ""


def card_pci(card: str) -> tuple[str, str]:
    """('8086', '5917') from device/vendor and device/device, '' when absent."""
    out = []
    for name in ("vendor", "device"):
        v = _int(f"{card}/device/{name}")
        out.append(f"{v:04x}" if v is not None else "")
    return out[0], out[1]


def card_pdev(card: str) -> str:
    """PCI slot of the card ('0000:00:02.0'), the drm-pdev of its clients."""
    try:
        return os.path.basename(os.path.realpath(f"{card}/device"))
    except OSError:
        return ""


def card_freqs(card: str) -> dict[str, int]:
    """The GT clock files that exist, in MHz (i915 layout)."""
    out: dict[str, int] = {}
    for key, name in FREQ_FILES:
        v = _int(f"{card}/{name}")
        if v is not None:
            out[key] = v
    return out


def card_rc6_ms(card: str) -> int | None:
    """Total ms the GPU spent in RC6 (monotonic), None if not exposed."""
    for rel in ("gt/gt0/rc6_residency_ms", "power/rc6_residency_ms"):
        v = _int(f"{card}/{rel}")
        if v is not None:
            return v
    return None


def pci_name(vendor: str, device: str, ids_paths: tuple[str, ...] = PCI_IDS) -> str:
    """'Intel UHD Graphics 620' from pci.ids (cached; '' when unknown)."""
    key = (vendor.lower(), device.lower())
    if not vendor or not device:
        return ""
    if key in _pci_cache:
        return _pci_cache[key]
    name = ""
    for path in ids_paths:
        try:
            name = _scan_pci_ids(path, *key)
        except OSError:
            continue
        break
    if len(_pci_cache) < 32:
        _pci_cache[key] = name
    return name


def _scan_pci_ids(path: str, vendor: str, device: str) -> str:
    vname = ""
    in_vendor = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line or line[0] == "#":
                continue
            if line[0] != "\t":
                if in_vendor:
                    break
                if line[:4].lower() == vendor:
                    in_vendor = True
                    vname = line[4:].strip()
                continue
            if in_vendor and line[1] != "\t" and line[1:5].lower() == device:
                dname = line[5:].strip()
                m = re.search(r"\[([^\]]+)\]", dname)
                short = vname.split()[0] if vname else ""
                return f"{short} {m.group(1) if m else dname}".strip()
    return ""


def drm_fds(pid: int) -> list[int]:
    """fd numbers of pid that point at /dev/dri/* (empty when not permitted)."""
    d = f"{paths.proc_root()}/{pid}/fd"
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out: list[int] = []
    for n in names[:MAX_FDS_PER_PID]:
        try:
            if os.readlink(f"{d}/{n}").startswith("/dev/dri/"):
                out.append(int(n))
        except (OSError, ValueError):
            continue
    return out


def read_fdinfo(pid: int, fd: int) -> bytes | None:
    return read_bytes(f"{paths.proc_root()}/{pid}/fdinfo/{fd}", 8192)


def parse_fdinfo(data: bytes | None) -> DrmClient | None:
    """Parse DRM fdinfo; None unless it carries drm-client-id."""
    if not data or b"drm-client-id" not in data:
        return None
    driver = pdev = ""
    cid: int | None = None
    engines: dict[str, int] = {}
    capacity: dict[str, int] = {}
    resident = 0
    for raw in data.split(b"\n"):
        key, sep, val = raw.partition(b":")
        if not sep or not key.startswith(b"drm-"):
            continue
        k = key.decode("ascii", "replace")
        v = val.strip().decode("ascii", "replace")
        try:
            if k == "drm-driver":
                driver = v[:32]
            elif k == "drm-client-id":
                cid = int(v)
            elif k == "drm-pdev":
                pdev = v[:32]
            elif k.startswith("drm-engine-capacity-"):
                capacity[k[20:][:32]] = max(1, int(v))
            elif k.startswith("drm-engine-"):
                num, _, unit = v.partition(" ")
                if unit.strip() == "ns" and len(engines) < MAX_ENGINES:
                    engines[k[11:][:32]] = int(num)
            elif k.startswith("drm-resident-"):
                num, _, unit = v.partition(" ")
                resident += int(num) * _UNITS.get(unit.strip(), 1)
        except ValueError:
            continue
    if cid is None:
        return None
    return DrmClient(driver, cid, pdev, engines, capacity, resident)
