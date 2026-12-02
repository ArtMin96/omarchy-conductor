"""observe.details and its readers: per-core CPU, memory/zram/oomd, GPU via DRM fdinfo."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path

from conductor.observe import details as detailsmod
from conductor.tools import gpu, oomd, procfs, sysfs

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "details"
PDEV = "0000:00:02.0"


def fdinfo(cid: int, render_ns: int, video_ns: int = 0, pdev: str = PDEV, resident: str = "8 MiB") -> str:
    return (f"pos:\t0\nflags:\t02100002\ndrm-driver:\ti915\ndrm-client-id:\t{cid}\ndrm-pdev:\t{pdev}\n"
            f"drm-resident-system0:\t{resident}\ndrm-engine-render:\t{render_ns} ns\n"
            f"drm-engine-copy:\t0 ns\ndrm-engine-video:\t{video_ns} ns\n")


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FixtureTree(unittest.TestCase):
    """A fake /proc, /sys, cgroup tree and /etc|/run root, wired in through env vars."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conductor-details-"))
        self.proc = self.tmp / "proc"
        self.sys = self.tmp / "sys"
        self.cg = self.tmp / "cgroup"
        self.fs = self.tmp / "fs"
        self._env = {k: os.environ.get(k) for k in
                     ("CONDUCTOR_PROC_ROOT", "CONDUCTOR_SYS_ROOT", "CONDUCTOR_CGROUP_ROOT", "CONDUCTOR_FS_ROOT")}
        os.environ.update({"CONDUCTOR_PROC_ROOT": str(self.proc), "CONDUCTOR_SYS_ROOT": str(self.sys),
                           "CONDUCTOR_CGROUP_ROOT": str(self.cg), "CONDUCTOR_FS_ROOT": str(self.fs)})
        self.write("proc/stat", "cpu  0 0 0 0 0 0 0 0 0 0\ncpu0 100 0 0 900 0 0 0 0 0 0\n"
                                "cpu1 100 0 0 900 0 0 0 0 0 0\nintr 1 2 3\n")
        self.write("proc/loadavg", "1.50 1.00 0.50 3/400 999\n")
        self.write("proc/meminfo", "MemTotal: 16000000 kB\nMemFree: 2000000 kB\nMemAvailable: 8000000 kB\n"
                                   "Buffers: 40 kB\nCached: 6000000 kB\nSwapCached: 100 kB\nShmem: 800000 kB\n"
                                   "SReclaimable: 500000 kB\nSwapTotal: 32000000 kB\nSwapFree: 28000000 kB\n"
                                   "Dirty: 1000 kB\nHugePages_Total: 0\n")
        self.write("proc/swaps", "Filename\tType\tSize\tUsed\tPriority\n"
                                 "/swap/swapfile                          file\t16000000\t0\t0\n"
                                 "/dev/zram0                              partition\t16000000\t4000000\t100\n")
        self.write("proc/pressure/memory", "some avg10=1.50 avg60=0.50 avg300=0.10 total=1\n"
                                           "full avg10=0.75 avg60=0.25 avg300=0.05 total=1\n")
        cpu = "sys/devices/system/cpu"
        for i in range(2):
            self.write(f"{cpu}/cpu{i}/cpufreq/scaling_cur_freq", f"{2000000 + i * 100000}\n")
            self.write(f"{cpu}/cpu{i}/topology/core_id", "0\n")
        self.write(f"{cpu}/cpu0/cpufreq/scaling_driver", "intel_pstate\n")
        self.write(f"{cpu}/cpu0/cpufreq/scaling_governor", "powersave\n")
        self.write(f"{cpu}/cpu0/cpufreq/cpuinfo_max_freq", "4000000\n")
        self.write(f"{cpu}/cpu0/thermal_throttle/package_throttle_count", "100\n")
        self.write(f"{cpu}/cpu0/thermal_throttle/package_throttle_total_time_ms", "1000\n")
        self.write("sys/class/hwmon/hwmon6/name", "coretemp\n")
        self.write("sys/class/hwmon/hwmon6/temp1_label", "Package id 0\n")
        self.write("sys/class/hwmon/hwmon6/temp1_input", "95000\n")
        self.write("sys/class/hwmon/hwmon6/temp2_label", "Core 0\n")
        self.write("sys/class/hwmon/hwmon6/temp2_input", "93000\n")
        self.write("sys/block/zram0/disksize", "16384000000\n")
        self.write("sys/block/zram0/mm_stat", "4000000000 2000000000 2100000000 0 2500000000 1 0 0 0\n")
        self.write("sys/block/zram0/comp_algorithm", "lzo lz4 [zstd] deflate\n")
        card = self.sys / "class/drm/card1"
        dev = self.sys / "devices/pci0000:00" / PDEV
        self.write(f"devices/pci0000:00/{PDEV}/vendor", "0x8086\n", base=self.sys)
        self.write(f"devices/pci0000:00/{PDEV}/device", "0x5917\n", base=self.sys)
        (dev / "driver_dir" / "i915").mkdir(parents=True)
        os.symlink(dev / "driver_dir" / "i915", dev / "driver")
        card.mkdir(parents=True)
        os.symlink(dev, card / "device")
        (self.sys / "class/drm/card1-eDP-1").mkdir()
        for name, val in (("act", 750), ("cur", 700), ("min", 300), ("max", 1150), ("boost", 1150)):
            self.write(f"class/drm/card1/gt_{name}_freq_mhz", f"{val}\n", base=self.sys)
        self.write("class/drm/card1/gt/gt0/rc6_residency_ms", "10000\n", base=self.sys)
        uid = os.getuid()
        self.write(f"cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/memory.pressure",
                   "some avg10=4.00 avg60=1.00 avg300=0.00 total=1\nfull avg10=12.00 avg60=3.00 avg300=0.00 total=1\n")
        self.write("fs/etc/systemd/oomd.conf", "[OOM]\n#DefaultMemoryPressureLimit=60%\n")
        self.write("fs/etc/systemd/oomd.conf.d/10-omarchy.conf",
                   "[OOM]\nDefaultMemoryPressureDurationSec=20s\nDefaultMemoryPressureLimit=50%\n")
        self.write("fs/usr/lib/systemd/user/app.slice.d/10-oomd.conf",
                   "[Slice]\nManagedOOMMemoryPressure=kill\nManagedOOMSwap=kill\n")
        self.write("fs/run/systemd/oom/io.systemd.ManagedOOM", "")
        # Two GPU processes; pid 20 has two fds sharing one client id (dup'd fd).
        self.gpu_proc(10, "Hyprland", {3: fdinfo(5, 0), 4: fdinfo(6, 0)}, other_fds={5: "/dev/null"})
        self.gpu_proc(20, "ghostty", {7: fdinfo(9, 0), 8: fdinfo(9, 0)})
        self.write("proc/30/comm", "bash\n")
        (self.proc / "30/fd").mkdir(parents=True)
        os.symlink("/dev/pts/1", self.proc / "30/fd/0")

    def tearDown(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)
        gpu._pci_cache.clear()

    def write(self, rel: str, text: str, base: Path | None = None) -> None:
        p = (base or self.tmp) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def gpu_proc(self, pid: int, comm: str, fds: dict[int, str], other_fds: dict[int, str] | None = None) -> None:
        self.write(f"proc/{pid}/comm", comm + "\n")
        (self.proc / f"{pid}/fd").mkdir(parents=True, exist_ok=True)
        for fd, info in fds.items():
            os.symlink("/dev/dri/renderD128", self.proc / f"{pid}/fd/{fd}")
            self.write(f"proc/{pid}/fdinfo/{fd}", info)
        for fd, target in (other_fds or {}).items():
            os.symlink(target, self.proc / f"{pid}/fd/{fd}")
            self.write(f"proc/{pid}/fdinfo/{fd}", "pos:\t0\nflags:\t0\n")


