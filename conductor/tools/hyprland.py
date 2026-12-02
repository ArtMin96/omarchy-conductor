"""Hyprland IPC adapter: socket2 event listener thread + read-only request socket.

Only query requests are ever sent ('j/activewindow', 'j/clients'); never dispatch.
One daemon thread, reconnects with exponential backoff, clean stop().
Clients are refreshed only on open/close events (and on (re)connect), never per tick.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import socket
import threading
from typing import Any, Callable

log = logging.getLogger("conductor.hyprland")

MAX_REPLY = 4 * 1024 * 1024     # j/clients with many windows stays far below this
MAX_LINE = 64 * 1024            # a single event line longer than this is dropped
_BACKOFF_MIN, _BACKOFF_MAX = 0.5, 30.0
_RECV_TIMEOUT = 5.0             # lets the thread notice stop() even without traffic
_REFRESH_EVENTS = frozenset({"openwindow", "closewindow"})


def socket_dir() -> str | None:
    """Directory holding .socket.sock / .socket2.sock for the current instance."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    base = os.path.join(runtime, "hypr")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if sig and "/" not in sig and sig not in (".", ".."):
        d = os.path.join(base, sig)
        if os.path.exists(os.path.join(d, ".socket2.sock")):
            return d
    found = glob.glob(os.path.join(base, "*", ".socket2.sock"))
    if not found:
        return None
    found.sort(key=_mtime, reverse=True)
    return os.path.dirname(found[0])


