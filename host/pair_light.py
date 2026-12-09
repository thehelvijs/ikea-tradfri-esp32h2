#!/usr/bin/env python3
"""Interactive pairing & verification wizard for IKEA TRÅDFRI lights and drivers.

Supports pairing one or multiple lights/drivers (up to 16 total Zigbee devices on the
ESP32-H2 coordinator) without touching already-paired lights or remotes. When Zigbee
groups already exist (or --group is provided), lets you assign each new light to an
existing group, a new group ID, or none.

Usage:
  python3 host/pair_light.py [--port /dev/ttyACM0] [--group 0xd952] [--factory-reset] [--verbose]
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pair_common import (  # noqa: E402
    H2Session,
    add_lights_to_group,
    ask,
    ask_yn,
    banner,
    c_cyan,
    c_green,
    c_red,
    c_yellow,
    list_light_groups,
    probe_light,
    test_light_toggle,
    wait_for_join,
    warn_if_daemon_running,
)


def choose_group_for_light(dev, existing_groups, explicit_group=None):
    """Prompt user for which Zigbee group (if any) to assign a newly paired light."""
    if explicit_group:
        return explicit_group
    if not existing_groups:
        return None
    group_keys = list(existing_groups.keys())
    if len(group_keys) == 1:
        gid = group_keys[0]
        if ask_yn(f"  Add light id={dev['id']} to existing Zigbee group {gid}?", default=True):
            return gid
        return None

    print("  Existing Zigbee groups on this coordinator:")
    for i, gid in enumerate(group_keys, 1):
        members = ", ".join(f"id={d['id']} ({d['model'] or d['short']})" for d in existing_groups[gid])
        print(f"    {i}) {gid}  [{members}]")
    ans = ask(f"  Group for light id={dev['id']} (1-{len(group_keys)}, hex/dec gid, or 'none')", default="none")
    if ans.lower() == "none":
        return None
    if ans.isdigit() and 1 <= int(ans) <= len(group_keys):
        return group_keys[int(ans) - 1]
    return ans


def main():
    parser = argparse.ArgumentParser(description="Interactive IKEA TRÅDFRI light/driver pairing wizard.")
    parser.add_argument("--port", help="serial device (default: auto-detect or $TRADFRI_PORT)")
    parser.add_argument("--group", help="optional Zigbee group id (decimal or 0x hex) to join after pairing")
    parser.add_argument("--factory-reset", action="store_true", help="factory-reset the coordinator before pairing")
    parser.add_argument("--verbose", action="store_true", help="print every raw serial line")
    args = parser.parse_args()

    print(c_cyan("ikea-tradfri — Light / Driver Pairing Wizard"))
    warn_if_daemon_running()

    h2 = H2Session(port=args.port, verbose=args.verbose)
    try:
        # Step 1: Check coordinator and existing lights
        banner(1, "Coordinator & Existing Lights")
        st, reply = h2.get_status()
        if not st or st.get("formed") != "1":
            print(f"  {c_red('[FAIL]')} Coordinator not ready: {reply}")
            return 1
        print(f"  {c_green('[PASS]')} Port={h2.port} pan={st.get('pan')} ch={st.get('ch')} devices={st.get('devices')}/16")

        if args.factory_reset:
            if ask_yn("  Factory-reset coordinator now (erases all paired lights and remotes)?", default=False):
                st = h2.factory_reset()
                if not st:
                    print(f"  {c_red('[FAIL]')} Coordinator did not reform network after factory-reset.")
                    return 1
                print(f"  {c_green('[PASS]')} Fresh network formed: pan={st.get('pan')} ch={st.get('ch')}")

        devs, _ = h2.get_devices()
        existing_lights = [d for d in devs if d.get("role") == "light"]
        existing_groups = list_light_groups(devs)
        if existing_lights:
            print(f"  Found {len(existing_lights)} paired light(s):")
            for d in existing_lights:
                ok, info = probe_light(h2, d["id"], d["short"])
                tag = c_green("[ONLINE]") if ok else c_yellow("[OFFLINE]")
                print(f"    {tag} id={d['id']} short={d['short']} group={d['group']} model='{d['model']}' ({info})")
        else:
            print("  No lights paired yet.")

        h2.cmd("debug on")

        # Step 2: Pair one or more lights
        banner(2, "Pair New Light(s) / Driver(s)")
        newly_paired = []
        while True:
            devs, _ = h2.get_devices()
            if len(devs) >= 16:
                print(f"  {c_yellow('[WARN]')} Coordinator device table is full (16/16). Forget an unused device first.")
                break

            print("  Put your IKEA light/driver into pairing mode now:")
            print("   - TRADFRI Driver 10W/30W: press and hold the tiny recessed pinhole next to the")
            print("     24 V LED sockets for ~5-10 s with a paperclip until the lights pulse, then release.")
            print("   - TRADFRI Bulb: start ON, toggle OFF (~0.5 s) -> ON (~1 s) 6 times, leave ON until it pulses.")
            dev = wait_for_join(h2, "light", timeout=120.0)
            if not dev:
                if ask_yn("  Retry pairing light?", default=True):
                    continue
                if not newly_paired:
                    return 1
                break

            print(f"\n  Testing coordinator control on light id={dev['id']} ({dev['short']})...")
            if not test_light_toggle(h2, dev["id"], dev["short"]):
                print(f"  {c_red('[FAIL]')} Light joined but did not ACK off/on.")
                if ask_yn("  Retry pairing?", default=True):
                    continue
                return 1

            if not ask_yn("  Did the physical light turn OFF and back ON?", default=True):
                print(f"  {c_yellow('[WARN]')} Double-check wiring/power on the light or driver.")

            newly_paired.append(dev)
            if not ask_yn("  Pair another light or driver?", default=False):
                break

        # Step 3: Optional group membership for each newly paired light
        if newly_paired and (args.group or existing_groups):
            banner(3, "Assign Zigbee Group(s)")
            for dev in newly_paired:
                gid = choose_group_for_light(dev, existing_groups, explicit_group=args.group)
                if gid:
                    add_lights_to_group(h2, dev["id"], gid, expected_shorts=[dev["short"]])

        # Step 4: Summary
        banner(4, "Summary")
        h2.cmd("permit 0")
        h2.cmd("debug off")
        devs, _ = h2.get_devices()
        lights = [d for d in devs if d.get("role") == "light"]
        for d in lights:
            print(f"  id={d['id']} short={d['short']} group={d['group']} caps={d['caps']} model='{d['model']}'")
        print(f"\n  {c_green('[DONE]')} Paired {len(newly_paired)} new light(s) ({len(lights)} total). To pair or bind a remote:")
        print("         python3 host/pair_remote.py")
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted.")
        try:
            h2.cmd("permit 0")
            h2.cmd("debug off")
        except Exception:
            pass
        return 130
    finally:
        h2.close()


if __name__ == "__main__":
    sys.exit(main())