class ReaderTest(FixtureTree):
    def test_parse_fdinfo_fixture(self) -> None:
        c = gpu.parse_fdinfo((FIXTURES / "fdinfo_i915.txt").read_bytes())
        self.assertEqual((c.driver, c.client_id, c.pdev), ("i915", 5, PDEV))
        self.assertEqual(c.engines, {"render": 1_000_000_000, "copy": 0, "video": 250_000_000, "video-enhance": 0})
        self.assertEqual(c.resident, 8 * 1024 ** 2 + 512 * 1024)
        self.assertIsNone(gpu.parse_fdinfo(b"pos:\t0\nflags:\t0\n"))
        self.assertIsNone(gpu.parse_fdinfo(b"drm-client-id:\tx\n"))

    def test_capacity_and_garbage_lines(self) -> None:
        c = gpu.parse_fdinfo(b"drm-client-id:\t1\ndrm-engine-capacity-render:\t2\ndrm-engine-render:\t9 ns\n"
                             b"drm-engine-bogus:\tnot-a-number ns\ndrm-cycles-rcs:\t5\n")
        self.assertEqual(c.engines, {"render": 9})
        self.assertEqual(c.capacity, {"render": 2})

    def test_card_sources(self) -> None:
        cards = gpu.list_cards()
        self.assertEqual([Path(c).name for c in cards], ["card1"])
        self.assertEqual(gpu.card_driver(cards[0]), "i915")
        self.assertEqual(gpu.card_pci(cards[0]), ("8086", "5917"))
        self.assertEqual(gpu.card_pdev(cards[0]), PDEV)
        self.assertEqual(gpu.card_freqs(cards[0])["act"], 750)
        self.assertEqual(gpu.card_rc6_ms(cards[0]), 10000)
        self.assertEqual(sorted(gpu.drm_fds(10)), [3, 4])
        self.assertEqual(gpu.drm_fds(30), [])
        self.assertEqual(gpu.drm_fds(99999), [])

    def test_pci_name(self) -> None:
        ids = self.tmp / "pci.ids"
        ids.write_text("# comment\n8086  Intel Corporation\n\t5916  HD Graphics 620\n"
                       "\t5917  Kaby Lake-R GT2 [UHD Graphics 620]\n\t\t103c 837d  sub\n8087  Other\n")
        self.assertEqual(gpu.pci_name("8086", "5917", (str(ids),)), "Intel UHD Graphics 620")
        gpu._pci_cache.clear()
        self.assertEqual(gpu.pci_name("8086", "5916", (str(ids),)), "Intel HD Graphics 620")
        self.assertEqual(gpu.pci_name("dead", "beef", (str(ids),)), "")
        self.assertEqual(gpu.pci_name("8086", "5917", ("/nonexistent",)), "")

    def test_proc_and_sys_readers(self) -> None:
        self.assertEqual(procfs.read_per_cpu_times(), {0: (1000, 900, 0), 1: (1000, 900, 0)})
        self.assertEqual(procfs.read_loadavg_full()["tasks"], 400)
        swaps = procfs.read_swaps()
        self.assertEqual([s["type"] for s in swaps], ["file", "partition"])
        self.assertEqual(swaps[1]["used"], 4_000_000 * 1024)
        self.assertEqual(procfs.read_pressure_full("memory")["full10"], 0.75)
        self.assertEqual(procfs.read_pressure_full("bogus"), {})
        self.assertEqual(procfs.read_meminfo_all()["HugePages_Total"], 0)
        self.assertEqual(sysfs.per_cpu_freq_mhz(), {0: 2000.0, 1: 2100.0})
        self.assertEqual(sysfs.coretemp_cores(), {0: 93.0})
        self.assertEqual(sysfs.cpufreq_policy()["governor"], "powersave")
        z = sysfs.zram_devices()[0]
        self.assertEqual((z["algorithm"], z["orig"], z["compr"]), ("zstd", 4_000_000_000, 2_000_000_000))

    def test_oomd_config(self) -> None:
        conf = oomd.read_config()
        self.assertEqual(conf, {"limit_pct": 50.0, "duration_s": 20.0, "swap_limit_pct": 90.0, "app_slice_kill": True})
        self.assertTrue(oomd.running())
        self.assertEqual(oomd.parse_timespan("1min 30s"), 90.0)
        self.assertEqual(oomd.parse_timespan("500ms"), 0.5)
        self.assertIsNone(oomd.parse_percent("150%"))


