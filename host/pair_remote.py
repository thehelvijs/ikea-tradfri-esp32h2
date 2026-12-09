#!/usr/bin/env python3
"""Interactive pairing, diagnostic & binding wizard for IKEA TRÅDFRI remotes (E1810/E1524/etc.).

Supports multiple lights and multiple remotes on the same ESP32-H2 coordinator (up to 16
devices total) without touching unrelated lights or other paired remotes. For each remote,
lets you bind it to:
  - all paired lights,
  - a specific subset of light IDs (e.g. "0,2" for one room with its own Zigbee group), or
  - none (button-only remote bound to the coordinator for custom actions.json triggers).

Automatically adapts to every IKEA E1810 firmware generation:
  - Legacy E1810 (fw < 2.3.014, e.g. 1.2.223): adds selected lights + coordinator to the
    remote's built-in broadcast group shown on cluster 0x0000 (e.g. g:0xd952).
  - E1810 fw 2.3.014-2.3.074 & 24.4.5+: exclusive group bind to selected lights.
  - E1810 fw 2.3.075-2.3.080: exclusive unicast bind to a single light.
  - Fallback: coordinator bind + software relay (`bind-self` + `relay on <target>`).

Usage:
  python3 host/pair_remote.py [--port /dev/ttyACM0] [--group 2] [--remote 1 | --new] [--verbose]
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
    bind_remote_to_subset,
    c_cyan,
    c_green,
    c_red,
    c_yellow,
    next_unused_group_id,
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
    """Unbind every distinct destination found in the remote's binding table."""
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


def select_or_pair_remote(h2, remotes, lights, args):
    """Select an existing remote by ID or pair an additional remote without removing others."""
    if args.remote is not None:
        match = [r for r in remotes if r["id"] == str(args.remote)]
        if match:
            return match[0]
        print(f"  {c_red('[FAIL]')} No paired remote with id={args.remote}")
        return None

    if remotes and not args.new:
        print(f"  Paired remote(s) on this coordinator ({len(remotes)}):")
        for r in remotes:
            print(f"    id={r['id']} short={r['short']} model='{r['model']}'")
        ans = ask("  Enter a remote ID to re-configure, or 'new' to pair an additional remote", default="new")
        if ans.lower() != "new":
            match = [r for r in remotes if r["id"] == ans]
            if match:
                return match[0]
            print(f"  {c_yellow('[WARN]')} Unknown remote id '{ans}' — pairing a new remote instead.")

    devs, _ = h2.get_devices()
    if len(devs) >= 16:
        print(f"  {c_red('[FAIL]')} Device table is full (16/16). Run `tradfri forget <id>` to free a slot.")
        return None

    remote = None
    while not remote:
        print(c_yellow("  WARNING: DO NOT HOLD the pair button (holding triggers Touchlink and steals lights!)."))
        print("  1. Keep the remote close to the ESP32-H2 and away from your lights/drivers.")
        print("  2. Press the pair button under the battery cover 4 QUICK TIMES within ~4 s.")
        remote = wait_for_join(h2, "remote", timeout=120.0)
        if not remote and not ask_yn("  Retry pairing remote?", default=True):
            return None

    if lights:
        print("\n  Verifying paired light(s) were not stolen by Touchlink...")
        for light in lights:
            ok, info = probe_light(h2, light["id"], light["short"])
            if not ok:
                print(f"  {c_red('[FAIL]')} Light id={light['id']} went offline ({info}) — Touchlink may have stolen it.")
                print("         Re-pair the light with `python3 host/pair_light.py`, then re-run this script.")
                return None
            print(f"  {c_green('[PASS]')} Light id={light['id']} still online")
    return remote


