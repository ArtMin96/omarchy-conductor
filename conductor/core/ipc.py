"""Unix-socket IPC: newline-delimited JSON. Server (one selector thread) and client.

Security: socket dir 0700, socket 0600, SO_PEERCRED uid check on every connection
(both directions), 64 KB request limit, JSON only, per-connection deadlines, bounded
connection counts and output buffers (slow subscribers are dropped).

Threading model: the server thread only does socket I/O. Parsed requests are queued
for the daemon's main thread (pop_requests); the daemon answers with reply(),
subscribe() and broadcast(), which are queued back and flushed by the server thread.
All shared queues are bounded deques (append/popleft are atomic).
"""

from __future__ import annotations

import dataclasses
import errno
import json
import logging
import math
import os
import re
import selectors
import socket
import stat
import struct
import threading
import time
from collections import deque
from typing import Any, Callable, Iterator

from conductor import paths

log = logging.getLogger("conductor.ipc")

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 32 * 1024 * 1024
CMD_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31})?$")
_CRED = struct.Struct("3i")
_ACCEPT_PAUSE_S = 1.0       # stop polling the listener this long after EMFILE/ENFILE


class IPCError(Exception):
    """Daemon unreachable or protocol error (client side)."""


def json_default(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, (set, frozenset, tuple, deque)):
        return list(o)
    return str(o)


def encode(obj: Any) -> bytes:
    """Strict JSON: NaN/Infinity (which JS JSON.parse rejects) become null."""
    try:
        text = json.dumps(obj, separators=(",", ":"), default=json_default, allow_nan=False)
    except ValueError:
        text = json.dumps(_finite(json.loads(json.dumps(obj, default=json_default))),
                          separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8") + b"\n"


def _finite(v: Any) -> Any:
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_finite(x) for x in v]
    return v


def peer_uid(sock: socket.socket) -> int | None:
    """uid of the process on the other end (SO_PEERCRED), None if unavailable."""
    try:
        _pid, uid, _gid = _CRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _CRED.size))
        return uid
    except (OSError, struct.error):
        return None


def peer_ok(sock: socket.socket) -> bool:
    return peer_uid(sock) == os.getuid()


def ensure_private_dir(d: str) -> None:
    """Create d as 0700 owned by us; refuse symlinks and foreign owners."""
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"{d} is not a directory owned by us")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)


def parse_request(line: bytes) -> tuple[str, dict[str, Any]]:
    """Validate one request line. Raises ValueError with a client-safe message."""
    if len(line) > MAX_REQUEST:
        raise ValueError("request too large")
    try:
        obj = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("invalid JSON") from None
    if not isinstance(obj, dict):
        raise ValueError("request must be an object")
    cmd = obj.get("cmd")
    args = obj.get("args") or {}
    if not isinstance(cmd, str) or not CMD_RE.match(cmd):
        raise ValueError("invalid cmd")
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    return cmd, args


@dataclasses.dataclass
class Request:
    conn_id: int
    cmd: str
    args: dict[str, Any]


class _Conn:
    __slots__ = ("id", "sock", "inbuf", "outbuf", "state", "deadline")

    def __init__(self, cid: int, sock: socket.socket, deadline: float) -> None:
        self.id = cid
        self.sock = sock
        self.inbuf = bytearray()
        self.outbuf = bytearray()
        self.state = "read"      # read -> wait -> close | sub
        self.deadline = deadline


