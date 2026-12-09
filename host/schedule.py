#!/usr/bin/env python3
"""Offline solar (NOAA sunrise/sunset) + fixed-time light scheduler (stdlib only).

Runs idempotent on/off commands so manual remote or app changes are always respected.
Designed to be called once per minute by systemd (host/systemd/tradfri-schedule.timer).
"""
import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

DEFAULT_CONFIG = os.path.expanduser("~/.config/tradfri/schedule.json")
DEFAULT_STATE = os.path.expanduser("~/.local/state/tradfri/schedule-state.json")

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def solar_times(date_obj, lat, lon, tz):
    """Return (sunrise_dt, sunset_dt) in tz using the NOAA solar calculation."""
    utc_noon = dt.datetime(date_obj.year, date_obj.month, date_obj.day, 12, 0, tzinfo=dt.timezone.utc)
    jd = utc_noon.timestamp() / 86400.0 + 2440587.5
    jc = (jd - 2451545.0) / 36525.0

    geom_mean_long = (280.46646 + jc * (36000.76983 + jc * 0.0003032)) % 360.0
    geom_mean_anom = 357.52911 + jc * (35999.05029 - 0.0001537 * jc)
    eccent = 0.016708634 - jc * (0.000042037 + 0.0000001267 * jc)

    anom_rad = math.radians(geom_mean_anom)
    sun_eq_ctr = (
        math.sin(anom_rad) * (1.914602 - jc * (0.004817 + 0.000014 * jc))
        + math.sin(2 * anom_rad) * (0.019993 - 0.000101 * jc)
        + math.sin(3 * anom_rad) * 0.000289
    )
    sun_true_long = geom_mean_long + sun_eq_ctr
    sun_app_long = sun_true_long - 0.00569 - 0.00478 * math.sin(math.radians(125.04 - 1934.136 * jc))

    mean_obliq = 23.0 + (26.0 + (21.448 - jc * (46.815 + jc * (0.00059 - jc * 0.001813))) / 60.0) / 60.0
    obliq_corr = mean_obliq + 0.00256 * math.cos(math.radians(125.04 - 1934.136 * jc))

    sin_decl = math.sin(math.radians(obliq_corr)) * math.sin(math.radians(sun_app_long))
    decl = math.asin(sin_decl)

    y = math.tan(math.radians(obliq_corr / 2.0)) ** 2
    l0 = math.radians(geom_mean_long)
    eq_time = 4.0 * math.degrees(
        y * math.sin(2 * l0)
        - 2 * eccent * math.sin(anom_rad)
        + 4 * eccent * y * math.sin(anom_rad) * math.cos(2 * l0)
        - 0.5 * y * y * math.sin(4 * l0)
        - 1.25 * eccent * eccent * math.sin(2 * anom_rad)
    )

    lat_rad = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(lat_rad) * math.cos(decl))) - (
        math.tan(lat_rad) * math.tan(decl)
    )
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha_deg = math.degrees(math.acos(cos_ha))

    solar_noon_utc_min = 720.0 - 4.0 * lon - eq_time
    sunrise_utc_min = solar_noon_utc_min - 4.0 * ha_deg
    sunset_utc_min = solar_noon_utc_min + 4.0 * ha_deg

    utc_midnight = dt.datetime(date_obj.year, date_obj.month, date_obj.day, 0, 0, tzinfo=dt.timezone.utc)
    sunrise = (utc_midnight + dt.timedelta(minutes=sunrise_utc_min)).astimezone(tz).replace(second=0, microsecond=0)
    sunset = (utc_midnight + dt.timedelta(minutes=sunset_utc_min)).astimezone(tz).replace(second=0, microsecond=0)
    return sunrise, sunset


def parse_weekdays(spec):
    if spec is None or spec == "all":
        return {0, 1, 2, 3, 4, 5, 6}
    out = set()
    for item in spec:
        if isinstance(item, int):
            out.add(item)
        else:
            name = str(item).strip().lower()[:3]
            if name in DAY_NAMES:
                out.add(DAY_NAMES.index(name))
    return out


