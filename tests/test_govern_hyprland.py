"""HyprlandWatcher against a fake Hyprland (two unix sockets) and, read-only, the real one."""

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from conductor.tools import hyprland


def wait_for(pred, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class FakeHyprland:
    """Serves .socket.sock (requests) and .socket2.sock (events) in a temp dir."""

    def __init__(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="hypr-")
        self.active = {"pid": 111, "title": "Editor", "address": "0xabc"}
        self.clients = [{"pid": 111, "mapped": True}, {"pid": 222, "mapped": True}]
        self.requests: list[str] = []
        self.event_conns: list[socket.socket] = []
        self._stop = threading.Event()
        self.req = self._listen(".socket.sock")
        self.ev = self._listen(".socket2.sock")
        self._threads = [threading.Thread(target=self._serve_req, daemon=True),
                         threading.Thread(target=self._serve_ev, daemon=True)]
        for t in self._threads:
            t.start()

    def _listen(self, name: str) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(os.path.join(self.dir, name))
        s.listen(8)
        s.settimeout(0.1)
        return s

    def _serve_req(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.req.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                cmd = conn.recv(1024).decode()
                self.requests.append(cmd)
                body = {"j/activewindow": self.active, "j/clients": self.clients}.get(cmd, {})
                conn.sendall(json.dumps(body).encode())

    def _serve_ev(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.ev.accept()
            except (socket.timeout, OSError):
                continue
            self.event_conns.append(conn)

    def send(self, *lines: str) -> None:
        data = "".join(line + "\n" for line in lines).encode()
        for c in list(self.event_conns):
            try:
                c.sendall(data)
            except OSError:
                pass

    def drop_event_clients(self) -> None:
        for c in self.event_conns:
            c.close()
        self.event_conns.clear()

    def close(self) -> None:
        self._stop.set()
        self.drop_event_clients()
        for t in self._threads:
            t.join(1)
        self.req.close()
        self.ev.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class TestFakeHyprland(unittest.TestCase):
    def setUp(self) -> None:
        self.hy = FakeHyprland()
        self.changes: list[str] = []
        self.w = hyprland.HyprlandWatcher(sock_dir=self.hy.dir, on_change=self.changes.append)

    def tearDown(self) -> None:
        self.w.stop()
        self.hy.close()

    def test_focus_clients_and_events(self) -> None:
        self.w.start()
        self.assertTrue(wait_for(lambda: self.w.focused_pid() == 111))
        self.assertEqual(self.w.window_pids(), frozenset({111, 222}))
        self.assertEqual(self.w.focused_title(), "Editor")
        n_clients = self.hy.requests.count("j/clients")
        # focus change => only activewindow is requested
        self.hy.active = {"pid": 222, "title": "Browser", "address": "0xdef"}
        self.hy.send("activewindow>>brave,Browser", "activewindowv2>>def")
        self.assertTrue(wait_for(lambda: self.w.focused_pid() == 222))
        self.assertEqual(self.hy.requests.count("j/clients"), n_clients)
        self.assertIn("focus", self.changes)
        # title event updates the focused title without a request
        n_req = len(self.hy.requests)
        self.hy.send("windowtitlev2>>def,New title")
        self.assertTrue(wait_for(lambda: self.w.focused_title() == "New title"))
        self.assertEqual(len(self.hy.requests), n_req)
        # open/close => one clients refresh per batch
        self.hy.clients.append({"pid": 333, "mapped": True})
        self.hy.send("openwindow>>1,2,foot,foot", "closewindow>>9")
        self.assertTrue(wait_for(lambda: 333 in self.w.window_pids()))
        self.assertEqual(self.hy.requests.count("j/clients"), n_clients + 1)
        # garbage / oversized lines are ignored
        self.hy.send("x" * 70000, "\x00\xff>>bad")
        self.hy.send("activewindowv2>>def")
        self.assertTrue(wait_for(lambda: self.w.connected))

    def test_reconnect_and_clean_stop(self) -> None:
        self.w.start()
        self.assertTrue(wait_for(lambda: self.w.connected))
        self.hy.drop_event_clients()
        self.assertTrue(wait_for(lambda: len(self.hy.event_conns) == 1, 5))
        self.hy.active = {"pid": 444, "title": "", "address": ""}
        self.hy.send("activewindowv2>>0")
        self.assertTrue(wait_for(lambda: self.w.focused_pid() == 444))
        t0 = time.monotonic()
        thread = self.w._thread
        self.w.stop()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse(thread.is_alive())

    def test_missing_socket_backoff_then_stop(self) -> None:
        w = hyprland.HyprlandWatcher(sock_dir=os.path.join(self.hy.dir, "nope"))
        w.start()
        time.sleep(0.2)
        self.assertFalse(w.connected)
        t0 = time.monotonic()
        w.stop()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertIsNone(w.focused_pid())

    def test_request_is_query_only(self) -> None:
        with self.assertRaises(ValueError):
            hyprland.request("dispatch exec rm -rf ~", self.hy.dir)
        self.assertEqual(hyprland.request_json("j/activewindow", self.hy.dir)["pid"], 111)


@unittest.skipUnless(hyprland.socket_dir(), "no running Hyprland")
class TestRealHyprlandReadOnly(unittest.TestCase):
    def test_queries_and_watcher(self) -> None:
        clients = hyprland.request_json("j/clients")
        self.assertIsInstance(clients, list)
        active = hyprland.request_json("j/activewindow")
        self.assertIsInstance(active, dict)
        w = hyprland.HyprlandWatcher()
        try:
            w.start()
            self.assertTrue(wait_for(lambda: w.connected, 3))
            pids = {c.get("pid") for c in clients if isinstance(c, dict)}
            self.assertTrue(wait_for(lambda: w.window_pids() and w.window_pids() <= pids | w.window_pids(), 3))
            if active.get("pid"):
                self.assertTrue(wait_for(lambda: w.focused_pid() is not None, 3))
        finally:
            thread = w._thread
            w.stop()
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
