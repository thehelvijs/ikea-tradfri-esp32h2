#!/usr/bin/env python3
"""Zigbee button-event daemon and serial multiplexer for ikea-tradfri (stdlib only).

Owns the ESP32-H2 USB serial port so there is never port contention:
- Decodes IKEA E1810 (and generic Zigbee) EVT remote frames into named buttons
- Debounces router rebroadcast duplicates (e.g. TRADFRI Driver 30W)
- Dispatches configured actions from actions.json (hot-reloaded on change or SIGHUP)
- Serves a local Unix domain socket so tradfri.py can run commands or `watch` concurrently
"""
import argparse
import glob
import json
import os
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.request

def default_socket_path():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "tradfri", "tradfri.sock")


def default_config_path():
    cfg_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(cfg_home, "tradfri", "actions.json")


DEFAULT_SOCKET = default_socket_path()
DEFAULT_CONFIG = default_config_path()


def log(msg):
    print(msg, flush=True)


def find_port(explicit=None):
    if explicit:
        return explicit
    env = os.environ.get("TRADFRI_PORT")
    if env:
        return env
    candidates = sorted(glob.glob("/dev/serial/by-id/usb-Espressif_USB_JTAG*"))
    candidates += sorted(glob.glob("/dev/ttyACM*"))
    return candidates[0] if candidates else None


def open_serial(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    iflag, oflag, cflag, lflag, _ispeed, _ospeed, cc = attrs
    iflag &= ~(
        termios.IGNBRK
        | termios.BRKINT
        | termios.PARMRK
        | termios.ISTRIP
        | termios.INLCR
        | termios.IGNCR
        | termios.ICRNL
        | termios.IXON
        | termios.IXOFF
    )
    oflag &= ~termios.OPOST
    lflag &= ~(
        termios.ECHO
        | termios.ECHONL
        | termios.ICANON
        | termios.ISIG
        | termios.IEXTEN
    )
    cflag &= ~(termios.CSIZE | termios.PARENB | termios.HUPCL)
    cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
    cc[termios.VMIN] = 0
    cc[termios.VTIME] = 0
    termios.tcsetattr(
        fd,
        termios.TCSANOW,
        [iflag, oflag, cflag, lflag, termios.B115200, termios.B115200, cc],
    )
    return fd


def parse_kv(line):
    """Parse `key=value` tokens from an EVT line."""
    kv = {}
    for tok in line.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k] = v
    return kv


