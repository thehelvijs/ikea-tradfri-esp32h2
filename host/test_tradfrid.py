#!/usr/bin/env python3
"""Unit tests for tradfrid.py (stdlib unittest)."""
import http.server
import json
import os
import socket
import tempfile
import threading
import time
import unittest

import tradfrid


class DecoderTests(unittest.TestCase):
    def test_e1810_buttons_and_debounce(self):
        dec = tradfrid.ButtonDecoder(debounce_ms=350)

        # Right arrow short press + router rebroadcast duplicate within 350ms
        kv_right = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x07 manuf=1 group=0xd952 payload=00010d00"
        )
        evt1 = dec.decode(kv_right, now=10.000)
        self.assertIsNotNone(evt1)
        self.assertEqual(evt1["button"], "right")

        evt_dup = dec.decode(kv_right, now=10.120)
        self.assertIsNone(evt_dup)

        evt_again = dec.decode(kv_right, now=10.400)
        self.assertIsNotNone(evt_again)
        self.assertEqual(evt_again["button"], "right")

        # Left arrow short press immediately after right press (different payload)
        kv_left = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x07 manuf=1 group=0xd952 payload=01010d00"
        )
        evt_left = dec.decode(kv_left, now=10.450)
        self.assertIsNotNone(evt_left)
        self.assertEqual(evt_left["button"], "left")

        # Left hold -> release with hold_ms=0x02bc (700 ms, LE = bc02)
        kv_lhold = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x08 manuf=1 group=0xd952 payload=010d00"
        )
        self.assertEqual(dec.decode(kv_lhold, now=11.0)["button"], "left_hold")

        kv_lrel = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x09 manuf=1 group=0xd952 payload=bc02"
        )
        rel = dec.decode(kv_lrel, now=11.7)
        self.assertEqual(rel["button"], "left_release")
        self.assertEqual(rel["hold_ms"], 700)

        # Center power toggle
        kv_pwr = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0006 cmd=0x02 group=0xd952 payload=-"
        )
        self.assertEqual(dec.decode(kv_pwr, now=12.0)["button"], "power")

        # Dim up / down step + hold / release
        kv_up = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0008 cmd=0x06 payload=002b0500")
        self.assertEqual(dec.decode(kv_up, now=13.0)["button"], "bright_up")
        kv_dn = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0008 cmd=0x02 payload=012b0500")
        self.assertEqual(dec.decode(kv_dn, now=13.5)["button"], "bright_down")
        kv_uph = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0008 cmd=0x05 payload=0053")
        self.assertEqual(dec.decode(kv_uph, now=14.0)["button"], "bright_up_hold")
        kv_stop = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0008 cmd=0x07 payload=-")
        self.assertEqual(dec.decode(kv_stop, now=14.6)["button"], "bright_up_release")

        # Unknown falls back to raw
        kv_unk = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0300 cmd=0x0a payload=abcd")
        self.assertEqual(dec.decode(kv_unk, now=15.0)["button"], "raw:0x0300:0x0a:abcd")

    def test_multi_remote_isolation(self):
        dec = tradfrid.ButtonDecoder(debounce_ms=350)
        r1_right = tradfrid.parse_kv(
            "EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x07 manuf=1 group=0xd952 payload=00010d00"
        )
        r2_right = tradfrid.parse_kv(
            "EVT remote id=3 short=0x7a12 ep=1 cluster=0x0005 cmd=0x07 manuf=1 group=0x0002 payload=00010d00"
        )
        # Simultaneous presses on two remotes must NOT debounce each other
        e1 = dec.decode(r1_right, now=20.00)
        e2 = dec.decode(r2_right, now=20.05)
        self.assertEqual((e1["remote_id"], e1["button"]), ("1", "right"))
        self.assertEqual((e2["remote_id"], e2["button"]), ("3", "right"))
        # Rebroadcast of remote 1 is suppressed while remote 2's hold/release tracks independently
        self.assertIsNone(dec.decode(r1_right, now=20.10))
        r1_lhold = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x08 manuf=1 payload=010d00")
        r2_rhold = tradfrid.parse_kv("EVT remote id=3 short=0x7a12 ep=1 cluster=0x0005 cmd=0x08 manuf=1 payload=000d00")
        self.assertEqual(dec.decode(r1_lhold, now=21.0)["button"], "left_hold")
        self.assertEqual(dec.decode(r2_rhold, now=21.1)["button"], "right_hold")
        r1_rel = tradfrid.parse_kv("EVT remote id=1 short=0x3f6f ep=1 cluster=0x0005 cmd=0x09 manuf=1 payload=f401")
        r2_rel = tradfrid.parse_kv("EVT remote id=3 short=0x7a12 ep=1 cluster=0x0005 cmd=0x09 manuf=1 payload=e803")
        self.assertEqual(dec.decode(r1_rel, now=21.5)["button"], "left_release")
        self.assertEqual(dec.decode(r2_rel, now=22.1)["button"], "right_release")


class DaemonIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sock_path = os.path.join(self.tmp.name, "tradfri.sock")
        self.cfg_path = os.path.join(self.tmp.name, "actions.json")
        self.marker = os.path.join(self.tmp.name, "fired.txt")
        self.http_hits = []

        hits = self.http_hits

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                hits.append((self.path, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.http_port = self.httpd.server_address[1]
        self.http_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.http_thread.start()

        cfg = {
            "debounce_ms": 200,
            "actions": {
                "right": f"printf '%s:%s' \"$TRADFRI_BUTTON\" \"$TRADFRI_REMOTE_ID\" > {self.marker}",
                "left": {
                    "http": f"http://127.0.0.1:{self.http_port}/hook",
                    "method": "POST",
                    "body": {"btn": "left"},
                },
            },
        }
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

        self.daemon = tradfrid.TradfriDaemon(
            port_arg=None,
            socket_path=self.sock_path,
            config_path=self.cfg_path,
        )
        self.daemon.start_background(start_serial=False)

    def tearDown(self):
        self.daemon.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _rpc(self, line):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect(self.sock_path)
        s.sendall((line + "\n").encode("utf-8"))
        out = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            out += chunk
        s.close()
        return out.decode("utf-8").strip().splitlines()

    def test_actions_trigger_watch_and_hot_reload(self):
        # 1. List actions
        lines = self._rpc("actions")
        self.assertTrue(any(ln.startswith("ACT right ") for ln in lines))
        self.assertEqual(lines[-1], "OK count=2")

        # 2. Subscribe watcher
        watcher = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        watcher.settimeout(3.0)
        watcher.connect(self.sock_path)
        watcher.sendall(b"watch\n")
        time.sleep(0.05)

        # 3. Trigger right (shell action) + left (HTTP webhook)
        self.assertEqual(self._rpc("trigger right 1"), ["OK triggered=right remote=1"])
        self.assertEqual(self._rpc("trigger left 1"), ["OK triggered=left remote=1"])

        # Wait for background actions
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if os.path.exists(self.marker) and self.http_hits:
                break
            time.sleep(0.05)

        with open(self.marker, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "right:1")
        self.assertEqual(self.http_hits, [("/hook", '{"btn": "left"}')])

        # Watcher should have received both BTN lines
        received = watcher.recv(4096).decode("utf-8")
        watcher.close()
        self.assertIn("BTN button=right remote=1", received)
        self.assertIn("BTN button=left remote=1", received)

        # 4. Hot-reload config without restarting daemon
        time.sleep(0.02)
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({"debounce_ms": 300, "actions": {"power": "true"}}, f)
        self.assertEqual(self._rpc("reload"), ["OK reloaded actions=1"])
        lines2 = self._rpc("actions")
        self.assertEqual(lines2[-1], "OK count=1")


if __name__ == "__main__":
    unittest.main()
