"""Shared serial session, UI, and live verification helpers for pairing wizards."""
import os
import re
import sys
import time

import tradfri

KV_RE = re.compile(r'(\w+)=(?:"([^"]*)"|(\S+))')


def parse_kv(line):
    """Parse key=value or key="quoted value" tokens from a firmware reply/event line."""
    return {m.group(1): (m.group(2) if m.group(2) is not None else m.group(3)) for m in KV_RE.finditer(line)}


def c_green(text):
    return f"\033[32m{text}\033[0m"


def c_red(text):
    return f"\033[31m{text}\033[0m"


def c_yellow(text):
    return f"\033[33m{text}\033[0m"


def c_cyan(text):
    return f"\033[36m{text}\033[0m"


def banner(step, title):
    print(f"\n{c_cyan('=' * 64)}")
    print(c_cyan(f"STEP {step}: {title}"))
    print(c_cyan("=" * 64))


def ask(prompt, default=""):
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        sys.exit(1)
    return ans if ans else default


def ask_yn(prompt, default=True):
    hint = "Y/n" if default else "y/N"
    ans = ask(f"{prompt} ({hint})").lower()
    if not ans:
        return default
    return ans.startswith("y")


def warn_if_daemon_running():
    """Warn if tradfrid.py appears to own the serial port via its Unix socket."""
    sock = tradfri.find_socket()
    if sock:
        print(c_yellow(f"WARNING: tradfrid socket found at {sock}."))
        print(c_yellow("         Stop tradfri.service first so this wizard has exclusive serial access:"))
        print(c_yellow("           systemctl --user stop tradfri.service"))


class H2Session:
    """Exclusive serial connection to the ESP32-H2 Zigbee coordinator."""

    def __init__(self, port=None, verbose=False):
        self.requested_port = port
        self.verbose = verbose
        self.port = None
        self.fd = None
        self.lines = None
        self.connect()

    def connect(self, wait_s=10.0):
        self.close()
        deadline = time.monotonic() + wait_s
        last_err = None
        while time.monotonic() < deadline:
            port = self.requested_port or tradfri.find_port()
            if port:
                try:
                    self.fd = tradfri.open_port(port)
                    self.port = port
                    self.lines = tradfri.Lines(self.fd)
                    self.lines.drain(quiet=0.1, limit=0.5)
                    # Clear any partial line left in the coordinator RX buffer.
                    os.write(self.fd, b"\n")
                    self.lines.drain(quiet=0.15, limit=0.6)
                    return
                except OSError as e:
                    last_err = e
            time.sleep(0.25)
        raise SystemExit(f"{c_red('[FAIL]')} Cannot open ESP32-H2 serial port: {last_err or 'no port found'}")

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
            self.lines = None

    def read_line(self, timeout):
        try:
            line = self.lines.read(timeout)
        except OSError:
            return None
        if line and self.verbose:
            print(f"  [raw] {line}")
        return line

    def cmd(self, text, timeout=5.0, retry_io=True):
        """Send one CLI command and return (ok_bool, reply_line, dev_dicts, evt_lines)."""
        try:
            self.lines.drain(quiet=0.05, limit=0.25)
            os.write(self.fd, (text.strip() + "\n").encode("utf-8"))
        except OSError:
            if not retry_io:
                return False, "ERR serial I/O error", [], []
            self.connect(wait_s=8.0)
            return self.cmd(text, timeout=timeout, retry_io=False)

        devs, evts = [], []
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False, "ERR timeout waiting for response (is tradfri.service or watch running?)", devs, evts
            line = self.read_line(left)
            if line is None:
                continue
            if line.startswith("OK"):
                return True, line, devs, evts
            if line.startswith("ERR"):
                return False, line, devs, evts
            if line.startswith("DEV "):
                devs.append(parse_kv(line))
            elif line.startswith("EVT "):
                evts.append(line)

    def get_status(self):
        ok, reply, _, _ = self.cmd("status")
        if not ok and "unknown command" in reply:
            ok, reply, _, _ = self.cmd("status")
        if not ok:
            return None, reply
        return parse_kv(reply), reply

    def get_devices(self):
        ok, reply, devs, _ = self.cmd("list")
        if not ok:
            return [], reply
        return devs, reply

    def factory_reset(self):
        print(c_yellow("  Sending factory-reset to ESP32-H2 (clears network & saved devices)..."))
        self.cmd("factory-reset", timeout=2.0, retry_io=True)
        self.close()
        time.sleep(2.0)
        self.connect(wait_s=12.0)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            st, _ = self.get_status()
            if st and st.get("formed") == "1":
                return st
            time.sleep(0.5)
        return None


def probe_light(h2, dev_id, short_addr):
    """Check whether a light responds on the Zigbee network (expects EVT state)."""
    ok, reply, _, evts = h2.cmd(f"state {dev_id}")
    if not ok:
        return False, reply
    for line in evts:
        if line.startswith("EVT state ") and f"short={short_addr}" in line:
            return True, line
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        line = h2.read_line(max(0.05, deadline - time.monotonic()))
        if not line:
            continue
        if line.startswith("EVT state ") and f"short={short_addr}" in line:
            return True, line
        if line.startswith("EVT tx-failed ") and f"dst={short_addr}" in line:
            return False, line
    return False, "no response to state query"