class ButtonDecoder:
    """Decodes EVT remote frames into readable button names with debounce."""

    def __init__(self, debounce_ms=350):
        self.debounce_ms = debounce_ms
        self._last_seen = {}
        self._hold_state = {}

    def set_debounce_ms(self, ms):
        self.debounce_ms = max(0, int(ms))

    def decode(self, kv, now=None):
        """Return event dict or None if suppressed by debounce."""
        if now is None:
            now = time.monotonic()

        remote_id = kv.get("id", "?")
        short = kv.get("short", "0x0000").lower()
        cluster = kv.get("cluster", "").lower()
        cmd = kv.get("cmd", "").lower()
        manuf = kv.get("manuf", "0")
        payload = kv.get("payload", "-").lower()

        dedup_key = (short, cluster, cmd, payload)
        prev = self._last_seen.get(dedup_key)
        if prev is not None and (now - prev) * 1000.0 < self.debounce_ms:
            return None
        self._last_seen[dedup_key] = now

        # Prune old dedup entries occasionally
        if len(self._last_seen) > 128:
            cutoff = now - max(5.0, self.debounce_ms / 1000.0 * 4)
            self._last_seen = {k: t for k, t in self._last_seen.items() if t >= cutoff}

        button = None
        hold_ms = None
        state = self._hold_state.setdefault(short, {})

        if cluster == "0x0006":
            if cmd == "0x02":
                button = "power"
            elif cmd == "0x01":
                button = "on"
            elif cmd == "0x00":
                button = "off"
        elif cluster == "0x0008":
            if cmd in ("0x06", "0x02"):
                if payload.startswith("00"):
                    button = "bright_up"
                elif payload.startswith("01"):
                    button = "bright_down"
            elif cmd in ("0x05", "0x01"):
                if payload.startswith("00"):
                    button = "bright_up_hold"
                    state["bright"] = "up"
                elif payload.startswith("01"):
                    button = "bright_down_hold"
                    state["bright"] = "down"
            elif cmd in ("0x07", "0x03"):
                direction = state.pop("bright", None)
                if direction == "up":
                    button = "bright_up_release"
                elif direction == "down":
                    button = "bright_down_release"
                else:
                    button = "bright_release"
        elif cluster == "0x0005":
            if cmd == "0x07":
                if payload.startswith("00"):
                    button = "right"
                elif payload.startswith("01"):
                    button = "left"
            elif cmd == "0x08":
                if payload.startswith("00"):
                    button = "right_hold"
                    state["arrow"] = "right"
                elif payload.startswith("01"):
                    button = "left_hold"
                    state["arrow"] = "left"
            elif cmd == "0x09":
                direction = state.pop("arrow", None)
                if direction == "right":
                    button = "right_release"
                elif direction == "left":
                    button = "left_release"
                else:
                    button = "arrow_release"
                if len(payload) >= 4:
                    try:
                        hold_ms = int(payload[2:4] + payload[0:2], 16)
                    except ValueError:
                        hold_ms = None

        if button is None:
            button = f"raw:{cluster}:{cmd}:{payload}"

        return {
            "button": button,
            "remote_id": remote_id,
            "short": short,
            "ep": kv.get("ep", "1"),
            "cluster": cluster,
            "cmd": cmd,
            "manuf": manuf,
            "group": kv.get("group", ""),
            "payload": payload,
            "hold_ms": hold_ms,
        }


def format_btn_line(evt):
    parts = [
        "BTN",
        f"button={evt['button']}",
        f"remote={evt['remote_id']}",
        f"short={evt['short']}",
    ]
    if evt.get("cluster"):
        parts.append(f"cluster={evt['cluster']}")
    if evt.get("cmd"):
        parts.append(f"cmd={evt['cmd']}")
    if evt.get("payload"):
        parts.append(f"payload={evt['payload']}")
    if evt.get("hold_ms") is not None:
        parts.append(f"hold_ms={evt['hold_ms']}")
    return " ".join(parts)


