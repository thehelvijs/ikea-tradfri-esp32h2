#!/usr/bin/env python3
import argparse
import concurrent.futures
import datetime as dt
import http.server
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import schedule

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8085
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
RULE_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{1,48}$")
VALID_DAYS = list(schedule.DAY_NAMES)
CONFIG_LOCK = threading.Lock()


def resolve_tuya_devices_path(explicit=None):
    if explicit:
        return os.path.expanduser(explicit)
    env_dir = os.environ.get("TUYA_CONFIG_DIR")
    if env_dir:
        return os.path.join(os.path.expanduser(env_dir), "tuya-devices.json")
    for candidate in (
        os.path.expanduser("~/.config/tuya-light/tuya-devices.json"),
        os.path.expanduser("~/.config/tradfri/tuya-devices.json"),
    ):
        if os.path.exists(candidate):
            return candidate
    return os.path.expanduser("~/.config/tradfri/tuya-devices.json")


def resolve_executable(name, fallback_filename):
    found = shutil.which(name)
    if found:
        return [found]
    local_bin = os.path.expanduser(os.path.join("~/.local/bin", name))
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        return [local_bin]
    sibling = os.path.join(SCRIPT_DIR, fallback_filename)
    if os.path.isfile(sibling):
        return [sys.executable, sibling]
    return [name]


def parse_dev_line(line):
    tokens = shlex.split(line)
    if not tokens or tokens[0] != "DEV":
        return None
    item = {}
    for tok in tokens[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            item[k] = v
    if "caps" in item:
        item["caps_list"] = [c for c in item["caps"].split(",") if c]
    else:
        item["caps_list"] = []
    return item


def run_tool(argv, timeout=20):
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", f"Command not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "Command timed out"
    except Exception as exc:
        return 1, "", str(exc)


def query_coordinator(tradfri_cmd):
    rc, out, err = run_tool(tradfri_cmd + ["status"], timeout=4)
    if rc != 0:
        return {"online": False, "detail": err or out or "unreachable"}
    return {"online": True, "detail": out}


def query_zigbee_devices(tradfri_cmd):
    rc, out, err = run_tool(tradfri_cmd + ["list"], timeout=4)
    lights = []
    remotes = []
    if rc != 0:
        return lights, remotes, err or out
    for line in out.splitlines():
        if not line.startswith("DEV "):
            continue
        dev = parse_dev_line(line)
        if not dev:
            continue
        if dev.get("role") == "light":
            lights.append(dev)
        else:
            remotes.append(dev)
    return lights, remotes, ""


def is_switchable_tuya_device(dev):
    status = dev.get("status")
    if not isinstance(status, dict):
        return False
    code = dev.get("switch_code") or "switch_led"
    if isinstance(status.get(code), bool):
        return True
    return any(k.startswith("switch") and isinstance(v, bool) for k, v in status.items())


def load_tuya_devices(tuya_devices_path):
    raw = schedule.load_json(tuya_devices_path, {})
    items = []
    for dev in raw.get("devices") or []:
        if not is_switchable_tuya_device(dev):
            continue
        code = dev.get("switch_code") or "switch_led"
        status = dev.get("status") or {}
        items.append(
            {
                "id": dev.get("id", ""),
                "name": dev.get("name", dev.get("id", "")),
                "product_name": dev.get("product_name", ""),
                "ip": dev.get("ip", ""),
                "online": dev.get("online"),
                "switch_code": code,
                "state": status.get(code),
            }
        )
    return items


def validate_date_list(items, field_name):
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f"{field_name} must be a list")
    cleaned = set()
    for item in items:
        s = str(item).strip()
        if not s:
            continue
        try:
            cleaned.add(dt.date.fromisoformat(s).isoformat())
        except ValueError as exc:
            raise ValueError(f"Invalid date in {field_name}: {s}") from exc
    return sorted(cleaned)


