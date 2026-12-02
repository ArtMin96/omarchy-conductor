"""SQLite history (WAL): system samples, top processes/cgroups per tick, incidents,
actions, exits and dismissed suggestions.

One connection guarded by a lock (the daemon thread writes; IPC threads may read).
Labels, units and cgroup paths are interned in a `strings` table so a tick costs a
few dozen small integer rows. The db holds cmdlines-derived labels => file mode 0600,
directory 0700. Pruning is throttled to once per hour and never VACUUMs.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import asdict
from typing import Any

from conductor import paths
from conductor.model import Action, Incident, Snapshot

SCHEMA_VERSION = "1"
PRUNE_EVERY_S = 3600.0
STRINGS_GC_EVERY_S = 86400.0
RSS_EVERY_TICKS = 10          # top-by-memory rows are stored every Nth tick (memory moves slowly)
MIN_CPU_ROW = 1.0             # % of one core: below this a process is not a "top cpu" row
MIN_CPU_CGROUP_ROW = 2.0      # same for cgroups
MAX_JSON = 64 * 1024
_STR_CACHE_MAX = 4096
_DISMISS_MAX = 1024
F_CPU, F_RSS = 1, 2           # proc_samples.flags

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS strings(id INTEGER PRIMARY KEY, s TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS samples(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, interval REAL, cpu REAL, load1 REAL,
  mem_total INTEGER, mem_avail INTEGER, swap_total INTEGER, swap_used INTEGER,
  psi_cpu REAL, psi_mem REAL, psi_mem_full REAL, psi_io REAL, psi_io_full REAL,
  temp REAL, throttle REAL, freq REAL, power TEXT, focused_pid INTEGER);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS proc_samples(
  sample_id INTEGER NOT NULL, pid INTEGER NOT NULL, label_id INTEGER, unit_id INTEGER,
  cpu10 INTEGER, rss_kb INTEGER, flags INTEGER, PRIMARY KEY(sample_id, pid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS cgroup_samples(
  sample_id INTEGER NOT NULL, path_id INTEGER NOT NULL, cpu10 INTEGER, mem_current INTEGER,
  mem_peak INTEGER, psi_mem REAL, PRIMARY KEY(sample_id, path_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY, kind TEXT, start REAL, "end" REAL, peak REAL, culprit TEXT, details TEXT);
CREATE INDEX IF NOT EXISTS incidents_start ON incidents(start);
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY, ts REAL, module TEXT, target TEXT, file TEXT, old TEXT, new TEXT,
  reason TEXT, label TEXT);
CREATE INDEX IF NOT EXISTS actions_ts ON actions(ts);
CREATE TABLE IF NOT EXISTS exits(id INTEGER PRIMARY KEY, ts REAL, app TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS exits_ts ON exits(ts);
CREATE TABLE IF NOT EXISTS dismissed(id TEXT PRIMARY KEY, until REAL);
"""


def _json(obj: Any) -> str:
    text = json.dumps(obj, default=str, separators=(",", ":"))
    return text if len(text) <= MAX_JSON else json.dumps({"truncated": True})


def _unjson(text: str | None) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _is_unit_cgroup(path: str) -> bool:
    """Scopes/services (incl. docker scopes), not slices, the user manager or container
    payload sub-cgroups (avoids double counting in history)."""
    return path.endswith((".scope", ".service")) and path != paths.user_root_rel()