def select_target_lights(lights):
    """Choose which paired light(s) this remote controls ('all', comma-separated IDs, or 'none')."""
    if not lights:
        print(f"  {c_yellow('[INFO]')} No lights paired — configuring remote in button-only mode (`bind-self`).")
        return []
    if len(lights) == 1:
        if ask_yn(f"  Bind remote to light id={lights[0]['id']} ({lights[0]['model'] or lights[0]['short']})?", default=True):
            return lights
        return []

    print("  Choose which light(s) this remote should control:")
    for light in lights:
        print(f"    id={light['id']} short={light['short']} group={light['group']} model='{light['model']}'")
    while True:
        ans = ask("  Light IDs (comma-separated, 'all', or 'none' for button-only actions)", default="all").strip().lower()
        if ans == "all":
            return lights
        if ans == "none":
            return []
        wanted = {tok.strip() for tok in ans.split(",") if tok.strip()}
        chosen = [d for d in lights if d["id"] in wanted]
        if chosen and len(chosen) == len(wanted):
            return chosen
        print(f"  {c_yellow('[WARN]')} Invalid ID list '{ans}'. Valid IDs: {[d['id'] for d in lights]}")


def finish_ok(h2, target_lights):
    h2.cmd("debug off")
    h2.cmd("permit 0")
    if target_lights:
        print("\n  Final coordinator control check (off -> on)...")
        test_light_toggle(h2, target_lights[0]["id"], target_lights[0]["short"])
    return 0