class DetailsTest(FixtureTree):
    def setUp(self) -> None:
        super().setUp()
        self.clock = Clock()
        self.d = detailsmod.Details(clock=self.clock)

    def advance(self, s: float = 2.0) -> None:
        self.clock.t += s

    def test_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ValueError):
            self.d.compute("disk")

    def test_cpu_cold_then_warm(self) -> None:
        cold = self.d.compute("cpu", {"top": [{"pid": 1, "label": "cargo", "cpu_pct": 300.0, "rss_mb": 10}] * 9})
        self.assertFalse(cold["warm"])
        self.assertIsNone(cold["cores"][0]["usage"])
        self.assertEqual(len(cold["top"]), detailsmod.TOP_N)
        self.assertEqual(cold["cores"][1]["temp_c"], 93.0)        # SMT sibling shares core 0's sensor
        self.write("proc/stat", "cpu  0\ncpu0 175 0 0 925 0 0 0 0\ncpu1 100 0 0 1000 0 0 0 0\nintr 1\n")
        self.write("sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count", "300\n")
        self.write("sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_total_time_ms", "2000\n")
        self.advance(2.0)
        warm = self.d.compute("cpu")
        self.assertTrue(warm["warm"])
        self.assertEqual([c["usage"] for c in warm["cores"]], [75.0, 0.0])
        self.assertEqual(warm["usage"], 37.5)
        self.assertEqual(warm["throttle_per_s"], 100.0)
        self.assertEqual(warm["throttled_pct"], 50.0)
        self.assertEqual(warm["load"]["load1"], 1.5)

    def test_repeat_asks_share_one_result(self) -> None:
        a = self.d.compute("cpu")
        self.advance(0.1)
        self.assertIs(self.d.compute("cpu"), a)

    def test_memory(self) -> None:
        m = self.d.compute("memory", {"top_mem": [{"pid": 2, "label": "Brave", "rss_mb": 5000}]})
        self.assertEqual(m["used"], (16_000_000 - 8_000_000) * 1024)
        self.assertEqual(m["cached"], (6_000_000 + 500_000) * 1024)
        self.assertEqual(m["zram"][0]["ratio"], 2.0)
        self.assertEqual([s["kind"] for s in m["swaps"]], ["file", "zram"])
        o = m["oomd"]
        self.assertEqual((o["limit_pct"], o["pressure_full10"], o["headroom_pct"]), (50.0, 12.0, 38.0))
        self.assertTrue(o["running"] and o["watched"])
        self.assertEqual(o["swap_used_pct"], 12.5)
        self.assertEqual(m["top"][0]["label"], "Brave")
        json.dumps(m)

    def test_gpu_busy_per_process_and_dedupe(self) -> None:
        names = {10: "Hyprland (compositor)"}
        cold = self.d.compute("gpu", labels=lambda: names)
        self.assertTrue(cold["available"])
        self.assertFalse(cold["warm"])
        self.assertIsNone(cold["busy_pct"])
        self.assertEqual(cold["clients"], 3)          # client 9 is shared by two fds of pid 20
        self.assertIsInstance(cold["name"], str)      # from pci.ids when the host has it
        self.assertEqual(cold["freq"]["act"], 750)
        self.write("proc/10/fdinfo/3", fdinfo(5, 500_000_000))        # 25% over 2 s
        self.write("proc/20/fdinfo/7", fdinfo(9, 800_000_000, 400_000_000))
        self.write("proc/20/fdinfo/8", fdinfo(9, 800_000_000, 400_000_000))
        self.write("sys/class/drm/card1/gt/gt0/rc6_residency_ms", "11000\n")   # 1 s of 2 s idle
        self.advance(2.0)
        warm = self.d.compute("gpu", labels=lambda: names)
        self.assertTrue(warm["warm"])
        engines = {e["name"]: e["busy_pct"] for e in warm["engines"]}
        self.assertEqual(engines["render"], 65.0)
        self.assertEqual(engines["video"], 20.0)
        self.assertEqual(warm["busy_pct"], 65.0)
        self.assertEqual(warm["rc6_pct"], 50.0)
        procs = {p["label"]: p for p in warm["procs"]}
        self.assertEqual(procs["ghostty"]["busy_pct"], 40.0)          # not double-counted
        self.assertEqual(procs["Hyprland (compositor)"]["busy_pct"], 25.0)
        self.assertEqual(procs["Hyprland (compositor)"]["clients"], 2)
        self.assertEqual(warm["procs"][0]["label"], "ghostty")
        self.assertEqual(warm["sources"], {"freq": True, "rc6": True, "fdinfo": True})

    def test_gpu_evicts_gone_clients_and_processes(self) -> None:
        self.d.compute("gpu")
        self.assertEqual(self.d.cache_sizes()["clients"], 3)
        shutil.rmtree(self.proc / "20")
        self.advance(2.0)
        out = self.d.compute("gpu")
        self.assertEqual(out["clients"], 2)
        self.assertEqual(self.d.cache_sizes()["clients"], 2)
        self.assertEqual(self.d.cache_sizes()["drm_pids"], 1)

    def test_gpu_unavailable(self) -> None:
        shutil.rmtree(self.sys / "class/drm")
        out = self.d.compute("gpu")
        self.assertFalse(out["available"])
        self.assertEqual(out["sources"], {"freq": False, "rc6": False, "fdinfo": False})

    def test_unreadable_sources_are_reported(self) -> None:
        os.remove(self.sys / "class/drm/card1/gt/gt0/rc6_residency_ms")
        for f in ("proc/10/fdinfo/3", "proc/10/fdinfo/4", "proc/20/fdinfo/7", "proc/20/fdinfo/8"):
            os.remove(self.tmp / f)
        out = self.d.compute("gpu")
        self.assertEqual(out["sources"], {"freq": True, "rc6": False, "fdinfo": False})
        self.assertIsNone(out["rc6_pct"])
        self.assertEqual(out["procs"], [])

    def test_stale_kinds_forget_their_caches(self) -> None:
        self.d.compute("gpu")
        self.d.compute("cpu")
        self.assertGreater(self.d.cache_sizes()["clients"], 0)
        self.advance(detailsmod.STALE_S + 1)
        self.d.compute("memory")
        self.assertEqual(self.d.cache_sizes(), {"cpus": 0, "drm_pids": 0, "clients": 0, "results": 1})
        self.assertFalse(self.d.compute("cpu")["warm"])

    def test_drm_scan_is_bounded(self) -> None:
        old = detailsmod.MAX_DRM_PIDS
        detailsmod.MAX_DRM_PIDS = 1
        try:
            self.d.compute("gpu")
            self.assertEqual(self.d.cache_sizes()["drm_pids"], 1)
        finally:
            detailsmod.MAX_DRM_PIDS = old


class CommandTest(FixtureTree):
    def test_daemon_command_validates_kind(self) -> None:
        from conductor.core.daemon import Daemon
        fake = types.SimpleNamespace(_details=None, _state={}, ctx=types.SimpleNamespace(last_snapshot=None))
        with self.assertRaises(ValueError):
            Daemon._cmd_details(fake, {"kind": "../etc"})
        out = Daemon._cmd_details(fake, {"kind": "memory"})
        self.assertEqual(out["kind"], "memory")
        self.assertIn("details", Daemon._COMMANDS)

    def test_cli_renders_every_kind(self) -> None:
        from conductor import cli
        d = detailsmod.Details()
        for kind in detailsmod.KINDS:
            text = cli.render_details(d.compute(kind))
            self.assertTrue(text)
        self.assertEqual(cli.render_details({"kind": "gpu", "available": False}), "No DRM GPU found.")
        args = cli.build_parser().parse_args(["details", "gpu", "--json"])
        self.assertEqual((args.kind, args.json), ("gpu", True))


if __name__ == "__main__":
    unittest.main()