class History:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or paths.history_db()
        self._lock = threading.Lock()
        self._strings: OrderedDict[str, int] = OrderedDict()
        self._dismissed: dict[str, float] = {}
        self._last_prune = 0.0
        self._last_strings_gc = 0.0
        self._ticks = 0
        self._db: sqlite3.Connection | None = self._open()

    # ------------------------------------------------------------------ setup
    def _open(self) -> sqlite3.Connection:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)  # also tightens a pre-existing file
        finally:
            os.close(fd)
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")   # only effective on a new file
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA cache_size=-1024")           # 1 MiB page cache
            db.execute("PRAGMA journal_size_limit=4194304")
            db.execute("PRAGMA foreign_keys=OFF")
            db.executescript(_SCHEMA)
            db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('schema', ?)", (SCHEMA_VERSION,))
            now = time.time()
            rows = db.execute("SELECT id, until FROM dismissed WHERE until > ? ORDER BY until DESC LIMIT ?",
                              (now, _DISMISS_MAX)).fetchall()
            self._dismissed = {k: u for k, u in rows}
        except sqlite3.Error:
            db.close()
            raise
        for suffix in ("-wal", "-shm"):
            try:
                os.chmod(self.path + suffix, 0o600)
            except OSError:
                pass
        return db

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            self._strings.clear()
            if db is None:
                return
            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            db.close()

    @property
    def closed(self) -> bool:
        return self._db is None

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            raise sqlite3.ProgrammingError("history is closed")
        return self._db

    def _sid(self, db: sqlite3.Connection, s: str) -> int:
        """Interned string id (bounded LRU in front of the strings table)."""
        sid = self._strings.get(s)
        if sid is not None:
            self._strings.move_to_end(s)
            return sid
        db.execute("INSERT OR IGNORE INTO strings(s) VALUES(?)", (s,))
        sid = db.execute("SELECT id FROM strings WHERE s = ?", (s,)).fetchone()[0]
        self._strings[s] = sid
        if len(self._strings) > _STR_CACHE_MAX:
            self._strings.popitem(last=False)
        return sid

    # ------------------------------------------------------------------ writes
    def add_tick(self, snap: Snapshot, top_n: int = 15) -> None:
        """One transaction: system row + top procs (cpu ∪ periodic rss) + top cgroups."""
        top_n = max(1, min(int(top_n), 100))
        with_rss = self._ticks % RSS_EVERY_TICKS == 0
        self._ticks += 1
        s = snap.system
        procs = snap.procs
        chosen: dict[int, list[Any]] = {}
        busy = sorted((p for p in procs if p.cpu_pct >= MIN_CPU_ROW), key=lambda p: p.cpu_pct, reverse=True)
        for p in busy[:top_n]:
            chosen[p.pid] = [p, F_CPU]
        if with_rss:
            for p in sorted(procs, key=lambda p: p.rss_kb, reverse=True)[:top_n]:
                entry = chosen.get(p.pid)
                if entry is None:
                    chosen[p.pid] = [p, F_RSS]
                else:
                    entry[1] |= F_RSS
        units = [c for c in snap.cgroups.values() if _is_unit_cgroup(c.path)]
        cg_rows: dict[str, Any] = {}
        for c in sorted((c for c in units if c.cpu_pct >= MIN_CPU_CGROUP_ROW), key=lambda c: c.cpu_pct, reverse=True)[:top_n]:
            cg_rows[c.path] = c
        if with_rss:
            for c in sorted(units, key=lambda c: c.mem_current, reverse=True)[:top_n]:
                cg_rows[c.path] = c
            for c in units:   # large peaks are kept for the advisor's "peak > 6 GB" rule
                if c.mem_peak >= 2 << 30 and len(cg_rows) < 3 * top_n:
                    cg_rows[c.path] = c
        with self._lock:
            db = self._conn()
            db.execute("BEGIN")
            try:
                cur = db.execute(
                    "INSERT INTO samples(ts, interval, cpu, load1, mem_total, mem_avail, swap_total, swap_used,"
                    " psi_cpu, psi_mem, psi_mem_full, psi_io, psi_io_full, temp, throttle, freq, power, focused_pid)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (snap.ts, round(snap.interval, 3), round(s.cpu_pct, 1), s.load1, s.mem_total, s.mem_available,
                     s.swap_total, s.swap_used, s.psi_cpu_some10, s.psi_mem_some10, s.psi_mem_full10,
                     s.psi_io_some10, s.psi_io_full10, s.temp_c, round(s.throttle_per_s, 2),
                     round(s.freq_mhz), s.power_profile, snap.focused_pid))
                sid = cur.lastrowid
                db.executemany(
                    "INSERT INTO proc_samples(sample_id, pid, label_id, unit_id, cpu10, rss_kb, flags)"
                    " VALUES(?,?,?,?,?,?,?)",
                    [(sid, p.pid, self._sid(db, p.label or p.comm), self._sid(db, p.unit),
                      round(p.cpu_pct * 10), p.rss_kb, flags) for p, flags in chosen.values()])
                db.executemany(
                    "INSERT INTO cgroup_samples(sample_id, path_id, cpu10, mem_current, mem_peak, psi_mem)"
                    " VALUES(?,?,?,?,?,?)",
                    [(sid, self._sid(db, c.path), round(c.cpu_pct * 10), c.mem_current, c.mem_peak,
                      c.psi_mem_some10) for c in cg_rows.values()])
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                self._strings.clear()   # ids inserted in the rolled back tx are gone
                raise

    def add_action(self, action: Action) -> None:
        with self._lock:
            self._conn().execute(
                "INSERT INTO actions(ts, module, target, file, old, new, reason, label) VALUES(?,?,?,?,?,?,?,?)",
                (action.ts, action.module, action.target, action.file, action.old, action.new,
                 action.reason[:500], action.label[:200]))

    def add_incident(self, inc: Incident) -> int:
        with self._lock:
            cur = self._conn().execute(
                'INSERT INTO incidents(kind, start, "end", peak, culprit, details) VALUES(?,?,?,?,?,?)',
                (inc.kind, inc.start, inc.end, inc.peak, inc.culprit[:200], _json(inc.details)))
            inc.id = int(cur.lastrowid)
            return inc.id

    def update_incident(self, inc: Incident) -> None:
        if inc.id is None:
            self.add_incident(inc)
            return
        with self._lock:
            self._conn().execute(
                'UPDATE incidents SET "end"=?, peak=?, culprit=?, details=? WHERE id=?',
                (inc.end, inc.peak, inc.culprit[:200], _json(inc.details), inc.id))

    def close_dangling_incidents(self) -> int:
        """Close incidents left open by a daemon that was killed (SIGKILL/OOM): end = start."""
        with self._lock:
            return self._conn().execute('UPDATE incidents SET "end" = start WHERE "end" IS NULL').rowcount

    def add_exit(self, record: dict) -> None:
        ts = float(record.get("ts") or time.time())
        with self._lock:
            self._conn().execute("INSERT INTO exits(ts, app, data) VALUES(?,?,?)",
                                 (ts, str(record.get("app", ""))[:64], _json(record)))

    # ------------------------------------------------------------------ dismissed
    def dismiss(self, sid: str, hours: float = 24.0) -> bool:
        if not isinstance(sid, str) or not sid or len(sid) > 256:
            return False
        try:
            hours = max(0.0, min(float(hours), 24.0 * 365))
        except (TypeError, ValueError):
            return False
        until = time.time() + hours * 3600.0
        with self._lock:
            self._conn().execute("INSERT OR REPLACE INTO dismissed(id, until) VALUES(?, ?)", (sid, until))
            self._dismissed[sid] = until
            if len(self._dismissed) > _DISMISS_MAX:
                del self._dismissed[min(self._dismissed, key=self._dismissed.__getitem__)]
        return True

    def is_dismissed(self, sid: str) -> bool:
        until = self._dismissed.get(sid)
        return until is not None and until > time.time()

    # ------------------------------------------------------------------ queries
    def _since_id(self, db: sqlite3.Connection, ts: float) -> int:
        row = db.execute("SELECT MIN(id) FROM samples WHERE ts >= ?", (ts,)).fetchone()
        return row[0] if row and row[0] is not None else (1 << 62)

    _TOP_SQL = """
      WITH per AS (
        SELECT p.sample_id AS sid, p.label_id AS lid, SUM(p.cpu10) AS cpu10, SUM(p.rss_kb) AS rss,
               COUNT(*) AS n, MAX(p.flags & 1) AS hot, MIN(p.unit_id) AS uid
        FROM proc_samples p WHERE p.sample_id BETWEEN ? AND ? GROUP BY p.sample_id, p.label_id)
      SELECT st.s, SUM(CASE WHEN per.hot THEN per.cpu10 * s.interval ELSE 0 END) / 1000.0 AS cpu_s,
             SUM(CASE WHEN per.hot THEN s.interval ELSE 0 END) AS secs,
             MAX(per.cpu10) / 10.0, MAX(per.rss), MAX(per.n), MIN(per.uid)
      FROM per JOIN samples s ON s.id = per.sid JOIN strings st ON st.id = per.lid
      GROUP BY per.lid ORDER BY cpu_s DESC, MAX(per.rss) DESC LIMIT ?"""

    def _top(self, db: sqlite3.Connection, lo: int, hi: int, limit: int) -> list[dict]:
        out = []
        units = {}
        for label, cpu_s, secs, max_cpu, max_rss, n, uid in db.execute(self._TOP_SQL, (lo, hi, limit)):
            if uid not in units:
                r = db.execute("SELECT s FROM strings WHERE id = ?", (uid,)).fetchone()
                units[uid] = r[0] if r else ""
            secs = secs or 0.0
            out.append({
                "label": label, "unit": units[uid],
                "avg_cpu": round(cpu_s * 100.0 / secs, 1) if secs else 0.0,
                "max_cpu": max_cpu or 0.0, "max_rss_mb": round((max_rss or 0) / 1024.0, 1),
                "seconds": round(secs, 1), "cpu_seconds": round(cpu_s or 0.0, 1), "procs": n,
            })
        return out

    def top(self, since_s: float | None = None, limit: int = 15, *, since: float | None = None) -> list[dict]:
        """Aggregated by label: avg cpu (while busy), max cpu, max rss, seconds seen busy.

        `since` is accepted as an alias of since_s (the daemon passes it by keyword).
        """
        if since is not None:
            since_s = since
        limit = max(1, min(int(limit or 15), 500))
        with self._lock:
            db = self._conn()
            lo = self._since_id(db, time.time() - float(since_s)) if since_s else 0
            return self._top(db, lo, 1 << 62, limit)

    def at(self, ts: float, window_s: float = 120.0) -> dict:
        """System summary + top labels + top cgroups + events in [ts - w/2, ts + w/2]."""
        window_s = max(2.0, min(float(window_s), 86400.0))
        t0, t1 = float(ts) - window_s / 2, float(ts) + window_s / 2
        with self._lock:
            db = self._conn()
            rows = db.execute(
                "SELECT id, ts, cpu, mem_total - mem_avail, mem_total, swap_used, psi_cpu, psi_mem,"
                " psi_io, temp, throttle, freq, power FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts LIMIT 2000",
                (t0, t1)).fetchall()
            res: dict[str, Any] = {"at": float(ts), "window": window_s, "system": {}, "samples": [],
                                   "top": [], "cgroups": [], "incidents": [], "actions": []}
            if rows:
                lo, hi = rows[0][0], rows[-1][0]
                n = len(rows)
                temps = [r[9] for r in rows if r[9] is not None]
                res["system"] = {
                    "samples": n, "cpu_avg": round(sum(r[2] or 0 for r in rows) / n, 1),
                    "cpu_max": max(r[2] or 0 for r in rows),
                    "mem_used_max": max(r[3] or 0 for r in rows), "mem_total": rows[-1][4],
                    "swap_used_max": max(r[5] or 0 for r in rows),
                    "psi_cpu_max": max(r[6] or 0 for r in rows), "psi_mem_max": max(r[7] or 0 for r in rows),
                    "psi_io_max": max(r[8] or 0 for r in rows),
                    "temp_max": max(temps) if temps else None,
                    "throttle_max": max(r[10] or 0 for r in rows), "power_profile": rows[-1][12],
                }
                step = max(1, n // 120)
                res["samples"] = [{"ts": r[1], "cpu": r[2], "mem_used": r[3], "temp": r[9], "psi_mem": r[7]}
                                  for r in rows[::step]]
                res["top"] = self._top(db, lo, hi, 15)
                res["cgroups"] = [
                    {"path": p, "max_cpu": c / 10.0, "max_mem_mb": round((m or 0) / 1048576, 1),
                     "max_peak_mb": round((pk or 0) / 1048576, 1)}
                    for p, c, m, pk in db.execute(
                        "SELECT st.s, MAX(c.cpu10), MAX(c.mem_current), MAX(c.mem_peak) FROM cgroup_samples c"
                        " JOIN strings st ON st.id = c.path_id WHERE c.sample_id BETWEEN ? AND ?"
                        " GROUP BY c.path_id ORDER BY MAX(c.cpu10) DESC LIMIT 15", (lo, hi))]
            res["incidents"] = self._incidents(db, 'start <= ? AND ("end" IS NULL OR "end" >= ?)', (t1, t0), 50)
            res["actions"] = self._actions(db, t0, t1)
            return res

    def _incidents(self, db: sqlite3.Connection, where: str, args: tuple, limit: int) -> list[dict]:
        rows = db.execute(f'SELECT id, kind, start, "end", peak, culprit, details FROM incidents WHERE {where}'
                          " ORDER BY start DESC LIMIT ?", (*args, limit))
        return [{"id": i, "kind": k, "start": s, "end": e, "peak": p, "culprit": c, "details": _unjson(d)}
                for i, k, s, e, p, c, d in rows]

    def incidents(self, since_s: float | None = 86400.0, limit: int = 200) -> list[dict]:
        since = time.time() - float(since_s) if since_s else 0.0
        with self._lock:
            return self._incidents(self._conn(), '"end" IS NULL OR "end" >= ? OR start >= ?', (since, since),
                                   max(1, min(int(limit), 1000)))

    def _actions(self, db: sqlite3.Connection, t0: float, t1: float, limit: int = 500) -> list[dict]:
        cols = ("ts", "module", "target", "file", "old", "new", "reason", "label")
        rows = db.execute("SELECT ts, module, target, file, old, new, reason, label FROM actions"
                          " WHERE ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT ?", (t0, t1, limit))
        return [dict(zip(cols, r)) for r in rows]

    def actions(self, since_s: float | None = 86400.0) -> list[dict]:
        since = time.time() - float(since_s) if since_s else 0.0
        with self._lock:
            return self._actions(self._conn(), since, float("inf"))

    def exits(self, since_s: float | None = 7 * 86400.0) -> list[dict]:
        since = time.time() - float(since_s) if since_s else 0.0
        with self._lock:
            rows = self._conn().execute("SELECT id, ts, data FROM exits WHERE ts >= ? ORDER BY ts DESC LIMIT 500",
                                        (since,)).fetchall()
        out = []
        for i, ts, data in rows:
            rec = _unjson(data)
            if isinstance(rec, dict):
                rec.setdefault("ts", ts)
                rec["id"] = i
                out.append(rec)
        return out

    def cgroup_peaks(self, since_s: float, min_bytes: int) -> list[dict]:
        """Unit cgroups whose memory.peak reached >= min_bytes in the window (advisor rule 5)."""
        with self._lock:
            db = self._conn()
            lo = self._since_id(db, time.time() - float(since_s))
            rows = db.execute(
                "SELECT st.s, MAX(c.mem_peak), MAX(s.ts) FROM cgroup_samples c JOIN strings st ON st.id = c.path_id"
                " JOIN samples s ON s.id = c.sample_id WHERE c.sample_id >= ? AND c.mem_peak >= ?"
                " GROUP BY c.path_id ORDER BY MAX(c.mem_peak) DESC LIMIT 50", (lo, int(min_bytes))).fetchall()
        return [{"path": p, "peak": pk, "ts": ts} for p, pk, ts in rows]

    def size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return total

    # ------------------------------------------------------------------ retention
    def prune(self, retention_days: float = 7.0, force: bool = False) -> int:
        """Delete data older than retention_days; at most once per hour unless force."""
        now_m = time.monotonic()
        if not force and self._last_prune and now_m - self._last_prune < PRUNE_EVERY_S:
            return 0
        self._last_prune = now_m
        days = max(0.01, min(float(retention_days), 365.0))
        cutoff = time.time() - days * 86400.0
        with self._lock:
            db = self._conn()
            deleted = 0
            db.execute("BEGIN")
            try:
                old = "SELECT id FROM samples WHERE ts < ?"   # by ts: robust to clock jumps
                for sql, args in (
                    (f"DELETE FROM proc_samples WHERE sample_id IN ({old})", (cutoff,)),
                    (f"DELETE FROM cgroup_samples WHERE sample_id IN ({old})", (cutoff,)),
                    ("DELETE FROM samples WHERE ts < ?", (cutoff,)),
                    ('DELETE FROM incidents WHERE "end" IS NOT NULL AND "end" < ?', (cutoff,)),
                    ("DELETE FROM actions WHERE ts < ?", (cutoff,)),
                    ("DELETE FROM exits WHERE ts < ?", (cutoff,)),
                    ("DELETE FROM dismissed WHERE until < ?", (time.time(),)),
                ):
                    deleted += db.execute(sql, args).rowcount
                # The strings GC is a full scan of proc_samples/cgroup_samples: once a day
                # is plenty (orphaned strings only cost a few bytes meanwhile).
                if deleted and (force or not self._last_strings_gc
                                or now_m - self._last_strings_gc >= STRINGS_GC_EVERY_S):
                    self._last_strings_gc = now_m
                    db.execute("DELETE FROM strings WHERE id NOT IN (SELECT label_id FROM proc_samples"
                               " UNION SELECT unit_id FROM proc_samples UNION SELECT path_id FROM cgroup_samples)")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            finally:
                self._strings.clear()
            now = time.time()
            self._dismissed = {k: u for k, u in self._dismissed.items() if u > now}
            if deleted:
                try:
                    db.execute("PRAGMA incremental_vacuum(4096)")
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
            return deleted