def main():
    parser = argparse.ArgumentParser(description="Interactive IKEA TRÅDFRI remote pairing & binding wizard.")
    parser.add_argument("--port", help="serial device (default: auto-detect or $TRADFRI_PORT)")
    parser.add_argument("--group", type=int, help="Zigbee group id for Mode A (default: next unused group)")
    parser.add_argument("--remote", type=int, help="re-configure an existing remote by device id")
    parser.add_argument("--new", action="store_true", help="pair an additional remote without prompting")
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
        print(f"  {c_green('[PASS]')} Port={h2.port} pan={st.get('pan')} ch={st.get('ch')} devices={st.get('devices')}/16")
        h2.cmd("debug on")

        devs, _ = h2.get_devices()
        lights = [d for d in devs if d.get("role") == "light"]
        remotes = [d for d in devs if d.get("role") == "remote"]
        for light in lights:
            ok, info = probe_light(h2, light["id"], light["short"])
            tag = c_green("[ONLINE]") if ok else c_red("[OFFLINE]")
            print(f"  {tag} Light id={light['id']} short={light['short']} group={light['group']} model='{light['model']}' ({info})")

        # Step 2: Select existing remote or pair an additional one
        banner(2, "Select or Pair IKEA Remote")
        remote = select_or_pair_remote(h2, remotes, lights, args)
        if not remote:
            return 1
        rid, rshort = remote["id"], remote["short"]

        # Step 3: Choose which light(s) this remote controls
        banner(3, f"Choose Target Light(s) for Remote id={rid}")
        target_lights = select_target_lights(lights)

        # Step 4: Inspect firmware & binding table
        banner(4, f"Inspect Remote id={rid} ({rshort}) Firmware & Binding Table")
        swver, bindings = read_swver_and_bindings(h2, rid, rshort)
        if not bindings:
            print(f"  {c_yellow('[INFO]')} Binding table is empty (or remote slept through the query).")

        # Button-only mode (no Zigbee lights controlled directly; events go to host actions.json)
        if not target_lights:
            banner(5, f"Button-Only Coordinator Bind (`bind-self {rid}`)")
            clear_bindings(h2, rid, rshort, coord_ieee, lights, bindings)
            print(c_yellow("  Tap a remote button right before Enter and every ~2 s..."))
            ask("  Press Enter right after tapping the remote")
            ok, reply, _, _ = h2.cmd(f"bind-self {rid}")
            print(f"  bind-self {rid} -> {reply}")
            if ok:
                wait_bind_results(h2, "bind", rshort, expected_count=2, timeout=18.0)
            saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
            if saw_evt:
                print(f"  {c_green('[PASS]')} Remote id={rid} is streaming EVT remote presses to the host!")
                print(f"         Bind custom actions in actions.json with keys like \"{rid}:power\", \"{rid}:right\", \"{rid}:left\".")
                return finish_ok(h2, [])
            print(f"  {c_yellow('[WARN]')} No EVT remote received yet; legacy E1810 remotes may require a light in their default group.")
            return finish_ok(h2, [])

        # Mode 0: Legacy E1810 (fw < 2.3.014) default broadcast group
        legacy_gid = find_legacy_default_group(swver, bindings)
        if legacy_gid:
            banner(5, f"Legacy Remote Group Match (group {legacy_gid})")
            print(f"  Detected legacy remote broadcast group {c_cyan(legacy_gid)} (SWBuildID={swver or 'unknown'}).")
            print(f"  Adding selected light(s) {[d['id'] for d in target_lights]} and coordinator to {legacy_gid}...")
            for light in target_lights:
                add_lights_to_group(h2, light["id"], legacy_gid, expected_shorts=[light["short"]])
            saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the selected light(s) toggle when you pressed the remote?", default=saw_evt):
                print(f"  {c_green('[PASS]')} Legacy group mode ({legacy_gid}) works for remote id={rid}!")
                return finish_ok(h2, target_lights)

        # Clear conflicting bindings on THIS remote before trying exclusive ZDO bind modes
        banner(6, "Clear Conflicting Bindings on Remote")
        clear_bindings(h2, rid, rshort, coord_ieee, lights, bindings)

        # Pick group id (default: next unused group so multiple remotes don't collide!)
        gid = args.group
        if gid is None:
            suggested = next_unused_group_id(devs, start=1)
            ans = ask(f"  Zigbee group ID for remote id={rid} (decimal)", default=str(suggested))
            gid = int(ans, 0)

        # Mode A: Exclusive Group Bind (E1810 2.3.014-2.3.074 & 24.4.5+)
        banner(7, f"Mode A: Exclusive Group Bind (g:{gid})")
        bind_remote_to_subset(h2, rid, target_lights, gid)
        saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
        if ask_yn("  Did the selected light(s) toggle when you pressed the remote?", default=saw_evt):
            print(f"  {c_green('[PASS]')} Mode A (direct group bind g:{gid}) works for remote id={rid}!")
            return finish_ok(h2, target_lights)

        # Mode B: Exclusive Direct Unicast Bind to a single light (E1810 2.3.075-2.3.080)
        unicast_light = target_lights[0]
        banner(8, f"Mode B: Direct Unicast Bind to Light id={unicast_light['id']}")
        if ask_yn(f"  Try Mode B (unbind g:{gid}, bind remote directly to light id={unicast_light['id']})?", default=True):
            print(c_yellow("  Tap a remote button right before Enter and every ~2 s..."))
            ask("  Press Enter right after tapping the remote")
            h2.cmd(f"unbind {rid} g:{gid}")
            wait_bind_results(h2, "unbind", rshort, expected_count=2, timeout=15.0)
            ok, reply, _, _ = h2.cmd(f"bind {rid} {unicast_light['id']}")
            print(f"  bind {rid} {unicast_light['id']} -> {reply}")
            if ok:
                wait_bind_results(h2, "bind", rshort, expected_count=2, timeout=18.0)
            listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the light toggle when you pressed the remote?", default=True):
                print(f"  {c_green('[PASS]')} Mode B (direct unicast bind) works!")
                return finish_ok(h2, target_lights)

        # Mode C: Coordinator Bind + Software Relay
        relay_target = f"g:{gid}" if len(target_lights) > 1 else target_lights[0]["id"]
        banner(9, f"Mode C: Coordinator Bind (`bind-self` + `relay on {relay_target}`)")
        if ask_yn(f"  Try Mode C (bind remote to coordinator and relay to {relay_target})?", default=True):
            print(c_yellow("  Tap a remote button right before Enter and every ~2 s..."))
            ask("  Press Enter right after tapping the remote")
            h2.cmd(f"unbind {rid} {unicast_light['id']}")
            wait_bind_results(h2, "unbind", rshort, expected_count=2, timeout=15.0)
            ok, reply, _, _ = h2.cmd(f"bind-self {rid}")
            print(f"  bind-self {rid} -> {reply}")
            if ok:
                wait_bind_results(h2, "bind", rshort, expected_count=2, timeout=18.0)
            h2.cmd(f"relay on {relay_target}")
            saw_evt, _ = listen_for_presses(h2, rshort, seconds=15.0)
            if ask_yn("  Did the light(s) toggle when you pressed the remote?", default=saw_evt):
                print(f"  {c_green('[PASS]')} Mode C (coordinator relay -> {relay_target}) works!")
                return finish_ok(h2, target_lights)

        print(f"\n  {c_red('[FAIL]')} Remote still did not control the light(s). Re-run with `--verbose` to inspect APS traffic.")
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
