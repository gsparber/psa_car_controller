"""Settings in the new design: automatic units, the Activity row with its problem count, the broker on its own page."""
import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from dash import html
from flask import Flask

from psa_car_controller.common import events
from psa_car_controller.web import units
from tests.utils import get_web_view


def as_json(component):
    return json.dumps(component.to_plotly_json(), default=lambda o: o.to_plotly_json())


class TestAutomaticUnits(unittest.TestCase):
    def test_from_languages(self):
        self.assertEqual(units.MI, units.from_languages("en-US,en;q=0.9"))
        self.assertEqual(units.MI, units.from_languages("en-GB"))
        self.assertEqual(units.KM, units.from_languages("de-AT,de;q=0.9,en-US;q=0.8"))
        self.assertEqual(units.KM, units.from_languages("fr"))
        self.assertEqual(units.KM, units.from_languages(""))
        self.assertEqual(units.KM, units.from_languages(None))
        # the first language with a region decides
        self.assertEqual(units.MI, units.from_languages("en,en-US;q=0.9"))

    def test_setting(self):
        self.assertEqual(units.AUTO, units.setting(" Auto "))
        self.assertEqual(units.MI, units.setting("miles"))
        self.assertEqual(units.KM, units.setting("furlong"))

    def current(self, setting, accept_language=None):
        app = MagicMock()
        app.config.General.length_unit = setting
        with patch("psa_car_controller.psacc.application.car_controller.PSACarController", return_value=app):
            if accept_language is None:
                return units.current()
            headers = {"Accept-Language": accept_language} if accept_language else {}
            with Flask(__name__).test_request_context(headers=headers):
                return units.current()

    def test_auto_follows_the_browser(self):
        self.assertEqual(units.MI, self.current("auto", "en-US"))
        self.assertEqual(units.KM, self.current("auto", "de-DE"))
        self.assertEqual(units.KM, self.current("auto", ""))

    def test_auto_outside_of_a_request_is_km(self):
        self.assertEqual(units.KM, self.current("auto"))

    def test_a_fixed_unit_ignores_the_browser(self):
        self.assertEqual(units.KM, self.current("km", "en-US"))
        self.assertEqual(units.MI, self.current("mi", "de-DE"))


class TestProblemCount(unittest.TestCase):
    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)

    def test_only_warnings_and_errors_of_the_last_day(self):
        events.record(events.API, "fine")
        events.record(events.MQTT, "Subscription failed", level=logging.WARNING)
        events.record(events.COMMAND, "Stop: not sent", level=logging.ERROR)
        self.assertEqual(2, events.problem_count())
        self.assertEqual(0, events.problem_count(now=datetime.now(timezone.utc) + timedelta(hours=25)))

    def test_repeats_count_once(self):
        for _ in range(3):
            events.record(events.API, "Status request failed", level=logging.WARNING, same_as="429")
        self.assertEqual(1, events.problem_count())


class TestSettingsPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = get_web_view("settings")

    def setUp(self):
        events.EVENTS.clear()
        self.addCleanup(events.EVENTS.clear)
        patcher = patch.object(self.settings, "app")
        self.app = patcher.start()
        self.addCleanup(patcher.stop)
        self.app.return_value.config.General.length_unit = "auto"
        broker = self.app.return_value.config.Home_Assistant_MQTT
        broker.is_enable.return_value = False
        for name, value in dict(enabled=False, host=None, port=1883, tls=False, username=None, password=None,
                                discovery_prefix="homeassistant", base_topic="psa_car_controller").items():
            setattr(broker, name, value)
        self.app.return_value.home_assistant = None

    def page(self):
        with patch.object(self.settings, "current_state", return_value=[self.settings.LOGGED_IN, None, None]):
            return as_json(self.settings.get_settings_layout())

    def test_activity_row_with_the_problems(self):
        events.record(events.COMMAND, "Stop: not sent", level=logging.ERROR)
        page = self.page()
        self.assertIn("Activity", page)
        self.assertIn('"aria-label": "1 problem"', page)
        self.assertIn("Stop: not sent", page)

    def test_no_badge_without_problems(self):
        events.record(events.API, "Status received")
        self.assertNotIn("badge-count", self.page())

    def test_units_offer_automatic(self):
        page = self.page()
        self.assertIn("Automatic", page)
        self.assertIn('"value": "auto"', page)

    def test_broker_is_a_row_and_its_form_on_its_own_page(self):
        page = self.page()
        self.assertIn(self.settings.HA_PATH, page)
        self.assertNotIn(self.settings.HA_INPUTS["host"], page)
        self.assertIn(self.settings.HA_INPUTS["host"], as_json(self.settings.get_home_assistant_layout()))

    def test_one_column_then_the_activity_column(self):
        page = self.page()
        self.assertLess(page.index("settings-main"), page.index("settings-activity"))
        self.assertIn("settings-activity d-none d-lg-block", page)

    def test_recent_activity_column(self):
        activity = get_web_view("activity")
        events.record(events.COMMAND, "Stop: not sent", level=logging.ERROR)
        with patch.object(activity, "_trips", return_value=[]), patch.object(activity, "_charges", return_value=[]), \
                patch.object(activity, "app"), patch.object(activity.units, "current", return_value="km"):
            recent = as_json(html.Div(activity.show_recent(None)))
        self.assertIn("not sent", recent)
        self.assertIn("problem-note", recent)
        self.assertNotIn("[[", recent.replace(" ", ""))

    def test_save_auto(self):
        self.assertTrue(self.settings.set_length_unit("auto"))
        self.assertEqual("auto", self.app.return_value.config.General.length_unit)
        self.assertTrue(self.settings.set_length_unit("miles"))
        self.assertEqual("mi", self.app.return_value.config.General.length_unit)


if __name__ == "__main__":
    unittest.main()