def test_light_toggle(h2, dev_id, short_addr):
    """Send off then on and verify EVT ack status=0x00 for both."""
    for action, cmd_id in (("off", "0x00"), ("on", "0x01")):
        ok, reply, _, evts = h2.cmd(f"{action} {dev_id}")
        if not ok:
            print(f"  {c_red('[FAIL]')} {action} {dev_id}: {reply}")
            return False
        acked = False
        failed = None
        for line in evts:
            if line.startswith("EVT ack ") and f"short={short_addr}" in line and "status=0x00" in line:
                acked = True
        deadline = time.monotonic() + 4.0
        while not acked and not failed and time.monotonic() < deadline:
            line = h2.read_line(max(0.05, deadline - time.monotonic()))
            if not line:
                continue
            if line.startswith("EVT ack ") and f"short={short_addr}" in line and f"cmd={cmd_id}" in line:
                if "status=0x00" in line:
                    acked = True
                else:
                    failed = line
            elif line.startswith("EVT tx-failed ") and f"dst={short_addr}" in line:
                failed = line
        if not acked:
            print(f"  {c_red('[FAIL]')} Light {dev_id} did not ACK '{action}' ({failed or 'timeout'})")
            return False
        print(f"  {c_green('[PASS]')} Light {dev_id} ACKed '{action}'")
        if action == "off":
            time.sleep(1.5)
    return True


def wait_for_join(h2, expected_role, timeout=90.0):
    """Open permit-join and wait for a device of expected_role to join, discover, and authorize."""
    ok, reply, _, _ = h2.cmd("permit 180")
    if not ok:
        print(f"  {c_red('[FAIL]')} permit 180 failed: {reply}")
        return None
    print(f"  {c_cyan('[WAIT]')} Joining open (180 s). Waiting for a {expected_role}...")

    joined = {}
    discovered = None
    authorized = False
    updates_without_join = 0
    nlme_errors = 0
    deadline = time.monotonic() + timeout
    settle_deadline = None
    discover_retry_at = None

    while time.monotonic() < deadline:
        now = time.monotonic()
        if settle_deadline is not None and now >= settle_deadline:
            break
        if discover_retry_at is not None and now >= discover_retry_at and joined and not discovered:
            discover_retry_at = None
            os.write(h2.fd, f"discover {joined['id']}\n".encode("utf-8"))
        wait = min(0.5, max(0.05, (settle_deadline or deadline) - now))
        line = h2.read_line(wait)
        if not line:
            continue

        if line.startswith("EVT join "):
            kv = parse_kv(line)
            joined = kv
            discovered = None
            authorized = False
            updates_without_join = 0
            print(f"  {c_green('[OK]')}   Joined: id={kv.get('id')} short={kv.get('short')} ieee={kv.get('ieee')}")
            settle_deadline = time.monotonic() + 18.0
            discover_retry_at = time.monotonic() + 2.5

        elif line.startswith("EVT discovered "):
            kv = parse_kv(line)
            role = kv.get("role")
            model = kv.get("model") or ""
            mfg = kv.get("manufacturer") or ""
            print(f"  {c_green('[OK]')}   Discovered: id={kv.get('id')} role={role} mfg='{mfg}' model='{model}' caps={kv.get('caps')}")
            if role == expected_role:
                discovered = kv
                discover_retry_at = None
                if model:
                    settle_deadline = max(settle_deadline or 0, time.monotonic() + 16.0)
            else:
                print(f"  {c_yellow('[WARN]')} Expected role={expected_role}, got role={role} (continuing to wait)")

        elif "device authorized " in line:
            kv = parse_kv(line)
            target_short = (discovered or joined).get("short")
            if target_short and kv.get("short") == target_short:
                if kv.get("status") == "0x00":
                    authorized = True
                    print(f"  {c_green('[PASS]')} Authorized on network (type={kv.get('type')} status=0x00)")
                    if discovered:
                        settle_deadline = min(settle_deadline or time.monotonic() + 2.0, time.monotonic() + 2.0)
                else:
                    print(f"  {c_red('[FAIL]')} Authorization failed: {line}")
                    return None

        elif line.startswith("EVT leave "):
            kv = parse_kv(line)
            print(f"  {c_yellow('[WARN]')} Device left network ({kv.get('short')}); still listening for rejoin...")
            if joined and kv.get("short") == joined.get("short"):
                joined = {}
                discovered = None
                authorized = False
                settle_deadline = None
                discover_retry_at = None

        elif "device update " in line and not joined:
            updates_without_join += 1
            if updates_without_join == 2:
                print(f"  {c_yellow('[WARN]')} Device associating repeatedly without completing join.")
                print("         Often caused by a stale frame counter — try --factory-reset if it times out.")

        elif "nlme status=" in line:
            nlme_errors += 1
            if nlme_errors <= 2:
                print(f"  {c_yellow('[WARN]')} Stack warning: {line.split('zb_tradfri:', 1)[-1].strip()}")

    if not discovered:
        print(f"  {c_red('[FAIL]')} Timed out waiting for a {expected_role} to join and be discovered.")
        return None
    if not authorized:
        print(f"  {c_yellow('[WARN]')} Device discovered (no explicit auth log seen), continuing to live verification...")
    return discovered


