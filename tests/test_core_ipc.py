"""IPC server/client with a real socket in a temp runtime dir."""

from __future__ import annotations

import os
import socket
import stat
import threading
import time
import unittest
from unittest import mock

from conductor import paths
from conductor.core import ipc
from test_core_support import FakeEnv


class EchoDaemon:
    """Minimal main-thread stand-in: answers requests from the server queue."""

    def __init__(self, server: ipc.IPCServer) -> None:
        self.server = server
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        while not self.stop.is_set():
            self.wake.wait(0.05)
            self.wake.clear()
            for req in self.server.pop_requests():
                if req.cmd == "subscribe":
                    self.server.subscribe(req.conn_id, ipc.encode({"n": 0}))
                elif req.cmd == "slow":
                    pass  # never answered: exercises the reply timeout
                else:
                    self.server.reply(req.conn_id, {"ok": True, "data": {"cmd": req.cmd, "args": req.args},
                                                    "error": None})


class IPCTest(unittest.TestCase):
    def setUp(self) -> None:
        self.env = FakeEnv()
        self.daemon: EchoDaemon | None = None
        self.server = ipc.IPCServer(paths.socket_path(), read_timeout=0.5, reply_timeout=0.5, max_subscribers=2)
        self.server._on_request = lambda: self.daemon.wake.set() if self.daemon else None
        self.server.start()
        self.daemon = EchoDaemon(self.server)
        self.daemon.thread.start()

    def tearDown(self) -> None:
        if self.daemon:
            self.daemon.stop.set()
            self.daemon.thread.join(1)
        self.server.stop()
        self.env.cleanup()

    def test_permissions(self) -> None:
        self.assertEqual(stat.S_IMODE(os.stat(paths.runtime_dir()).st_mode), 0o700)
        st = os.lstat(paths.socket_path())
        self.assertTrue(stat.S_ISSOCK(st.st_mode))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)

    def test_request_roundtrip(self) -> None:
        r = ipc.request("status", {"x": 1})
        self.assertEqual(r, {"ok": True, "data": {"cmd": "status", "args": {"x": 1}}, "error": None})
        r = ipc.request("focus_boost.list")
        self.assertTrue(r["ok"])

    def test_malformed_requests_rejected(self) -> None:
        for payload in (b"not json\n", b"[1,2]\n", b'{"cmd": "BAD CMD"}\n', b'{"cmd": "x", "args": 3}\n'):
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(2)
                s.connect(paths.socket_path())
                s.sendall(payload)
                data = s.recv(4096)
            self.assertIn(b'"ok":false', data, payload)

    def test_oversized_request_rejected(self) -> None:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(3)
            s.connect(paths.socket_path())
            try:
                s.sendall(b"x" * (ipc.MAX_REQUEST + 10))
            except (BrokenPipeError, ConnectionResetError):
                pass
            data = s.recv(4096)
        self.assertIn(b"too large", data)
        with self.assertRaises(ipc.IPCError):
            ipc.request("status", {"blob": "y" * ipc.MAX_REQUEST})

    def test_idle_connection_times_out(self) -> None:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(paths.socket_path())
            t0 = time.monotonic()
            self.assertEqual(s.recv(10), b"")
            self.assertLess(time.monotonic() - t0, 3.0)
        with self.assertRaises(ipc.IPCError):
            ipc.request("slow", timeout=3)
        self.assertEqual(self.server.n_connections, 0)

    def test_subscribe_broadcast_and_disconnect(self) -> None:
        it = ipc.stream("subscribe", timeout=3)
        self.assertEqual(next(it), {"n": 0})
        deadline = time.monotonic() + 2
        while self.server.n_subscribers < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.server.broadcast(ipc.encode({"n": 1}))
        self.assertEqual(next(it), {"n": 1})
        it.close()   # client disconnects
        deadline = time.monotonic() + 2
        self.server.broadcast(ipc.encode({"n": 2}))
        while self.server.n_subscribers and time.monotonic() < deadline:
            self.server.broadcast(ipc.encode({"n": 3}))
            time.sleep(0.02)
        self.assertEqual(self.server.n_subscribers, 0)

    def test_subscriber_limit(self) -> None:
        a = ipc.stream(timeout=3)
        b = ipc.stream(timeout=3)
        next(a), next(b)
        c = ipc.stream(timeout=3)
        self.assertEqual(next(c)["error"], "too many subscribers")
        for g in (a, b, c):
            g.close()

    def test_second_server_refused_and_stale_socket_reclaimed(self) -> None:
        other = ipc.IPCServer(paths.socket_path())
        with self.assertRaises(RuntimeError):
            other.start()

    def test_foreign_peer_rejected(self) -> None:
        with mock.patch.object(ipc, "peer_uid", return_value=os.getuid() + 1):
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(2)
                s.connect(paths.socket_path())
                try:
                    s.sendall(b'{"cmd":"status"}\n')
                except OSError:
                    pass
                try:
                    data = s.recv(100)
                except ConnectionResetError:
                    data = b""
            self.assertEqual(data, b"")
            # the client side also refuses a daemon owned by someone else
            with self.assertRaises(ipc.IPCError):
                ipc.request("status")

    def test_peer_uid_reads_so_peercred(self) -> None:
        a, b = socket.socketpair()
        with a, b:
            self.assertEqual(ipc.peer_uid(a), os.getuid())
            self.assertTrue(ipc.peer_ok(a))
        fake = mock.Mock()
        fake.getsockopt.side_effect = OSError("nope")
        self.assertIsNone(ipc.peer_uid(fake))
        self.assertFalse(ipc.peer_ok(fake))

    def test_stop_removes_socket(self) -> None:
        self.server.stop()
        self.assertFalse(os.path.exists(paths.socket_path()))
        with self.assertRaises(ipc.IPCError):
            ipc.request("status")


class StaleSocketTest(unittest.TestCase):
    def test_stale_socket_is_replaced(self) -> None:
        env = FakeEnv()
        try:
            ipc.ensure_private_dir(paths.runtime_dir())
            s = socket.socket(socket.AF_UNIX)
            s.bind(paths.socket_path())
            s.close()   # bound but nobody listening => stale
            srv = ipc.IPCServer(paths.socket_path())
            srv.start()
            srv.stop()
            self.assertFalse(os.path.exists(paths.socket_path()))
        finally:
            env.cleanup()

    def test_parse_request(self) -> None:
        self.assertEqual(ipc.parse_request(b'{"cmd":"mode","args":{"mode":"active"}}'), ("mode", {"mode": "active"}))
        with self.assertRaises(ValueError):
            ipc.parse_request(b'{"cmd":"x;rm -rf"}')


if __name__ == "__main__":
    unittest.main()