class ActionConfig:
    """Loads and hot-reloads actions.json."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._mtime_ns = None
        self.debounce_ms = 350
        self.action_timeout_sec = 30.0
        self.actions = {}

    def load(self, force=False):
        with self._lock:
            if not self.path or not os.path.exists(self.path):
                if force:
                    return False, f"config not found: {self.path}"
                return True, "no config"
            try:
                st = os.stat(self.path)
            except OSError as e:
                return False, f"cannot stat {self.path}: {e}"
            if not force and self._mtime_ns == st.st_mtime_ns:
                return True, "unchanged"
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("root JSON value must be an object")
                actions = data.get("actions", {})
                if not isinstance(actions, dict):
                    raise ValueError("'actions' must be an object")
                self.debounce_ms = int(data.get("debounce_ms", 350))
                self.action_timeout_sec = float(data.get("action_timeout_sec", 30.0))
                self.actions = actions
                self._mtime_ns = st.st_mtime_ns
                active = sum(1 for v in actions.values() if v is not None and v != "")
                log(f"CFG loaded {self.path} (active_actions={active}, debounce_ms={self.debounce_ms})")
                return True, f"reloaded actions={active}"
            except Exception as e:
                log(f"ERR failed to load {self.path}: {e}")
                return False, f"invalid config: {e}"

    def match(self, remote_id, button):
        self.load(force=False)
        with self._lock:
            matched = []
            scoped_key = f"{remote_id}:{button}"
            if scoped_key in self.actions:
                spec = self.actions[scoped_key]
                if spec is not None and spec != "":
                    matched.append((scoped_key, spec))
            elif button in self.actions:
                spec = self.actions[button]
                if spec is not None and spec != "":
                    matched.append((button, spec))
            wildcard = self.actions.get("*")
            if wildcard is not None and wildcard != "":
                matched.append(("*", wildcard))
            return matched, self.action_timeout_sec, self.debounce_ms

    def list_active(self):
        self.load(force=False)
        with self._lock:
            out = []
            for k, v in self.actions.items():
                if v is not None and v != "":
                    out.append((k, v))
            return out


class PendingCommand:
    def __init__(self, want_events=False):
        self.want_events = want_events
        self.lines = []
        self.result = None
        self.done = threading.Event()


class TradfriDaemon:
    def __init__(self, port_arg=None, socket_path=DEFAULT_SOCKET, config_path=DEFAULT_CONFIG, socket_mode=0o660):
        self.port_arg = port_arg
        self.socket_path = socket_path
        self.socket_mode = socket_mode
        self.config = ActionConfig(config_path)
        self.decoder = ButtonDecoder(debounce_ms=350)

        self._stop = threading.Event()
        self._serial_lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._fd = None
        self._port_path = None
        self._pending = None

        self._watchers_lock = threading.Lock()
        self._watchers = set()

        self._srv_sock = None

    def _broadcast(self, line):
        data = (line + "\n").encode("utf-8", "replace")
        dead = []
        with self._watchers_lock:
            for conn in list(self._watchers):
                try:
                    conn.sendall(data)
                except OSError:
                    dead.append(conn)
            for conn in dead:
                self._watchers.discard(conn)
                try:
                    conn.close()
                except OSError:
                    pass

    def _flush_initial_serial(self, fd):
        """Drain any stale bytes and clear half-echoed line buffer on the H2."""
        end = time.monotonic() + 0.15
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                break
            try:
                if not os.read(fd, 4096):
                    break
            except BlockingIOError:
                break
        try:
            os.write(fd, b"\nping\n")
        except OSError:
            return
        buf = b""
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                text = raw_line.decode("utf-8", "replace").strip("\r")
                if text == "OK pong":
                    return

    def _close_serial(self):
        with self._serial_lock:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
                self._port_path = None
            if self._pending is not None:
                self._pending.result = "ERR serial port disconnected"
                self._pending.done.set()
                self._pending = None

    def _serial_loop(self):
        warned_missing = False
        while not self._stop.is_set():
            path = find_port(self.port_arg)
            if not path:
                if not warned_missing:
                    log("WARN waiting for ESP32-H2 USB serial port...")
                    warned_missing = True
                self._stop.wait(2.0)
                continue

            try:
                fd = open_serial(path)
            except OSError as e:
                if not warned_missing:
                    log(f"WARN cannot open {path}: {e}; retrying...")
                    warned_missing = True
                self._stop.wait(2.0)
                continue

            warned_missing = False
            self._flush_initial_serial(fd)
            with self._serial_lock:
                self._fd = fd
                self._port_path = path
            log(f"SER connected {path}")

            buf = b""
            try:
                while not self._stop.is_set():
                    r, _, _ = select.select([fd], [], [], 0.5)
                    if not r:
                        continue
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        raise OSError("EOF on serial port")
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.decode("utf-8", "replace").strip("\r")
                        if line:
                            self._handle_serial_line(line)
            except OSError as e:
                log(f"WARN serial disconnected ({path}): {e}")
            finally:
                self._close_serial()
                if not self._stop.is_set():
                    self._stop.wait(2.0)

    def _handle_serial_line(self, line):
        with self._serial_lock:
            pending = self._pending
            if pending is not None:
                if line.startswith("OK") or line.startswith("ERR"):
                    pending.result = line
                    pending.done.set()
                    self._pending = None
                    return
                if line.startswith("DEV"):
                    pending.lines.append(line)
                    return
                if line.startswith("EVT") and pending.want_events:
                    pending.lines.append(line)

        if line.startswith("EVT"):
            log(line)
            self._broadcast(line)
            if line.startswith("EVT remote "):
                self._handle_remote_event(line)
        else:
            log(f"SER {line}")

    def _handle_remote_event(self, raw_line):
        kv = parse_kv(raw_line)
        self.config.load(force=False)
        self.decoder.set_debounce_ms(self.config.debounce_ms)
        evt = self.decoder.decode(kv)
        if evt is None:
            return
        evt["raw"] = raw_line
        self._dispatch_button(evt)

    def trigger_synthetic(self, button, remote_id="1"):
        evt = {
            "button": button,
            "remote_id": str(remote_id),
            "short": "0x0000",
            "ep": "1",
            "cluster": "synthetic",
            "cmd": "trigger",
            "manuf": "0",
            "group": "",
            "payload": "-",
            "hold_ms": None,
            "raw": f"TRIGGER button={button} remote={remote_id}",
        }
        self._dispatch_button(evt)
        return evt

    def _dispatch_button(self, evt):
        btn_line = format_btn_line(evt)
        log(btn_line)
        self._broadcast(btn_line)

        matched, default_timeout, debounce_ms = self.config.match(evt["remote_id"], evt["button"])
        self.decoder.set_debounce_ms(debounce_ms)
        if not matched:
            return

        for key, spec in matched:
            t = threading.Thread(
                target=self._run_action_spec,
                args=(key, spec, evt, default_timeout),
                daemon=True,
            )
            t.start()

    def _build_env(self, evt):
        env = os.environ.copy()
        env["TRADFRI_BUTTON"] = str(evt.get("button", ""))
        env["TRADFRI_REMOTE_ID"] = str(evt.get("remote_id", ""))
        env["TRADFRI_SHORT"] = str(evt.get("short", ""))
        env["TRADFRI_CLUSTER"] = str(evt.get("cluster", ""))
        env["TRADFRI_CMD"] = str(evt.get("cmd", ""))
        env["TRADFRI_PAYLOAD"] = str(evt.get("payload", ""))
        env["TRADFRI_HOLD_MS"] = "" if evt.get("hold_ms") is None else str(evt["hold_ms"])
        env["TRADFRI_RAW"] = str(evt.get("raw", ""))
        env["TRADFRI_SOCKET"] = self.socket_path or ""
        return env

    def _run_action_spec(self, key, spec, evt, default_timeout):
        if spec is None or spec == "":
            return
        if isinstance(spec, str):
            self._run_shell(key, spec, evt, default_timeout)
        elif isinstance(spec, list):
            if spec and all(isinstance(x, str) for x in spec):
                self._run_argv(key, spec, evt, default_timeout)
            else:
                for sub in spec:
                    self._run_action_spec(key, sub, evt, default_timeout)
        elif isinstance(spec, dict):
            if "actions" in spec and isinstance(spec["actions"], list):
                for sub in spec["actions"]:
                    self._run_action_spec(key, sub, evt, default_timeout)
                return
            timeout = float(spec.get("timeout", default_timeout))
            if "cmd" in spec:
                cmd = spec["cmd"]
                cwd = spec.get("cwd")
                if isinstance(cmd, str):
                    self._run_shell(key, cmd, evt, timeout, cwd=cwd)
                elif isinstance(cmd, list):
                    self._run_argv(key, [str(x) for x in cmd], evt, timeout, cwd=cwd)
                else:
                    log(f"ERR action[{key}] invalid cmd: {cmd!r}")
            elif "tradfri" in spec:
                cmdline = str(spec["tradfri"]).strip()
                res, lines = self.send_serial_command(cmdline, timeout=min(timeout, 10.0), want_events=False)
                log(f"ACT [{key}] tradfri '{cmdline}' -> {res}")
                for ln in lines:
                    log(f"ACT [{key}]   {ln}")
            elif "http" in spec:
                self._run_http(key, spec, evt, timeout)
            else:
                log(f"ERR action[{key}] unknown action dict keys: {list(spec.keys())}")
        else:
            log(f"ERR action[{key}] unsupported spec type: {type(spec).__name__}")

    def _run_shell(self, key, cmd, evt, timeout, cwd=None):
        self._exec_subprocess(key, ["/bin/sh", "-c", cmd], cmd, evt, timeout, cwd=cwd)

    def _run_argv(self, key, argv, evt, timeout, cwd=None):
        self._exec_subprocess(key, argv, " ".join(argv), evt, timeout, cwd=cwd)

    def _exec_subprocess(self, key, argv, desc, evt, timeout, cwd=None):
        env = self._build_env(evt)
        log(f"ACT [{key}] run: {desc}")
        try:
            proc = subprocess.run(
                argv,
                env=env,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            if proc.returncode == 0:
                log(f"ACT [{key}] ok (rc=0)" + (f" out={out!r}" if out else ""))
            else:
                log(f"ERR action[{key}] rc={proc.returncode} err={err!r} out={out!r}")
        except subprocess.TimeoutExpired:
            log(f"ERR action[{key}] timed out after {timeout}s")
        except OSError as e:
            log(f"ERR action[{key}] exec failed: {e}")

    def _run_http(self, key, spec, evt, timeout):
        url = str(spec["http"])
        method = str(spec.get("method", "POST" if "body" in spec else "GET")).upper()
        headers = {str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
        body = spec.get("body")
        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
            else:
                data = str(body).encode("utf-8")
        log(f"ACT [{key}] http {method} {url}")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                log(f"ACT [{key}] http status={resp.status}")
        except urllib.error.HTTPError as e:
            log(f"ERR action[{key}] http status={e.code} {e.reason}")
        except Exception as e:
            log(f"ERR action[{key}] http failed: {e}")

    def send_serial_command(self, cmdline, timeout=5.0, want_events=False):
        with self._cmd_lock:
            pending = PendingCommand(want_events=want_events)
            with self._serial_lock:
                fd = self._fd
                if fd is None:
                    return "ERR serial port disconnected", []
                self._pending = pending
                try:
                    os.write(fd, (cmdline + "\n").encode("utf-8"))
                except OSError as e:
                    self._pending = None
                    return f"ERR serial write failed: {e}", []
            if not pending.done.wait(timeout=timeout):
                with self._serial_lock:
                    if self._pending is pending:
                        self._pending = None
                return "ERR timeout waiting for response", pending.lines
            return pending.result or "ERR empty response", pending.lines

    def _handle_client(self, conn):
        try:
            conn.settimeout(10.0)
            buf = b""
            while b"\n" not in buf and len(buf) < 4096:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                buf += chunk
            raw_line = buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
            if not raw_line:
                conn.sendall(b"ERR empty command\n")
                return

            timeout = 5.0
            want_events = False
            parts = raw_line.split()
            while parts and parts[0].startswith("@"):
                flag = parts.pop(0)
                if flag == "@events":
                    want_events = True
                elif flag.startswith("@timeout="):
                    try:
                        timeout = max(0.5, min(120.0, float(flag.split("=", 1)[1])))
                    except ValueError:
                        pass
            if not parts:
                conn.sendall(b"ERR empty command\n")
                return

            cmd = parts[0]
            if cmd == "watch":
                conn.settimeout(None)
                with self._watchers_lock:
                    self._watchers.add(conn)
                try:
                    while not self._stop.is_set():
                        r, _, _ = select.select([conn], [], [], 1.0)
                        if r:
                            if not conn.recv(256):
                                break
                except OSError:
                    pass
                finally:
                    with self._watchers_lock:
                        self._watchers.discard(conn)
                return

            if cmd == "reload":
                ok, msg = self.config.load(force=True)
                self.decoder.set_debounce_ms(self.config.debounce_ms)
                reply = f"OK {msg}\n" if ok else f"ERR {msg}\n"
                conn.sendall(reply.encode("utf-8"))
                return

            if cmd == "actions":
                items = self.config.list_active()
                out = []
                for k, v in items:
                    out.append(f"ACT {k} {json.dumps(v, separators=(',', ':'))}")
                out.append(f"OK count={len(items)}")
                conn.sendall(("\n".join(out) + "\n").encode("utf-8"))
                return

            if cmd == "trigger":
                if len(parts) < 2:
                    conn.sendall(b"ERR usage: trigger <button> [remote_id]\n")
                    return
                button = parts[1]
                remote_id = parts[2] if len(parts) >= 3 else "1"
                self.trigger_synthetic(button, remote_id=remote_id)
                conn.sendall(f"OK triggered={button} remote={remote_id}\n".encode("utf-8"))
                return

            result, extra = self.send_serial_command(" ".join(parts), timeout=timeout, want_events=want_events)
            out_lines = list(extra) + [result]
            conn.sendall(("\n".join(out_lines) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _start_socket(self):
        if not self.socket_path:
            return
        parent = os.path.dirname(self.socket_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.socket_path)
        os.chmod(self.socket_path, self.socket_mode)
        srv.listen(16)
        srv.settimeout(0.5)
        self._srv_sock = srv
        log(f"IPC listening {self.socket_path}")

    def _socket_loop(self):
        while not self._stop.is_set() and self._srv_sock is not None:
            try:
                conn, _ = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def start_background(self, start_serial=True):
        self.config.load(force=True)
        self.decoder.set_debounce_ms(self.config.debounce_ms)
        self._start_socket()
        threads = []
        if start_serial:
            st = threading.Thread(target=self._serial_loop, name="serial", daemon=True)
            st.start()
            threads.append(st)
        if self._srv_sock is not None:
            it = threading.Thread(target=self._socket_loop, name="ipc", daemon=True)
            it.start()
            threads.append(it)
        return threads

    def stop(self):
        self._stop.set()
        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass
            self._srv_sock = None
        if self.socket_path:
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass
        with self._watchers_lock:
            for conn in list(self._watchers):
                try:
                    conn.close()
                except OSError:
                    pass
            self._watchers.clear()
        self._close_serial()

    def run_forever(self):
        def _handle_stop(signum, _frame):
            log(f"SYS signal {signum}, shutting down")
            self._stop.set()

        def _handle_hup(_signum, _frame):
            self.config.load(force=True)
            self.decoder.set_debounce_ms(self.config.debounce_ms)

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGHUP, _handle_hup)

        threads = self.start_background(start_serial=True)
        try:
            while not self._stop.is_set():
                self._stop.wait(0.5)
        finally:
            self.stop()
            for t in threads:
                t.join(timeout=2.0)


def main():
    parser = argparse.ArgumentParser(description="IKEA TRÅDFRI ESP32-H2 button-event daemon")
    parser.add_argument("--port", help="serial device (default: auto-detect or $TRADFRI_PORT)")
    parser.add_argument(
        "--socket",
        default=os.environ.get("TRADFRI_SOCKET", DEFAULT_SOCKET),
        help=f"Unix socket path (default: {DEFAULT_SOCKET})",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("TRADFRI_CONFIG", DEFAULT_CONFIG),
        help=f"JSON actions config path (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--socket-mode",
        default="0660",
        help="octal permissions for Unix socket (default: 0660)",
    )
    args = parser.parse_args()
    daemon = TradfriDaemon(
        port_arg=args.port,
        socket_path=args.socket,
        config_path=args.config,
        socket_mode=int(args.socket_mode, 8),
    )
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