def build_day_events(date_obj, cfg):
    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    lat = float(cfg.get("latitude", 0.0))
    lon = float(cfg.get("longitude", 0.0))
    sunrise, sunset = solar_times(date_obj, lat, lon, tz)

    sunrise_off_dt = None
    for rule in cfg.get("rules", []):
        if rule.get("type") == "sunrise":
            sunrise_off_dt = sunrise + dt.timedelta(minutes=int(rule.get("offset_min", 0)))

    events = []
    for rule in cfg.get("rules", []):
        if not rule.get("enabled", True):
            continue
        name = rule["name"]
        action = rule["action"]
        days = parse_weekdays(rule.get("weekdays"))
        if date_obj.weekday() not in days:
            continue

        rtype = rule["type"]
        if rtype == "fixed":
            hh, mm = [int(x) for x in rule["time"].split(":")]
            when = dt.datetime(date_obj.year, date_obj.month, date_obj.day, hh, mm, tzinfo=tz)
            note = f"fixed {rule['time']}"
            if rule.get("skip_if_after_sunrise_off") and sunrise_off_dt and when >= sunrise_off_dt:
                events.append({"name": name, "action": action, "when": when, "note": f"{note} (skipped: daylight)", "skipped": True})
                continue
        elif rtype == "sunrise":
            off = int(rule.get("offset_min", 0))
            when = sunrise + dt.timedelta(minutes=off)
            note = f"sunrise {sunrise.strftime('%H:%M')} {off:+d}m"
        elif rtype == "sunset":
            off = int(rule.get("offset_min", 0))
            when = sunset + dt.timedelta(minutes=off)
            note = f"sunset {sunset.strftime('%H:%M')} {off:+d}m"
        else:
            continue

        events.append({"name": name, "action": action, "when": when, "note": note, "skipped": False})

    events.sort(key=lambda e: e["when"])
    return sunrise, sunset, events


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def run_commands(cmds, dry_run=False):
    def exec_one(cmd):
        if dry_run:
            return 0, f"[dry-run] {cmd}"
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=25,
            )
            out = (proc.stdout or "").strip().replace("\n", " | ")
            err = (proc.stderr or "").strip().replace("\n", " | ")
            if proc.returncode == 0:
                return 0, f"OK '{cmd}' -> {out}"
            return proc.returncode, f"ERR '{cmd}' rc={proc.returncode} err={err} out={out}"
        except Exception as e:
            return 1, f"ERR '{cmd}' -> {e}"

    rc = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cmds))) as ex:
        for code, msg in ex.map(exec_one, cmds):
            print(msg, flush=True)
            if code != 0:
                rc = 1
    return rc


def main():
    parser = argparse.ArgumentParser(description="Offline solar + fixed-time light scheduler")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--dry-run", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick", help="Evaluate schedule for the current minute and fire due events")
    sub.add_parser("status", help="Show today's and tomorrow's computed trigger times")
    p_run = sub.add_parser("run", help="Manually execute an action group (e.g. on / off)")
    p_run.add_argument("action")
    args = parser.parse_args()

    cfg = load_json(args.config, None)
    if not cfg:
        print(f"ERR missing config: {args.config}", file=sys.stderr)
        return 2

    tz = ZoneInfo(cfg.get("timezone", "UTC"))
    now = dt.datetime.now(tz)
    state = load_json(args.state, {"fired": {}})
    fired = state.setdefault("fired", {})
    grace_sec = int(cfg.get("catchup_seconds", 180))

    if args.cmd == "run":
        cmds = (cfg.get("actions") or {}).get(args.action)
        if not cmds:
            print(f"ERR unknown action {args.action!r}", file=sys.stderr)
            return 1
        return run_commands(cmds, dry_run=args.dry_run)

    if args.cmd == "status":
        print(f"Now: {now.strftime('%Y-%m-%d %H:%M %Z')} ({cfg.get('timezone', 'UTC')})")
        for delta in (0, 1):
            d = (now + dt.timedelta(days=delta)).date()
            sr, ss, events = build_day_events(d, cfg)
            print(f"\n{d.isoformat()} ({DAY_NAMES[d.weekday()].capitalize()}) — sunrise {sr.strftime('%H:%M')}, sunset {ss.strftime('%H:%M')}:")
            for ev in events:
                key = f"{d.isoformat()}:{ev['name']}"
                if ev["skipped"]:
                    mark = "SKIP"
                elif key in fired:
                    mark = "DONE"
                elif (now - ev["when"]).total_seconds() > grace_sec:
                    mark = "PAST"
                else:
                    mark = "WAIT"
                print(f"  [{mark}] {ev['when'].strftime('%H:%M')}  {ev['name']:12s} -> {ev['action']:3s}  ({ev['note']})")
        return 0

    rc = 0
    changed = False
    for delta in (-1, 0):
        d = (now + dt.timedelta(days=delta)).date()
        _, _, events = build_day_events(d, cfg)
        for ev in events:
            if ev["skipped"]:
                continue
            key = f"{d.isoformat()}:{ev['name']}"
            if key in fired:
                continue
            lag = (now - ev["when"]).total_seconds()
            if 0 <= lag <= grace_sec:
                cmds = (cfg.get("actions") or {}).get(ev["action"], [])
                print(f"SCHED firing {key} ({ev['note']}) -> {ev['action']}", flush=True)
                rc |= run_commands(cmds, dry_run=args.dry_run)
                if not args.dry_run:
                    fired[key] = now.isoformat()
                    changed = True

    if changed:
        cutoff = (now.date() - dt.timedelta(days=14)).isoformat()
        state["fired"] = {k: v for k, v in fired.items() if k.split(":", 1)[0] >= cutoff}
        save_json(args.state, state)
    return rc


if __name__ == "__main__":
    sys.exit(main())