def _mtime(path: str) -> float:
    """st_mtime, or 0 when the socket vanished between glob() and stat() (Hyprland restart)."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def request(cmd: str, sock_dir: str | None = None, timeout: float = 2.0) -> bytes | None:
    """Send one read-only request to .socket.sock and return the raw reply."""
    if not cmd.startswith("j/"):
        raise ValueError("only JSON query requests are allowed")
    d = sock_dir or socket_dir()
    if d is None:
        return None
    chunks: list[bytes] = []
    size = 0
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(os.path.join(d, ".socket.sock"))
            s.sendall(cmd.encode())
            while True:
                data = s.recv(65536)
                if not data:
                    break
                size += len(data)
                if size > MAX_REPLY:
                    return None
                chunks.append(data)
    except OSError:
        return None
    return b"".join(chunks)


def request_json(cmd: str, sock_dir: str | None = None) -> Any:
    raw = request(cmd, sock_dir)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


class HyprlandWatcher:
    """Tracks the focused window pid/title and the set of window pids.

    on_change(kind) is invoked from the watcher thread with "focus" or "clients";
    it must be cheap and thread-safe (e.g. set an Event to wake the daemon loop).
    """

    def __init__(self, sock_dir: str | None = None,
                 on_change: Callable[[str], None] | None = None) -> None:
        self._fixed_dir = sock_dir
        self._on_change = on_change
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._focused_pid: int | None = None
        self._focused_title = ""
        self._focused_addr = ""
        self._window_pids: frozenset[int] = frozenset()
        self._window_counts: dict[int, int] = {}     # pid -> mapped windows it owns
        self._focus_serial = 0
        self._clients_ok = False        # last j/clients refresh on this connection succeeded
        self._focus_ok = False          # last j/activewindow refresh on this connection succeeded
        self.connected = False

    # ---- public, thread-safe accessors -------------------------------------------------
    def focused_pid(self) -> int | None:
        with self._lock:
            return self._focused_pid

    def focused_title(self) -> str:
        with self._lock:
            return self._focused_title

    def window_pids(self) -> frozenset[int]:
        with self._lock:
            return self._window_pids

    def window_counts(self) -> dict[int, int]:
        """pid -> number of mapped windows. Ghostty (one process for all windows) and
        other single-instance apps report the same pid for every window."""
        with self._lock:
            return dict(self._window_counts)

    def fresh(self) -> bool:
        """True only while the event stream is connected AND window/focus data was read on it.

        Governing features must not start new demote/squeeze/freeze/cap actions when this
        is False: without current window/focus data every app looks windowless and
        unfocused, including the one the user is typing in.
        """
        t = self._thread
        with self._lock:
            ok = self._clients_ok and self._focus_ok
        return bool(self.connected and ok and t is not None and t.is_alive())

    def focus_serial(self) -> int:
        """Incremented on every focus change; lets callers detect changes cheaply."""
        with self._lock:
            return self._focus_serial

    # ---- lifecycle ----------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="conductor-hyprland", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    # ---- internals ----------------------------------------------------------------------
    def _dir(self) -> str | None:
        return self._fixed_dir or socket_dir()

    def _run(self) -> None:
        backoff = _BACKOFF_MIN
        while not self._stop.is_set():
            try:
                d = self._dir()
                ok = d is not None and self._listen(d)
            except Exception:  # noqa: BLE001 - the listener thread must never die
                log.exception("hyprland listener error; reconnecting")
                ok = False
            backoff = _BACKOFF_MIN if ok else min(backoff * 2, _BACKOFF_MAX)
            self._mark_disconnected()
            self._stop.wait(backoff)

    def _mark_disconnected(self) -> None:
        self.connected = False
        with self._lock:
            self._clients_ok = self._focus_ok = False

    def _listen(self, d: str) -> bool:
        """Consume events until the socket closes. True if a connection was made."""
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError:
            return False
        with sock:
            try:
                sock.settimeout(_RECV_TIMEOUT)
                sock.connect(os.path.join(d, ".socket2.sock"))
            except OSError:
                return False
            self._sock = sock
            self.connected = True
            self._refresh_focus(d)
            self._refresh_clients(d)
            buf = b""
            try:
                while not self._stop.is_set():
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        self._retry_stale(d)
                        continue
                    if not data:
                        break
                    buf += data
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    if len(buf) > MAX_LINE:
                        buf = b""
                    self._handle_lines(d, lines)
            except OSError:
                pass
            finally:
                self._sock = None
        return True

    def _handle_lines(self, d: str, lines: list[bytes]) -> None:
        focus = clients = False
        for raw in lines:
            event, _, payload = raw.decode("utf-8", "replace").partition(">>")
            if event == "activewindowv2":
                focus = True
            elif event in _REFRESH_EVENTS:
                clients = True
            elif event == "windowtitlev2":
                addr, _, title = payload.partition(",")
                with self._lock:
                    if addr and self._focused_addr.endswith(addr):
                        self._focused_title = title[:256]
        if clients:  # one refresh per batch of events, never per tick
            self._refresh_clients(d)
        if focus:
            self._refresh_focus(d)

    def _retry_stale(self, d: str) -> None:
        """A refresh failed earlier on this connection: retry it (at most every recv timeout)."""
        with self._lock:
            clients_ok, focus_ok = self._clients_ok, self._focus_ok
        if not clients_ok:
            self._refresh_clients(d)
        if not focus_ok:
            self._refresh_focus(d)

    def _refresh_focus(self, d: str) -> None:
        raw = request("j/activewindow", d)
        if not raw:          # socket error / no reply: keep the old focus but mark the data stale
            with self._lock:
                self._focus_ok = False
            return
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        pid = title = addr = None
        if isinstance(data, dict):
            p = data.get("pid")
            pid = p if isinstance(p, int) and p > 0 else None
            title = str(data.get("title") or "")[:256]
            addr = str(data.get("address") or "")
        with self._lock:
            self._focus_ok = True     # an empty reply ({} / no window) is valid data
            changed = pid != self._focused_pid
            self._focused_pid = pid
            self._focused_title = title or ""
            self._focused_addr = addr or ""
            if changed:
                self._focus_serial += 1
        if changed:
            self._notify("focus")

    def _refresh_clients(self, d: str) -> None:
        data = request_json("j/clients", d)
        if not isinstance(data, list):
            with self._lock:
                self._clients_ok = False
            return
        counts: dict[int, int] = {}
        for c in data:
            if (isinstance(c, dict) and isinstance(c.get("pid"), int) and c["pid"] > 0
                    and c.get("mapped", True)):
                counts[c["pid"]] = counts.get(c["pid"], 0) + 1
        pids = frozenset(counts)
        with self._lock:
            self._clients_ok = True
            changed = pids != self._window_pids or counts != self._window_counts
            self._window_pids = pids
            self._window_counts = counts
        if changed:
            self._notify("clients")

    def _notify(self, kind: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(kind)
        except Exception:  # a buggy callback must never kill the listener
            log.exception("hyprland on_change callback failed")
