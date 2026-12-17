"""Events kept in info.db: they survive a restart and a killed process, repeats count up one row, 90 days are kept,
a store that fails loses nothing. And the Activity page built from them, the trips and the charges."""
import json
import logging
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from psa_car_controller.common import events
from psa_car_controller.common.event_store import EventStore
from psa_car_controller.web.view import activity_data
from tests.utils import get_web_view

ROOT = Path(__file__).parent.parent
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.dir.cleanup)
        self.db_file = os.path.join(self.dir.name, "info.db")
        self.log = events.EventLog()

    def attach(self):
        store = EventStore(self.db_file)
        self.addCleanup(store.close)
        self.log.attach(store)
        return store


class TestEventStore(StoreTest):
    def test_survives_a_restart(self):
        self.attach()
        self.log.record(events.COMMAND, "Stop charging: not sent", level=logging.ERROR, vin="VR3UHZKXZLT000000")
        restarted = events.EventLog()
        restarted.attach(EventStore(self.db_file))
        [event] = restarted.entries()
        self.assertEqual("Stop charging: not sent", event.message)
        self.assertEqual("ERROR", event.level)
        self.assertNotIn("VR3UHZKXZLT000000", event.vin)  # masked as in memory

    def test_survives_a_killed_process(self):
        """os._exit right after record: no atexit, no close, as a crash or a pulled plug from the side of Python."""
        script = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {str(ROOT)!r})
            from psa_car_controller.common import events
            events.EVENTS.attach_file({self.db_file!r})
            events.record(events.CHARGE_CONTROL, "Automatic stop sent at 80 %")
            os._exit(9)
        """)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
                                check=False)
        self.assertEqual(9, result.returncode, result.stderr)
        rows = EventStore(self.db_file).rows()
        self.assertEqual(["Automatic stop sent at 80 %"], [row[6] for row in rows])

    def test_repeat_counts_up_its_row(self):
        store = self.attach()
        for _ in range(3):
            self.log.record(events.API, "Status received", same_as=("parked", 72))
        rows = store.rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(3, rows[0][7])

    def test_repeat_after_a_restart_still_counts_up(self):
        self.attach()
        self.log.record(events.API, "Status received", same_as=("parked", 72))
        restarted = events.EventLog()
        store = EventStore(self.db_file)
        restarted.attach(store)
        restarted.record(events.API, "Status received", same_as=("parked", 72))
        self.assertEqual([2], [row[7] for row in store.rows()])

    def test_old_events_go_after_90_days(self):
        store = self.attach()
        self.log.record(events.USER, "Web page: automatic stop 80 %")
        self.assertEqual(0, store.prune(datetime.now(timezone.utc) + timedelta(days=89)))
        self.assertEqual(1, store.prune(datetime.now(timezone.utc) + timedelta(days=91)))
        self.assertEqual([], store.rows())

    def test_a_failing_store_loses_nothing(self):
        store = self.attach()
        with patch.object(store, "add", side_effect=OSError("disk I/O error")), \
                self.assertLogs(events.logger, logging.WARNING):
            self.log.record(events.MQTT, "Disconnected", level=logging.WARNING)
        self.assertEqual(1, len(self.log.entries()))
        self.assertEqual(["Disconnected"], [event.message for event in self.log.history()])  # not yet stored
        self.log.record(events.MQTT, "Connected")
        self.assertEqual(["Connected", "Disconnected"], [row[6] for row in store.rows()])

    def test_history_reaches_further_than_memory(self):
        small = events.EventLog(size=2)
        store = EventStore(self.db_file)
        self.addCleanup(store.close)
        small.attach(store)
        for number in range(5):
            small.record(events.API, f"event {number}")
        self.assertEqual(2, len(small.entries()))
        self.assertEqual(5, len(small.history()))
        self.assertEqual(["event 4"], [event.message for event in small.history(categories=[events.API])][:1])

    def test_history_without_store_is_memory(self):
        self.log.record(events.API, "only here")
        self.assertEqual(["only here"], [event.message for event in self.log.history()])

    def test_attach_file_twice_keeps_one_store(self):
        log = events.EventLog()
        log.attach_file(self.db_file)
        store = log._store  # pylint: disable=protected-access
        log.attach_file(self.db_file)
        self.assertIs(store, log._store)  # pylint: disable=protected-access
        store.close()

    def test_full_sync_and_wal(self):
        store = self.attach()
        conn = store._conn  # pylint: disable=protected-access
        self.assertEqual("wal", conn.execute("PRAGMA journal_mode;").fetchone()[0])
        self.assertEqual(2, conn.execute("PRAGMA synchronous;").fetchone()[0])  # FULL


def event(message, category=events.API, level="INFO", at=NOW):
    return events.Event(at, category, level, message)


class TestActivityData(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(activity_data.CHANGES,
                         activity_data.event_kind(event("Web page: automatic stop 80 %", events.USER)))
        self.assertEqual(activity_data.CLIMATE,
                         activity_data.event_kind(event("Preconditioning: done", events.COMMAND)))
        self.assertEqual(activity_data.CHARGING,
                         activity_data.event_kind(event("Charge now: sent", events.COMMAND)))
        self.assertEqual(activity_data.CHARGING,
                         activity_data.event_kind(event("Automatic stop sent", events.CHARGE_CONTROL)))
        self.assertEqual(activity_data.OTHER, activity_data.event_kind(event("Connected", events.MQTT)))

    def test_mqtt_grace_period(self):
        lost = event("Disconnected: Unspecified error", events.MQTT, "WARNING", NOW)
        for minutes, expected in [(9, []), (10, ["Disconnected"])]:
            check = NOW + timedelta(minutes=minutes)
            for extra in ([], [event("Connected", events.MQTT, at=check)]):
                items = activity_data.build([lost, event("Event: charging", events.MQTT), *extra],
                                            now=check if not extra else check + timedelta(hours=1))
                self.assertEqual(expected, [item.title for item in items])

    def test_charge_monitoring_progress_is_only_in_the_technical_log(self):
        progress = event("Charging, stops at 80 %: battery 61.0 %", events.CHARGE_CONTROL)
        stopped = event("Charge stopped, battery 80 %", events.CHARGE_CONTROL)
        failed = event("Stop not sent", events.CHARGE_CONTROL, "WARNING")
        changed = event("Web page: automatic stop 80 %", events.USER)
        entries = [progress, stopped, failed, changed]
        self.assertEqual([stopped, failed, changed], list(events.activity_events(entries, NOW)))
        self.assertIn(progress.message, events.as_text(entries))

    def test_short_trips_in_display_units(self):
        for unit, factor in [("km", 1), ("mi", 1.609344)]:
            trips = [{"start_at": NOW, "distance": km / factor} for km in (0.1, 0.499, 0.5)]
            self.assertEqual(1, len(activity_data.build([], trips, distance_unit=unit, now=NOW)))

    def test_problems_are_their_own_kind(self):
        item = activity_data.event_item(event("Stop charging: not sent", events.COMMAND, "ERROR"))
        self.assertTrue(item.problem)
        self.assertEqual(activity_data.PROBLEMS, item.kind)
        self.assertEqual("Stop charging", item.title)
        self.assertIn("not sent", item.detail)

    def build(self, kind="all", days=7):
        trips = [{"start_at": NOW - timedelta(hours=2), "end_at": NOW - timedelta(hours=1, minutes=20),
                  "distance": 18.4, "consumption_km": 14.9}]
        charges = [{"start_at": NOW - timedelta(days=1), "stop_at": NOW - timedelta(hours=20), "start_level": 35,
                    "end_level": 80, "kw": 16.2, "price": 4.86},
                   {"start_at": NOW - timedelta(days=20), "stop_at": NOW - timedelta(days=19), "start_level": 10,
                    "end_level": 90, "kw": 30, "price": None}]
        event_list = [event("Disconnected", events.MQTT, "WARNING", NOW - timedelta(hours=3)),
                      event("Web page: automatic stop 80 %", events.USER, at=NOW - timedelta(minutes=5))]
        return activity_data.build(event_list, trips, charges, days=days, kind=kind, now=NOW)

    def test_newest_first_within_the_range(self):
        titles = [item.title for item in self.build()]
        self.assertEqual(["Web page", "Trip", "Disconnected", "Charged"], titles)
        self.assertEqual(5, len(self.build(days=30)))

    def test_filters(self):
        self.assertEqual(["Charged"], [item.title for item in self.build(activity_data.CHARGING)])
        self.assertEqual(["Trip"], [item.title for item in self.build(activity_data.TRIPS)])
        self.assertEqual(["Disconnected"], [item.title for item in self.build(activity_data.PROBLEMS)])

    def test_charge_detail(self):
        charge = [item for item in self.build() if item.kind == activity_data.CHARGING][0]
        self.assertEqual("35 → 80 % · 4 h 00 · 16.2 kWh · 4.86 €", charge.detail)

    def test_latest_problem_only_of_the_last_day(self):
        self.assertEqual("Disconnected", activity_data.latest_problem(self.build(), NOW).title)
        self.assertIsNone(activity_data.latest_problem(self.build(), NOW + timedelta(days=2)))

    def test_csv_has_no_formulas(self):
        text = activity_data.as_csv([activity_data.Item(NOW, activity_data.OTHER, "=HYPERLINK(1)", "a, b")])
        self.assertIn("'=HYPERLINK(1)", text)
        self.assertIn('"a, b"', text)
        self.assertTrue(text.startswith("time,kind,title,detail,problem,count\n"))


class TestActivityPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.activity = get_web_view("activity")

    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)
        for target, value in (("current", "km"),):
            patcher = patch.object(self.activity.units, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(self.activity, "app")
        patcher.start().return_value.config.General.currency = "€"
        self.addCleanup(patcher.stop)

    def page(self, kind="all"):
        with patch.object(self.activity, "_trips", return_value=[]), \
                patch.object(self.activity, "_charges", return_value=[]):
            content, problem = self.activity.show_activity(kind, "7", 0)
        return json.dumps([content, problem], default=lambda o: o.to_plotly_json())

    def test_problem_on_top_and_marked(self):
        events.record(events.COMMAND, "Stop charging: not sent", level=logging.ERROR)
        page = self.page()
        self.assertIn("problem-note", page)
        self.assertIn('"Problem"', page)
        self.assertIn("Today", page)

    def test_empty(self):
        self.assertIn("Nothing in this range yet.", self.page())

    def test_layout_links_the_technical_log(self):
        layout = json.dumps(self.activity.get_activity_layout().to_plotly_json(), default=lambda o: o.to_plotly_json())
        self.assertIn("/log", layout)
        self.assertIn("Export CSV", layout)

    def test_download(self):
        events.record(events.USER, "Web page: automatic stop 80 %")
        with patch.object(self.activity, "_trips", return_value=[]), \
                patch.object(self.activity, "_charges", return_value=[]):
            data = self.activity.download(1, "all", "7")
        self.assertEqual("psacc-activity.csv", data["filename"])
        self.assertIn("automatic stop 80 %", data["content"])


if __name__ == "__main__":
    unittest.main()


class TestActivityNumbers(unittest.TestCase):
    def test_numbers_of_trips_follow_the_browser(self):
        activity = get_web_view("activity")
        parts = activity._local_numbers("1 234.5 km · 1 h 56 · 33.3 kWh/100km")  # pylint: disable=protected-access
        numbers = [(part.value, getattr(part, "data-digits")) for part in parts if not isinstance(part, str)]
        self.assertEqual([("1234.5", 1), ("1.0", 0), ("56.0", 0), ("33.3", 1)], numbers)
        self.assertEqual(" km · ", parts[1])


class TestRoutineStatus(unittest.TestCase):
    def test_a_status_as_asked_is_left_out(self):
        from psa_car_controller.web.view import activity_data  # pylint: disable=import-outside-toplevel
        now = datetime.now(timezone.utc)
        status = events.Event(now, events.API, "INFO", "Status: battery 80 %, charging Disconnected")
        failed = events.Event(now, events.API, "WARNING", "Status request failed: HTTP 500")
        change = events.Event(now, events.USER, "INFO", "Charge limit set to 80 %")
        titles = [item.title for item in activity_data.build([status, failed, change], now=now)]
        self.assertEqual(["Charge limit set to 80 %", "Status request failed"], sorted(titles))