def add_lights_to_group(h2, target, gid_str, expected_shorts=None, timeout=10.0):
    """Add target light(s) (and coordinator) to a Zigbee group and verify EVT group responses."""
    ok, reply, _, evts = h2.cmd(f"group add {target} {gid_str}")
    if not ok:
        print(f"  {c_red('[FAIL]')} group add {target} {gid_str} failed: {reply}")
        return False

    grouped = set()
    want = set(expected_shorts or [])

    def handle(line):
        if line.startswith("EVT group op=add "):
            kv = parse_kv(line)
            st = kv.get("status")
            sh = kv.get("short")
            if st in ("0x00", "0x8a"):
                grouped.add(sh)
                print(f"  {c_green('[PASS]')} Light id={kv.get('id')} ({sh}) joined group {kv.get('gid')} (status={st})")
            else:
                print(f"  {c_red('[FAIL]')} Light id={kv.get('id')} ({sh}) group add failed: status={st}")

    for line in evts:
        handle(line)

    deadline = time.monotonic() + timeout
    while (not want or not want.issubset(grouped)) and time.monotonic() < deadline:
        line = h2.read_line(min(0.4, max(0.05, deadline - time.monotonic())))
        if line:
            handle(line)
        elif not want and grouped:
            break

    if want and not want.issubset(grouped):
        print(f"  {c_red('[FAIL]')} Light(s) did not confirm group add: {sorted(want - grouped)}")
        return False
    return bool(grouped) or not want


def list_light_groups(devs):
    """Return ordered dict {group_hex: [light_dicts]} for all non-zero groups on paired lights."""
    groups = {}
    for d in devs:
        grp = (d.get("group") or "").lower()
        if d.get("role") == "light" and grp and grp != "0x0000":
            groups.setdefault(grp, []).append(d)
    return groups


def next_unused_group_id(devs, start=1):
    """Return the lowest integer group id >= start not currently used by any paired light."""
    used = set()
    for grp in list_light_groups(devs):
        try:
            used.add(int(grp, 16))
        except ValueError:
            pass
    gid = start
    while gid in used:
        gid += 1
    return gid


def bind_remote_to_subset(h2, remote_id, lights, gid):
    """Add selected lights to gid, then bind remote_id to g:gid without touching other lights."""
    gid_hex = f"0x{gid:04x}"
    print(f"  Target group: g:{gid} ({gid_hex}) | Remote: id={remote_id} | Lights: {[d['id'] for d in lights]}")

    # Step A: Add each selected light (and coordinator) to gid
    all_grouped = True
    for light in lights:
        if not add_lights_to_group(h2, light["id"], gid_hex, expected_shorts=[light["short"]]):
            all_grouped = False

    # Step B: Bind remote to g:gid
    print(c_yellow("  IMPORTANT: Tap ANY button on the remote right before hitting Enter,"))
    print(c_yellow("             and tap every ~2 s until binding reports PASS."))
    ask("  Press Enter right after tapping the remote")

    ok, reply, _, evts = h2.cmd(f"bind {remote_id} g:{gid}")
    if not ok:
        print(f"  {c_red('[FAIL]')} bind {remote_id} g:{gid} failed: {reply}")
        return False

    needed_clusters = {"0x0006", "0x0008"}
    bound_clusters = set()

    def handle_line(line):
        if line.startswith("EVT bind "):
            kv = parse_kv(line)
            cl = kv.get("cluster")
            st = kv.get("status")
            att = kv.get("attempt")
            if st == "0x00":
                bound_clusters.add(cl)
                print(f"  {c_green('[PASS]')} Remote bound cluster {cl} -> {kv.get('dst')} (attempt {att})")
            elif st == "0x85":
                print(f"  {c_yellow('[WAIT]')} Remote sleeping on cluster {cl} (attempt {att}/5) — TAP REMOTE BUTTON!")
            else:
                print(f"  {c_red('[FAIL]')} Remote bind cluster {cl} failed: status={st}")

    for line in evts:
        handle_line(line)

    deadline = time.monotonic() + 22.0
    while not needed_clusters.issubset(bound_clusters) and time.monotonic() < deadline:
        line = h2.read_line(min(0.5, max(0.05, deadline - time.monotonic())))
        if line:
            handle_line(line)

    missing_clusters = needed_clusters - bound_clusters
    if missing_clusters:
        print(f"  {c_red('[FAIL]')} Remote did not confirm bind for clusters: {sorted(missing_clusters)}")
        print("         Tap a button on the remote to keep it awake during binding.")
        return False
    return all_grouped


def bind_remote_to_group(h2, remote_id, lights, gid):
    """Backward-compatible wrapper around bind_remote_to_subset."""
    return bind_remote_to_subset(h2, remote_id, lights, gid)
