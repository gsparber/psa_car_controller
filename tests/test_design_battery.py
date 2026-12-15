import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from psa_car_controller.psa import precond_programs
from psa_car_controller.web.view import status_text, ui
from tests.utils import get_web_view

TZ = timezone(timedelta(hours=1))
MONDAY_7 = datetime(2026, 12, 14, 7, 0, tzinfo=TZ)


def program(on=1, days=(1, 1, 1, 1, 1, 0, 0), hour=7, minute=30):
    return {"on": on, "day": list(days), "hour": hour, "minute": minute}


class TestNextStart(unittest.TestCase):
    def test_later_today(self):
        self.assertEqual(MONDAY_7.replace(minute=30), precond_programs.next_start({"program1": program()}, MONDAY_7))

    def test_passed_today_is_tomorrow(self):
        start = precond_programs.next_start({"program1": program(hour=6)}, MONDAY_7)
        self.assertEqual(datetime(2026, 12, 15, 6, 30, tzinfo=TZ), start)

    def test_weekend_only_waits_for_saturday(self):
        start = precond_programs.next_start({"program1": program(days=(0, 0, 0, 0, 0, 1, 0))}, MONDAY_7)
        self.assertEqual(datetime(2026, 12, 19, 7, 30, tzinfo=TZ), start)

    def test_earliest_of_several(self):
        programs = {"program1": program(hour=9), "program2": program(hour=8)}
        self.assertEqual(8, precond_programs.next_start(programs, MONDAY_7).hour)

    def test_off_or_unset_programs_are_ignored(self):
        programs = {"program1": program(on=0), "program2": program(days=(0,) * 7),
                    "program3": {"on": 1, "day": [1] * 7, "hour": precond_programs.UNSET_HOUR, "minute": 0}}
        self.assertIsNone(precond_programs.next_start(programs, MONDAY_7))
        self.assertIsNone(precond_programs.next_start(None, MONDAY_7))


class TestLevelBlock(unittest.TestCase):
    def test_level_range_and_bar(self):
        block = ui.level_block(72, 200, "km", 80, True)
        row, bar, times = block.children
        self.assertEqual("Battery {72} percent, range {200} km", getattr(row, "data-label"))
        self.assertEqual("Battery {72} percent, charging to the {80} percent limit", getattr(bar, "data-label"))
        self.assertIsNone(times)

    def test_fuel_has_its_name(self):
        _, bar, _ = ui.level_block(40, 300, "km", name="Fuel").children
        self.assertEqual("Fuel {40} percent", getattr(bar, "data-label"))


class TestChargeTimes(unittest.TestCase):
    def setUp(self):
        self.home = get_web_view("home")
        self.car = MagicMock(vin="VIN1")

    def times(self, charging, start=None, stop=None, programs=None):
        state = MagicMock()
        state.chc.get.return_value.get_stop_hour.return_value = stop
        with patch.object(self.home, "app", return_value=state), \
                patch.object(self.home, "charge_start_of", return_value=start), \
                patch.object(self.home, "current_programs", return_value=programs):
            return self.home.charge_times(self.car, charging, MONDAY_7)

    def test_nothing_known_is_no_row(self):
        self.assertIsNone(self.times(False))

    def test_start_stop_and_climate(self):
        row = self.times(True, (MONDAY_7 - timedelta(hours=1), 35), [7, 45], {"program1": program()})
        text = str(row.to_plotly_json())
        self.assertIn("'from '", text)
        self.assertIn("latest stop 07:45", text)
        self.assertIn("depart 07:30", text)

    def test_start_only_while_charging(self):
        row = self.times(False, (MONDAY_7, 35), None, {"program1": program(hour=6)})
        text = str(row.to_plotly_json())
        self.assertNotIn("'from '", text)
        self.assertIn("depart 06:30 Tue", text)

    def test_no_stop_at_midnight(self):
        self.assertIsNone(self.times(False, stop=[0, 0]))


