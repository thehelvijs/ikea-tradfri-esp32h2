#!/usr/bin/env python3
import datetime as dt
import http.server
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import dashboard
import schedule


def make_riga_config():
    return {
        "timezone": "Europe/Riga",
        "latitude": 56.9496,
        "longitude": 24.1052,
        "holidays": "LV",
        "extra_holidays": [],
        "extra_workdays": [],
        "catchup_seconds": 180,
        "actions": {
            "on": ["tradfri on all", "tuya-light on all"],
            "off": ["tradfri off all", "tuya-light off all"],
        },
        "rules": [
            {"name": "night_off", "type": "fixed", "time": "00:00", "weekdays": "all", "action": "off"},
            {
                "name": "morning_on",
                "type": "fixed",
                "time": "06:00",
                "weekdays": ["mon", "tue", "wed", "thu", "fri"],
                "skip_holidays": True,
                "skip_if_after_sunrise_off": True,
                "action": "on",
            },
            {"name": "sunrise_off", "type": "sunrise", "offset_min": 40, "weekdays": "all", "action": "off"},
            {"name": "sunset_on", "type": "sunset", "offset_min": -40, "weekdays": "all", "action": "on"},
        ],
    }


class LatviaHolidayTests(unittest.TestCase):
    def test_movable_and_fixed_holidays(self):
        self.assertEqual(schedule.gregorian_easter(2026), dt.date(2026, 4, 5))
        self.assertEqual(schedule.gregorian_easter(2027), dt.date(2027, 3, 28))

        lv_2027 = schedule.latvia_holidays(2027)
        self.assertIn(dt.date(2027, 1, 1), lv_2027)
        self.assertIn(dt.date(2027, 3, 26), lv_2027)
        self.assertIn(dt.date(2027, 3, 28), lv_2027)
        self.assertIn(dt.date(2027, 3, 29), lv_2027)
        self.assertIn(dt.date(2027, 5, 1), lv_2027)
        self.assertIn(dt.date(2027, 5, 4), lv_2027)
        self.assertIn(dt.date(2027, 6, 23), lv_2027)
        self.assertIn(dt.date(2027, 6, 24), lv_2027)
        self.assertIn(dt.date(2027, 11, 18), lv_2027)
        self.assertIn(dt.date(2027, 12, 24), lv_2027)
        self.assertIn(dt.date(2027, 12, 25), lv_2027)
        self.assertIn(dt.date(2027, 12, 26), lv_2027)
        self.assertIn(dt.date(2027, 12, 31), lv_2027)
        self.assertNotIn(dt.date(2027, 1, 4), lv_2027)

    def test_weekend_substitute_mondays(self):
        self.assertIn(dt.date(2024, 5, 6), schedule.latvia_holidays(2024))
        self.assertIn(dt.date(2025, 5, 5), schedule.latvia_holidays(2025))
        self.assertIn(dt.date(2028, 11, 20), schedule.latvia_holidays(2028))
        self.assertIn(dt.date(2029, 11, 19), schedule.latvia_holidays(2029))
        self.assertNotIn(dt.date(2027, 5, 5), schedule.latvia_holidays(2027))

    def test_morning_on_skipped_on_lv_holiday_and_custom_overrides(self):
        cfg = make_riga_config()

        _, _, events_jan1 = schedule.build_day_events(dt.date(2027, 1, 1), cfg)
        by_name = {e["name"]: e for e in events_jan1}
        self.assertTrue(by_name["morning_on"]["skipped"])
        self.assertIn("Jaungada diena", by_name["morning_on"]["note"])
        self.assertFalse(by_name["night_off"]["skipped"])
        self.assertFalse(by_name["sunrise_off"]["skipped"])
        self.assertFalse(by_name["sunset_on"]["skipped"])

        _, _, events_workday = schedule.build_day_events(dt.date(2027, 1, 4), cfg)
        by_name_work = {e["name"]: e for e in events_workday}
        self.assertFalse(by_name_work["morning_on"]["skipped"])

        cfg["extra_holidays"] = ["2027-01-04"]
        _, _, events_extra_off = schedule.build_day_events(dt.date(2027, 1, 4), cfg)
        self.assertTrue({e["name"]: e for e in events_extra_off}["morning_on"]["skipped"])

        cfg["extra_workdays"] = ["2027-01-01"]
        _, _, events_override_work = schedule.build_day_events(dt.date(2027, 1, 1), cfg)
        self.assertFalse({e["name"]: e for e in events_override_work}["morning_on"]["skipped"])


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmpdir.name, "schedule.json")
        self.state_path = os.path.join(self.tmpdir.name, "schedule-state.json")
        self.tuya_path = os.path.join(self.tmpdir.name, "tuya-devices.json")
        schedule.save_json(self.cfg_path, make_riga_config())
        schedule.save_json(self.state_path, {"fired": {}})
        schedule.save_json(
            self.tuya_path,
            {
                "devices": [
                    {
                        "id": "dev1",
                        "name": "NOUS P4",
                        "ip": "192.168.1.103",
                        "online": True,
                        "switch_code": "switch_led",
                        "status": {"switch_led": False},
                    },
                    {
                        "id": "bat1",
                        "name": "U20 Ultra",
                        "ip": "",
                        "online": False,
                        "switch_code": "switch_led",
                        "status": {"battery_percentage": 0},
                    },
                ]
            },
        )
        self.app = dashboard.DashboardApp(
            schedule_config=self.cfg_path,
            schedule_state=self.state_path,
            tuya_devices_path=self.tuya_path,
            tradfri_cmd=["/bin/true"],
            tuya_cmd=["/bin/true"],
        )
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.make_handler(self.app))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def request_json(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read().decode("utf-8"))

    def test_index_and_state(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Lights Dashboard", html)

        status, state = self.request_json("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["schedule"]["holidays"], "LV")
        self.assertEqual(len(state["tuya_lights"]), 1)
        self.assertEqual(state["tuya_lights"][0]["name"], "NOUS P4")
        self.assertGreaterEqual(len(state["upcoming_holidays"]), 1)

    def test_schedule_update_preserves_actions_and_validates(self):
        status, updated = self.request_json(
            "PUT",
            "/api/schedule",
            {
                "holidays": "LV",
                "extra_holidays": ["2027-06-25"],
                "extra_workdays": [],
                "actions": {"on": ["rm -rf /"]},
                "rules": [
                    {
                        "name": "morning_on",
                        "type": "fixed",
                        "time": "06:30",
                        "weekdays": ["mon", "tue", "wed", "thu", "fri"],
                        "action": "on",
                        "enabled": True,
                        "skip_holidays": True,
                        "skip_if_after_sunrise_off": True,
                    }
                ],
            },
        )
        self.assertEqual(status, 200)
        saved = schedule.load_json(self.cfg_path, {})
        self.assertEqual(saved["actions"], make_riga_config()["actions"])
        self.assertEqual(saved["extra_holidays"], ["2027-06-25"])
        self.assertEqual(saved["rules"][0]["time"], "06:30")
        self.assertEqual(updated["schedule"]["rules"][0]["time"], "06:30")

        bad_status, bad_body = self.request_json(
            "PUT",
            "/api/schedule",
            {
                "holidays": "LV",
                "rules": [
                    {"name": "bad", "type": "fixed", "time": "99:99", "weekdays": "all", "action": "on"}
                ],
            },
        )
        self.assertEqual(bad_status, 400)
        self.assertFalse(bad_body["ok"])

    def test_light_control_validation(self):
        status, res = self.request_json("POST", "/api/lights/zigbee", {"target": "0;whoami", "action": "on"})
        self.assertEqual(status, 500)
        self.assertFalse(res["ok"])

        status_ok, res_ok = self.request_json("POST", "/api/lights/tuya", {"target": "dev1", "action": "on"})
        self.assertEqual(status_ok, 200)
        self.assertTrue(res_ok["ok"])
        cached = schedule.load_json(self.tuya_path, {})
        self.assertTrue(cached["devices"][0]["status"]["switch_led"])


if __name__ == "__main__":
    unittest.main()