def validate_schedule_update(payload, existing_cfg):
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")

    allowed_actions = set((existing_cfg.get("actions") or {}).keys())
    holidays_region = str(payload.get("holidays", existing_cfg.get("holidays", "")) or "").strip().upper()
    if holidays_region not in ("", "LV"):
        raise ValueError("holidays must be '' or 'LV'")

    extra_holidays = validate_date_list(
        payload.get("extra_holidays", existing_cfg.get("extra_holidays", [])),
        "extra_holidays",
    )
    extra_workdays = validate_date_list(
        payload.get("extra_workdays", existing_cfg.get("extra_workdays", [])),
        "extra_workdays",
    )

    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError("rules must be a list")

    rules = []
    seen_names = set()
    for idx, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise ValueError(f"Rule #{idx + 1} must be an object")
        name = str(raw.get("name") or "").strip()
        if not RULE_NAME_RE.match(name):
            raise ValueError(f"Invalid rule name: {name!r}")
        if name in seen_names:
            raise ValueError(f"Duplicate rule name: {name!r}")
        seen_names.add(name)

        rtype = str(raw.get("type") or "").strip().lower()
        if rtype not in ("fixed", "sunrise", "sunset"):
            raise ValueError(f"Rule {name!r}: invalid type {rtype!r}")

        action = str(raw.get("action") or "").strip()
        if action not in allowed_actions:
            raise ValueError(f"Rule {name!r}: unknown action {action!r}")

        wd_raw = raw.get("weekdays", "all")
        if wd_raw == "all":
            weekdays = "all"
        elif isinstance(wd_raw, list):
            normalized = []
            for d in wd_raw:
                key = str(d).strip().lower()[:3]
                if key not in VALID_DAYS:
                    raise ValueError(f"Rule {name!r}: invalid weekday {d!r}")
                if key not in normalized:
                    normalized.append(key)
            if not normalized:
                raise ValueError(f"Rule {name!r}: select at least one weekday")
            normalized.sort(key=VALID_DAYS.index)
            weekdays = "all" if len(normalized) == 7 else normalized
        else:
            raise ValueError(f"Rule {name!r}: invalid weekdays")

        rule = {
            "name": name,
            "type": rtype,
            "weekdays": weekdays,
            "action": action,
            "enabled": bool(raw.get("enabled", True)),
            "skip_holidays": bool(raw.get("skip_holidays", False)),
        }

        if rtype == "fixed":
            time_str = str(raw.get("time") or "").strip()
            if not TIME_RE.match(time_str):
                raise ValueError(f"Rule {name!r}: time must be HH:MM")
            rule["time"] = time_str
            if bool(raw.get("skip_if_after_sunrise_off", False)):
                rule["skip_if_after_sunrise_off"] = True
        else:
            try:
                offset_min = int(raw.get("offset_min", 0))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Rule {name!r}: offset_min must be an integer") from exc
            if offset_min < -360 or offset_min > 360:
                raise ValueError(f"Rule {name!r}: offset_min must be between -360 and 360")
            rule["offset_min"] = offset_min

        rules.append(rule)

    updated = dict(existing_cfg)
    updated["holidays"] = holidays_region
    updated["extra_holidays"] = extra_holidays
    updated["extra_workdays"] = extra_workdays
    updated["rules"] = rules
    return updated


