#!/usr/bin/env python3
"""Host CLI for the ikea-tradfri ESP32-H2 Zigbee coordinator (stdlib only).

Usage:
  tradfri.py ping
  tradfri.py on g:1
  tradfri.py level 50% 0 10
  tradfri.py --events permit 180     # also print EVT lines while waiting
  tradfri.py watch                   # stream EVT lines until Ctrl-C

Exit code: 0 on "OK", 1 on "ERR" or timeout, 2 on port problems.
The port is auto-detected; override with --port or TRADFRI_PORT.
"""
import argparse
import glob
import os
import select
import socket
import sys
import termios
import time

def find_socket(explicit=None):
    if explicit:
        return explicit
    env = os.environ.get("TRADFRI_SOCKET")
    if env:
        return env
    candidates = []
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        candidates.append(os.path.join(xdg, "tradfri", "tradfri.sock"))
    candidates.append(f"/run/user/{os.getuid()}/tradfri/tradfri.sock")
    candidates.append("/run/tradfri/tradfri.sock")
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def find_port():
    env = os.environ.get("TRADFRI_PORT")
    if env:
        return env
    candidates = sorted(glob.glob("/dev/serial/by-id/usb-Espressif_USB_JTAG*"))
    candidates += sorted(glob.glob("/dev/ttyACM*"))
    return candidates[0] if candidates else None


def open_port(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    iflag, oflag, cflag, lflag, ispeed, ospeed, cc = attrs
    iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
               | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON | termios.IXOFF)
    oflag &= ~termios.OPOST
    lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
    cflag &= ~(termios.CSIZE | termios.PARENB | termios.HUPCL)
    cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
    cc[termios.VMIN] = 0
    cc[termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, [iflag, oflag, cflag, lflag, termios.B115200, termios.B115200, cc])
    return fd


def read_some(fd):
    try:
        return os.read(fd, 4096)
    except BlockingIOError:
        return b""  # another reader got there first


class Lines:
    """Reads complete lines from a non-blocking fd."""

    def __init__(self, fd):
        self.fd = fd
        self.buf = b""

    def read(self, timeout):
        """Returns the next line (str) or None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                return line.decode("utf-8", "replace").strip("\r")
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.fd], [], [], left)
            if ready:
                chunk = read_some(self.fd)
                if not chunk:
                    time.sleep(0.01)
                self.buf += chunk

    def drain(self, quiet=0.1, limit=1.0):
        """Discards stale output until the line has been quiet for `quiet` seconds."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            ready, _, _ = select.select([self.fd], [], [], quiet)
            if not ready:
                break
            read_some(self.fd)
        self.buf = b""


def run_command(fd, words, timeout, events):
    lines = Lines(fd)
    lines.drain()
    os.write(fd, (" ".join(words) + "\n").encode())
    deadline = time.monotonic() + timeout
    while True:
        line = lines.read(max(0.0, deadline - time.monotonic()))
        if line is None:
            print("ERR timeout waiting for response", file=sys.stderr)
            return 1
        if line.startswith("OK"):
            print(line)
            return 0
        if line.startswith("ERR"):
            print(line)
            return 1
        if line.startswith("DEV"):
            print(line)
        elif line.startswith("EVT"):
            if events:
                print(line)
        elif line and events:
            print(line, file=sys.stderr)  # logs (debug on) or boot noise


def watch(fd):
    lines = Lines(fd)
    try:
        while True:
            line = lines.read(3600)
            if line:
                print(line, flush=True)
    except KeyboardInterrupt:
        return 0


def run_socket(sock_path, words, timeout, events):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout + 2.0)
        sock.connect(sock_path)
    except OSError as e:
        sock.close()
        print(f"ERR cannot connect to {sock_path}: {e}", file=sys.stderr)
        return 2

    try:
        if words == ["watch"]:
            sock.sendall(b"watch\n")
            sock.settimeout(None)
            buf = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    return 0
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", "replace").strip("\r")
                    if text:
                        print(text, flush=True)

        prefix = [f"@timeout={timeout}"]
        if events:
            prefix.append("@events")
        payload = " ".join(prefix + words) + "\n"
        sock.sendall(payload.encode("utf-8"))
        buf = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                print("ERR daemon closed connection", file=sys.stderr)
                return 1
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").strip("\r")
                if line.startswith("OK"):
                    print(line)
                    return 0
                if line.startswith("ERR"):
                    print(line)
                    return 1
                if line.startswith(("DEV", "ACT")):
                    print(line)
                elif line.startswith(("EVT", "BTN")) and events:
                    print(line)
    except KeyboardInterrupt:
        return 0
    except socket.timeout:
        print("ERR timeout waiting for response", file=sys.stderr)
        return 1
    finally:
        sock.close()


def main():
    parser = argparse.ArgumentParser(
        description="Control the ikea-tradfri ESP32-H2 coordinator over USB serial or tradfrid socket.",
        epilog="Commands: ping status list permit on off toggle level ct color identify state discover "
               "group bind bind-group bind-self unbind relay forget debug factory-reset help watch "
               "actions reload trigger",
    )
    parser.add_argument("--port", help="serial device (bypasses daemon socket; default: auto-detect, or $TRADFRI_PORT)")
    parser.add_argument("--socket", help="tradfrid Unix socket (default: $TRADFRI_SOCKET or auto-detect)")
    parser.add_argument("--timeout", type=float, default=5.0, help="seconds to wait for OK/ERR (default 5)")
    parser.add_argument("--events", action="store_true", help="also print EVT lines while waiting")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments, e.g. on g:1")
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 2

    use_direct_port = bool(args.port or os.environ.get("TRADFRI_PORT"))
    sock_path = None if use_direct_port else find_socket(args.socket)
    if sock_path:
        return run_socket(sock_path, args.command, args.timeout, args.events)

    port = args.port or find_port()
    if not port:
        print("ERR no serial port found (use --port)", file=sys.stderr)
        return 2
    try:
        fd = open_port(port)
    except OSError as e:
        print(f"ERR cannot open {port}: {e}", file=sys.stderr)
        return 2
    try:
        if args.command == ["watch"]:
            return watch(fd)
        return run_command(fd, args.command, args.timeout, args.events)
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
