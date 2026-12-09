#!/usr/bin/env python3
"""Interactive pairing, diagnostic & binding wizard for IKEA TRÅDFRI remotes (E1810/E1524/etc.).

Leaves already-paired lights untouched. Reads the remote's firmware version (SWBuildID
0x4000) and ZDO binding table (Mgmt_Bind_req), then picks the right binding strategy for
that firmware generation:
  - Legacy E1810 (fw < 2.3.014, e.g. 1.2.223): adds lights + coordinator to the remote's
    built-in broadcast group shown on cluster 0x0000 (e.g. g:0xd952).
  - E1810 fw 2.3.014-2.3.074 & 24.4.5+: exclusive group bind (`bind-group`).
  - E1810 fw 2.3.075-2.3.080: exclusive unicast bind to light (`bind <remote> <light>`).
  - Fallback: coordinator bind + software relay (`bind-self` + `relay on all`).

Usage:
  python3 host/pair_remote.py [--port /dev/ttyACM0] [--group 1] [--verbose]
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pair_common import (  # noqa: E402
    H2Session,
    add_lights_to_group,
    ask,
    ask_yn,
    banner,
    bind_remote_to_group,
    c_cyan,
    c_green,
    c_red,
    c_yellow,
    parse_kv,
    probe_light,
    test_light_toggle,
    wait_for_join,
    warn_if_daemon_running,
)


def read_swver_and_bindings(h2, remote_id, remote_short):
    """Query SWBuildID and ZDO Mgmt_Bind table from a sleeping remote."""
    print(c_yellow("  Tap ANY button on the remote right before hitting Enter,"))
    print(c_yellow("  and tap every ~2 s until the binding table read completes."))
    ask("  Press Enter right after tapping the remote")

    swver = None
    bindings = []

    h2.cmd(f"swver {remote_id}")
    ok, reply, _, evts = h2.cmd(f"bindings {remote_id}")
    if not ok:
        print(f"  {c_red('[FAIL]')} bindings command failed: {reply}")
        return swver, bindings

    done = False

    def handle(line):
        nonlocal swver, done
        if line.startswith("EVT swver ") and f"short={remote_short}" in line:
            kv = parse_kv(line)
            if "sw" in kv:
                swver = kv["sw"]
                print(f"  {c_green('[INFO]')} Remote firmware SWBuildID = {c_cyan(swver)}")
            else:
                print(f"  {c_yellow('[INFO]')} SWBuildID read status={kv.get('status')}")
        elif line.startswith("EVT binding ") and f"short={remote_short}" in line:
            kv = parse_kv(line)
            bindings.append(kv)
            print(
                f"  {c_cyan('[BIND]')} #{kv.get('index')}/{kv.get('total')} ep={kv.get('src_ep')} "
                f"cluster={kv.get('cluster')} mode={kv.get('mode')} dst={kv.get('dst')}"
            )
        elif line.startswith("EVT bindings-retry ") and f"short={remote_short}" in line:
            kv = parse_kv(line)
            print(f"  {c_yellow('[WAIT]')} Remote sleeping (attempt {kv.get('attempt')}/5) — TAP REMOTE BUTTON!")
        elif line.startswith("EVT bindings-done ") and f"short={remote_short}" in line:
            kv = parse_kv(line)
            st = kv.get("status")
            if st == "0x00":
                print(f"  {c_green('[PASS]')} Binding table read complete (total={kv.get('total')})")
            else:
                print(f"  {c_yellow('[WARN]')} Binding table read status={st}")
            done = True

    for line in evts:
        handle(line)

    deadline = time.monotonic() + 22.0
    while not done and time.monotonic() < deadline:
        line = h2.read_line(0.4)
        if line:
            handle(line)
    extra = time.monotonic() + 2.0
    while swver is None and time.monotonic() < extra:
        line = h2.read_line(0.3)
        if line:
            handle(line)
    return swver, bindings


def wait_bind_results(h2, op_name, remote_short, expected_count=2, timeout=20.0):
    ok_clusters = set()
    deadline = time.monotonic() + timeout
    while len(ok_clusters) < expected_count and time.monotonic() < deadline:
        line = h2.read_line(0.4)
        if not line:
            continue
        if line.startswith(f"EVT {op_name} ") and f"short={remote_short}" in line:
            kv = parse_kv(line)
            st = kv.get("status")
            cl = kv.get("cluster")
            if st == "0x00":
                ok_clusters.add(cl)
                print(f"  {c_green('[PASS]')} {op_name} cluster={cl} dst={kv.get('dst')} OK")
            elif st == "0x85":
                print(f"  {c_yellow('[WAIT]')} Remote sleeping on {cl} (attempt {kv.get('attempt')}/5) — TAP REMOTE BUTTON!")
            elif st == "0x88":
                ok_clusters.add(cl)
                print(f"  {c_yellow('[OK]')}   {op_name} cluster={cl} dst={kv.get('dst')} already absent (0x88)")
            else:
                print(f"  {c_yellow('[INFO]')} {op_name} cluster={cl} dst={kv.get('dst')} status={st}")
    return len(ok_clusters) > 0


def find_legacy_default_group(swver, bindings):
    """Detect legacy E1810 (fw < 2.3.014) default broadcast group on cluster 0x0000."""
    for b in bindings:
        dst = b.get("dst", "")
        if b.get("cluster") == "0x0000" and dst.startswith("g:"):
            return dst[2:]
    if swver and swver.startswith("1."):
        for b in bindings:
            dst = b.get("dst", "")
            if dst.startswith("g:"):
                return dst[2:]
    return None


def clear_bindings(h2, remote_id, remote_short, coord_ieee, lights, bindings):
    """Unbind every distinct destination found in the binding table."""
    targets = []
    seen = set()

    def add_target(t):
        if t not in seen:
            seen.add(t)
            targets.append(t)

    for b in bindings:
        dst = b.get("dst", "")
        if dst.startswith("g:"):
            add_target(dst)
        elif dst.startswith(coord_ieee):
            add_target("self")
        else:
            for light in lights:
                if dst.startswith(light.get("ieee", "___")):
                    add_target(light["id"])

    if not targets:
        print(f"  {c_green('[PASS]')} No existing bindings to clear.")
        return

    print(f"  Clearing existing bindings on remote {remote_id}: {targets}")
    print(c_yellow("  Tap a remote button right before Enter and every ~2 s while unbinding..."))
    ask("  Press Enter right after tapping the remote")
    for t in targets:
        ok, reply, _, _ = h2.cmd(f"unbind {remote_id} {t}")
        print(f"  unbind {remote_id} {t} -> {reply}")
        if ok:
            wait_bind_results(h2, "unbind", remote_short, expected_count=2, timeout=18.0)


def listen_for_presses(h2, remote_short, seconds=15.0):
    """Watch for EVT remote and APS debug frames from remote_short."""
    print(c_yellow(f"  Press the center ON/OFF button on the remote a few times now ({int(seconds)} s)..."))
    deadline = time.monotonic() + seconds
    saw_evt = False
    saw_aps = False
    while time.monotonic() < deadline:
        line = h2.read_line(0.4)
        if not line:
            continue
        if line.startswith("EVT remote ") or line.startswith("EVT relay "):
            print(f"  {c_green('[EVENT]')} {line}")
            saw_evt = True
        elif "zb_tradfri: aps " in line and f"src={remote_short}" in line:
            print(f"  {c_cyan('[APS]')}   {line.split('zb_tradfri:', 1)[-1].strip()}")
            saw_aps = True
        elif "zb_tradfri: action " in line:
            print(f"  {c_cyan('[ZCL]')}   {line.split('zb_tradfri:', 1)[-1].strip()}")
            saw_aps = True
        elif line.startswith("EVT ack ") or line.startswith("EVT tx-failed "):
            print(f"  {c_cyan('[TX]')}    {line}")
    return saw_evt, saw_aps


def finish_ok(h2, lights):
    h2.cmd("debug off")
    h2.cmd("permit 0")
    if lights:
        print("\n  Final coordinator control check (off -> on)...")
        test_light_toggle(h2, lights[0]["id"], lights[0]["short"])
    return 0


def main():
    parser = argparse.ArgumentParser(description="Interactive IKEA TRÅDFRI remote pairing & binding wizard.")
    parser.add_argument("--port", help="serial device (default: auto-detect or $TRADFRI_PORT)")
    parser.add_argument("--group", type=int, default=1, help="Zigbee group id for Mode A (default: 1)")
    parser.add_argument("--verbose", action="store_true", help="print every raw serial line")
    args = parser.parse_args()

    print(c_cyan("ikea-tradfri — Remote Pairing & Binding Wizard"))
    warn_if_daemon_running()

    h2 = H2Session(port=args.port, verbose=args.verbose)
    try:
        # Step 1: Check existing coordinator & lights
        banner(1, "Check Existing Network & Paired Lights")
        st, reply = h2.get_status()
        if not st or st.get("formed") != "1":
            print(f"  {c_red('[FAIL]')} Coordinator not ready: {reply}")
            return 1
        coord_ieee = st.get("ieee", "")
        print(f"  {c_green('[PASS]')} Port={h2.port} pan={st.get('pan')} ch={st.get('ch')} ieee={coord_ieee}")
        h2.cmd("debug on")
        h2.cmd("relay off")

        devs, _ = h2.get_devices()
        lights = [d for d in devs if d.get("role") == "light"]
        remotes = [d for d in devs if d.get("role") == "remote"]
        if not lights:
            print(f"  {c_red('[FAIL]')} No lights paired yet — run `python3 host/pair_light.py` first.")
            return 1

        for light in lights:
            ok, info = probe_light(h2, light["id"], light["short"])
            tag = c_green("[ONLINE]") if ok else c_red("[OFFLINE]")
            print(f"  {tag} Light id={light['id']} short={light['short']} group={light['group']} model='{light['model']}' ({info})")

        # Step 2: Pair or select remote
        banner(2, "Pair or Select IKEA Remote")
        remote = remotes[0] if remotes else None
        if remote and ask_yn(f"  Use existing remote id={remote['id']} ({remote['model'] or remote['short']})?", default=True):
            pass
        else:
            if remotes and ask_yn("  Forget previously paired remote(s) before pairing a new one?", default=True):
                for r in remotes:
                    _, reply, _, _ = h2.cmd(f"forget {r['id']}")
                    print(f"  Removed old remote id={r['id']} -> {reply}")
            remote = None
            while not remote:
                print(c_yellow("  WARNING: DO NOT HOLD the pair button (holding triggers Touchlink and steals lights!)."))
                print("  1. Keep the remote close to the ESP32-H2 and away from your lights/drivers.")
                print("  2. Press the pair button under the battery cover 4 QUICK TIMES within ~4 s.")
                remote = wait_for_join(h2, "remote", timeout=120.0)
                if not remote and not ask_yn("  Retry pairing remote?", default=True):
                    return 1

            # Verify no light was stolen by accidental Touchlink
            print("\n  Verifying paired light(s) are still online...")
            for light in lights:
                ok, info = probe_light(h2, light["id"], light["short"])
                if not ok:
                    print(f"  {c_red('[FAIL]')} Light id={light['id']} went offline ({info}) — Touchlink may have stolen it.")
                    print("         Re-pair the light with `python3 host/pair_light.py`, then re-run this script.")
                    return 1
                print(f"  {c_green('[PASS]')} Light id={light['id']} still online")

        rid, rshort = remote["id"], remote["short"]

        # Step 3: Inspect firmware & binding table
        banner(3, f"Inspect Remote id={rid} ({rshort}) Firmware & Binding Table")
        swver, bindings = read_swver_and_bindings(h2, rid, rshort)
        if not bindings:
            print(f"  {c_yellow('[INFO]')} Binding table is empty (or remote slept through the query).")

        # Mode 0: Legacy E1810 (fw < 2.3.014) default broadcast group
        legacy_gid = find_legacy_default_group(swver, bindings)
        if legacy_gid:
            banner(4, f"Legacy Remote Group Match (group {legacy_gid})")
            print(f"  Detected legacy remote broadcast group {c_cyan(legacy_gid)} (SWBuildID={swver or 'unknown'}).")
            print("  Adding all lights and the coordinator to this group so both remote and H2 see every press...")
            add_lights_to_group(h2, "all", legacy_gid, expected_shorts=[d["short"] for d in lights])
            saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the light toggle when you pressed the remote?", default=saw_evt):
                print(f"  {c_green('[PASS]')} Legacy group mode ({legacy_gid}) works!")
                return finish_ok(h2, lights)

        # Clear conflicting bindings before trying exclusive ZDO bind modes
        banner(5, "Clear Conflicting Bindings on Remote")
        clear_bindings(h2, rid, rshort, coord_ieee, lights, bindings)

        # Mode A: Exclusive Group Bind (E1810 2.3.014-2.3.074 & 24.4.5+)
        banner(6, f"Mode A: Exclusive Group Bind (g:{args.group})")
        bind_remote_to_group(h2, rid, lights, args.group)
        saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
        if ask_yn("  Did the light toggle when you pressed the remote?", default=saw_evt):
            print(f"  {c_green('[PASS]')} Mode A (direct group bind) works!")
            return finish_ok(h2, lights)

        # Mode B: Exclusive Direct Unicast Bind to Light (E1810 2.3.075-2.3.080)
        banner(7, f"Mode B: Direct Unicast Bind to Light id={lights[0]['id']}")
        if ask_yn("  Try Mode B (unbind group, bind remote directly to the light)?", default=True):
            print(c_yellow("  Tap a remote button right before Enter and every ~2 s..."))
            ask("  Press Enter right after tapping the remote")
            h2.cmd(f"unbind {rid} g:{args.group}")
            wait_bind_results(h2, "unbind", rshort, expected_count=2, timeout=15.0)
            ok, reply, _, _ = h2.cmd(f"bind {rid} {lights[0]['id']}")
            print(f"  bind {rid} {lights[0]['id']} -> {reply}")
            if ok:
                wait_bind_results(h2, "bind", rshort, expected_count=2, timeout=18.0)
            listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the light toggle when you pressed the remote?", default=True):
                print(f"  {c_green('[PASS]')} Mode B (direct unicast bind) works!")
                return finish_ok(h2, lights)

        # Mode C: Coordinator Bind + Software Relay
        banner(8, "Mode C: Coordinator Bind (`bind-self` + `relay on all`)")
        if ask_yn("  Try Mode C (bind remote to coordinator and enable software relay)?", default=True):
            print(c_yellow("  Tap a remote button right before Enter and every ~2 s..."))
            ask("  Press Enter right after tapping the remote")
            h2.cmd(f"unbind {rid} {lights[0]['id']}")
            wait_bind_results(h2, "unbind", rshort, expected_count=2, timeout=15.0)
            ok, reply, _, _ = h2.cmd(f"bind-self {rid}")
            print(f"  bind-self {rid} -> {reply}")
            if ok:
                wait_bind_results(h2, "bind", rshort, expected_count=2, timeout=18.0)
            h2.cmd("relay on all")
            saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the light toggle when you pressed the remote?", default=saw_evt):
                print(f"  {c_green('[PASS]')} Mode C (coordinator relay) works!")
                return finish_ok(h2, lights)

        print(f"\n  {c_red('[FAIL]')} Remote still did not control the light. Re-run with `--verbose` to inspect APS traffic.")
        h2.cmd("debug off")
        h2.cmd("permit 0")
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.")
        try:
            h2.cmd("debug off")
            h2.cmd("permit 0")
        except Exception:
            pass
        return 130
    finally:
        h2.close()


if __name__ == "__main__":
    sys.exit(main())