class DashboardApp:
    def __init__(self, schedule_config, schedule_state, tuya_devices_path, tradfri_cmd, tuya_cmd):
        self.schedule_config = schedule_config
        self.schedule_state = schedule_state
        self.tuya_devices_path = tuya_devices_path
        self.tradfri_cmd = tradfri_cmd
        self.tuya_cmd = tuya_cmd

    def load_schedule_cfg(self):
        return schedule.load_json(
            self.schedule_config,
            {
                "timezone": "Europe/Riga",
                "latitude": 56.9496,
                "longitude": 24.1052,
                "holidays": "LV",
                "extra_holidays": [],
                "extra_workdays": [],
                "catchup_seconds": 180,
                "actions": {"on": [], "off": []},
                "rules": [],
            },
        )

    def get_state(self):
        cfg = self.load_schedule_cfg()
        tz_name = cfg.get("timezone", "UTC")
        tz = ZoneInfo(tz_name)
        now = dt.datetime.now(tz)
        state = schedule.load_json(self.schedule_state, {"fired": {}})
        fired = state.get("fired") or {}
        grace_sec = int(cfg.get("catchup_seconds", 180))

        days = []
        today_sunrise = ""
        today_sunset = ""
        today_holiday = schedule.holiday_name(now.date(), cfg)

        for delta, label in ((0, "Today"), (1, "Tomorrow")):
            d = (now + dt.timedelta(days=delta)).date()
            sr, ss, events = schedule.build_day_events(d, cfg)
            if delta == 0:
                today_sunrise = sr.strftime("%H:%M")
                today_sunset = ss.strftime("%H:%M")
            day_events = []
            for ev in events:
                key = f"{d.isoformat()}:{ev['name']}"
                if ev["skipped"]:
                    status = "SKIP"
                elif key in fired:
                    status = "DONE"
                elif (now - ev["when"]).total_seconds() > grace_sec:
                    status = "PAST"
                else:
                    status = "WAIT"
                day_events.append(
                    {
                        "name": ev["name"],
                        "action": ev["action"],
                        "time": ev["when"].strftime("%H:%M"),
                        "note": ev["note"],
                        "skipped": ev["skipped"],
                        "status": status,
                    }
                )
            days.append(
                {
                    "label": label,
                    "date": d.isoformat(),
                    "weekday": schedule.DAY_NAMES[d.weekday()].capitalize(),
                    "holiday": schedule.holiday_name(d, cfg),
                    "sunrise": sr.strftime("%H:%M"),
                    "sunset": ss.strftime("%H:%M"),
                    "events": day_events,
                }
            )

        coordinator = query_coordinator(self.tradfri_cmd)
        zigbee_lights, zigbee_remotes, zigbee_err = query_zigbee_devices(self.tradfri_cmd)
        tuya_lights = load_tuya_devices(self.tuya_devices_path)

        recent_runs = sorted(
            ({"key": k, "fired_at": v} for k, v in fired.items()),
            key=lambda x: x["fired_at"],
            reverse=True,
        )[:10]

        safe_schedule = {
            "timezone": tz_name,
            "latitude": cfg.get("latitude", 0.0),
            "longitude": cfg.get("longitude", 0.0),
            "holidays": cfg.get("holidays", ""),
            "extra_holidays": cfg.get("extra_holidays", []),
            "extra_workdays": cfg.get("extra_workdays", []),
            "actions": sorted((cfg.get("actions") or {}).keys()),
            "rules": cfg.get("rules", []),
        }

        return {
            "now": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "timezone": tz_name,
            "today_holiday": today_holiday,
            "sunrise": today_sunrise,
            "sunset": today_sunset,
            "coordinator": coordinator,
            "zigbee_error": zigbee_err,
            "zigbee_lights": zigbee_lights,
            "zigbee_remotes": zigbee_remotes,
            "tuya_lights": tuya_lights,
            "schedule": safe_schedule,
            "days": days,
            "upcoming_holidays": schedule.upcoming_holidays(now.date(), cfg, count=8),
            "recent_runs": recent_runs,
        }

    def control_all(self, action):
        cfg = self.load_schedule_cfg()
        cmds = (cfg.get("actions") or {}).get(action)
        if not cmds:
            return False, f"Unknown action: {action}"

        def exec_one(cmd):
            argv = shlex.split(cmd)
            if argv and argv[0] == "tradfri":
                argv = self.tradfri_cmd + argv[1:]
            elif argv and argv[0] == "tuya-light":
                argv = self.tuya_cmd + argv[1:]
            rc, out, err = run_tool(argv, timeout=25)
            return rc, out or err or f"rc={rc}"

        outputs = []
        ok = True
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cmds))) as ex:
            for rc, msg in ex.map(exec_one, cmds):
                outputs.append(msg)
                if rc != 0:
                    ok = False
        if ok and action in ("on", "off"):
            self._update_cached_tuya_state("all", action == "on")
        return ok, " | ".join(outputs)

    def control_zigbee(self, target, action, level=None):
        target_str = str(target).strip()
        if target_str != "all":
            if not target_str.isdigit() or int(target_str) > 31:
                return False, f"Invalid Zigbee target: {target_str}"
        if action in ("on", "off", "toggle"):
            argv = self.tradfri_cmd + [action, target_str]
        elif action == "level":
            try:
                pct = int(level)
            except (TypeError, ValueError):
                return False, "Invalid brightness level"
            pct = max(0, min(100, pct))
            argv = self.tradfri_cmd + ["level", f"{pct}%", target_str, "5"]
        else:
            return False, f"Invalid Zigbee action: {action}"
        rc, out, err = run_tool(argv, timeout=10)
        return rc == 0, out or err or f"rc={rc}"

    def control_tuya(self, target, action):
        if action == "refresh":
            rc, out, err = run_tool(self.tuya_cmd + ["list"], timeout=25)
            if rc == 0:
                self._prune_non_switchable_tuya_devices()
                names = [f"{d['name']} ({'ON' if d['state'] else 'OFF'})" for d in load_tuya_devices(self.tuya_devices_path)]
                return True, "Synced: " + ", ".join(names) if names else (out or "Synced")
            return False, out or err or f"rc={rc}"
        if action not in ("on", "off", "toggle"):
            return False, f"Invalid SmartLife action: {action}"
        target_str = str(target).strip()
        known_ids = {d["id"] for d in load_tuya_devices(self.tuya_devices_path)}
        if target_str != "all" and target_str not in known_ids:
            return False, f"Unknown SmartLife device: {target_str}"
        rc, out, err = run_tool(self.tuya_cmd + [action, target_str], timeout=25)
        if rc == 0 and action in ("on", "off"):
            self._update_cached_tuya_state(target_str, action == "on")
        return rc == 0, out or err or f"rc={rc}"

    def _prune_non_switchable_tuya_devices(self):
        with CONFIG_LOCK:
            raw = schedule.load_json(self.tuya_devices_path, None)
            if not raw or not isinstance(raw.get("devices"), list):
                return
            kept = [dev for dev in raw["devices"] if is_switchable_tuya_device(dev)]
            if len(kept) != len(raw["devices"]):
                raw["devices"] = kept
                schedule.save_json(self.tuya_devices_path, raw)

    def _update_cached_tuya_state(self, target_id, value):
        with CONFIG_LOCK:
            raw = schedule.load_json(self.tuya_devices_path, None)
            if not raw or not isinstance(raw.get("devices"), list):
                return
            changed = False
            for dev in raw["devices"]:
                if target_id == "all" or dev.get("id") == target_id:
                    code = dev.get("switch_code") or "switch_led"
                    dev.setdefault("status", {})[code] = value
                    changed = True
            if changed:
                schedule.save_json(self.tuya_devices_path, raw)

    def update_schedule(self, payload):
        with CONFIG_LOCK:
            existing = self.load_schedule_cfg()
            updated = validate_schedule_update(payload, existing)
            schedule.save_json(self.schedule_config, updated)
        return self.get_state()


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lights Dashboard</title>
<style>
  :root {
    --bg: #0f131a;
    --card: #171d27;
    --card-alt: #1d2533;
    --border: #2a3446;
    --text: #e8eef7;
    --muted: #8f9db3;
    --accent: #f5b942;
    --green: #34c77b;
    --red: #ef5b5b;
    --blue: #5294ff;
    --radius: 12px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.45;
  }
  .wrap {
    max-width: 980px;
    margin: 0 auto;
    padding: 18px 16px 72px;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 18px;
  }
  h1 {
    margin: 0;
    font-size: 1.45rem;
    letter-spacing: -0.02em;
  }
  h2 {
    margin: 0 0 12px;
    font-size: 1.05rem;
    color: var(--text);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .meta-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    font-size: 0.84rem;
    color: var(--muted);
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 10px;
    border-radius: 999px;
    background: var(--card-alt);
    border: 1px solid var(--border);
    font-size: 0.8rem;
  }
  .pill.holiday { border-color: #6b4e16; background: #2c2312; color: #ffd176; }
  .pill.ok { border-color: #1f5c3d; background: #12291d; color: #6be5a4; }
  .pill.bad { border-color: #6e2727; background: #2c1414; color: #ff8e8e; }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--muted);
  }
  .dot.on { background: var(--green); }
  .dot.off { background: var(--red); }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
    gap: 14px;
    margin-bottom: 16px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px;
    margin-bottom: 16px;
  }
  .grid .card { margin-bottom: 0; }
  .btn-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  button {
    cursor: pointer;
    border: 1px solid var(--border);
    background: var(--card-alt);
    color: var(--text);
    padding: 8px 13px;
    border-radius: 8px;
    font-size: 0.88rem;
    font-weight: 500;
    transition: background 0.12s, border-color 0.12s, opacity 0.12s;
  }
  button:hover { background: #263144; border-color: #3d4d68; }
  button:disabled { opacity: 0.5; cursor: wait; }
  button.primary { background: #2b59b8; border-color: #3c6fd9; color: #fff; }
  button.primary:hover { background: #3467d1; }
  button.on-btn { background: #1e4d34; border-color: #2f7a52; color: #9df3c3; }
  button.on-btn:hover { background: #266343; }
  button.off-btn { background: #3b2226; border-color: #6b343d; color: #f6a4ae; }
  button.off-btn:hover { background: #4d2b30; }
  button.small { padding: 5px 9px; font-size: 0.8rem; }
  button.danger { background: transparent; border-color: #6b343d; color: #f6a4ae; }
  button.danger:hover { background: #3b2226; }
  .light-item {
    background: var(--card-alt);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px;
    margin-bottom: 10px;
  }
  .light-item:last-child { margin-bottom: 0; }
  .light-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 10px;
  }
  .light-title { font-weight: 600; font-size: 0.95rem; }
  .light-sub { font-size: 0.78rem; color: var(--muted); }
  .slider-row {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-top: 10px;
  }
  .slider-row input[type="range"] { flex: 1; accent-color: var(--accent); }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.86rem;
  }
  th, td {
    text-align: left;
    padding: 7px 8px;
    border-bottom: 1px solid var(--border);
  }
  th { color: var(--muted); font-weight: 500; font-size: 0.78rem; text-transform: uppercase; }
  tr:last-child td { border-bottom: none; }
  .badge {
    display: inline-block;
    padding: 2px 7px;
    border-radius: 6px;
    font-size: 0.74rem;
    font-weight: 600;
  }
  .badge-DONE { background: #143624; color: #6be5a4; }
  .badge-WAIT { background: #1a2d4d; color: #8ab8ff; }
  .badge-SKIP { background: #3b2d12; color: #ffd176; }
  .badge-PAST { background: #262c36; color: #8f9db3; }
  .rule-card {
    background: var(--card-alt);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px;
    margin-bottom: 10px;
  }
  .rule-card.disabled { opacity: 0.58; }
  .rule-row {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    margin-bottom: 8px;
  }
  .rule-row:last-child { margin-bottom: 0; }
  label.inline {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 0.84rem;
    color: var(--muted);
  }
  input[type="text"], input[type="time"], input[type="number"], input[type="date"], select {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 6px 8px;
    font-size: 0.86rem;
  }
  input[type="number"] { width: 84px; }
  .day-picker { display: inline-flex; flex-wrap: wrap; gap: 4px; }
  .day-btn {
    padding: 4px 8px;
    font-size: 0.76rem;
    border-radius: 6px;
    background: var(--bg);
    color: var(--muted);
  }
  .day-btn.active {
    background: #2b59b8;
    border-color: #4678e0;
    color: #fff;
  }
  .chip-list { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: var(--bg);
    border: 1px solid var(--border);
    padding: 4px 8px;
    border-radius: 999px;
    font-size: 0.8rem;
  }
  .chip button {
    padding: 0 4px;
    border: none;
    background: transparent;
    color: var(--red);
    font-size: 0.9rem;
  }
  .holiday-list {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 8px;
    margin-top: 10px;
  }
  .holiday-item {
    background: var(--card-alt);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    font-size: 0.82rem;
  }
  .holiday-date { color: var(--accent); font-weight: 600; }
  #toast {
    position: fixed;
    left: 50%;
    bottom: 18px;
    transform: translateX(-50%);
    background: #1e2838;
    border: 1px solid #3c4f6e;
    color: var(--text);
    padding: 10px 16px;
    border-radius: 10px;
    font-size: 0.86rem;
    max-width: 92vw;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
    display: none;
    z-index: 99;
  }
  #toast.err { border-color: #8c3434; background: #33191c; color: #ffb3b3; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Lights Dashboard</h1>
      <div class="meta-row" id="metaRow">Loading...</div>
    </div>
    <div class="btn-row">
      <button class="on-btn" onclick="controlAll('on', this)">All Lights ON</button>
      <button class="off-btn" onclick="controlAll('off', this)">All Lights OFF</button>
      <button onclick="loadState(true)">Refresh</button>
    </div>
  </header>

  <div class="grid">
    <section class="card">
      <h2>
        <span>IKEA Zigbee Lights</span>
        <span class="btn-row">
          <button class="small on-btn" onclick="controlZigbee('all', 'on', null, this)">All ON</button>
          <button class="small off-btn" onclick="controlZigbee('all', 'off', null, this)">All OFF</button>
        </span>
      </h2>
      <div id="zigbeeLights">Loading...</div>
    </section>

    <section class="card">
      <h2>
        <span>SmartLife Wi-Fi Lights</span>
        <span class="btn-row">
          <button class="small on-btn" onclick="controlTuya('all', 'on', this)">All ON</button>
          <button class="small off-btn" onclick="controlTuya('all', 'off', this)">All OFF</button>
          <button class="small" onclick="controlTuya('all', 'refresh', this)">Sync State</button>
        </span>
      </h2>
      <div id="tuyaLights">Loading...</div>
    </section>
  </div>

  <section class="card">
    <h2>Today &amp; Tomorrow Schedule</h2>
    <div class="grid" id="schedulePreview">Loading...</div>
  </section>

  <section class="card">
    <h2>
      <span>Schedule Rules</span>
      <span class="btn-row">
        <button class="small" onclick="addRule()">+ Add Rule</button>
        <button class="small primary" id="saveBtn" onclick="saveSchedule()">Save Schedule</button>
      </span>
    </h2>
    <div id="rulesEditor">Loading...</div>
  </section>

  <section class="card">
    <h2>Latvia Public Holidays &amp; Custom Dates</h2>
    <div class="rule-row">
      <label class="inline">
        Holiday Calendar:
        <select id="holidayRegion" onchange="draftSchedule.holidays = this.value">
          <option value="LV">Latvia (LV) public holidays</option>
          <option value="">Disabled</option>
        </select>
      </label>
      <label class="inline">
        Add extra day off:
        <input type="date" id="extraHolidayInput">
        <button class="small" onclick="addCustomDate('extra_holidays', 'extraHolidayInput')">Add</button>
      </label>
      <label class="inline">
        Force workday:
        <input type="date" id="extraWorkdayInput">
        <button class="small" onclick="addCustomDate('extra_workdays', 'extraWorkdayInput')">Add</button>
      </label>
    </div>
    <div id="customDates"></div>
    <div class="holiday-list" id="upcomingHolidays"></div>
  </section>
</div>
<div id="toast"></div>

<script>
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_LABELS = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };
let appState = null;
let draftSchedule = null;
let toastTimer = null;

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function showToast(msg, isErr = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = isErr ? "err" : "";
  el.style.display = "block";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.display = "none"; }, 4200);
}

async function api(method, url, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({ ok: false, error: resp.statusText }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || data.message || resp.statusText);
  }
  return data;
}

async function loadState(resetDraft = false) {
  try {
    const data = await api("GET", "/api/state");
    appState = data;
    if (resetDraft || !draftSchedule) {
      draftSchedule = JSON.parse(JSON.stringify(data.schedule));
    }
    renderAll();
  } catch (err) {
    showToast("Failed to load state: " + err.message, true);
  }
}

function renderAll() {
  if (!appState) return;
  renderHeader();
  renderZigbee();
  renderTuya();
  renderSchedulePreview();
  renderRulesEditor();
  renderHolidays();
}

function renderHeader() {
  const coordOk = appState.coordinator && appState.coordinator.online;
  const parts = [
    `<span class="pill"><span class="dot ${coordOk ? "on" : "off"}"></span>ESP32-H2 ${coordOk ? "Online" : "Offline"}</span>`,
    `<span class="pill">${esc(appState.now)}</span>`,
    `<span class="pill">Sunrise ${esc(appState.sunrise)} · Sunset ${esc(appState.sunset)}</span>`
  ];
  if (appState.today_holiday) {
    parts.push(`<span class="pill holiday">Holiday: ${esc(appState.today_holiday)}</span>`);
  }
  document.getElementById("metaRow").innerHTML = parts.join("");
}

function renderZigbee() {
  const box = document.getElementById("zigbeeLights");
  const lights = appState.zigbee_lights || [];
  if (!lights.length) {
    box.innerHTML = `<div class="light-sub">${esc(appState.zigbee_error || "No paired Zigbee lights found.")}</div>`;
    return;
  }
  box.innerHTML = lights.map(d => {
    const hasLevel = (d.caps_list || []).includes("level");
    const slider = hasLevel ? `
      <div class="slider-row">
        <span class="light-sub">Dim</span>
        <input type="range" min="1" max="100" value="100" id="lvl-${esc(d.id)}"
          oninput="document.getElementById('lvlv-${esc(d.id)}').textContent=this.value+'%'"
          onchange="controlZigbee('${esc(d.id)}', 'level', Number(this.value))">
        <span class="light-sub" id="lvlv-${esc(d.id)}">100%</span>
        <button class="small" onclick="setZigbeeLevel('${esc(d.id)}', 25)">25%</button>
        <button class="small" onclick="setZigbeeLevel('${esc(d.id)}', 50)">50%</button>
        <button class="small" onclick="setZigbeeLevel('${esc(d.id)}', 100)">100%</button>
      </div>` : "";
    return `
      <div class="light-item">
        <div class="light-head">
          <div>
            <div class="light-title">${esc(d.model || ("Light " + d.id))}</div>
            <div class="light-sub">ID ${esc(d.id)} · ${esc(d.manufacturer || "Zigbee")} · group ${esc(d.group || "-")}</div>
          </div>
          <div class="btn-row">
            <button class="small on-btn" onclick="controlZigbee('${esc(d.id)}', 'on', null, this)">ON</button>
            <button class="small off-btn" onclick="controlZigbee('${esc(d.id)}', 'off', null, this)">OFF</button>
            <button class="small" onclick="controlZigbee('${esc(d.id)}', 'toggle', null, this)">Toggle</button>
          </div>
        </div>
        ${slider}
      </div>`;
  }).join("");
}

function renderTuya() {
  const box = document.getElementById("tuyaLights");
  const lights = appState.tuya_lights || [];
  if (!lights.length) {
    box.innerHTML = `<div class="light-sub">No SmartLife lights found in tuya-devices.json.</div>`;
    return;
  }
  box.innerHTML = lights.map(d => {
    const stateClass = d.state === true ? "ok" : d.state === false ? "bad" : "";
    const stateLabel = d.state === true ? "ON" : d.state === false ? "OFF" : "Unknown";
    return `
      <div class="light-item">
        <div class="light-head">
          <div>
            <div class="light-title">${esc(d.name)}</div>
            <div class="light-sub">${esc(d.ip || "cloud")} · <span class="pill ${stateClass}" style="padding:1px 7px;font-size:0.72rem">${stateLabel}</span></div>
          </div>
          <div class="btn-row">
            <button class="small on-btn" onclick="controlTuya('${esc(d.id)}', 'on', this)">ON</button>
            <button class="small off-btn" onclick="controlTuya('${esc(d.id)}', 'off', this)">OFF</button>
            <button class="small" onclick="controlTuya('${esc(d.id)}', 'toggle', this)">Toggle</button>
          </div>
        </div>
      </div>`;
  }).join("");
}

function renderSchedulePreview() {
  const box = document.getElementById("schedulePreview");
  box.innerHTML = (appState.days || []).map(day => {
    const hol = day.holiday ? ` <span class="pill holiday">${esc(day.holiday)}</span>` : "";
    const rows = (day.events || []).map(ev => `
      <tr>
        <td><strong>${esc(ev.time)}</strong></td>
        <td>${esc(ev.name)}</td>
        <td>${esc(ev.action.toUpperCase())}</td>
        <td><span class="badge badge-${esc(ev.status)}">${esc(ev.status)}</span></td>
        <td class="light-sub">${esc(ev.note)}</td>
      </tr>`).join("");
    return `
      <div class="light-item">
        <div class="light-head" style="margin-bottom:6px">
          <div>
            <div class="light-title">${esc(day.label)} · ${esc(day.date)} (${esc(day.weekday)})${hol}</div>
            <div class="light-sub">Sunrise ${esc(day.sunrise)} · Sunset ${esc(day.sunset)}</div>
          </div>
        </div>
        <table>
          <thead><tr><th>Time</th><th>Rule</th><th>Act</th><th>Status</th><th>Details</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="5" class="light-sub">No active rules</td></tr>'}</tbody>
        </table>
      </div>`;
  }).join("");
}

function renderRulesEditor() {
  const box = document.getElementById("rulesEditor");
  const actions = (draftSchedule && draftSchedule.actions && draftSchedule.actions.length) ? draftSchedule.actions : ["on", "off"];
  const rules = (draftSchedule && draftSchedule.rules) || [];
  if (!rules.length) {
    box.innerHTML = `<div class="light-sub">No rules configured. Click "+ Add Rule" to create one.</div>`;
    return;
  }
  box.innerHTML = rules.map((r, idx) => {
    const enabled = r.enabled !== false;
    const activeDays = r.weekdays === "all" ? DAYS : (Array.isArray(r.weekdays) ? r.weekdays : DAYS);
    const timingInput = r.type === "fixed"
      ? `<label class="inline">Time <input type="time" value="${esc(r.time || "06:00")}" onchange="updateRuleField(${idx}, 'time', this.value)"></label>`
      : `<label class="inline">Offset (min) <input type="number" min="-360" max="360" value="${Number(r.offset_min || 0)}" onchange="updateRuleField(${idx}, 'offset_min', Number(this.value))"></label>`;
    const daylightCheck = r.type === "fixed"
      ? `<label class="inline"><input type="checkbox" ${r.skip_if_after_sunrise_off ? "checked" : ""} onchange="updateRuleField(${idx}, 'skip_if_after_sunrise_off', this.checked)"> Skip if already daylight</label>`
      : "";
    const dayButtons = DAYS.map(d => {
      const isOn = activeDays.includes(d);
      return `<button type="button" class="day-btn ${isOn ? "active" : ""}" onclick="toggleRuleDay(${idx}, '${d}')">${DAY_LABELS[d]}</button>`;
    }).join("");
    const actionOpts = actions.map(a => `<option value="${esc(a)}" ${r.action === a ? "selected" : ""}>${esc(a.toUpperCase())}</option>`).join("");
    return `
      <div class="rule-card ${enabled ? "" : "disabled"}">
        <div class="rule-row">
          <label class="inline"><input type="checkbox" ${enabled ? "checked" : ""} onchange="updateRuleField(${idx}, 'enabled', this.checked)"> Enabled</label>
          <input type="text" value="${esc(r.name)}" style="width:155px" onchange="updateRuleField(${idx}, 'name', this.value)">
          <select onchange="changeRuleType(${idx}, this.value)">
            <option value="fixed" ${r.type === "fixed" ? "selected" : ""}>Fixed time</option>
            <option value="sunrise" ${r.type === "sunrise" ? "selected" : ""}>Sunrise</option>
            <option value="sunset" ${r.type === "sunset" ? "selected" : ""}>Sunset</option>
          </select>
          ${timingInput}
          <label class="inline">Action <select onchange="updateRuleField(${idx}, 'action', this.value)">${actionOpts}</select></label>
          <button type="button" class="small danger" style="margin-left:auto" onclick="deleteRule(${idx})">Delete</button>
        </div>
        <div class="rule-row">
          <div class="day-picker">${dayButtons}</div>
          <label class="inline"><input type="checkbox" ${r.skip_holidays ? "checked" : ""} onchange="updateRuleField(${idx}, 'skip_holidays', this.checked)"> Skip LV holidays</label>
          ${daylightCheck}
        </div>
      </div>`;
  }).join("");
}

function renderHolidays() {
  document.getElementById("holidayRegion").value = draftSchedule.holidays || "";
  const extraH = (draftSchedule.extra_holidays || []).map(d =>
    `<span class="chip">Day off: ${esc(d)} <button type="button" onclick="removeCustomDate('extra_holidays', '${esc(d)}')">&times;</button></span>`
  );
  const extraW = (draftSchedule.extra_workdays || []).map(d =>
    `<span class="chip">Workday: ${esc(d)} <button type="button" onclick="removeCustomDate('extra_workdays', '${esc(d)}')">&times;</button></span>`
  );
  document.getElementById("customDates").innerHTML = (extraH.length || extraW.length)
    ? `<div class="chip-list">${extraH.concat(extraW).join("")}</div>`
    : `<div class="light-sub" style="margin-top:6px">No custom holiday or workday overrides.</div>`;

  const upcoming = appState.upcoming_holidays || [];
  document.getElementById("upcomingHolidays").innerHTML = upcoming.map(h => `
    <div class="holiday-item">
      <div class="holiday-date">${esc(h.date)} (${esc(h.weekday)})</div>
      <div>${esc(h.name)}</div>
    </div>`).join("");
}

function updateRuleField(idx, field, value) {
  draftSchedule.rules[idx][field] = value;
  if (field === "enabled") renderRulesEditor();
}

function changeRuleType(idx, newType) {
  const r = draftSchedule.rules[idx];
  r.type = newType;
  if (newType === "fixed") {
    r.time = r.time || "06:00";
    delete r.offset_min;
  } else {
    r.offset_min = Number.isFinite(r.offset_min) ? r.offset_min : 0;
    delete r.time;
    delete r.skip_if_after_sunrise_off;
  }
  renderRulesEditor();
}

function toggleRuleDay(idx, day) {
  const r = draftSchedule.rules[idx];
  let list = r.weekdays === "all" ? [...DAYS] : [...(r.weekdays || [])];
  if (list.includes(day)) {
    if (list.length === 1) return;
    list = list.filter(x => x !== day);
  } else {
    list.push(day);
  }
  list.sort((a, b) => DAYS.indexOf(a) - DAYS.indexOf(b));
  r.weekdays = list.length === 7 ? "all" : list;
  renderRulesEditor();
}

function addRule() {
  const idx = draftSchedule.rules.length + 1;
  draftSchedule.rules.push({
    name: `rule_${idx}`,
    type: "fixed",
    time: "07:00",
    weekdays: ["mon", "tue", "wed", "thu", "fri"],
    action: "on",
    enabled: true,
    skip_holidays: true,
    skip_if_after_sunrise_off: false
  });
  renderRulesEditor();
}

function deleteRule(idx) {
  draftSchedule.rules.splice(idx, 1);
  renderRulesEditor();
}

function addCustomDate(field, inputId) {
  const input = document.getElementById(inputId);
  const val = (input.value || "").trim();
  if (!val) return;
  draftSchedule[field] = Array.from(new Set([...(draftSchedule[field] || []), val])).sort();
  input.value = "";
  renderHolidays();
}

function removeCustomDate(field, dateStr) {
  draftSchedule[field] = (draftSchedule[field] || []).filter(d => d !== dateStr);
  renderHolidays();
}

async function withBusy(btn, fn) {
  if (btn) btn.disabled = true;
  try {
    await fn();
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function controlAll(action, btn) {
  await withBusy(btn, async () => {
    try {
      const res = await api("POST", "/api/lights/all", { action });
      showToast(res.message || ("All lights -> " + action.toUpperCase()));
      await loadState(false);
    } catch (err) {
      showToast(err.message, true);
    }
  });
}

async function controlZigbee(target, action, level, btn) {
  await withBusy(btn, async () => {
    try {
      const res = await api("POST", "/api/lights/zigbee", { target, action, level });
      showToast(res.message || "Zigbee updated");
    } catch (err) {
      showToast(err.message, true);
    }
  });
}

function setZigbeeLevel(id, pct) {
  const slider = document.getElementById("lvl-" + id);
  const label = document.getElementById("lvlv-" + id);
  if (slider) slider.value = pct;
  if (label) label.textContent = pct + "%";
  controlZigbee(id, "level", pct);
}

async function controlTuya(target, action, btn) {
  await withBusy(btn, async () => {
    try {
      const res = await api("POST", "/api/lights/tuya", { target, action });
      showToast(res.message || "SmartLife updated");
      await loadState(false);
    } catch (err) {
      showToast(err.message, true);
    }
  });
}

async function saveSchedule() {
  const btn = document.getElementById("saveBtn");
  await withBusy(btn, async () => {
    try {
      const data = await api("PUT", "/api/schedule", {
        holidays: draftSchedule.holidays,
        extra_holidays: draftSchedule.extra_holidays,
        extra_workdays: draftSchedule.extra_workdays,
        rules: draftSchedule.rules
      });
      appState = data;
      draftSchedule = JSON.parse(JSON.stringify(data.schedule));
      renderAll();
      showToast("Schedule saved");
    } catch (err) {
      showToast("Save failed: " + err.message, true);
    }
  });
}

loadState(true);
setInterval(() => loadState(false), 60000);
</script>
</body>
</html>
"""


def make_handler(app):
    class DashboardHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stdout.write(f"{self.address_string()} - {fmt % args}\n")
            sys.stdout.flush()

        def send_json(self, status, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def read_json(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length > 262144:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/state":
                self.send_json(200, app.get_state())
                return
            if path == "/api/health":
                self.send_json(200, {"ok": True})
                return
            self.send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self.read_json()
            except Exception as exc:
                self.send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            if path == "/api/lights/all":
                ok, msg = app.control_all(str(body.get("action") or ""))
                self.send_json(200 if ok else 500, {"ok": ok, "message": msg})
                return
            if path == "/api/lights/zigbee":
                ok, msg = app.control_zigbee(
                    body.get("target", "all"),
                    str(body.get("action") or ""),
                    body.get("level"),
                )
                self.send_json(200 if ok else 500, {"ok": ok, "message": msg})
                return
            if path == "/api/lights/tuya":
                ok, msg = app.control_tuya(
                    body.get("target", "all"),
                    str(body.get("action") or ""),
                )
                self.send_json(200 if ok else 500, {"ok": ok, "message": msg})
                return
            self.send_json(404, {"ok": False, "error": "Not found"})

        def do_PUT(self):
            path = urlparse(self.path).path
            if path != "/api/schedule":
                self.send_json(404, {"ok": False, "error": "Not found"})
                return
            try:
                body = self.read_json()
                state = app.update_schedule(body)
                self.send_json(200, state)
            except ValueError as exc:
                self.send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self.send_json(500, {"ok": False, "error": str(exc)})

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description="Web dashboard for IKEA TRADFRI + SmartLife lights and schedule")
    parser.add_argument("--host", default=os.environ.get("TRADFRI_DASHBOARD_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TRADFRI_DASHBOARD_PORT", DEFAULT_PORT)))
    parser.add_argument("--schedule-config", default=schedule.DEFAULT_CONFIG)
    parser.add_argument("--schedule-state", default=schedule.DEFAULT_STATE)
    parser.add_argument("--tuya-devices", default=None)
    parser.add_argument("--tradfri-bin", default="tradfri")
    parser.add_argument("--tuya-bin", default="tuya-light")
    args = parser.parse_args()

    app = DashboardApp(
        schedule_config=args.schedule_config,
        schedule_state=args.schedule_state,
        tuya_devices_path=resolve_tuya_devices_path(args.tuya_devices),
        tradfri_cmd=resolve_executable(args.tradfri_bin, "tradfri.py"),
        tuya_cmd=resolve_executable(args.tuya_bin, "tuya_light.py"),
    )
    server = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(app))
    print(f"Dashboard listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