class TestEstimate(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc)

    def forecast(self, level=36, minutes=20, speed=0.25, limit=80):
        return {"level": level, "since": self.NOW - timedelta(minutes=minutes), "speed": speed, "limit": limit}

    def test_level_plus_speed_since_the_report(self):
        self.assertAlmostEqual(41, status_text.estimated_level(self.forecast(), self.NOW))

    def test_not_past_the_limit(self):
        self.assertEqual(80, status_text.estimated_level(self.forecast(minutes=600), self.NOW))

    def test_none_without_a_forecast(self):
        self.assertIsNone(status_text.estimated_level(None, self.NOW))
        self.assertIsNone(status_text.estimated_level({"level": 36}, self.NOW))

    def test_shown_lighter_and_in_words(self):
        row, bar, _ = ui.level_block(36, 62, "km", 80, True, estimate=41.2, reported="13 min ago").children
        text = str(row.to_plotly_json())
        self.assertIn("level-value charging estimated", text)
        self.assertIn("level-reported", text)
        self.assertIn("13 min ago", text)
        self.assertEqual("Battery about {41} percent now, the car reported {36} percent, range {62} km",
                         getattr(row, "data-label"))
        self.assertEqual("41.2%", bar.style["--estimate"])
        self.assertIn("estimated {41} percent now", getattr(bar, "data-label"))

    def test_not_shown_without_a_gain(self):
        row, bar, _ = ui.level_block(36, 62, "km", 80, True, estimate=36.3).children
        self.assertNotIn("estimated", str(row.to_plotly_json()))
        self.assertNotIn("--estimate", bar.style)


class TestBarNotes(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc)

    def setUp(self):
        self.home = get_web_view("home")

    def notes(self, start=30, limit=80, minutes_left=69, speed=0.25, estimate=58):
        forecast = {"level": 54, "speed": speed, "limit": limit, "at": self.NOW + timedelta(minutes=minutes_left)}
        return self.home.bar_notes(start, limit, forecast, estimate, self.NOW)

    def text(self, notes):
        return [(at, str(children)) for at, children in notes]

    def test_start_stop_and_full(self):
        notes = self.text(self.notes(limit=70))
        self.assertEqual([30, 70, "end"], [at for at, _ in notes])
        self.assertIn("in 1 h 9 min", notes[1][1])
        self.assertIn("2 h 48 min", notes[2][1])  # (100 - 58) / 0.25 = 168 min

    def test_no_room_for_100_next_to_a_high_limit(self):
        self.assertEqual([30, 80], [at for at, _ in self.notes(limit=80)])

    def test_start_left_out_close_to_the_limit(self):
        self.assertEqual([80], [at for at, _ in self.notes(start=65, limit=80)])

    def test_nothing_without_a_forecast(self):
        self.assertEqual([], self.home.bar_notes(30, 80, None, None, self.NOW))

    def test_start_mark_on_the_bar(self):
        bar = ui.battery_bar(54, 80, True, start=30, notes=[(80, "stop in 1 h")])
        self.assertEqual("30%", bar.style["--start"])
        self.assertIn("charging since {30} percent", getattr(bar, "data-label"))
        self.assertIn("battery-bar-notes", str(bar.to_plotly_json()))
        self.assertIn("charging", bar.className)


class TestSweep(unittest.TestCase):
    def test_one_sweep_from_the_start_to_the_estimate(self):
        bar = ui.battery_bar(54, 80, True, estimate=58, start=30)
        self.assertEqual(("30%", "58%"), (bar.style["--sweep-from"], bar.style["--sweep-to"]))
        self.assertEqual(1, str(bar.to_plotly_json()).count("battery-bar-sweep"))

    def test_from_empty_to_the_level_without_start_and_estimate(self):
        bar = ui.battery_bar(54, 80, True)
        self.assertEqual(("0%", "54%"), (bar.style["--sweep-from"], bar.style["--sweep-to"]))

    def test_none_when_not_charging(self):
        self.assertNotIn("battery-bar-sweep", str(ui.battery_bar(54, 80, False).to_plotly_json()))


class TestGreenWhileCharging(unittest.TestCase):
    def test_green_right_after_a_report(self):
        row = ui.level_block(54, 110, "km", 80, True).children[0]
        self.assertIn("level-value charging", str(row.to_plotly_json()))

    def test_not_green_when_not_charging(self):
        row = ui.level_block(54, 110, "km", 80, False).children[0]
        self.assertNotIn("charging", str(row.to_plotly_json()))