class IPCServer:
    def __init__(
        self,
        path: str | None = None,
        on_request: Callable[[], None] | None = None,
        *,
        max_clients: int = 32,
        max_subscribers: int = 8,
        read_timeout: float = 5.0,
        reply_timeout: float = 30.0,
        max_outbuf: int = 4 * 1024 * 1024,
    ) -> None:
        self.path = path or paths.socket_path()
        self._on_request = on_request
        self.max_clients = max_clients
        self.max_subscribers = max_subscribers
        self.read_timeout = read_timeout
        self.reply_timeout = reply_timeout
        self.max_outbuf = max_outbuf
        self._requests: deque[Request] = deque(maxlen=256)
        self._outbox: deque[tuple[str, int, bytes]] = deque(maxlen=1024)
        self._conns: dict[int, _Conn] = {}
        self._next_id = 0
        self._sel: selectors.BaseSelector | None = None
        self._listener: socket.socket | None = None
        self._wake_r: socket.socket | None = None
        self._wake_w: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._accept_paused_until = 0.0
        self.n_subscribers = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        ensure_private_dir(os.path.dirname(self.path))
        self._claim_path()
        lst = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            old = os.umask(0o177)
            try:
                lst.bind(self.path)
            finally:
                os.umask(old)
            os.chmod(self.path, 0o600)
            lst.listen(16)
            lst.setblocking(False)
        except OSError:
            lst.close()
            raise
        self._listener = lst
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._sel = selectors.DefaultSelector()
        self._sel.register(lst, selectors.EVENT_READ, "listen")
        self._sel.register(self._wake_r, selectors.EVENT_READ, "wake")
        self._thread = threading.Thread(target=self._run, name="conductor-ipc", daemon=True)
        self._thread.start()

    def _claim_path(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(st.st_mode):
            raise FileExistsError(f"{self.path} exists and is not a socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        probe.settimeout(0.5)
        try:
            probe.connect(self.path)
            raise RuntimeError(f"another daemon is listening on {self.path}")
        except socket.timeout:
            # Something accepted the probe slowly (a live daemon with a full backlog):
            # never unlink a socket that may still be in use.
            raise RuntimeError(f"{self.path} is busy (probe timed out); not replacing it") from None
        except (ConnectionRefusedError, FileNotFoundError):
            os.unlink(self.path)  # stale socket
        finally:
            probe.close()

    def stop(self) -> None:
        self._stopping.set()
        self._wake()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        for c in list(self._conns.values()):
            self._close(c)
        for s in (self._listener, self._wake_r, self._wake_w):
            if s is not None:
                s.close()
        self._listener = self._wake_r = self._wake_w = None
        if self._sel is not None:
            self._sel.close()
            self._sel = None
        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except OSError:
            pass

    # ------------------------------------------------------------------ daemon-side API
    def pop_requests(self) -> list[Request]:
        out: list[Request] = []
        while True:
            try:
                out.append(self._requests.popleft())
            except IndexError:
                return out

    def reply(self, conn_id: int, response: dict[str, Any]) -> None:
        self._post("reply", conn_id, encode(response))

    def subscribe(self, conn_id: int, first_line: bytes | None = None) -> None:
        self._post("sub", conn_id, first_line or b"")

    def broadcast(self, line: bytes) -> None:
        """Send one pre-serialized line to every subscriber."""
        if self.n_subscribers:
            self._post("bcast", -1, line)

    def _post(self, kind: str, cid: int, data: bytes) -> None:
        self._outbox.append((kind, cid, data))
        self._wake()

    def _wake(self) -> None:
        w = self._wake_w
        if w is not None:
            try:
                w.send(b"x")
            except (BlockingIOError, OSError):
                pass  # already pending / shutting down

    # ------------------------------------------------------------------ server thread
    def _run(self) -> None:
        sel = self._sel
        assert sel is not None
        while not self._stopping.is_set():
            try:
                events = sel.select(timeout=1.0)
            except OSError:
                break
            for key, mask in events:
                tag = key.data
                try:
                    if tag == "listen":
                        self._accept()
                    elif tag == "wake":
                        self._drain_wake()
                    elif isinstance(tag, _Conn):
                        if mask & selectors.EVENT_READ:
                            self._on_readable(tag)
                        if mask & selectors.EVENT_WRITE and tag.id in self._conns:
                            self._flush(tag)
                except Exception:  # noqa: BLE001 - one bad client must not kill the IPC thread
                    log.exception("ipc: event handling failed")
                    if isinstance(tag, _Conn) and tag.id in self._conns:
                        try:
                            self._close(tag)
                        except Exception:  # noqa: BLE001
                            pass
            try:
                self._process_outbox()
                self._expire()
                self._resume_listener()
            except Exception:  # noqa: BLE001
                log.exception("ipc: housekeeping failed")

    def _pause_listener(self) -> None:
        if self._sel is None or self._listener is None or self._accept_paused_until:
            return
        try:
            self._sel.unregister(self._listener)
        except (KeyError, ValueError, OSError):
            return
        self._accept_paused_until = time.monotonic() + _ACCEPT_PAUSE_S

    def _resume_listener(self) -> None:
        if not self._accept_paused_until or time.monotonic() < self._accept_paused_until:
            return
        self._accept_paused_until = 0.0
        if self._sel is not None and self._listener is not None:
            try:
                self._sel.register(self._listener, selectors.EVENT_READ, "listen")
            except (KeyError, ValueError, OSError):
                pass

    def _drain_wake(self) -> None:
        try:
            while self._wake_r is not None and self._wake_r.recv(4096):
                pass
        except (BlockingIOError, OSError):
            pass

    def _accept(self) -> None:
        assert self._listener is not None and self._sel is not None
        while True:
            try:
                sock, _ = self._listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError as e:
                if e.errno in (errno.EMFILE, errno.ENFILE):
                    # The listener stays readable while the backlog is full: without
                    # this, select() returns at once and the thread spins at 100 %.
                    log.warning("ipc: out of file descriptors; pausing accept for %.0f s", _ACCEPT_PAUSE_S)
                    self._pause_listener()
                return
            try:
                if not peer_ok(sock):
                    log.warning("ipc: rejected connection from foreign uid %s", peer_uid(sock))
                    sock.close()
                    continue
                if len(self._conns) >= self.max_clients:
                    sock.close()
                    continue
                sock.setblocking(False)
                self._next_id += 1
                c = _Conn(self._next_id, sock, time.monotonic() + self.read_timeout)
                self._sel.register(sock, selectors.EVENT_READ, c)
                self._conns[c.id] = c
            except BaseException:
                sock.close()      # never leak the fd of a half-accepted connection
                raise

    def _on_readable(self, c: _Conn) -> None:
        try:
            data = c.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            self._close(c)
            return
        if c.state != "read":
            return  # ignore anything after the request (subscribers just keep the line open)
        c.inbuf += data
        nl = c.inbuf.find(b"\n")
        if nl < 0:
            if len(c.inbuf) > MAX_REQUEST:
                self._error_and_close(c, "request too large")
            return
        line = bytes(c.inbuf[:nl])
        c.inbuf = bytearray()
        try:
            cmd, args = parse_request(line)
        except ValueError as e:
            self._error_and_close(c, str(e))
            return
        c.state = "wait"
        c.deadline = time.monotonic() + self.reply_timeout
        self._requests.append(Request(c.id, cmd, args))
        if self._on_request is not None:
            try:
                self._on_request()
            except Exception:  # noqa: BLE001
                log.exception("ipc: on_request callback failed")

    def _error_and_close(self, c: _Conn, msg: str) -> None:
        c.outbuf += encode({"ok": False, "data": None, "error": msg})
        c.state = "close"
        self._flush(c)

    def _process_outbox(self) -> None:
        while True:
            try:
                kind, cid, data = self._outbox.popleft()
            except IndexError:
                return
            if kind == "bcast":
                for c in [c for c in self._conns.values() if c.state == "sub"]:
                    self._queue(c, data)
                continue
            c = self._conns.get(cid)
            if c is None or c.state != "wait":
                continue
            if kind == "reply":
                c.state = "close"
                self._queue(c, data)
            elif kind == "sub":
                if self.n_subscribers >= self.max_subscribers:
                    c.state = "close"
                    self._queue(c, encode({"ok": False, "data": None, "error": "too many subscribers"}))
                    continue
                c.state = "sub"
                c.deadline = float("inf")
                self.n_subscribers += 1
                if data:
                    self._queue(c, data)

    def _queue(self, c: _Conn, data: bytes) -> None:
        if len(c.outbuf) + len(data) > self.max_outbuf:
            log.info("ipc: dropping slow client %d", c.id)
            self._close(c)
            return
        c.outbuf += data
        self._flush(c)

    def _flush(self, c: _Conn) -> None:
        while c.outbuf:
            try:
                n = c.sock.send(c.outbuf)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                self._close(c)
                return
            del c.outbuf[:n]
        if not c.outbuf and c.state == "close":
            self._close(c)
            return
        if self._sel is not None and c.id in self._conns:
            want = selectors.EVENT_READ | (selectors.EVENT_WRITE if c.outbuf else 0)
            try:
                self._sel.modify(c.sock, want, c)
            except (KeyError, ValueError, OSError):
                self._close(c)

    def _expire(self) -> None:
        now = time.monotonic()
        for c in [c for c in self._conns.values() if c.deadline < now]:
            self._close(c)

    def _close(self, c: _Conn) -> None:
        if self._conns.pop(c.id, None) is None:
            return
        if c.state == "sub":
            self.n_subscribers -= 1
        if self._sel is not None:
            try:
                self._sel.unregister(c.sock)
            except (KeyError, ValueError):
                pass
        try:
            c.sock.close()
        except OSError:
            pass
        c.inbuf = bytearray()
        c.outbuf = bytearray()

    @property
    def n_connections(self) -> int:
        return len(self._conns)


# ---------------------------------------------------------------------- client
def _connect(path: str | None, timeout: float | None) -> socket.socket:
    path = path or paths.socket_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise IPCError("conductor daemon is not running (no socket)") from None
    except OSError as e:
        raise IPCError(f"cannot access {path}: {e}") from None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise IPCError(f"{path} is not a socket owned by us; refusing")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
    except OSError as e:
        sock.close()
        raise IPCError(f"conductor daemon is not running ({e.strerror or e})") from None
    if not peer_ok(sock):
        sock.close()
        raise IPCError("daemon socket is owned by another user; refusing")
    return sock


def _send(sock: socket.socket, cmd: str, args: dict[str, Any] | None) -> None:
    line = encode({"cmd": cmd, "args": args or {}})
    if len(line) > MAX_REQUEST:
        raise IPCError("request too large")
    sock.sendall(line)


def _lines(sock: socket.socket, limit: int = MAX_RESPONSE) -> Iterator[bytes]:
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return
        buf += chunk
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            yield line
        if len(buf) > limit:
            raise IPCError("response too large")


def request(cmd: str, args: dict[str, Any] | None = None, timeout: float = 3.0, path: str | None = None) -> dict[str, Any]:
    """Send one command; returns {"ok", "data", "error"}. Raises IPCError if unreachable."""
    try:
        with _connect(path, timeout) as sock:
            _send(sock, cmd, args)
            for line in _lines(sock):
                resp = json.loads(line)
                if not isinstance(resp, dict):
                    raise IPCError("malformed response")
                return resp
    except (socket.timeout, TimeoutError):
        raise IPCError("timed out waiting for the daemon") from None
    except (OSError, ValueError) as e:
        raise IPCError(f"IPC failure: {e}") from None
    raise IPCError("daemon closed the connection without answering")


def stream(cmd: str = "subscribe", args: dict[str, Any] | None = None, path: str | None = None,
           timeout: float | None = None) -> Iterator[dict[str, Any]]:
    """Yield each JSON line the daemon pushes until it disconnects."""
    try:
        with _connect(path, timeout) as sock:
            _send(sock, cmd, args)
            for line in _lines(sock):
                obj = json.loads(line)
                if isinstance(obj, dict):
                    yield obj
    except (socket.timeout, TimeoutError):
        raise IPCError("timed out waiting for the daemon") from None
    except (OSError, ValueError) as e:
        raise IPCError(f"IPC failure: {e}") from None
